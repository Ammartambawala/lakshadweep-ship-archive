"""Build the SQLite schedule database from the raw archive and saved extractions.

    python -m extractor.build_db [--out lakshadweep.sqlite]

No LLM here: the database is rebuilt from scratch on every run with fixed rules,
so it can be dropped and recreated at any time and a rule change applies to the
whole history at once.

All times in the database are IST (UTC+05:30) without an offset.

How sailings are merged (see README for the full description):
  * The unit of schedule data is a vessel-day: the calls one vessel makes on one
    date, as printed in one cell of a schedule grid.
  * Observations are applied oldest first. For each vessel-day the newest
    statement wins. A re-post that says the same thing is not an update.
  * A new full schedule replaces what it covers: a vessel-day of the same kind
    of vessel (ship or HSC) inside its date range that it no longer lists is
    marked dropped.
  * Cancellations and delays change the status but keep the last known times.
  * Vessel-days are then joined into trips (a trip ends at a mainland port or
    where the vessel stays more than 8 hours), and every origin-destination pair
    along a trip becomes a row in od_connection.
  * Booking notices attach to the matching trip; Telegram movement reports fill
    actual departure and arrival times.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetcher.common import DATA, ROOT, read_json

from . import sources
from .reference import PORTS, VESSELS, is_mainland, vessel_type

log = logging.getLogger("build_db")
EXTRACTED = DATA / "extracted"
SAILING = ("scheduled", "additional")
NO_CALLS = ("standby", "lay_up", "no_service")
LAYOVER_HOURS = 8
MATCH_WINDOW_HOURS = {"ship": 18, "hsc": 4}  # how far a report may be from the planned time


# --- Loading ----------------------------------------------------------------------


@dataclass
class Obs:
    ref: str
    published_at: str
    source: str
    kind: str
    result: dict
    order: int = 0


def load_observations() -> tuple[list[Obs], list[dict]]:
    obs, extraction_rows = [], []
    for f in sorted((EXTRACTED / "irctc").glob("*/v*.json")):
        e = read_json(f, None)
        if not e:
            continue
        obs.append(Obs(e["source_ref"], e["published_at"], "irctc", e["result"].get("kind"), e["result"]))
        extraction_rows.append(e)
    latest: dict[str, dict] = {}
    for f in sorted((EXTRACTED / "telegram").glob("*/*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                e = json.loads(line)
                prev = latest.get(e["source_ref"])
                if prev is None or e["extracted_at"] >= prev["extracted_at"]:
                    latest[e["source_ref"]] = e
    for e in latest.values():
        obs.append(Obs(e["source_ref"], e["published_at"], "telegram", e["result"].get("kind"), e["result"]))
        extraction_rows.append(e)
    obs.sort(key=lambda o: (o.published_at or "", 0 if o.source == "irctc" else 1, o.ref))
    for i, o in enumerate(obs):
        o.order = i
    return obs, extraction_rows


# --- Unlabelled schedule columns --------------------------------------------------


def route_key(calls) -> str:
    return "-".join(c["port"] for c in calls)


UNCONFIRMED_RE = re.compile(r"^UNCONFIRMED_(HSC)_COL(\d+)$")


def any_vessel_type(code: str) -> str | None:
    """vessel_type, also for the placeholder codes of unconfirmed HSCs."""
    m = UNCONFIRMED_RE.match(code)
    return m.group(1).lower() if m else vessel_type(code)


def unconfirmed_name(code: str) -> str:
    return f"HSC not confirmed (schedule column {UNCONFIRMED_RE.match(code).group(2)})"


def _add_note(vd: dict, text: str):
    vd["note"] = f"{vd.get('note') or ''} [{text}]".strip()


def resolve_unknown_vessels(obs: list[Obs]) -> list[dict]:
    """Name unlabelled schedule columns by matching their routes to other sources.

    Some PDFs lose a column header (it prints as "50"). If another source names
    one vessel, and only one, sailing exactly that route on the same date (a
    booking notice, a daily programme), the sailing gets that vessel.

    HSC columns are matched day by day, because one column can hold different
    craft on different days. A sailing no other source names is kept under a
    placeholder code (UNCONFIRMED_HSC_COL5) instead of a guess. Ships sail for
    days on end, so a ship column is matched as a whole. Returns a log of
    decisions, one per HSC sailing or ship column.
    """
    known: dict[tuple[str, str], set[str]] = defaultdict(set)  # (date, route) -> vessels
    for o in obs:
        r = o.result
        for vd in r.get("vessel_days", []):
            if not vd["vessel"].startswith("?") and vd["calls"]:
                known[(vd["date"], route_key(vd["calls"]))].add(vd["vessel"])
        for b in r.get("bookings", []):
            if b.get("vessel") and b.get("service_date") and b.get("route"):
                known[(b["service_date"], b["route"])].add(b["vessel"])
        for c in r.get("changes", []):
            if c.get("route"):
                known[(c["date"], c["route"])].add(c["vessel"])

    decisions = []
    for o in obs:
        vds = o.result.get("vessel_days", [])
        unnamed = [vd for vd in vds if vd["vessel"].startswith("?")]
        if not unnamed:
            continue
        named = {vd["vessel"] for vd in vds if not vd["vessel"].startswith("?")}
        if {vessel_type(v) for v in named} == {"hsc"}:
            decisions += _resolve_by_day(o, unnamed, named, known)
        else:
            decisions += _resolve_by_column(o, unnamed, named, known)
    return decisions


def _resolve_by_day(o: Obs, unnamed: list[dict], named: set[str], known: dict) -> list[dict]:
    decisions = []
    same_route = Counter((vd["date"], route_key(vd["calls"])) for vd in unnamed)
    candidates = [known.get((vd["date"], route_key(vd["calls"])), set()) - named for vd in unnamed]
    for vd, cands in zip(unnamed, candidates):
        header, route = vd["vessel"][1:], route_key(vd["calls"])
        # Two unnamed columns with the same route on one day cannot be told apart.
        choice = next(iter(cands)) if len(cands) == 1 and same_route[(vd["date"], route)] == 1 else None
        if choice:
            vd["vessel"] = choice
            _add_note(vd, f"vessel inferred from other sources for column '{header}'")
        else:
            m = re.search(r"column (\d+)", header, re.I)
            vd["vessel"] = f"UNCONFIRMED_HSC_COL{m.group(1) if m else 0}"
            _add_note(vd, f"vessel not confirmed: the schedule prints no name for column '{header}'")
        if vd["calls"]:
            decisions.append({"source_ref": o.ref, "column": header, "date": vd["date"], "route": route,
                              "vessel": choice, "votes": {v: 1 for v in sorted(cands)}})
    return decisions


def _resolve_by_column(o: Obs, unnamed: list[dict], named: set[str], known: dict) -> list[dict]:
    decisions = []
    taken = set(named)
    for ph in sorted({vd["vessel"] for vd in unnamed}):
        column = [vd for vd in unnamed if vd["vessel"] == ph]
        votes = Counter(v for vd in column if vd["calls"]
                        for v in known.get((vd["date"], route_key(vd["calls"])), ()) if v not in taken)
        ranked = votes.most_common(2)
        choice = ranked[0][0] if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]) else None
        decisions.append({"source_ref": o.ref, "column": ph[1:], "date": None, "route": None,
                          "vessel": choice, "votes": dict(votes)})
        if choice:
            taken.add(choice)
            for vd in column:
                vd["vessel"] = choice
                _add_note(vd, f"vessel inferred from other sources for column '{ph[1:]}'")
    return decisions


# --- Vessel-day state ---------------------------------------------------------------


@dataclass
class Cell:
    vessel: str
    date: str
    status: str = ""
    calls: list = field(default_factory=list)
    note: str | None = None
    first_published_at: str | None = None
    first_ref: str | None = None
    last_changed_at: str | None = None
    change_refs: list = field(default_factory=list)  # refs that changed this cell, in order
    mention_refs: set = field(default_factory=set)


def calls_text(calls) -> str:
    return " / ".join(f"{c['port']} {c['arr'] or ''}-{c['dep'] or ''}".strip() for c in calls)


class Ledger:
    def __init__(self):
        self.cells: dict[tuple[str, str], Cell] = {}
        self.changes: list[dict] = []

    def apply(self, o: Obs, vessel, date, status=None, calls=None, note=None):
        cell = self.cells.get((vessel, date))
        new = cell is None
        if new:
            cell = self.cells[(vessel, date)] = Cell(vessel, date)
        cell.mention_refs.add(o.ref)
        old_status, old_calls = cell.status, cell.calls
        if calls is not None:
            calls = [dict(c) for c in calls]
            # Same route with some times missing (e.g. a daily programme): keep known times.
            if old_calls and route_key(old_calls) == route_key(calls):
                for c, oc in zip(calls, old_calls):
                    c["arr"] = c["arr"] or oc["arr"]
                    c["dep"] = c["dep"] or oc["dep"]
        new_status = status if status is not None else old_status
        new_calls = calls if calls is not None else old_calls
        changed = []
        if new_status != old_status:
            changed.append(("status", old_status or None, new_status))
        if route_key(new_calls) != route_key(old_calls) or calls_text(new_calls) != calls_text(old_calls):
            changed.append(("calls", calls_text(old_calls) or None, calls_text(new_calls) or None))
        cell.status, cell.calls = new_status, new_calls
        if note:
            cell.note = note
        if changed:
            if cell.first_published_at is None:
                cell.first_published_at, cell.first_ref = o.published_at, o.ref
            else:
                for fld, a, b in changed:
                    self.changes.append(
                        {"vessel": vessel, "date": date, "field": fld, "old_value": a, "new_value": b,
                         "changed_at": o.published_at, "source_ref": o.ref}
                    )
            cell.last_changed_at = o.published_at
            if o.ref not in cell.change_refs:
                cell.change_refs.append(o.ref)

    def apply_obs(self, o: Obs):
        r = o.result
        listed = set()
        for vd in r.get("vessel_days", []):
            listed.add((vd["vessel"], vd["date"]))
            self.apply(o, vd["vessel"], vd["date"], vd["status"], vd["calls"], vd.get("note"))

        # A full schedule replaces what it covers.
        if r.get("kind") == "full_schedule" and r.get("coverage_from") and r.get("coverage_to"):
            types = {any_vessel_type(v) for v, _d in listed if any_vessel_type(v)}
            for (v, d), cell in list(self.cells.items()):
                if (
                    any_vessel_type(v) in types
                    and r["coverage_from"] <= d <= r["coverage_to"]
                    and (v, d) not in listed
                    and cell.status in SAILING
                ):
                    self.apply(o, v, d, "dropped", note="not in the newer full schedule")

        for ch in r.get("changes", []):
            v, d, act = ch["vessel"], ch["date"], ch["action"]
            existing = self.cells.get((v, d))
            route_calls = [{"port": p, "arr": None, "dep": None} for p in (ch.get("route") or "").split("-") if p]
            base_calls = existing.calls if existing and existing.calls else route_calls
            if act == "cancelled":
                self.apply(o, v, d, "cancelled", None if existing and existing.calls else base_calls, ch.get("reason"))
            elif act in ("postponed", "advanced") and ch.get("new_date"):
                self.apply(o, v, d, act, None if existing and existing.calls else base_calls,
                           f"{act} to {ch['new_date']}" + (f": {ch['reason']}" if ch.get("reason") else ""))
                self.apply(o, v, ch["new_date"], "scheduled", ch["new_calls"] or base_calls, f"{act} from {d}")
            elif act == "delayed":
                self.apply(o, v, d, "delayed", ch["new_calls"] or None, ch.get("reason"))
            elif act in ("retimed", "rerouted"):
                if ch["new_calls"]:
                    self.apply(o, v, d, None, ch["new_calls"], ch.get("reason"))
            elif act == "reinstated":
                self.apply(o, v, d, "scheduled", ch["new_calls"] or None, ch.get("reason"))
            elif act == "additional":
                self.apply(o, v, d, "additional", ch["new_calls"] or base_calls, ch.get("reason"))


# --- Trips ----------------------------------------------------------------------------


def _dt(date: str, hhmm: str | None) -> datetime | None:
    return datetime.fromisoformat(f"{date}T{hhmm}") if hhmm else None


def _fmt(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M") if dt else None


@dataclass
class TripCall:
    port: str
    arr: datetime | None
    dep: datetime | None
    cells: list  # Cell objects this call came from
    overnight: bool = False  # same port on two dates with unknown times

    def time(self):
        """Best known time for ordering; midnight of its date when no time is printed."""
        return self.arr or self.dep or datetime.fromisoformat(self.cells[0].date)

    def date(self) -> str:
        return (self.dep or self.arr).date().isoformat() if (self.dep or self.arr) else self.cells[-1].date


def _cell_calls(cell: Cell) -> list[TripCall]:
    out, prev_t, shift = [], None, timedelta(0)
    for c in cell.calls:
        arr, dep = _dt(cell.date, c["arr"]), _dt(cell.date, c["dep"])
        arr, dep = arr and arr + shift, dep and dep + shift
        if prev_t and (arr or dep) and (arr or dep) < prev_t:  # crossed midnight inside one cell
            shift += timedelta(days=1)
            arr, dep = arr and arr + timedelta(days=1), dep and dep + timedelta(days=1)
        if arr and dep and dep < arr:
            dep += timedelta(days=1)
        prev_t = dep or arr or prev_t
        out.append(TripCall(c["port"], arr, dep, [cell]))
    return out


def _split_chain(vessel: str, flat: list[TripCall]) -> list[dict]:
    """Cut a ship's chain of calls into trips: at mainland ports, long layovers and gaps."""
    trips, current = [], []

    def close():
        if len(current) >= 2:
            trips.append(_trip(vessel, list(current)))

    for tc in flat:
        if current:
            prev = current[-1]
            if tc.time() - (prev.dep or prev.time()) > timedelta(hours=60):
                close()
                current = []
        dwell = (tc.dep - tc.arr) if tc.arr and tc.dep else None
        ends_here = current and (
            is_mainland(tc.port) or tc.overnight or (dwell and dwell > timedelta(hours=LAYOVER_HOURS))
        )
        if ends_here:
            current.append(TripCall(tc.port, tc.arr, None, tc.cells[:1]))
            close()
            current = [TripCall(tc.port, None, tc.dep, tc.cells[-1:])]
        else:
            current.append(tc)
    close()
    return trips


def build_trips(ledger: Ledger) -> list[dict]:
    by_vessel: dict[str, list[Cell]] = defaultdict(list)
    for (v, _d), cell in ledger.cells.items():
        if v.startswith("?") or cell.status in NO_CALLS or not cell.calls:
            continue
        by_vessel[v].append(cell)

    trips = []
    for vessel, cells in by_vessel.items():
        cells.sort(key=lambda c: c.date)
        if any_vessel_type(vessel) == "hsc":
            # HSCs run day trips: each vessel-day is one trip.
            for cell in cells:
                calls = _cell_calls(cell)
                if len(calls) >= 2:
                    trips.append(_trip(vessel, calls))
            continue
        # Ships: one continuous chain of calls, cut into trips.
        flat: list[TripCall] = []
        for cell in cells:
            for tc in _cell_calls(cell):
                # Same port twice in a row (e.g. "KOCHI Arr.0700" then next day "KOCHI Dept.1430"): one call.
                if flat and flat[-1].port == tc.port:
                    last = flat[-1]
                    if last.cells[-1].date != cell.date and not (last.arr and tc.dep):
                        last.overnight = True
                    last.arr = last.arr or tc.arr
                    last.dep = tc.dep or last.dep
                    last.cells = last.cells + [cell]
                else:
                    flat.append(tc)
        trips += _split_chain(vessel, flat)
    return trips


def _trip(vessel: str, calls: list[TripCall]) -> dict:
    cells = []
    for c in calls:
        for cell in c.cells:
            if cell not in cells:
                cells.append(cell)
    first_cell = calls[0].cells[-1]
    statuses = {c.status for c in cells}
    status = first_cell.status
    if status in SAILING and "cancelled" in statuses:
        status = "partly_cancelled"
    origin = calls[0]
    start = origin.dep or origin.arr
    change_refs = []
    for cell in cells:
        for r in cell.change_refs:
            if r not in change_refs:
                change_refs.append(r)
    trip_id = f"{vessel}:{origin.date()}T{start:%H%M}:{origin.port}" if start else f"{vessel}:{origin.date()}:{origin.port}"
    return {
        "trip_id": trip_id,
        "vessel": vessel,
        "service_date": origin.date(),
        "status": status,
        "route": "-".join(c.port for c in calls),
        "calls": calls,
        "first_published_at": min(c.first_published_at for c in cells if c.first_published_at),
        "first_source_ref": min(cells, key=lambda c: c.first_published_at or "9").first_ref,
        "last_changed_at": max(c.last_changed_at for c in cells if c.last_changed_at),
        "n_updates": len(change_refs),
        "n_sources": len(set().union(*(c.mention_refs for c in cells))),
        "notes": "; ".join(sorted({c.note for c in cells if c.note})) or None,
    }


# --- Bookings and movements -------------------------------------------------------------


def match_bookings(obs: list[Obs], trips: list[dict]) -> list[dict]:
    by_vessel = defaultdict(list)
    for t in trips:
        by_vessel[t["vessel"]].append(t)
    rows = []
    for o in obs:
        for b in o.result.get("bookings", []):
            trip = None
            if b.get("vessel") and b.get("service_date"):
                cands = [t for t in by_vessel[b["vessel"]] if t["service_date"] == b["service_date"]]
                if not cands:
                    cands = [
                        t for t in by_vessel[b["vessel"]]
                        if any(c.date() == b["service_date"] for c in t["calls"])
                    ]
                if b.get("route") and len(cands) > 1:
                    first = b["route"].split("-")[0]
                    cands = [t for t in cands if t["route"].startswith(first)] or cands
                trip = cands[0] if cands else None
            rows.append({**b, "published_at": o.published_at, "source_ref": o.ref, "trip_id": trip["trip_id"] if trip else None})
            if trip:
                trip.setdefault("bookings", []).append(rows[-1])
    for t in trips:
        bs = t.get("bookings", [])
        general = [b for b in bs if b["quota"] == "general"] or bs
        if general:
            latest = max(general, key=lambda b: b["published_at"])
            t["booking_opens_at"] = latest["opens_at"]
            t["booking_notice_at"] = min(b["published_at"] for b in general)
    return rows


def match_movements(obs: list[Obs], trips: list[dict]) -> list[dict]:
    calls_by_vp = defaultdict(list)  # (vessel, port) -> [(trip, seq, call)]
    for t in trips:
        for i, c in enumerate(t["calls"]):
            calls_by_vp[(t["vessel"], c.port)].append((t, i, c))
    rows = []
    slot = {"departed": "dep", "boarding": "dep", "arrived": "arr", "berthed": "arr", "eta": "arr"}
    for o in obs:
        for m in o.result.get("movements", []):
            at = datetime.fromisoformat(m["at"])
            ev = m["event"]
            # A report of something that has already happened cannot be later than the post itself
            # ("DEPT KVT 0740" posted at 06:46 is a typo); keep it, but do not use it.
            usable = ev == "eta" or not o.published_at or at <= datetime.fromisoformat(o.published_at) + timedelta(minutes=15)
            best = None
            window = timedelta(hours=MATCH_WINDOW_HOURS.get(vessel_type(m["vessel"]), 18))
            for t, i, c in calls_by_vp.get((m["vessel"], m["port"]), []) if usable else []:
                if i == 0 and slot[ev] == "arr" and c.arr is None:
                    continue  # nobody reports arriving at the port a trip starts from
                planned = (c.dep or c.arr) if slot[ev] == "dep" else (c.arr or c.dep)
                if planned is not None:
                    d = abs(at - planned)
                elif c.date() == at.date().isoformat():
                    # No printed time (e.g. a daily programme): same date, and the first call at
                    # this port after the last call the vessel is known to have left.
                    acts = t.get("actuals", {})
                    progress = max((k for k, a in acts.items() if "dep" in a), default=-1)
                    ok = i > progress and (slot[ev] == "dep" or i > 0)
                    d = timedelta(hours=3, minutes=i) if ok else None
                else:
                    d = None
                if d is not None and d <= max(window, timedelta(hours=4)) and (best is None or d < best[0]):
                    best = (d, t, i, c)
            row = {**m, "published_at": o.published_at, "source_ref": o.ref, "trip_id": None, "call_seq": None}
            if best:
                _d, t, i, c = best
                row["trip_id"], row["call_seq"] = t["trip_id"], i
                act = t.setdefault("actuals", defaultdict(dict))[i]
                if ev == "departed" and "dep" not in act:
                    act["dep"] = at
                elif ev in ("arrived", "berthed") and ("arr" not in act or ev == "arrived" and act.get("arr_from") == "berthed"):
                    act["arr"], act["arr_from"] = at, ev
                elif ev == "eta":
                    act["eta"] = at  # latest ETA wins (observations are in time order)
            rows.append(row)
    return rows


# --- SQLite -------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE port (code TEXT PRIMARY KEY, name TEXT, mainland INTEGER);
CREATE TABLE vessel (code TEXT PRIMARY KEY, name TEXT, type TEXT);

-- Layer 1: raw sources (one row per alert version or Telegram post that was extracted)
CREATE TABLE source_item (
  source_ref TEXT PRIMARY KEY, source TEXT, published_at TEXT, title TEXT, text TEXT, url TEXT, document_path TEXT);

-- Layer 2: what each source said
CREATE TABLE extraction (
  source_ref TEXT PRIMARY KEY, kind TEXT, summary TEXT, model TEXT, prompt_version TEXT, status TEXT,
  problems TEXT, cost_usd REAL, extracted_at TEXT);
CREATE TABLE obs_vessel_day (source_ref TEXT, published_at TEXT, vessel TEXT, date TEXT, status TEXT, calls TEXT, note TEXT);
CREATE TABLE obs_change (source_ref TEXT, published_at TEXT, vessel TEXT, date TEXT, action TEXT, route TEXT,
  new_date TEXT, new_calls TEXT, reason TEXT);
CREATE TABLE booking (source_ref TEXT, published_at TEXT, vessel TEXT, service_date TEXT, route TEXT, opens_at TEXT,
  quota TEXT, notes TEXT, trip_id TEXT);
CREATE TABLE movement (source_ref TEXT, published_at TEXT, vessel TEXT, port TEXT, event TEXT, at TEXT,
  trip_id TEXT, call_seq INTEGER);

-- Layer 3: consolidated
CREATE TABLE vessel_day (vessel TEXT, date TEXT, status TEXT, calls TEXT, note TEXT, first_published_at TEXT,
  first_source_ref TEXT, last_changed_at TEXT, n_updates INTEGER, n_sources INTEGER, PRIMARY KEY (vessel, date));
CREATE TABLE change_log (vessel TEXT, date TEXT, field TEXT, old_value TEXT, new_value TEXT, changed_at TEXT, source_ref TEXT);
CREATE TABLE trip (trip_id TEXT PRIMARY KEY, vessel TEXT, service_date TEXT, status TEXT, route TEXT, origin TEXT,
  destination TEXT, dep_at TEXT, arr_at TEXT, first_published_at TEXT, first_source_ref TEXT, last_changed_at TEXT,
  n_updates INTEGER, n_sources INTEGER, booking_opens_at TEXT, booking_notice_at TEXT, notes TEXT);
CREATE TABLE trip_call (trip_id TEXT, seq INTEGER, port TEXT, arr_at TEXT, dep_at TEXT, actual_arr_at TEXT,
  actual_dep_at TEXT, latest_eta TEXT, PRIMARY KEY (trip_id, seq));
CREATE TABLE od_connection (service_date TEXT, origin TEXT, destination TEXT, vessel TEXT, trip_id TEXT,
  dep_at TEXT, arr_at TEXT, duration_min INTEGER, n_stops INTEGER, status TEXT, first_published_at TEXT,
  last_changed_at TEXT, n_updates INTEGER, booking_opens_at TEXT, booking_notice_at TEXT,
  actual_dep_at TEXT, actual_arr_at TEXT, dep_delay_min INTEGER, arr_delay_min INTEGER);
CREATE TABLE vessel_resolution (source_ref TEXT, column_header TEXT, date TEXT, route TEXT, vessel TEXT, votes TEXT);

CREATE INDEX od_lookup ON od_connection (origin, destination, service_date);
CREATE INDEX od_date ON od_connection (service_date);
CREATE INDEX change_vd ON change_log (vessel, date);

CREATE VIEW needs_review AS
  SELECT 'extraction' AS what, source_ref AS ref, problems AS detail FROM extraction WHERE status != 'ok'
  UNION ALL SELECT 'unnamed column', source_ref, column_header || IFNULL(' ' || date || ' ' || route, '') FROM vessel_resolution WHERE vessel IS NULL
  UNION ALL SELECT 'booking not matched', source_ref, vessel || ' ' || IFNULL(service_date, '?') || ' ' || IFNULL(route, '')
    FROM booking WHERE trip_id IS NULL;
"""


def _mins(a: datetime | None, b: datetime | None):
    return int((b - a).total_seconds() // 60) if a and b else None


def build(out: Path) -> dict:
    obs, extraction_rows = load_observations()
    decisions = resolve_unknown_vessels(obs)
    ledger = Ledger()
    for o in obs:
        ledger.apply_obs(o)
    trips = build_trips(ledger)
    booking_rows = match_bookings(obs, trips)
    movement_rows = match_movements(obs, trips)

    if out.exists():
        out.unlink()
    db = sqlite3.connect(out)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO port VALUES (?,?,?)", [(c, n, int(m)) for c, (n, m, _a) in PORTS.items()])
    db.executemany("INSERT INTO vessel VALUES (?,?,?)", [(c, n, t) for c, (n, t, _a) in VESSELS.items()])
    db.executemany("INSERT INTO vessel VALUES (?,?,?)",
                   [(v, unconfirmed_name(v), any_vessel_type(v))
                    for v in sorted({v for v, _d in ledger.cells if UNCONFIRMED_RE.match(v)})])

    # Layer 1
    refs = {e["source_ref"] for e in extraction_rows}
    for v in sources.irctc_versions():
        if v.ref in refs:
            db.execute(
                "INSERT INTO source_item VALUES (?,?,?,?,?,?,?)",
                (v.ref, "irctc", v.published_at, (v.item.get("title") or "").strip(), v.item.get("description"),
                 v.item.get("documentUrl"), str(v.pdfs[0].relative_to(ROOT)) if v.pdfs else None),
            )
    for p in sources.telegram_posts():
        ref = f"telegram:{p.get('channel', 'lakport')}:{p['id']}"
        if ref in refs:
            db.execute("INSERT INTO source_item VALUES (?,?,?,?,?,?,?)",
                       (ref, "telegram", p["posted_ist"], None, p["text"], p.get("url"), None))

    # Layer 2
    for e in extraction_rows:
        db.execute(
            "INSERT OR REPLACE INTO extraction VALUES (?,?,?,?,?,?,?,?,?)",
            (e["source_ref"], e["result"].get("kind"), e["result"].get("summary"), e.get("model"), e.get("prompt_version"),
             e.get("status"), json.dumps(e.get("problems") or []), e.get("cost_usd"), e.get("extracted_at")),
        )
    for o in obs:
        for vd in o.result.get("vessel_days", []):
            db.execute("INSERT INTO obs_vessel_day VALUES (?,?,?,?,?,?,?)",
                       (o.ref, o.published_at, vd["vessel"], vd["date"], vd["status"], calls_text(vd["calls"]), vd.get("note")))
        for c in o.result.get("changes", []):
            db.execute("INSERT INTO obs_change VALUES (?,?,?,?,?,?,?,?,?)",
                       (o.ref, o.published_at, c["vessel"], c["date"], c["action"], c.get("route"), c.get("new_date"),
                        calls_text(c.get("new_calls") or []) or None, c.get("reason")))
    db.executemany(
        "INSERT INTO booking VALUES (?,?,?,?,?,?,?,?,?)",
        [(b["source_ref"], b["published_at"], b.get("vessel"), b.get("service_date"), b.get("route"), b["opens_at"],
          b.get("quota"), b.get("notes"), b["trip_id"]) for b in booking_rows],
    )
    db.executemany(
        "INSERT INTO movement VALUES (?,?,?,?,?,?,?,?)",
        [(m["source_ref"], m["published_at"], m["vessel"], m["port"], m["event"], m["at"], m["trip_id"], m["call_seq"])
         for m in movement_rows],
    )
    db.executemany("INSERT INTO vessel_resolution VALUES (?,?,?,?,?,?)",
                   [(d["source_ref"], d["column"], d["date"], d["route"], d["vessel"], json.dumps(d["votes"])) for d in decisions])

    # Layer 3
    for cell in ledger.cells.values():
        db.execute(
            "INSERT INTO vessel_day VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cell.vessel, cell.date, cell.status, calls_text(cell.calls) or None, cell.note, cell.first_published_at,
             cell.first_ref, cell.last_changed_at, len(cell.change_refs), len(cell.mention_refs)),
        )
    db.executemany("INSERT INTO change_log VALUES (?,?,?,?,?,?,?)",
                   [(c["vessel"], c["date"], c["field"], c["old_value"], c["new_value"], c["changed_at"], c["source_ref"])
                    for c in ledger.changes])
    n_od = 0
    for t in trips:
        calls = t["calls"]
        actuals = t.get("actuals", {})
        db.execute(
            "INSERT OR REPLACE INTO trip VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t["trip_id"], t["vessel"], t["service_date"], t["status"], t["route"], calls[0].port, calls[-1].port,
             _fmt(calls[0].dep), _fmt(calls[-1].arr), t["first_published_at"], t["first_source_ref"], t["last_changed_at"],
             t["n_updates"], t["n_sources"], t.get("booking_opens_at"), t.get("booking_notice_at"), t["notes"]),
        )
        for i, c in enumerate(calls):
            a = actuals.get(i, {})
            db.execute("INSERT OR REPLACE INTO trip_call VALUES (?,?,?,?,?,?,?,?)",
                       (t["trip_id"], i, c.port, _fmt(c.arr), _fmt(c.dep), _fmt(a.get("arr")), _fmt(a.get("dep")), _fmt(a.get("eta"))))
        # Every origin-destination pair along the trip. Where a port is visited
        # twice (KVT-AGT-KDT-AGT-KVT), keep the quickest way between the two.
        pairs: dict[tuple[str, str], tuple] = {}
        for i, o in enumerate(calls):
            if i == len(calls) - 1 or (o.arr and not o.dep):
                continue
            for j in range(i + 1, len(calls)):
                d = calls[j]
                if d.port == o.port:
                    continue
                dur = _mins(o.dep, d.arr)
                rank = (dur is None, dur or 0, j - i)  # quickest, else fewest stops
                prev = pairs.get((o.port, d.port))
                if prev is None or rank < prev[3]:
                    pairs[(o.port, d.port)] = (i, j, dur, rank)
        for (op, dp), (i, j, dur, _rank) in pairs.items():
            o, d = calls[i], calls[j]
            ai, aj = actuals.get(i, {}), actuals.get(j, {})
            db.execute(
                "INSERT INTO od_connection VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (o.date(), op, dp, t["vessel"], t["trip_id"], _fmt(o.dep), _fmt(d.arr), dur, j - i - 1, t["status"],
                 t["first_published_at"], t["last_changed_at"], t["n_updates"], t.get("booking_opens_at"),
                 t.get("booking_notice_at"), _fmt(ai.get("dep")), _fmt(aj.get("arr")), _mins(o.dep, ai.get("dep")),
                 _mins(d.arr, aj.get("arr"))),
            )
            n_od += 1

    stats = {
        "observations": len(obs),
        "vessel_days": len(ledger.cells),
        "changes": len(ledger.changes),
        "trips": len(trips),
        "od_connections": n_od,
        "bookings": len(booking_rows),
        "bookings_matched": sum(1 for b in booking_rows if b["trip_id"]),
        "movements": len(movement_rows),
        "movements_matched": sum(1 for m in movement_rows if m["trip_id"]),
    }
    db.executemany("INSERT INTO meta VALUES (?,?)", [("built_at_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
                                                     ("times", "IST (UTC+05:30), no offset"),
                                                     ("stats", json.dumps(stats))])
    db.commit()
    db.execute("VACUUM")
    db.close()
    return stats


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "lakshadweep.sqlite")
    args = ap.parse_args(argv)
    stats = build(args.out)
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
