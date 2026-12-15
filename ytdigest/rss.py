"""Poll YouTube channel RSS feeds (no API key, no quota)."""

from __future__ import annotations

import calendar
import logging
from datetime import datetime, timedelta, timezone

import feedparser
import requests

from ytdigest.db import DB, Video

log = logging.getLogger(__name__)

FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
USER_AGENT = "ytdigest/0.1 (+personal RSS reader)"


def fetch_feed_xml(channel_id: str, session: requests.Session | None = None) -> str:
    s = session or requests
    resp = s.get(
        FEED_URL.format(cid=channel_id), headers={"User-Agent": USER_AGENT}, timeout=30
    )
    resp.raise_for_status()
    return resp.text


def _iso(struct_time) -> str:
    if not struct_time:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return datetime.fromtimestamp(calendar.timegm(struct_time), tz=timezone.utc).isoformat()


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_feed(xml: str, channel_id: str, channel_title: str = "") -> list[Video]:
    feed = feedparser.parse(xml)
    title = channel_title or feed.feed.get("title", channel_id)
    out: list[Video] = []
    for e in feed.entries:
        vid = e.get("yt_videoid")
        if not vid:
            continue
        published = e.get("published") or e.get("updated") or ""
        try:
            published = _parse_dt(published).astimezone(timezone.utc).isoformat()
        except ValueError:
            published = _iso(e.get("published_parsed"))
        desc = e.get("summary", "") or ""  # media:description
        out.append(
            Video(
                video_id=vid,
                channel_id=channel_id,
                channel_title=title,
                title=e.get("title", vid),
                url=e.get("link") or f"https://www.youtube.com/watch?v={vid}",
                description=desc,
                published=published,
            )
        )
    return out


def poll_channels(
    db: DB,
    *,
    max_age_days: int,
    fetch=None,
    now: datetime | None = None,
) -> dict:
    """Poll every active channel. Videos older than `max_age_days` are stored as
    'backlog' (seen, never summarised) so a first run does not flood the digest."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max_age_days)
    stats = {"channels": 0, "errors": 0, "new": 0, "backlog": 0}
    session = requests.Session()
    if fetch is None:
        fetch = lambda cid: fetch_feed_xml(cid, session)  # noqa: E731
    for ch in db.active_channels():
        stats["channels"] += 1
        try:
            xml = fetch(ch["channel_id"])
            title = "" if ch["title"] == ch["channel_id"] else ch["title"]
            videos = parse_feed(xml, ch["channel_id"], title)
        except Exception as exc:  # network / HTTP / parse
            stats["errors"] += 1
            log.warning("rss: %s (%s) failed: %s", ch["title"], ch["channel_id"], exc)
            db.mark_polled(ch["channel_id"], error=str(exc)[:300])
            continue
        for v in videos:
            if _parse_dt(v.published) < cutoff:
                v.status = "backlog"
            if db.add_video(v):
                stats["new" if v.status == "new" else "backlog"] += 1
                if v.status == "new":
                    log.info("rss: new video %s | %s", v.channel_title, v.title)
        db.mark_polled(ch["channel_id"])
    session.close()
    return stats
