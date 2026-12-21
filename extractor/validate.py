"""Check and normalise a model's output before it can reach the database.

Every record is checked on its own. Bad records are dropped and reported, so
one unreadable cell does not throw away a whole schedule. Any problem makes the
extractor retry once with a stronger model; whatever is still wrong after that
is kept in the extraction file under `problems` for review.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from .reference import port_code, vessel_code

TIME_RE = re.compile(r"^(\d{1,2}):?(\d{2})$")
UNKNOWN_RE = re.compile(r"^UNKNOWN\b", re.I)


def norm_time(t):
    if t is None:
        return None, None
    s = str(t).strip().replace(".", ":")
    m = TIME_RE.match(s)
    if not m:
        return None, f"bad time {t!r}"
    h, mi = int(m.group(1)), int(m.group(2))
    if h == 24 and mi == 0:
        h = 0
    if not (0 <= h < 24 and 0 <= mi < 60):
        return None, f"bad time {t!r}"
    return f"{h:02d}:{mi:02d}", None


def norm_date(d):
    if not d:
        return None, None
    try:
        return date.fromisoformat(str(d)[:10]).isoformat(), None
    except ValueError:
        return None, f"bad date {d!r}"


def norm_ts(ts):
    if not ts:
        return None, None
    try:
        return datetime.fromisoformat(str(ts)[:16]).strftime("%Y-%m-%dT%H:%M"), None
    except ValueError:
        return None, f"bad timestamp {ts!r}"


def norm_vessel(name, allow_unknown_column=False):
    if allow_unknown_column and name and UNKNOWN_RE.match(name.strip()):
        return "?" + name.strip(), None
    code = vessel_code(name)
    return code, (None if code else f"unknown vessel {name!r}")


def norm_calls(calls, where):
    out, errs = [], []
    for c in calls or []:
        p = port_code(c.get("port"))
        if not p:
            errs.append(f"{where}: unknown port {c.get('port')!r}")
            continue
        arr, e1 = norm_time(c.get("arr"))
        dep, e2 = norm_time(c.get("dep"))
        errs += [f"{where}: {e}" for e in (e1, e2) if e]
        out.append({"port": p, "arr": arr, "dep": dep})
    # Times along one day's calls should never go backwards.
    seq = [t for c in out for t in (c["arr"], c["dep"]) if t]
    if any(b < a for a, b in zip(seq, seq[1:])):
        errs.append(f"{where}: times out of order {seq}")
    return out, errs


def route_ports(route):
    if not route:
        return []
    return [port_code(p) or p for p in re.split(r"\s*[-/–]\s*|\s+TO\s+", route.strip()) if p]


def validate(result: dict) -> tuple[dict, list[str]]:
    clean = {
        "kind": result.get("kind"),
        "summary": result.get("summary"),
        "coverage_from": None,
        "coverage_to": None,
        "vessels_covered": [],
        "vessel_days": [],
        "changes": [],
        "bookings": [],
        "movements": [],
    }
    problems: list[str] = []

    cf, e1 = norm_date(result.get("coverage_from"))
    ct, e2 = norm_date(result.get("coverage_to"))
    problems += [e for e in (e1, e2) if e]
    clean["coverage_from"], clean["coverage_to"] = cf, ct
    for v in result.get("vessels_covered") or []:
        code = vessel_code(v)
        if code:
            clean["vessels_covered"].append(code)

    for i, vd in enumerate(result.get("vessel_days") or []):
        where = f"vessel_days[{i}] {vd.get('vessel')} {vd.get('date')}"
        v, ev = norm_vessel(vd.get("vessel"), allow_unknown_column=True)
        d, ed = norm_date(vd.get("date"))
        errs = [f"{where}: {e}" for e in (ev, ed) if e]
        if d and cf and ct and not (cf <= d <= ct):
            errs.append(f"{where}: date outside coverage {cf}..{ct}")
        calls, ec = norm_calls(vd.get("calls"), where)
        errs += ec
        if vd.get("status") in ("scheduled", "additional") and not calls:
            errs.append(f"{where}: sailing with no ports")
        if errs:
            problems += errs
            if not (v and d):
                continue
            if any("unknown port" in e or "bad time" in e for e in ec):
                continue  # keep the cell only if every call could be read
        clean["vessel_days"].append(
            {"vessel": v, "date": d, "status": vd.get("status"), "calls": calls, "note": vd.get("note")}
        )

    for i, ch in enumerate(result.get("changes") or []):
        where = f"changes[{i}] {ch.get('vessel')} {ch.get('date')}"
        v, ev = norm_vessel(ch.get("vessel"))
        d, ed = norm_date(ch.get("date"))
        nd, end = norm_date(ch.get("new_date"))
        calls, ec = norm_calls(ch.get("new_calls"), where)
        errs = [f"{where}: {e}" for e in (ev, ed, end) if e] + ec
        if ch.get("action") in ("postponed", "advanced") and not nd:
            errs.append(f"{where}: {ch.get('action')} without new_date")
        problems += errs
        if not (v and d) or any("unknown port" in e or "bad time" in e for e in ec):
            continue
        clean["changes"].append(
            {
                "vessel": v,
                "date": d,
                "route": "-".join(route_ports(ch.get("route"))) or None,
                "action": ch.get("action"),
                "new_date": nd,
                "new_calls": calls,
                "reason": ch.get("reason"),
            }
        )

    for i, b in enumerate(result.get("bookings") or []):
        where = f"bookings[{i}]"
        v, ev = (norm_vessel(b["vessel"]) if b.get("vessel") else (None, None))
        sd, esd = norm_date(b.get("service_date"))
        oa, eoa = norm_ts(b.get("opens_at"))
        errs = [f"{where}: {e}" for e in (ev, esd, eoa) if e]
        problems += errs
        if not oa:
            continue
        clean["bookings"].append(
            {
                "vessel": v,
                "service_date": sd,
                "route": "-".join(route_ports(b.get("route"))) or None,
                "opens_at": oa,
                "quota": b.get("quota"),
                "notes": b.get("notes"),
            }
        )

    for i, m in enumerate(result.get("movements") or []):
        v = vessel_code(m.get("vessel"))
        if not v:
            continue  # cargo boats and the like: not tracked, not an error
        where = f"movements[{i}] {m.get('vessel')}"
        p = port_code(m.get("port"))
        at, eat = norm_ts(m.get("at"))
        errs = ([f"{where}: unknown port {m.get('port')!r}"] if not p else []) + ([f"{where}: {eat}"] if eat else [])
        problems += errs
        if p and at:
            clean["movements"].append({"vessel": v, "port": p, "event": m.get("event"), "at": at})

    return clean, problems
