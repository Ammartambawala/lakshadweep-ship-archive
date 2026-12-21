"""One-time import of a Telegram channel's full public history.

Walks https://t.me/s/<channel>?before=<id> backwards from the oldest post
already stored down to the channel's first post. Progress is checkpointed to
a scratch file so an interrupted run resumes where it stopped.

    python -m fetcher.telegram_backfill [--channel lakport] [--delay 1.0]

Posts are merged into data/telegram/<channel>/<YYYY-MM>.jsonl (sorted by id,
no duplicates). The live fetcher's state.json is not touched.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from collections import defaultdict
from pathlib import Path

from .common import DATA, TIMEOUT, now_utc, session
from .telegram import CHANNEL, PREVIEW, parse_page

log = logging.getLogger("backfill")


def load_existing(base: Path) -> dict[int, dict]:
    posts = {}
    for f in sorted(base.glob("*.jsonl")):
        for line in f.open(encoding="utf-8"):
            p = json.loads(line)
            posts[p["id"]] = p
    return posts


def write_months(base: Path, posts: dict[int, dict]) -> None:
    by_month: dict[str, list[dict]] = defaultdict(list)
    for p in posts.values():
        by_month[(p.get("posted_at") or p["fetched_at"])[:7]].append(p)
    for month, items in by_month.items():
        items.sort(key=lambda p: p["id"])
        tmp = base / f"{month}.jsonl.tmp"
        with tmp.open("w", encoding="utf-8") as f:
            for p in items:
                f.write(json.dumps(p, ensure_ascii=False, sort_keys=True) + "\n")
        tmp.replace(base / f"{month}.jsonl")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default=CHANNEL)
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between page loads")
    ap.add_argument("--checkpoint", default="/tmp/telegram_backfill.jsonl")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    base = DATA / "telegram" / args.channel
    base.mkdir(parents=True, exist_ok=True)
    s = session()
    ckpt = Path(args.checkpoint)

    collected: dict[int, dict] = {}
    if ckpt.exists():
        for line in ckpt.open(encoding="utf-8"):
            p = json.loads(line)
            collected[p["id"]] = p
    existing = load_existing(base)
    known = set(existing) | set(collected)
    before = min(known) if known else None
    log.info("starting before=%s (%d already stored, %d in checkpoint)", before, len(existing), len(collected))

    pages = 0
    with ckpt.open("a", encoding="utf-8") as out:
        while before is None or before > 1:
            params = {"before": before} if before else None
            for attempt in range(6):
                r = s.get(PREVIEW.format(channel=args.channel), params=params, timeout=TIMEOUT)
                if r.status_code == 429:
                    wait = int(r.headers.get("Retry-After", 30))
                    log.warning("rate limited, sleeping %ss", wait)
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                break
            page = [p for p in parse_page(r.text, args.channel) if before is None or p["id"] < before]
            if not page:
                log.info("no older posts before %s; done", before)
                break
            fetched_at = now_utc()
            for p in page:
                if p["id"] in collected or p["id"] in existing:
                    continue
                p["fetched_at"] = fetched_at
                p["import"] = "web_preview_backfill"
                # Photo URLs on the preview are signed and expire; keep only the post link.
                for ph in p["photos"]:
                    ph.pop("image_url", None)
                collected[p["id"]] = p
                out.write(json.dumps(p, ensure_ascii=False, sort_keys=True) + "\n")
            out.flush()
            before = min(p["id"] for p in page)
            pages += 1
            if pages % 100 == 0:
                log.info("page %d: now before id %d, %d posts collected", pages, before, len(collected))
            time.sleep(args.delay)

    merged = {**collected, **load_existing(base)}
    write_months(base, merged)
    log.info("done: %d pages, %d posts imported, %d total stored", pages, len(collected), len(merged))


if __name__ == "__main__":
    main()
