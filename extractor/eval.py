"""Compare models against hand-checked answers in tests/gold/irctc/.

    python -m extractor.eval                                   # Haiku and Sonnet on every gold item
    python -m extractor.eval --models claude-haiku-5-5 --items 922817614381057273
    python -m extractor.eval --score-only                      # re-score saved runs, no API calls

Model outputs are saved under eval/runs/<model>/<item>.json and a summary is
written to eval/report.md. Gold times written as "?" are ambiguous in the
source and are not scored.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from fetcher.common import ROOT

from . import llm, prompts, sources
from .reference import port_code, vessel_code

GOLD = ROOT / "tests" / "gold" / "irctc"
RUNS = ROOT / "eval" / "runs"
COL_RE = re.compile(r"column\s*(\d+)", re.I)


def vkey(name: str) -> str:
    if name and name.strip().upper().startswith("UNKNOWN"):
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
    ap.add_argument("--models", default="claude-haiku-5-5,claude-sonnet-5-5")
    ap.add_argument("--items", nargs="*")
    ap.add_argument("--score-only", action="store_true")
    args = ap.parse_args(argv)
    models = args.models.split(",")
    versions = {v.item_id: v for v in sources.irctc_versions() if v.version == 1}
    items = args.items or sorted(p.stem for p in GOLD.glob("*.json"))

    totals = {m: defaultdict(float) for m in models}
    lines = ["# Extraction eval", "", "Scored against hand-checked answers in `tests/gold/irctc/`.", ""]
    for item in items:
        gold = json.loads((GOLD / f"{item}.json").read_text())
        v = versions[item]
        for m in models:
            path = RUNS / m / f"{item}.json"
            if not args.score_only:
                layout = "\n\n".join(sources.pdf_layout_text(p) for p in v.pdfs) or None
                r = llm.call(m, prompts.RESULT, prompts.irctc_user_text(v.item, layout), v.pdfs)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"usage": r.usage, "cost_usd": r.cost_usd, "output": r.data}, indent=1))
            if not path.exists():
                continue
            run = json.loads(path.read_text())
            s = score(gold, run["output"])
            t = totals[m]
            t["cost_usd"] += run["cost_usd"]
            for k, val in s.items():
                if k != "misses":
                    t[k] += val
            if s["misses"]:
                lines.append(f"## {item} / {m}")
                lines += [f"- {x}" for x in s["misses"][:40]]
                lines.append("")

    head = ["| Model | Cost | Kind | Sailings found | Routes right | Times right | Bookings right | Changes right |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for m, t in totals.items():
        pct = lambda a, b: f"{t[a]:.0f}/{t[b]:.0f}" + (f" ({100 * t[a] / t[b]:.0f}%)" if t[b] else "")
        head.append(f"| {m} | ${t['cost_usd']:.3f} | {t['kind_ok']:.0f}/{len(items)} | {pct('vd_found', 'vd_gold')} | "
                    f"{pct('route_ok', 'vd_found')} | {pct('times_ok', 'times_total')} | {pct('book_ok', 'book_gold')} | "
                    f"{pct('chg_ok', 'chg_gold')} |")
    report = "\n".join(lines[:4] + head + [""] + lines[4:])
    (ROOT / "eval").mkdir(exist_ok=True)
    (ROOT / "eval" / "report.md").write_text(report + "\n")
    print("\n".join(head))
    return 0


if __name__ == "__main__":
    sys.exit(main())
