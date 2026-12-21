"""Build a database from the hand-checked answers instead of model output.

    python -m tests.gold_db /tmp/gold-archive

Creates <dir>/data with links to the real raw archive plus extraction files made
from tests/gold, then builds <dir>/lakshadweep.sqlite. Used by the tests and
handy for checking consolidation rules without spending on the API.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def make(root: Path, telegram_results: list[dict] | None = None) -> Path:
    """telegram_results: [{"post_id", "published_at", "result"}] written as Telegram extractions."""
    data = root / "data"
    (data / "extracted" / "irctc").mkdir(parents=True, exist_ok=True)
    for name in ("irctc", "telegram"):
        link = data / name
        if not link.exists():
            link.symlink_to(REPO / "data" / name)
    script = r"""
import json, sys
from pathlib import Path
from extractor import sources
from extractor.validate import validate
gold_dir = Path(sys.argv[1]); out = Path(sys.argv[2])

def unq(x):
    if isinstance(x, dict): return {k: (None if v == "?" else unq(v)) for k, v in x.items()}
    if isinstance(x, list): return [unq(v) for v in x]
    return x

for v in sources.irctc_versions():
    g = gold_dir / f"{v.item_id}.json"
    if not g.exists(): continue
    clean, problems = validate(unq(json.loads(g.read_text())))
    p = out / v.item_id / f"v{v.version}.json"; p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"source_ref": v.ref, "published_at": v.published_at, "extracted_at": "gold",
        "prompt_version": "gold", "model": "gold", "status": "ok" if not problems else "needs_review",
        "problems": problems, "result": clean}))
"""
    env = {**os.environ, "ARCHIVE_ROOT": str(root), "PYTHONPATH": str(REPO)}
    subprocess.run([sys.executable, "-c", script, str(REPO / "tests" / "gold" / "irctc"), str(data / "extracted" / "irctc")],
                   check=True, env=env, cwd=REPO)
    if telegram_results:
        tdir = data / "extracted" / "telegram" / "lakport"
        tdir.mkdir(parents=True, exist_ok=True)
        with (tdir / "test.jsonl").open("w") as fh:
            for t in telegram_results:
                fh.write(json.dumps({"source_ref": f"telegram:lakport:{t['post_id']}", "post_id": t["post_id"],
                                     "published_at": t["published_at"], "extracted_at": "gold", "model": "gold",
                                     "prompt_version": "gold", "status": "ok", "problems": [], "result": t["result"]}) + "\n")
    db = root / "lakshadweep.sqlite"
    subprocess.run([sys.executable, "-m", "extractor.build_db", "--out", str(db)], check=True, env=env, cwd=REPO)
    return db


if __name__ == "__main__":
    print(make(Path(sys.argv[1])))
