"""Read the raw archive written by the fetcher (and the Telegram history import)."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetcher.common import DATA, read_json

from .reference import VESSELS, key

IST = timezone(timedelta(hours=5, minutes=30))


def utc_to_ist(ts: str | None) -> str | None:
    """'2026-12-21T14:31:50Z' or '...+00:00' -> '2026-12-21T20:01:50' (IST, no offset)."""
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).replace(tzinfo=None, microsecond=0).isoformat()


def site_time(ts: str | None) -> str | None:
    """IRCTC timestamps are naive IST with microseconds; trim to seconds."""
    if not ts:
        return None
    return ts.split(".")[0]


@dataclass
class IrctcVersion:
    item_id: str
    version: int
    dir: Path
    fetched_at: str  # UTC
    item: dict
    pdfs: list[Path] = field(default_factory=list)

    @property
    def ref(self) -> str:
        return f"irctc:{self.item_id}:v{self.version}"

    @property
    def published_at(self) -> str:
        """Best guess at when this version went live, IST."""
        return site_time(self.item.get("updatedAt")) or utc_to_ist(self.fetched_at)


def irctc_versions() -> list[IrctcVersion]:
    base = DATA / "irctc"
    index = read_json(base / "index.json", {})
    out = []
    for item_id, entry in index.items():
        d = base / entry["dir"]
        docs = {doc["url"]: d / doc["file"] for doc in entry.get("documents", [])}
        for n in range(1, entry["versions"] + 1):
            v = read_json(d / f"v{n}.json", None)
            if v is None:
                continue
            item = v["item"]
            pdfs = []
            url = item.get("documentUrl")
            if url and url in docs and docs[url].exists():
                pdfs.append(docs[url])
            out.append(IrctcVersion(item_id, n, d, v["fetched_at"], item, pdfs))
    out.sort(key=lambda x: (x.published_at, x.item_id, x.version))
    return out


def pdf_layout_text(path: Path) -> str:
    r = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, timeout=60)
    return r.stdout


# --- Telegram -----------------------------------------------------------------

_VESSEL_WORDS = sorted({key(a) for _c, (n, _t, al) in VESSELS.items() for a in [n.split(" ", 1)[1], *al] if len(key(a)) >= 4})
MOVEMENT_RE = re.compile(
    r"DEPART|DEPT|DPRTD|DPTD|ARRIV|ALONG ?SIDE|BERTH|ETA|ETD|CAST ?OFF|BOARDING|SAILING|CANCEL|POSTPON|DELAY|"
    r"RESCHEDUL|REVISED|BOOKING|SCHEDULE",
    re.I,
)
SKIP_RE = re.compile(r"CARGO VESSEL POSITION|HELICOPTER|SORTIE|AIRBORNE|\bMSV\b|FISHING|PVT BOAT|LPG|TANKER", re.I)


def normalise_text(s: str) -> str:
    """Telegram posts often use Unicode 'bold' letters; fold them to ASCII."""
    import unicodedata

    return unicodedata.normalize("NFKC", s or "")


def telegram_relevant(text: str) -> bool:
    """Cheap pre-filter so only likely passenger-vessel posts reach the model."""
    t = normalise_text(text)
    if not t.strip() or SKIP_RE.search(t):
        return False
    if not MOVEMENT_RE.search(t):
        return False
    letters = key(t)
    return any(w in letters for w in _VESSEL_WORDS)


def telegram_posts(channel: str = "lakport") -> list[dict]:
    """All archived posts, oldest first, de-duplicated by id."""
    seen: dict[int, dict] = {}
    for f in sorted((DATA / "telegram" / channel).glob("*.jsonl")):
        with f.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                p = json.loads(line)
                seen[int(p["id"])] = p
    posts = [seen[k] for k in sorted(seen)]
    for p in posts:
        p["text"] = normalise_text(p.get("text") or "")
        p["posted_ist"] = utc_to_ist(p.get("posted_at"))
    return posts
