"""Archive new posts from the public @lakport Telegram channel.

Reads the channel's public web preview (https://t.me/s/lakport), so no Telegram
account or API key is needed. Each run walks back from the newest post until it
reaches the last post already stored. Full history is imported separately from
a Telegram Desktop export.

Layout:
  data/telegram/<channel>/state.json      last stored post id
  data/telegram/<channel>/<YYYY-MM>.jsonl one post per line, in post-id order
"""

from __future__ import annotations

import json
import logging
import re

from bs4 import BeautifulSoup

from .common import DATA, TIMEOUT, now_utc, read_json, session, write_json

CHANNEL = "lakport"
PREVIEW = "https://t.me/s/{channel}"
# On the very first run, only go this far back; older posts come from the export.
FIRST_RUN_PAGES = 5
MAX_PAGES = 30

log = logging.getLogger("telegram")
URL_RE = re.compile(r"url\('([^']+)'\)")


def _text(el) -> str | None:
    if el is None:
        return None
    for br in el.find_all("br"):
        br.replace_with("\n")
    return el.get_text().strip() or None


def parse_page(html: str, channel: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for msg in soup.select("div.tgme_widget_message[data-post]"):
        data_post = msg["data-post"]
        if not data_post.startswith(channel + "/"):
            continue
        post_id = int(data_post.split("/", 1)[1])
        time_el = msg.select_one("a.tgme_widget_message_date time")
        meta = msg.select_one(".tgme_widget_message_meta")
        photos = []
        for p in msg.select("a.tgme_widget_message_photo_wrap"):
            m = URL_RE.search(p.get("style", ""))
            photos.append({"link": p.get("href"), "image_url": m.group(1) if m else None})
        documents = []
        for d in msg.select(".tgme_widget_message_document"):
            documents.append(
                {
                    "title": _text(d.select_one(".tgme_widget_message_document_title")),
                    "extra": _text(d.select_one(".tgme_widget_message_document_extra")),
                }
            )
        fwd = msg.select_one(".tgme_widget_message_forwarded_from_name")
        reply = msg.select_one("a.tgme_widget_message_reply")
        posts.append(
            {
                "channel": channel,
                "id": post_id,
                "url": f"https://t.me/{channel}/{post_id}",
                "posted_at": time_el.get("datetime") if time_el else None,
                "author": _text(msg.select_one(".tgme_widget_message_from_author")),
                "text": _text(msg.select_one(".tgme_widget_message_text")),
                "photos": photos,
                "documents": documents,
                "has_video": bool(msg.select_one(".tgme_widget_message_video_player")),
                "forwarded_from": _text(fwd),
                "reply_to": reply.get("href") if reply else None,
                "edited": bool(meta and "edited" in meta.get_text()),
                "views": _text(msg.select_one(".tgme_widget_message_views")),
                "service_message": "service_message" in msg.get("class", []),
            }
        )
    return posts


def run(channel: str = CHANNEL) -> dict:
    s = session()
    base = DATA / "telegram" / channel
    state_path = base / "state.json"
    state = read_json(state_path, {})
    last_id = state.get("last_id")
    fetched_at = now_utc()

    collected: dict[int, dict] = {}
    before = None
    max_pages = FIRST_RUN_PAGES if last_id is None else MAX_PAGES
    for _ in range(max_pages):
        url = PREVIEW.format(channel=channel)
        r = s.get(url, params={"before": before} if before else None, timeout=TIMEOUT)
        r.raise_for_status()
        page = parse_page(r.text, channel)
        if not page:
            if before is None:
                raise RuntimeError("no posts found on the channel preview page; layout may have changed")
            break
        for p in page:
            collected[p["id"]] = p
        oldest = min(p["id"] for p in page)
        if last_id is not None and oldest <= last_id:
            break
        if before is not None and oldest >= before:
            break  # no progress; stop rather than loop
        before = oldest
    else:
        if last_id is not None:
            log.warning("hit the %d-page limit before reaching post %s; there may be a gap", max_pages, last_id)

    new = sorted((p for p in collected.values() if last_id is None or p["id"] > last_id), key=lambda p: p["id"])
    for p in new:
        p["fetched_at"] = fetched_at
        month = (p["posted_at"] or fetched_at)[:7]
        path = base / f"{month}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(p, ensure_ascii=False, sort_keys=True) + "\n")

    if new:
        state["last_id"] = new[-1]["id"]
        state["last_new_post_at"] = fetched_at
        write_json(state_path, state)
    log.info("telegram/%s: %d new posts (last id %s)", channel, len(new), state.get("last_id"))
    return {"new_posts": len(new), "last_id": state.get("last_id")}
