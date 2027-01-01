"""Extraction done by a Claude session instead of the API.

A scheduled Claude task runs this once a week, on Monday evening (see README):

    python -m extractor.work prepare            # write work/ with the tasks since the last run
    ... Claude reads work/INSTRUCTIONS.md and each task, writes work/out/<task>.json ...
    python -m extractor.work ingest             # validate and save into data/extracted/

prepare picks every IRCTC alert version not yet extracted and up to
--telegram-limit relevant Telegram posts, newest first (so new posts are always
covered and the history backlog shrinks from the recent end), in batches of 25.
Posts before TELEGRAM_FROM are kept in the raw archive but never extracted.

Outputs (committed to git, so nothing is extracted twice):
  data/extracted/irctc/<item id>/v<N>.json             one file per alert version
  data/extracted/telegram/<channel>/<YYYY-MM>.jsonl    one line per relevant post
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from fetcher.common import DATA, ROOT, now_utc, read_json, write_json

from . import prompts, sources
from .validate import validate

OUT = DATA / "extracted"
WORK = ROOT / "work"
TELEGRAM_BATCH = 25
CHANNEL = "lakport"
TELEGRAM_FROM = "2025-01-01"  # IST date; older posts are out of scope (Ammar, 2026-12-21)


def irctc_out_path(item_id: str, version: int) -> Path:
    return OUT / "irctc" / item_id / f"v{version}.json"


def telegram_done(reextract: bool) -> set[int]:
    done = set()
    for f in (OUT / "telegram" / CHANNEL).glob("*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                if not reextract or rec.get("prompt_version") == prompts.PROMPT_VERSION:
                    done.add(int(rec["post_id"]))
    return done


def prepare(work: Path, telegram_limit: int, irctc_limit: int | None, reextract: bool) -> dict:
    if work.exists():
        shutil.rmtree(work)
    (work / "tasks").mkdir(parents=True)
    (work / "out").mkdir()
    (work / "INSTRUCTIONS.md").write_text(
        "# Extraction instructions\n\n"
        "For each task in tasks.json: read the task's prompt file (and its PDF, if any), then write "
        "your answer to out/<task_id>.json. The answer must be one JSON object that matches the schema "
        "below exactly (all keys present, nulls where unknown, no extra keys).\n\n"
        "## Rules\n\n" + prompts.SYSTEM + "\n\n"
        "## Schema for an IRCTC task\n\n```json\n" + json.dumps(prompts.RESULT, indent=1) + "\n```\n\n"
        "## Schema for a Telegram task\n\n```json\n" + json.dumps(prompts.TELEGRAM_BATCH, indent=1) + "\n```\n",
        encoding="utf-8",
    )
    tasks = []
    n_irctc = 0
    for v in sources.irctc_versions():
        prev = read_json(irctc_out_path(v.item_id, v.version), None)
        if prev and (not reextract or prev.get("prompt_version") == prompts.PROMPT_VERSION):
            continue
        if irctc_limit is not None and n_irctc >= irctc_limit:
            break
        n_irctc += 1
        tid = f"irctc-{v.item_id}-v{v.version}"
        layout = "\n\n".join(sources.pdf_layout_text(p) for p in v.pdfs) or None
        (work / "tasks" / f"{tid}.txt").write_text(prompts.irctc_user_text(v.item, layout), encoding="utf-8")
        tasks.append({"task_id": tid, "type": "irctc", "item_id": v.item_id, "version": v.version,
                      "prompt": f"tasks/{tid}.txt", "pdfs": [str(p) for p in v.pdfs],
                      "published_at": v.published_at, "source_ref": v.ref})

    done = telegram_done(reextract)
    pending = [p for p in sources.telegram_posts(CHANNEL) if p["id"] not in done and p["posted_ist"] >= TELEGRAM_FROM
               and sources.telegram_relevant(p["text"])]
    backlog = len(pending)
    chosen = sorted(pending, key=lambda p: -p["id"])[:telegram_limit]
    chosen.sort(key=lambda p: p["id"])
    for i in range(0, len(chosen), TELEGRAM_BATCH):
        batch = chosen[i : i + TELEGRAM_BATCH]
        tid = f"telegram-{batch[0]['id']}-{batch[-1]['id']}"
        (work / "tasks" / f"{tid}.txt").write_text(prompts.telegram_user_text(batch), encoding="utf-8")
        tasks.append({"task_id": tid, "type": "telegram", "prompt": f"tasks/{tid}.txt", "pdfs": [],
                      "posts": [{"id": p["id"], "published_at": p["posted_ist"]} for p in batch]})
    write_json(work / "tasks.json", tasks)
    return {"irctc_tasks": n_irctc, "telegram_tasks": len(tasks) - n_irctc, "telegram_posts": len(chosen),
            "telegram_backlog_after": backlog - len(chosen)}


def ingest(work: Path, model: str) -> dict:
    tasks = read_json(work / "tasks.json", [])
    stats = {"irctc": 0, "telegram_posts": 0, "missing": [], "needs_review": []}
    lines_by_month: dict[str, list[str]] = {}
    for t in tasks:
        out_path = work / "out" / f"{t['task_id']}.json"
        if not out_path.exists():
            stats["missing"].append(t["task_id"])
            continue
        data = json.loads(out_path.read_text(encoding="utf-8"))
        meta = {"extracted_at": now_utc(), "prompt_version": prompts.PROMPT_VERSION, "model": model}
        if t["type"] == "irctc":
            clean, problems = validate(data)
            write_json(irctc_out_path(t["item_id"], t["version"]), {
                "source_ref": t["source_ref"], "published_at": t["published_at"], **meta,
                "status": "ok" if not problems else "needs_review", "problems": problems,
                "result": clean, "raw_output": data,
            })
            stats["irctc"] += 1
            if problems:
                stats["needs_review"].append(t["source_ref"])
            continue
        by_id = {int(p.get("post_id", -1)): p for p in data.get("posts", [])}
        for p in t["posts"]:
            out = by_id.get(p["id"])
            if out is None:
                stats["missing"].append(f"telegram post {p['id']}")
                continue
            clean, problems = validate(out)
            rec = {"post_id": p["id"], "source_ref": f"telegram:{CHANNEL}:{p['id']}", "published_at": p["published_at"],
                   **meta, "status": "ok" if not problems else "needs_review", "problems": problems, "result": clean}
            lines_by_month.setdefault(p["published_at"][:7], []).append(json.dumps(rec, ensure_ascii=False, sort_keys=True))
            stats["telegram_posts"] += 1
            if problems:
                stats["needs_review"].append(rec["source_ref"])
    for month, lines in lines_by_month.items():
        path = OUT / "telegram" / CHANNEL / f"{month}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--telegram-limit", type=int, default=400, help="relevant Telegram posts per run (newest first)")
    p.add_argument("--irctc-limit", type=int, default=None)
    p.add_argument("--reextract", action="store_true", help="redo items extracted with an older prompt version")
    i = sub.add_parser("ingest")
    i.add_argument("--model", default="claude-scheduled-task", help="recorded as the extracting model")
    for s in (p, i):
        s.add_argument("--work", type=Path, default=WORK)
    args = ap.parse_args(argv)
    if args.cmd == "prepare":
        print(json.dumps(prepare(args.work, args.telegram_limit, args.irctc_limit, args.reextract)))
    else:
        print(json.dumps(ingest(args.work, args.model)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
