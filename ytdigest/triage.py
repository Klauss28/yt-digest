"""Backlog triage: queue videos from your playlists ("Must", Watch Later) so
they get a transcript + summary and a keep / summary-is-enough / drop verdict.

- Playlists you own: read through the YouTube API (needs `yt-auth`).
- Watch Later: the API cannot read it; use the Google Takeout CSV
  (Takeout -> YouTube -> playlists -> "Watch later-videos.csv").
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from ytdigest.db import DB, Video, now_iso

VIDEO_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
UNAVAILABLE_TITLES = {"Deleted video", "Private video"}
VERDICT_LABEL = {"watch": "keep", "skim": "summary is enough", "skip": "drop"}


def parse_takeout_playlist_csv(text: str) -> list[str]:
    """Video ids from a Takeout playlist CSV (old and new formats: any row whose
    first cell is an 11-char video id)."""
    ids, seen = [], set()
    for row in csv.reader(io.StringIO(text.lstrip("﻿"))):
        if row and VIDEO_ID_RE.match(row[0].strip()):
            vid = row[0].strip()
            if vid not in seen:
                seen.add(vid)
                ids.append(vid)
    return ids


def _video(d: dict) -> Video:
    return Video(
        video_id=d["video_id"],
        channel_id=d.get("channel_id") or "",
        channel_title=d.get("channel_title") or "?",
        title=d["title"],
        url=f"https://www.youtube.com/watch?v={d['video_id']}",
        description=d.get("description") or "",
        published=d.get("published") or now_iso(),
    )


def import_from_api(db: DB, yt, playlist_title: str) -> dict:
    pl = yt.find_playlist(playlist_title)
    if not pl:
        raise ValueError(f"no playlist called {playlist_title!r} on your channel")
    stats = {"items": 0, "queued": 0, "unavailable": 0}
    for it in yt.playlist_items(pl["id"]):
        stats["items"] += 1
        if it["title"] in UNAVAILABLE_TITLES:
            stats["unavailable"] += 1
            continue
        if db.add_triage_video(_video(it), pl["title"], pl["id"], it["item_id"]):
            stats["queued"] += 1
    return stats


def import_from_takeout(db: DB, yt, csv_path: Path, playlist_title: str) -> dict:
    ids = parse_takeout_playlist_csv(Path(csv_path).read_text(encoding="utf-8-sig"))
    details = {d["video_id"]: d for d in yt.video_details(ids)}
    stats = {"items": len(ids), "queued": 0, "unavailable": 0}
    for vid in ids:
        d = details.get(vid)
        if d is None:  # deleted / private
            stats["unavailable"] += 1
            continue
        if db.add_triage_video(_video(d), playlist_title, None, None):
            stats["queued"] += 1
    return stats
