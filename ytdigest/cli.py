"""Command line: python -m ytdigest <command>."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from ytdigest.config import Settings
from ytdigest.db import DB
from ytdigest.digest import build_and_deliver
from ytdigest.rss import poll_channels
from ytdigest.subscriptions import (
    apply_skip_list,
    load_channel_list,
    load_skip_list,
    load_subscriptions,
    resolve_channel,
)
from ytdigest.summarize import make_summarizer, summarize_pending
from ytdigest.summarize.base import SYSTEM_PROMPT, SummaryParseError, build_user_prompt, parse_summary_json
from ytdigest.summarize.offline import OfflineSummarizer
from ytdigest.telegram import TelegramNotifier
from ytdigest.transcripts import fetch_pending_transcripts

log = logging.getLogger("ytdigest")


def _sync_subs(db: DB, s: Settings) -> None:
    subs = load_subscriptions(s.subscriptions_csv) if s.subscriptions_csv.exists() else []
    if s.channels_file.exists():
        # Allow-list mode: only the channels in channels.txt (subscribed or not).
        all_channels, unmatched = load_channel_list(s.channels_file, subs)
        for line in unmatched:
            log.warning("channels.txt: no subscribed channel called %r (use its UC id or add-channel)", line)
        channels = apply_skip_list(all_channels, load_skip_list(s.skip_channels_file))
        added, gone = db.sync_channels(channels)
        log.info("channels.txt: %d channels (%d new, %d removed)", len(channels), added, gone)
    elif subs:
        all_channels = subs
        channels = apply_skip_list(all_channels, load_skip_list(s.skip_channels_file))
        added, gone = db.sync_channels(channels)
        log.info(
            "subscriptions: %d channels, %d skipped (%d new, %d removed)",
            len(channels), len(all_channels) - len(channels), added, gone,
        )
    elif not db.active_channels():
        log.warning(
            "no subscriptions: put your Takeout subscriptions.csv at %s", s.subscriptions_csv
        )


def cmd_subs(db: DB, s: Settings, args) -> int:
    if args.csv:
        s.subscriptions_csv = args.csv
    _sync_subs(db, s)
    for ch in db.active_channels():
        print(f"{ch['channel_id']}  {ch['title']}")
    return 0


def cmd_add_channel(db: DB, s: Settings, args) -> int:
    """Resolve @handle / URL / id and append it to channels.txt."""
    cid, title = resolve_channel(args.ref)
    s.channels_file.parent.mkdir(parents=True, exist_ok=True)
    existing = s.channels_file.read_text(encoding="utf-8") if s.channels_file.exists() else ""
    if cid in existing:
        print(f"already listed: {cid}  {title}")
        return 0
    with s.channels_file.open("a", encoding="utf-8") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write(f"{cid}  {title}\n")
    print(f"added: {cid}  {title}")
    return 0


def cmd_yt_auth(db: DB, s: Settings, args) -> int:
    """One-time browser sign-in to your Google account (YouTube scope)."""
    from ytdigest.youtube_api import YouTube

    yt = YouTube.connect(s.data_dir, interactive=True)
    me = yt.my_channel()
    print(f"signed in as YouTube channel: {me.get('title', '?')}")
    return 0


def cmd_yt_playlists(db: DB, s: Settings, args) -> int:
    from ytdigest.youtube_api import YouTube

    for p in YouTube.connect(s.data_dir).my_playlists():
        print(f"{p['id']}  {p['count']:>4}  {p['title']}")
    return 0


def cmd_triage_import(db: DB, s: Settings, args) -> int:
    """Queue a playlist's videos for triage (API for your playlists, Takeout CSV
    for Watch Later)."""
    from ytdigest.triage import import_from_api, import_from_takeout
    from ytdigest.youtube_api import YouTube

    yt = YouTube.connect(s.data_dir)
    if args.csv:
        st = import_from_takeout(db, yt, args.csv, args.playlist)
    else:
        st = import_from_api(db, yt, args.playlist)
    print(json.dumps({"playlist": args.playlist, **st}))
    return 0


def cmd_bot(db: DB, s: Settings, args) -> int:
    """Always-on Telegram listener for buttons and commands."""
    from ytdigest.bot import PlaylistActions, run_bot
    from ytdigest.youtube_api import YouTube

    # pythonw (background) has no console: also log to data/bot.log.
    fh = logging.FileHandler(s.data_dir / "bot.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    notifier = TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id)
    if not notifier.configured:
        log.error("bot: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        return 1
    state: dict = {}

    def actions_factory():
        # Connect lazily and reuse; reconnect after an auth error.
        if "a" not in state:
            state["a"] = PlaylistActions(db, YouTube.connect(s.data_dir), s.must_playlist, s.later_playlist)
        return state["a"]

    run_bot(db, notifier, actions_factory, once=args.once)
    return 0


def cmd_fetch(db: DB, s: Settings, args) -> int:
    if "new" in db.scope:  # the backlog needs no RSS polling
        _sync_subs(db, s)
        rss = poll_channels(db, max_age_days=s.max_age_days)
        log.info("rss: %s", rss)
    tr = fetch_pending_transcripts(
        db,
        s.transcript_languages,
        delay=s.transcript_delay_seconds,
        max_per_run=getattr(args, "limit", None) or s.max_transcripts_per_run,
        give_up_hours=s.transcript_give_up_hours,
    )
    log.info("transcripts: %s", tr)
    return 0


def cmd_summarize(db: DB, s: Settings, args) -> int:
    summarizer = make_summarizer(s)
    log.info("summariser: %s", summarizer.name)
    st = summarize_pending(db, summarizer, max_attempts=s.max_summary_attempts, interests=s.interests)
    log.info("summaries: %s", st)
    return 0


def _playlist_actions(db: DB, s: Settings):
    """PlaylistActions if Google sign-in is set up, else None. Raises
    YouTubeAuthError if it was set up but the sign-in expired."""
    from ytdigest.bot import PlaylistActions
    from ytdigest.youtube_api import YouTube

    if not (s.data_dir / "youtube_token.json").exists():
        return None
    return PlaylistActions(db, YouTube.connect(s.data_dir), s.must_playlist, s.later_playlist)


def cmd_digest(db: DB, s: Settings, args) -> int:
    from ytdigest.bot import apply_triage_keepers, digest_keyboards
    from ytdigest.youtube_api import YouTubeAuthError

    notifier = None if args.no_telegram else TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id)
    keyboards = None
    if not args.dry_run:
        try:
            actions = _playlist_actions(db, s)
            if actions is not None:
                if "triage" in db.scope:  # only backlog runs copy keepers to Later
                    for line in apply_triage_keepers(db, actions):
                        log.info("triage: %s", line)
                keyboards = lambda v, t: digest_keyboards(v, t, db, s.must_playlist)  # noqa: E731
        except YouTubeAuthError:
            log.warning("google sign-in expired; playlist buttons skipped")
            if notifier and notifier.configured:
                notifier.reply(
                    "⚠️ Google sign-in expired, so playlist buttons are off today. "
                    "On the PC run: .venv\\Scripts\\python -m ytdigest yt-auth"
                )
    path, n, sent = build_and_deliver(db, s.digests_dir, notifier, mark=not args.dry_run, keyboards=keyboards)
    log.info("digest: %d videos -> %s%s", n, path, " (sent to Telegram)" if sent else "")
    if args.print:
        print(path.read_text(encoding="utf-8"))
    return 0


INBOX_INSTRUCTIONS = """# Summarise these videos

{system}

For each `<video_id>.txt` in this folder, write `<video_id>.json` next to it
(same video id) containing only the JSON object described above. Then run:
    python -m ytdigest import-summaries
"""


def _inbox(s: Settings, args) -> Path:
    return Path(getattr(args, "dir", None) or s.data_dir / "claude-inbox")


def cmd_export_pending(db: DB, s: Settings, args) -> int:
    """Write the prompts for videos awaiting a summary, so a Claude session (e.g.
    a scheduled task) can summarise them without an API key. Videos beyond
    --limit get the offline summary so nothing piles up."""
    inbox = _inbox(s, args)
    inbox.mkdir(parents=True, exist_ok=True)
    for old in list(inbox.glob("*.txt")) + list(inbox.glob("*.json")):
        old.unlink()  # only files this command / the summariser created
    pending = sorted(db.videos_needing_summary(), key=lambda v: v.published, reverse=True)
    pending.sort(key=lambda v: v.status != "new")  # new uploads first, then backlog triage
    take, rest = pending[: args.limit], pending[args.limit :]
    rest = [v for v in rest if v.status == "new"]  # triage leftovers simply wait for the next run
    (inbox / "_instructions.md").write_text(
        INBOX_INSTRUCTIONS.format(system=SYSTEM_PROMPT.format(interests=s.interests)),
        encoding="utf-8",
    )
    for v in take:
        (inbox / f"{v.video_id}.txt").write_text(
            build_user_prompt(v, args.max_chars), encoding="utf-8"
        )
    if rest and not args.keep_overflow:
        offline = OfflineSummarizer(s.interests)
        for v in rest:
            db.set_summary(v.video_id, offline.summarize(v), "offline(overflow)")
    log.info(
        "export: %d prompts in %s; %d over the limit %s",
        len(take), inbox, len(rest), "kept for later" if args.keep_overflow else "got the offline summary",
    )
    print(json.dumps({"inbox": str(inbox), "exported": len(take), "overflow": len(rest)}))
    return 0


def cmd_import_summaries(db: DB, s: Settings, args) -> int:
    inbox = _inbox(s, args)
    ok, bad = 0, []
    for f in sorted(inbox.glob("*.json")):
        vid = f.stem
        if db.get_video(vid) is None:
            bad.append(f"{vid}: unknown video id")
            continue
        try:
            summary = parse_summary_json(f.read_text(encoding="utf-8"))
        except SummaryParseError as exc:
            db.record_summary_failure(vid, str(exc))
            bad.append(f"{vid}: {exc}")
            continue
        db.set_summary(vid, summary, args.name)
        f.unlink()
        (inbox / f"{vid}.txt").unlink(missing_ok=True)
        ok += 1
    missing = [p.stem for p in inbox.glob("*.txt")]
    print(json.dumps({"imported": ok, "errors": bad, "still_missing": missing}))
    return 1 if bad else 0


def cmd_run(db: DB, s: Settings, args) -> int:
    cmd_fetch(db, s, args)
    cmd_summarize(db, s, args)
    return cmd_digest(db, s, args)


def cmd_status(db: DB, s: Settings, args) -> int:
    st = db.stats()
    st["summariser"] = make_summarizer(s).name
    st["telegram"] = "configured" if s.telegram_configured else "not configured"
    st["subscriptions_csv"] = f"{s.subscriptions_csv} ({'found' if s.subscriptions_csv.exists() else 'missing'})"
    print(json.dumps(st, indent=2))
    return 0


def cmd_loop(db: DB, s: Settings, args) -> int:
    """Fetch + summarise every FETCH_INTERVAL_HOURS; send the digest once a day
    at or after DIGEST_HOUR (local time, set TZ in docker-compose)."""
    log.info("loop: fetch every %dh, digest daily at %02d:00", s.fetch_interval_hours, s.digest_hour)
    while True:
        try:
            cmd_fetch(db, s, args)
            cmd_summarize(db, s, args)
            now = datetime.now()
            if now.hour >= s.digest_hour and db.get_meta("last_digest_day") != now.date().isoformat():
                cmd_digest(db, s, args)
        except Exception:
            log.exception("loop: run failed")
        # Wake hourly so the digest hour is not missed between fetches.
        for _ in range(s.fetch_interval_hours):
            time.sleep(3600)
            now = datetime.now()
            if now.hour >= s.digest_hour and db.get_meta("last_digest_day") != now.date().isoformat():
                try:
                    cmd_summarize(db, s, args)
                    cmd_digest(db, s, args)
                except Exception:
                    log.exception("loop: digest failed")


COMMANDS = {
    "subs": (cmd_subs, "load subscriptions.csv and list channels"),
    "add-channel": (cmd_add_channel, "add a channel (@handle, URL or UC id) to channels.txt"),
    "yt-auth": (cmd_yt_auth, "one-time Google sign-in for playlist access"),
    "yt-playlists": (cmd_yt_playlists, "list your YouTube playlists (needs yt-auth)"),
    "triage-import": (cmd_triage_import, "queue a playlist (or Takeout CSV) for backlog triage"),
    "bot": (cmd_bot, "always-on Telegram listener (buttons + must/later/remove commands)"),
    "fetch": (cmd_fetch, "poll RSS for new videos and fetch transcripts"),
    "summarize": (cmd_summarize, "summarise videos that have a transcript result"),
    "digest": (cmd_digest, "write today's digest (and send to Telegram if configured)"),
    "export-pending": (cmd_export_pending, "write prompts for a Claude session to summarise (no API key)"),
    "import-summaries": (cmd_import_summaries, "load the <video_id>.json summaries a Claude session wrote"),
    "run": (cmd_run, "fetch + summarize + digest"),
    "status": (cmd_status, "show counts and configuration (no secrets)"),
    "loop": (cmd_loop, "run forever (for Docker)"),
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ytdigest", description="YouTube tech-news digest")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--backlog", action="store_true",
                   help="work on the Must / Watch later backlog instead of new uploads (run by hand)")
    sub = p.add_subparsers(dest="command", required=True)
    for name, (_, help_) in COMMANDS.items():
        sp = sub.add_parser(name, help=help_)
        if name == "subs":
            sp.add_argument("--csv", type=Path, help="path to subscriptions.csv")
        if name == "triage-import":
            sp.add_argument("--playlist", required=True, help='playlist title, e.g. "Must" or "Watch later"')
            sp.add_argument("--csv", type=Path, help="Takeout playlist CSV (needed for Watch Later)")
        if name == "fetch":
            sp.add_argument("--limit", type=int, help="max transcripts this run (default MAX_TRANSCRIPTS_PER_RUN)")
        if name == "bot":
            sp.add_argument("--once", action="store_true", help="handle pending updates once and exit")
        if name == "add-channel":
            sp.add_argument("ref", help="@handle, channel/video URL or UC... id")
        if name in ("export-pending", "import-summaries"):
            sp.add_argument("--dir", type=Path, help="inbox folder (default DATA_DIR/claude-inbox)")
        if name == "export-pending":
            sp.add_argument("--limit", type=int, default=25, help="max videos per run (default 25)")
            sp.add_argument("--max-chars", type=int, default=40_000, help="transcript chars per video")
            sp.add_argument("--keep-overflow", action="store_true",
                            help="leave videos over the limit for the next run instead of offline-summarising them")
        if name == "import-summaries":
            sp.add_argument("--name", default="claude-scheduled", help="summariser name to record")
        if name in ("digest", "run", "loop"):
            sp.add_argument("--no-telegram", action="store_true", help="only write the Markdown file")
            sp.add_argument("--dry-run", action="store_true", help="do not mark videos as sent")
            sp.add_argument("--print", action="store_true", help="print the digest")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Keep library request logs (which can contain URLs) quiet.
    for noisy in ("httpx", "urllib3", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    s = Settings.from_env()
    db = DB(s.db_path)
    if args.backlog:
        db.scope = ("triage",)
    elif not s.backlog_in_daily:
        db.scope = ("new",)
    try:
        return COMMANDS[args.command][0](db, s, args)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
