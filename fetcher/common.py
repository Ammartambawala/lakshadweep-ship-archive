"""Shared helpers: paths, HTTP session, JSON files, hashing."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(os.environ.get("ARCHIVE_ROOT", Path(__file__).resolve().parent.parent))
DATA = ROOT / "data"

USER_AGENT = (
    "Mozilla/5.0 (compatible; lakshadweep-ship-archive/0.1; "
    "+https://github.com/Ammartambawala/lakshadweep-ship-archive)"
)
TIMEOUT = 45


def session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    adapter = requests.adapters.HTTPAdapter(
        max_retries=requests.adapters.Retry(
            total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504)
        )
    )
    s.mount("https://", adapter)
    return s


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def stable_hash(obj) -> str:
    return sha256_bytes(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def read_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, obj) -> None:
    """Write pretty, key-sorted JSON so git diffs stay small and readable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    tmp.replace(path)
