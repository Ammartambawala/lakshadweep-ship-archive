"""Entry point: python -m fetcher.run

Runs every source independently so one failing source does not stop the
others, prints a one-line summary, and exits non-zero if anything failed
(which makes the GitHub Actions run fail and emails the repo owner).
"""

from __future__ import annotations

import json
import logging
import sys
import traceback

from . import irctc, telegram
from .common import now_utc

SOURCES = {"irctc": irctc.run, "telegram": telegram.run}


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    selected = argv or list(SOURCES)
    summary = {"run_at": now_utc()}
    failed = False
    for name in selected:
        try:
            stats = SOURCES[name]()
            summary[name] = stats
            if stats.get("errors"):
                failed = True
        except Exception as e:
            failed = True
            summary[name] = {"error": f"{type(e).__name__}: {e}"}
            traceback.print_exc()
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
