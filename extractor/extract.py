"""Run the LLM over every raw item that has not been extracted yet.

    python -m extractor.extract                 # IRCTC versions and Telegram posts
    python -m extractor.extract irctc           # one source
    python -m extractor.extract --reextract     # redo items from older prompt versions
    python -m extractor.extract --max-cost 2    # stop once this run has spent $2

Outputs (committed to git, so nothing is paid for twice):
  data/extracted/irctc/<item id>/v<N>.json             one file per alert version
  data/extracted/telegram/<channel>/<YYYY-MM>.jsonl    one line per relevant post

Needs ANTHROPIC_API_KEY. Without it, prints a notice and exits 0 so the fetch
workflow keeps running before the key is added.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fetcher.common import DATA, now_utc, read_json, write_json

from . import llm, prompts, sources
from .validate import validate

log = logging.getLogger("extract")
OUT = DATA / "extracted"
TELEGRAM_BATCH = 25


class Budget:
    def __init__(self, max_cost: float | None):
        self.max_cost = max_cost
        self.spent = 0.0

    def add(self, c: float):
        self.spent += c

    def exhausted(self) -> bool:
        return self.max_cost is not None and self.spent >= self.max_cost


def run_with_retry(schema, user_text, model, pdfs=(), budget: Budget | None = None):
    """First model, then one retry with a stronger model if the output has problems."""
    attempts = []
    for m in [model, llm.RETRY_MODEL.get(model)]:
        if not m:
            break
        try:
            r = llm.call(m, schema, user_text, pdfs)
        except llm.ExtractionError as e:
            attempts.append({"model": m, "error": str(e)})
            log.warning("%s", e)
            continue
        if budget:
            budget.add(r.cost_usd)
        attempts.append({"model": m, "result": r})
        # Odd times and empty cells are usually in the source itself; a stronger
        # model will not fix them, so only unreadable names and values trigger a retry.
        problems = [p for p in _problems(schema, r.data) if "out of order" not in p and "no ports" not in p]
        if not problems:
            break
        log.info("%s output has %d problem(s), retrying with a stronger model", m, len(problems))
    good = [a for a in attempts if "result" in a]
    if not good:
        raise llm.ExtractionError("; ".join(a["error"] for a in attempts))
    best = min(good, key=lambda a: len(_problems(schema, a["result"].data)))
    total_cost = round(sum(a["result"].cost_usd for a in good), 6)
    return best["result"], total_cost, [a["model"] for a in attempts]


def _problems(schema, data):
    if schema is prompts.TELEGRAM_BATCH:
        return [p for post in data.get("posts", []) for p in validate(post)[1]]
    return validate(data)[1]


# --- IRCTC ----------------------------------------------------------------------


def irctc_out_path(v: sources.IrctcVersion) -> Path:
    return OUT / "irctc" / v.item_id / f"v{v.version}.json"


def extract_irctc(reextract: bool, budget: Budget, limit: int | None) -> dict:
    stats = {"done": 0, "failed": 0, "cost_usd": 0.0}
    todo = []
    for v in sources.irctc_versions():
        prev = read_json(irctc_out_path(v), None)
        if prev and (not reextract or prev.get("prompt_version") == prompts.PROMPT_VERSION):
            continue
        todo.append(v)
    for v in todo[:limit]:
        if budget.exhausted():
            log.warning("cost limit reached, stopping")
            break
        layout = "\n\n".join(sources.pdf_layout_text(p) for p in v.pdfs) or None
        model = llm.PDF_MODEL if v.pdfs else llm.TEXT_MODEL
        user_text = prompts.irctc_user_text(v.item, layout)
        try:
            r, total_cost, models = run_with_retry(prompts.RESULT, user_text, model, v.pdfs, budget)
        except Exception as e:  # keep going; the item is retried next run
            log.error("%s failed: %s", v.ref, e)
            stats["failed"] += 1
            continue
        clean, problems = validate(r.data)
        write_json(
            irctc_out_path(v),
            {
                "source_ref": v.ref,
                "published_at": v.published_at,
                "extracted_at": now_utc(),
                "prompt_version": prompts.PROMPT_VERSION,
                "model": r.model,
                "models_tried": models,
                "usage": r.usage,
                "cost_usd": total_cost,
                "status": "ok" if not problems else "needs_review",
                "problems": problems,
                "result": clean,
                "raw_output": r.data,
            },
        )
        stats["done"] += 1
        stats["cost_usd"] += total_cost
        log.info("%s: %s (%s, $%.4f, %d problems)", v.ref, clean["kind"], r.model, total_cost, len(problems))
    return stats


# --- Telegram -------------------------------------------------------------------


def telegram_done(channel: str, reextract: bool) -> set[int]:
    done = set()
    for f in (OUT / "telegram" / channel).glob("*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                if not reextract or rec.get("prompt_version") == prompts.PROMPT_VERSION:
                    done.add(int(rec["post_id"]))
    return done


def _telegram_batch(batch: list[dict]):
    user_text = prompts.telegram_user_text(batch)
    return run_with_retry(prompts.TELEGRAM_BATCH, user_text, llm.TEXT_MODEL)


def extract_telegram(reextract: bool, budget: Budget, limit: int | None, channel: str = "lakport", workers: int = 4) -> dict:
    stats = {"relevant": 0, "done": 0, "failed": 0, "cost_usd": 0.0}
    done = telegram_done(channel, reextract)
    todo = [p for p in sources.telegram_posts(channel) if p["id"] not in done and sources.telegram_relevant(p["text"])]
    stats["relevant"] = len(todo)
    todo = todo[:limit]
    batches = [todo[i : i + TELEGRAM_BATCH] for i in range(0, len(todo), TELEGRAM_BATCH)]

    # Run a few batches at a time, in chunks so the cost limit is honoured.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(batches), workers):
            if budget.exhausted():
                log.warning("cost limit reached, stopping")
                break
            chunk = batches[start : start + workers]
            futures = [pool.submit(_telegram_batch, b) for b in chunk]
            for batch, fut in zip(chunk, futures):
                try:
                    r, total_cost, models = fut.result()
                except Exception as e:
                    log.error("telegram batch %d-%d failed: %s", batch[0]["id"], batch[-1]["id"], e)
                    stats["failed"] += len(batch)
                    continue
                budget.add(total_cost)
                stats["cost_usd"] += total_cost
                by_id = {int(p.get("post_id", -1)): p for p in r.data.get("posts", [])}
                per_post_cost = round(total_cost / len(batch), 6)
                lines_by_month: dict[str, list[str]] = {}
                for p in batch:
                    out = by_id.get(p["id"])
                    if out is None:
                        log.warning("post %s missing from model output; will retry next run", p["id"])
                        stats["failed"] += 1
                        continue
                    clean, problems = validate(out)
                    rec = {
                        "post_id": p["id"],
                        "source_ref": f"telegram:{channel}:{p['id']}",
                        "published_at": p["posted_ist"],
                        "extracted_at": now_utc(),
                        "prompt_version": prompts.PROMPT_VERSION,
                        "model": r.model,
                        "models_tried": models,
                        "cost_usd": per_post_cost,
                        "status": "ok" if not problems else "needs_review",
                        "problems": problems,
                        "result": clean,
                    }
                    month = p["posted_ist"][:7]
                    lines_by_month.setdefault(month, []).append(json.dumps(rec, ensure_ascii=False, sort_keys=True))
                    stats["done"] += 1
                for month, lines in lines_by_month.items():
                    path = OUT / "telegram" / channel / f"{month}.jsonl"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write("\n".join(lines) + "\n")
    return stats


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("sources", nargs="*", help="irctc and/or telegram (default: both)")
    ap.add_argument("--reextract", action="store_true", help="redo items extracted with an older prompt version")
    ap.add_argument("--max-cost", type=float, default=float(os.environ.get("EXTRACT_MAX_COST", "1.0")),
                    help="stop once this run has spent this many US dollars (default $1)")
    ap.add_argument("--limit", type=int, default=None, help="at most this many items per source")
    args = ap.parse_args(argv)
    if set(args.sources) - {"irctc", "telegram"}:
        ap.error("sources must be irctc and/or telegram")

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(json.dumps({"extract": "skipped: ANTHROPIC_API_KEY is not set"}))
        return 0

    budget = Budget(args.max_cost)
    summary = {"run_at": now_utc()}
    selected = args.sources or ["irctc", "telegram"]
    failed = False
    if "irctc" in selected:
        summary["irctc"] = extract_irctc(args.reextract, budget, args.limit)
        failed |= summary["irctc"]["failed"] > 0
    if "telegram" in selected:
        summary["telegram"] = extract_telegram(args.reextract, budget, args.limit)
        failed |= summary["telegram"]["failed"] > 0
    summary["cost_usd"] = round(budget.spent, 4)
    print(json.dumps(summary))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
