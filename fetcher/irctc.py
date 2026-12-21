"""Archive alerts and circulars from the IRCTC Lakshadweep site.

The site only serves *active* announcements, so anything not captured while it
is live is lost. Every distinct version of every item is kept.

Layout:
  data/irctc/index.json                     one entry per item id
  data/irctc/<YYYY-MM>/<id>/v<N>.json       each version, exactly as the API returned it
  data/irctc/<YYYY-MM>/<id>/<file>.pdf      linked documents (one per distinct URL)
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse

from .common import DATA, TIMEOUT, now_utc, read_json, session, sha256_bytes, stable_hash, write_json

API = "https://lakshadweep.irctc.co.in/api/v1/alert"
TYPES = ("ALERTS", "CIRCULARS")
PAGE_SIZE = 50
MAX_PAGES = 20

log = logging.getLogger("irctc")
BASE = DATA / "irctc"
INDEX = BASE / "index.json"


def fetch_all(s, announcement_type: str) -> list[dict]:
    items: list[dict] = []
    page = 0
    while page < MAX_PAGES:
        r = s.get(
            API,
            params={
                "isActive": "true",
                "announcementType": announcement_type,
                "page": page,
                "limit": PAGE_SIZE,
            },
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        body = r.json()
        if body.get("status") != "success" or not isinstance(body.get("data"), dict):
            raise RuntimeError(f"unexpected response for {announcement_type}: {str(body)[:300]}")
        data = body["data"]
        items.extend(data.get("alertList") or [])
        total_pages = data.get("totalPages") or 0
        page += 1
        if page >= total_pages:
            break
    return items


def doc_filename(url: str) -> str:
    name = PurePosixPath(unquote(urlparse(url).path)).name or "document"
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name)


def download_doc(s, url: str, item_dir, entry: dict) -> None:
    r = s.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    content = r.content
    name = doc_filename(url)
    path = item_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    entry.setdefault("documents", []).append(
        {
            "url": url,
            "file": name,
            "sha256": sha256_bytes(content),
            "bytes": len(content),
            "content_type": r.headers.get("Content-Type"),
            "fetched_at": now_utc(),
        }
    )
    log.info("saved document %s (%d bytes)", name, len(content))


def run() -> dict:
    s = session()
    index: dict = read_json(INDEX, {})
    fetched_at = now_utc()
    stats = {"seen": 0, "new_items": 0, "new_versions": 0, "documents": 0, "removed": 0, "errors": []}

    current: dict[str, dict] = {}
    for t in TYPES:
        for item in fetch_all(s, t):
            current[str(item["id"])] = item
    stats["seen"] = len(current)

    for item_id, item in current.items():
        h = stable_hash(item)
        entry = index.get(item_id)
        if entry is None:
            month = (item.get("visibleFrom") or fetched_at)[:7]
            entry = {
                "id": item_id,
                "type": item.get("announcementType"),
                "dir": f"{month}/{item_id}",
                "first_seen_at": fetched_at,
                "versions": 0,
                "last_hash": None,
            }
            index[item_id] = entry
            stats["new_items"] += 1

        if entry.get("removed_at"):
            entry.setdefault("reappeared_at", []).append(fetched_at)
            entry.pop("removed_at")

        if entry["last_hash"] != h:
            entry["versions"] += 1
            entry["last_hash"] = h
            entry["last_changed_at"] = fetched_at
            entry["title"] = (item.get("title") or "").strip()
            write_json(
                BASE / entry["dir"] / f"v{entry['versions']}.json",
                {"fetched_at": fetched_at, "version": entry["versions"], "item": item},
            )
            stats["new_versions"] += 1
            log.info("%s v%d: %s", item_id, entry["versions"], entry["title"][:80])

        url = item.get("documentUrl")
        if url and url not in {d["url"] for d in entry.get("documents", [])}:
            try:
                download_doc(s, url, BASE / entry["dir"], entry)
                stats["documents"] += 1
            except Exception as e:  # keep going; retried on the next run
                log.error("document download failed for %s: %s", url, e)
                stats["errors"].append(f"document {url}: {e}")

    # Items no longer served were taken down (or expired) on the site.
    if current:
        for item_id, entry in index.items():
            if item_id not in current and not entry.get("removed_at"):
                entry["removed_at"] = fetched_at
                stats["removed"] += 1

    write_json(INDEX, index)
    return stats
