"""SQLite storage: channels, videos (with transcript + summary), meta."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from ytdigest.subscriptions import Channel

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id   TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    url          TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 1,
    last_polled  TEXT,
    last_error   TEXT
);
CREATE TABLE IF NOT EXISTS videos (
    video_id           TEXT PRIMARY KEY,
    channel_id         TEXT NOT NULL,
    channel_title      TEXT NOT NULL,
    title              TEXT NOT NULL,
    url                TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    published          TEXT NOT NULL,
    discovered_at      TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'new',  -- new | backlog | skipped | triage
    transcript_status  TEXT,          -- ok | none | disabled | unavailable | blocked | error
    transcript_lang    TEXT,
    transcript_json    TEXT,          -- [[start_seconds, text], ...]
    transcript_error   TEXT,
    summary_json       TEXT,
    summarizer         TEXT,
    summary_attempts   INTEGER NOT NULL DEFAULT 0,
    summary_error      TEXT,
    summarized_at      TEXT,
    digested_on        TEXT
);
CREATE INDEX IF NOT EXISTS idx_videos_pub ON videos(published);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS playlist_items (
    video_id       TEXT NOT NULL,
    playlist_title TEXT NOT NULL,
    playlist_id    TEXT,            -- NULL for Watch Later (not reachable via API)
    item_id        TEXT,            -- playlistItem id, needed to remove it
    PRIMARY KEY (video_id, playlist_title)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Video:
    video_id: str
    channel_id: str
    channel_title: str
    title: str
    url: str
    description: str
    published: str
    status: str = "new"
    transcript_status: str | None = None
    transcript_lang: str | None = None
    transcript: list[tuple[float, str]] | None = None
    summary: dict | None = None
    summarizer: str | None = None
    summary_attempts: int = 0
    digested_on: str | None = None


def _row_to_video(r: sqlite3.Row) -> Video:
    return Video(
        video_id=r["video_id"],
        channel_id=r["channel_id"],
        channel_title=r["channel_title"],
        title=r["title"],
        url=r["url"],
        description=r["description"],
        published=r["published"],
        status=r["status"],
        transcript_status=r["transcript_status"],
        transcript_lang=r["transcript_lang"],
        transcript=[(float(s), t) for s, t in json.loads(r["transcript_json"])]
        if r["transcript_json"]
        else None,
        summary=json.loads(r["summary_json"]) if r["summary_json"] else None,
        summarizer=r["summarizer"],
        summary_attempts=r["summary_attempts"],
        digested_on=r["digested_on"],
    )


class DB:
    # Which videos the pipeline works on: ('new',) = daily uploads,
    # ('triage',) = the playlist backlog (run by hand), or both.
    scope: tuple[str, ...] = ("new", "triage")

    def _scope_sql(self) -> str:
        return "status IN (" + ",".join(f"'{x}'" for x in self.scope) + ")"

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # --- channels -------------------------------------------------------
    def sync_channels(self, channels: Iterable[Channel]) -> tuple[int, int]:
        """Upsert channels as active; deactivate ones no longer listed.
        Returns (added, deactivated)."""
        channels = list(channels)
        ids = {c.channel_id for c in channels}
        existing = {r[0] for r in self.conn.execute("SELECT channel_id FROM channels")}
        with self.conn:
            for c in channels:
                self.conn.execute(
                    "INSERT INTO channels(channel_id, title, url, active) VALUES (?,?,?,1) "
                    "ON CONFLICT(channel_id) DO UPDATE SET title=excluded.title, "
                    "url=excluded.url, active=1",
                    (c.channel_id, c.title, c.url),
                )
            gone = existing - ids
            for cid in gone:
                self.conn.execute("UPDATE channels SET active=0 WHERE channel_id=?", (cid,))
            # Unsubscribed / skipped channels: drop their unsummarised videos from the pipeline.
            self.conn.execute(
                "UPDATE videos SET status='skipped' WHERE status='new' AND summary_json IS NULL "
                "AND channel_id IN (SELECT channel_id FROM channels WHERE active=0)"
            )
        return len(ids - existing), len(gone)

    def active_channels(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM channels WHERE active=1 ORDER BY title COLLATE NOCASE")
        )

    def mark_polled(self, channel_id: str, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE channels SET last_polled=?, last_error=? WHERE channel_id=?",
                (now_iso(), error, channel_id),
            )

    # --- videos ---------------------------------------------------------
    def add_video(self, v: Video) -> bool:
        """Insert if unseen. Returns True if new."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO videos(video_id, channel_id, channel_title, title, url, "
                "description, published, discovered_at, status) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    v.video_id, v.channel_id, v.channel_title, v.title, v.url,
                    v.description, v.published, now_iso(), v.status,
                ),
            )
        return cur.rowcount == 1

    def get_video(self, video_id: str) -> Video | None:
        r = self.conn.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
        return _row_to_video(r) if r else None

    def videos_needing_transcript(self) -> list[Video]:
        rows = self.conn.execute(
            f"SELECT * FROM videos WHERE {self._scope_sql()} AND (transcript_status IS NULL "
            "OR transcript_status IN ('blocked','error')) ORDER BY published"
        )
        return [_row_to_video(r) for r in rows]

    def give_up_stalled_transcripts(self, hours: float, now: datetime | None = None) -> int:
        """New uploads still without a transcript `hours` after discovery (YouTube
        blocking us) are marked 'unavailable' so they get summarised from title
        and description instead of waiting forever. Backlog triage keeps waiting."""
        from datetime import timedelta

        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(hours=hours)).replace(microsecond=0).isoformat()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE videos SET transcript_status='unavailable', "
                "transcript_error='gave up: no captions after ' || ? || 'h (YouTube blocking?)' "
                "WHERE status='new' AND (transcript_status IS NULL OR transcript_status IN ('blocked','error')) "
                "AND discovered_at < ?",
                (str(int(hours)), cutoff),
            )
        return cur.rowcount

    def set_transcript(
        self,
        video_id: str,
        status: str,
        *,
        lang: str | None = None,
        segments: list[tuple[float, str]] | None = None,
        error: str | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET transcript_status=?, transcript_lang=?, transcript_json=?, "
                "transcript_error=? WHERE video_id=?",
                (
                    status, lang,
                    json.dumps([[round(s, 2), t] for s, t in segments]) if segments else None,
                    error, video_id,
                ),
            )

    def videos_needing_summary(self) -> list[Video]:
        """New videos whose transcript step is final (ok/none/disabled/unavailable)
        and that have no summary yet."""
        rows = self.conn.execute(
            f"SELECT * FROM videos WHERE {self._scope_sql()} AND summary_json IS NULL "
            "AND transcript_status IN ('ok','none','disabled','unavailable') ORDER BY published"
        )
        return [_row_to_video(r) for r in rows]

    def set_summary(self, video_id: str, summary: dict, summarizer: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET summary_json=?, summarizer=?, summarized_at=?, "
                "summary_error=NULL WHERE video_id=?",
                (json.dumps(summary, ensure_ascii=False), summarizer, now_iso(), video_id),
            )

    def record_summary_failure(self, video_id: str, error: str) -> int:
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET summary_attempts=summary_attempts+1, summary_error=? "
                "WHERE video_id=?",
                (error[:500], video_id),
            )
        return self.conn.execute(
            "SELECT summary_attempts FROM videos WHERE video_id=?", (video_id,)
        ).fetchone()[0]

    def undigested(self) -> list[Video]:
        if "new" not in self.scope:
            return []
        rows = self.conn.execute(
            "SELECT * FROM videos WHERE status='new' AND summary_json IS NOT NULL "
            "AND digested_on IS NULL ORDER BY published DESC"
        )
        return [_row_to_video(r) for r in rows]

    def triage_undigested(self) -> list[Video]:
        if "triage" not in self.scope:
            return []
        rows = self.conn.execute(
            "SELECT * FROM videos WHERE status='triage' AND summary_json IS NOT NULL "
            "AND digested_on IS NULL ORDER BY published DESC"
        )
        return [_row_to_video(r) for r in rows]

    def add_triage_video(self, v: Video, playlist_title: str, playlist_id: str | None, item_id: str | None) -> bool:
        """Put a playlist video into triage. Returns True if it is newly queued."""
        with self.conn:
            existing = self.conn.execute(
                "SELECT status FROM videos WHERE video_id=?", (v.video_id,)
            ).fetchone()
            queued = False
            if existing is None:
                v.status = "triage"
                self.add_video(v)
                queued = True
            elif existing[0] in ("backlog", "skipped"):
                self.conn.execute(
                    "UPDATE videos SET status='triage', digested_on=NULL WHERE video_id=?", (v.video_id,)
                )
                queued = True
            self.conn.execute(
                "INSERT INTO playlist_items(video_id, playlist_title, playlist_id, item_id) VALUES (?,?,?,?) "
                "ON CONFLICT(video_id, playlist_title) DO UPDATE SET playlist_id=excluded.playlist_id, "
                "item_id=excluded.item_id",
                (v.video_id, playlist_title, playlist_id, item_id),
            )
        return queued

    def record_playlist_item(self, video_id: str, playlist_title: str, playlist_id: str | None, item_id: str | None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO playlist_items(video_id, playlist_title, playlist_id, item_id) VALUES (?,?,?,?) "
                "ON CONFLICT(video_id, playlist_title) DO UPDATE SET playlist_id=excluded.playlist_id, "
                "item_id=excluded.item_id",
                (video_id, playlist_title, playlist_id, item_id),
            )

    def playlist_item_id(self, video_id: str, playlist_title: str) -> str | None:
        r = self.conn.execute(
            "SELECT item_id FROM playlist_items WHERE video_id=? AND playlist_title=?",
            (video_id, playlist_title),
        ).fetchone()
        return r[0] if r else None

    def forget_playlist_item(self, video_id: str, playlist_title: str) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM playlist_items WHERE video_id=? AND playlist_title=?", (video_id, playlist_title)
            )

    def playlists_of(self, video_id: str) -> list[str]:
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT playlist_title FROM playlist_items WHERE video_id=? ORDER BY 1", (video_id,)
            )
        ]

    def mark_digested(self, video_ids: Iterable[str], day: str) -> None:
        with self.conn:
            self.conn.executemany(
                "UPDATE videos SET digested_on=? WHERE video_id=?", [(day, v) for v in video_ids]
            )

    # --- meta / stats ---------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def stats(self) -> dict:
        q = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        by_ts = dict(
            self.conn.execute(
                "SELECT COALESCE(transcript_status,'pending'), COUNT(*) FROM videos "
                "WHERE status='new' GROUP BY 1"
            ).fetchall()
        )
        return {
            "channels_active": q("SELECT COUNT(*) FROM channels WHERE active=1"),
            "channels_with_errors": q(
                "SELECT COUNT(*) FROM channels WHERE active=1 AND last_error IS NOT NULL"
            ),
            "videos_total": q("SELECT COUNT(*) FROM videos"),
            "videos_backlog": q("SELECT COUNT(*) FROM videos WHERE status='backlog'"),
            "triage_queued": q("SELECT COUNT(*) FROM videos WHERE status='triage' AND summary_json IS NULL"),
            "triage_summarized": q("SELECT COUNT(*) FROM videos WHERE status='triage' AND summary_json IS NOT NULL"),
            "transcripts": by_ts,
            "summarized": q("SELECT COUNT(*) FROM videos WHERE summary_json IS NOT NULL"),
            "awaiting_digest": q(
                "SELECT COUNT(*) FROM videos WHERE status='new' AND summary_json IS NOT NULL "
                "AND digested_on IS NULL"
            ),
            "last_digest": self.get_meta("last_digest_day"),
        }
