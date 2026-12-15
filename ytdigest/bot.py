"""Telegram bot: buttons and short commands that edit your YouTube playlists.

Buttons under the digest:  ➕ Must / ➕ Later (new uploads),
                           🗑 Remove from Must (triage videos whose summary is enough).
Text commands (reply in the bot chat):
  must <link or words from the title>     add to Must
  later <link or words from the title>    add to Later
  remove <link or words>                  remove from Must
  status                                  queue counts
Only messages from TELEGRAM_CHAT_ID are accepted; everything else is ignored.
Run it always-on with: python -m ytdigest bot
"""

from __future__ import annotations

import html
import logging
import re
import time

from ytdigest.db import DB, Video

log = logging.getLogger(__name__)

URL_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([0-9A-Za-z_-]{11})")
COMMANDS = {"must": "must", "later": "later", "remove": "remove", "rm": "remove", "wl": "later"}
HELP = (
    "Commands:\n"
    "must <link or title words>  → add to Must\n"
    "later <link or title words> → add to Later\n"
    "remove <link or title words> → remove from Must\n"
    "status → queue counts\n"
    "Or tap the buttons under the digest."
)


class PlaylistActions:
    """Add/remove videos in Klaus's playlists and keep the local record in sync."""

    def __init__(self, db: DB, yt, must_title: str = "Must", later_title: str = "Later") -> None:
        self.db, self.yt = db, yt
        self.titles = {"must": must_title, "later": later_title}
        self._ids: dict[str, str] = {}

    def playlist_id(self, key: str) -> str:
        if key not in self._ids:
            pl = self.yt.find_playlist(self.titles[key])
            if pl is None:
                pl = self.yt.create_playlist(self.titles[key])
            self._ids[key] = pl["id"]
        return self._ids[key]

    def _label(self, video_id: str) -> str:
        v = self.db.get_video(video_id)
        return v.title if v else video_id

    def add(self, video_id: str, key: str) -> str:
        title = self.titles[key]
        if title in self.db.playlists_of(video_id):
            return f"Already in {title}: {self._label(video_id)}"
        pid = self.playlist_id(key)
        item_id = self.yt.add_to_playlist(pid, video_id)
        self.db.record_playlist_item(video_id, title, pid, item_id)
        return f"Added to {title}: {self._label(video_id)}"

    def remove_from_must(self, video_id: str) -> str:
        title = self.titles["must"]
        item_id = self.db.playlist_item_id(video_id, title)
        if not item_id:  # not recorded locally: look it up once
            for it in self.yt.playlist_items(self.playlist_id("must")):
                if it["video_id"] == video_id:
                    item_id = it["item_id"]
                    break
        if not item_id:
            return f"Not in {title}: {self._label(video_id)}"
        self.yt.remove_item(item_id)
        self.db.forget_playlist_item(video_id, title)
        return f"Removed from {title}: {self._label(video_id)}"


def find_video(db: DB, query: str) -> tuple[str | None, list[Video]]:
    """A YouTube link → its id. Otherwise words → best title match in the DB.
    Returns (video_id or None, other candidates)."""
    m = URL_ID_RE.search(query)
    if m:
        return m.group(1), []
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", query.strip()):
        return query.strip(), []
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]
    if not words:
        return None, []
    sql = "SELECT * FROM videos WHERE " + " AND ".join(["lower(title) LIKE ?"] * len(words))
    sql += " ORDER BY (status='new') DESC, published DESC LIMIT 5"
    from ytdigest.db import _row_to_video

    rows = [_row_to_video(r) for r in db.conn.execute(sql, [f"%{w}%" for w in words])]
    if not rows:
        return None, []
    return rows[0].video_id, rows[1:]


def handle_text(text: str, db: DB, actions_factory) -> str:
    text = text.strip()
    cmd, _, rest = text.partition(" ")
    cmd = cmd.lower().lstrip("/")
    if cmd in ("start", "help", "?"):
        return HELP
    if cmd == "status":
        st = db.stats()
        return (
            f"New uploads waiting for the digest: {st['awaiting_digest']}\n"
            f"Backlog queued: {st['triage_queued']}, summarised: {st['triage_summarized']}"
        )
    if cmd not in COMMANDS or not rest.strip():
        return "I didn't get that.\n\n" + HELP
    vid, others = find_video(db, rest)
    if not vid:
        return f"No video found for “{rest.strip()}”. Paste the YouTube link instead."
    actions = actions_factory()
    action = COMMANDS[cmd]
    msg = actions.remove_from_must(vid) if action == "remove" else actions.add(vid, action)
    if others:
        msg += "\n(Other matches: " + "; ".join(v.title[:40] for v in others[:3]) + " — use more words or the link.)"
    return msg


def handle_callback(data: str, actions_factory) -> str:
    kind, _, vid = data.partition("|")
    actions = actions_factory()
    if kind == "m":
        return actions.add(vid, "must")
    if kind == "l":
        return actions.add(vid, "later")
    if kind == "r":
        return actions.remove_from_must(vid)
    return "Unknown button"


def _short(title: str, n: int = 28) -> str:
    return title if len(title) <= n else title[: n - 1] + "…"


def digest_keyboards(videos: list[Video], triage: list[Video], db: DB, must_title: str = "Must") -> list[tuple[str, list]]:
    """Inline keyboards sent after the digest text."""
    out = []
    rows = [
        [
            {"text": f"➕ Must · {_short(v.title)}", "callback_data": f"m|{v.video_id}"},
            {"text": "➕ Later", "callback_data": f"l|{v.video_id}"},
        ]
        for v in videos
        if v.summary and v.summary["verdict"] in ("watch", "skim")
    ]
    if rows:
        out.append(("<b>Save new videos</b> (tap to add to a playlist):", rows))
    rows = [
        [
            {"text": f"🗑 Remove · {_short(v.title)}", "callback_data": f"r|{v.video_id}"},
            {"text": "➕ Later", "callback_data": f"l|{v.video_id}"},
        ]
        for v in triage
        if v.summary and v.summary["verdict"] in ("skim", "skip") and must_title in db.playlists_of(v.video_id)
    ]
    if rows:
        out.append((f"<b>Clean up {html.escape(must_title)}</b> (summary was enough or drop):", rows))
    return out


def apply_triage_keepers(db: DB, actions: PlaylistActions, source: str = "Watch later") -> list[str]:
    """Copy 'keep' (watch) verdicts from Watch Later into Later. Watch Later
    itself can't be edited through the API; Klaus clears it by hand."""
    import json

    done = []
    rows = db.conn.execute(
        "SELECT v.video_id, v.summary_json FROM videos v JOIN playlist_items p ON p.video_id=v.video_id "
        "WHERE v.status='triage' AND v.summary_json IS NOT NULL AND p.playlist_title=?",
        (source,),
    ).fetchall()
    for vid, summary_json in rows:
        if json.loads(summary_json).get("verdict") != "watch":
            continue
        if actions.titles["later"] not in db.playlists_of(vid):
            done.append(actions.add(vid, "later"))
    return done


def run_bot(db: DB, notifier, actions_factory, *, poll_timeout: int = 50, once: bool = False) -> None:
    """Long-poll Telegram and handle buttons/commands from Klaus's chat only."""
    offset = db.get_meta("tg_offset")
    offset = int(offset) if offset else None
    log.info("bot: listening (chat %s)", notifier.chat_id)
    while True:
        updates = notifier.get_updates(offset, timeout=poll_timeout)
        if updates is None:
            time.sleep(10)  # network / API error: back off
            if once:
                return
            continue
        for u in updates:
            offset = u["update_id"] + 1
            db.set_meta("tg_offset", str(offset))
            try:
                _dispatch(u, db, notifier, actions_factory)
            except Exception as exc:
                log.exception("bot: update failed")
                notifier.reply(f"⚠️ {_friendly(exc)}")
        if once:
            return


def _friendly(exc: Exception) -> str:
    from ytdigest.youtube_api import YouTubeAuthError

    if isinstance(exc, YouTubeAuthError):
        return "Google sign-in expired. On the PC run: .venv\\Scripts\\python -m ytdigest yt-auth"
    return f"Failed: {type(exc).__name__}: {str(exc)[:150]}"


def _dispatch(u: dict, db: DB, notifier, actions_factory) -> None:
    allowed = str(notifier.chat_id)
    if "callback_query" in u:
        cq = u["callback_query"]
        chat = str(cq.get("message", {}).get("chat", {}).get("id", ""))
        if chat != allowed:
            log.warning("bot: ignored callback from chat %s", chat)
            return
        try:
            msg = handle_callback(cq.get("data", ""), actions_factory)
        except Exception as exc:
            msg = f"⚠️ {_friendly(exc)}"
        notifier.answer_callback(cq["id"], msg)
        notifier.reply(msg)
        return
    m = u.get("message") or {}
    chat = str(m.get("chat", {}).get("id", ""))
    if chat != allowed:
        log.warning("bot: ignored message from chat %s", chat)
        return
    if m.get("text"):
        notifier.reply(handle_text(m["text"], db, actions_factory))
