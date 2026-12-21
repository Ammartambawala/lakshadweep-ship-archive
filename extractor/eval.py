"""Score the saved extractions against hand-checked answers in tests/gold/irctc/.

    python -m extractor.eval

Writes eval/report.md. Gold times written as "?" are ambiguous in the source
and are not scored.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict

from fetcher.common import ROOT

from .reference import port_code, vessel_code

GOLD = ROOT / "tests" / "gold" / "irctc"
EXTRACTED = ROOT / "data" / "extracted" / "irctc"
COL_RE = re.compile(r"column\s*(\d+)", re.I)


def vkey(name: str) -> str:
    if name and name.strip().lstrip("?").upper().startswith("UNKNOWN"):
        m = COL_RE.search(name)
        return f"?col{m.group(1) if m else '?'}"
    return vessel_code(name) or f"?{name}"


def calls_key(calls):
    return "-".join(port_code(c["port"]) or c["port"] for c in calls)


def norm_t(t):
    if not t:
        return None
    s = t.replace(":", "")
    return f"{s[:-2].zfill(2)}:{s[-2:]}" if s.isdigit() and len(s) in (3, 4) else t


def score(gold: dict, out: dict) -> dict:
    s = defaultdict(int)
    s["kind_ok"] = int(gold["kind"] == out.get("kind"))
    g_vd = {(vkey(v["vessel"]), v["date"]): v for v in gold["vessel_days"]}
    o_vd = {(vkey(v["vessel"]), v["date"]): v for v in out.get("vessel_days") or []}
    s["vd_gold"], s["vd_out"] = len(g_vd), len(o_vd)
    s["vd_found"] = len(g_vd.keys() & o_vd.keys())
    misses = []
    for k in g_vd.keys() & o_vd.keys():
        g, o = g_vd[k], o_vd[k]
        if g["status"] == o["status"]:
            s["status_ok"] += 1
        if calls_key(g["calls"]) == calls_key(o["calls"]):
            s["route_ok"] += 1
            for gc, oc in zip(g["calls"], o["calls"]):
                for f in ("arr", "dep"):
                    if gc[f] == "?":
                        continue
                    s["times_total"] += 1
                    if gc[f] == norm_t(oc[f]):
                        s["times_ok"] += 1
                    else:
                        misses.append(f"{k[0]} {k[1]} {gc['port']} {f}: gold {gc[f]} got {oc[f]}")
        else:
            misses.append(f"{k[0]} {k[1]} route: gold {calls_key(g['calls'])} got {calls_key(o['calls'])}")
    misses += [f"missing {k}" for k in g_vd.keys() - o_vd.keys()]
    misses += [f"extra {k}" for k in o_vd.keys() - g_vd.keys()]

    def bkey(b):
        return (vessel_code(b.get("vessel") or ""), b.get("service_date"), b.get("quota"))

    g_b = {bkey(b): b for b in gold["bookings"]}
    o_b = {bkey(b): b for b in out.get("bookings") or []}
    s["book_gold"] = len(g_b)
    s["book_ok"] = sum(1 for k in g_b if k in o_b and (o_b[k].get("opens_at") or "")[:16] == g_b[k]["opens_at"])
    misses += [f"booking {k}: gold {g_b[k]['opens_at']} got {o_b.get(k, {}).get('opens_at')}" for k in g_b
               if not (k in o_b and (o_b[k].get("opens_at") or "")[:16] == g_b[k]["opens_at"])]

    g_c = {(vessel_code(c["vessel"]), c["date"], c["action"]) for c in gold["changes"]}
    o_c = {(vessel_code(c["vessel"]), c["date"], c["action"]) for c in out.get("changes") or []}
    s["chg_gold"], s["chg_ok"] = len(g_c), len(g_c & o_c)
    misses += [f"change missing {k}" for k in g_c - o_c]
    s["misses"] = misses
    return dict(s)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", nargs="*")
    args = ap.parse_args(argv)
    items = args.items or sorted(p.stem for p in GOLD.glob("*.json"))

    t = defaultdict(float)
    n = 0
    detail = []
    for item in items:
        path = EXTRACTED / item / "v1.json"
        if not path.exists():
            continue
        n += 1
        run = json.loads(path.read_text())
        s = score(json.loads((GOLD / f"{item}.json").read_text()), run.get("raw_output") or run["result"])
        for k, val in s.items():
            if k != "misses":
                t[k] += val
        if s["misses"]:
            detail.append(f"## {item}")
            detail += [f"- {x}" for x in s["misses"][:40]]
            detail.append("")

    pct = lambda a, b: f"{t[a]:.0f}/{t[b]:.0f}" + (f" ({100 * t[a] / t[b]:.0f}%)" if t[b] else "")
    head = [
        "| Items | Kind | Sailings found | Routes right | Times right | Bookings right | Changes right |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        f"| {n} | {t['kind_ok']:.0f}/{n} | {pct('vd_found', 'vd_gold')} | {pct('route_ok', 'vd_found')} | "
        f"{pct('times_ok', 'times_total')} | {pct('book_ok', 'book_gold')} | {pct('chg_ok', 'chg_gold')} |",
    ]
    report = "\n".join(["# Extraction eval", "", "Saved extractions scored against `tests/gold/irctc/`.", ""] + head + [""] + detail)
    (ROOT / "eval").mkdir(exist_ok=True)
    (ROOT / "eval" / "report.md").write_text(report + "\n")
    print("\n".join(head))
    return 0


if __name__ == "__main__":
    sys.exit(main())
