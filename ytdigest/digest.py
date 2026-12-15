"""Render the daily digest (Markdown file + Telegram HTML) and deliver it."""

from __future__ import annotations

import html
import logging
from datetime import date
from pathlib import Path

from ytdigest.db import DB, Video
from ytdigest.telegram import TelegramNotifier

log = logging.getLogger(__name__)

ORDER = {"watch": 0, "skim": 1, "skip": 2}
HEADINGS = {"watch": "Watch", "skim": "Skim (summary is enough)", "skip": "Skip"}


def _sorted(videos: list[Video]) -> list[Video]:
    return sorted(videos, key=lambda v: (ORDER.get(v.summary["verdict"], 1), v.published))


def _ts_url(v: Video, seconds: int) -> str:
    return f"https://www.youtube.com/watch?v={v.video_id}&t={seconds}s"


def _note(v: Video) -> str:
    if v.transcript_status != "ok":
        return f" (no transcript: {v.transcript_status})"
    return ""


def render_markdown(videos: list[Video], day: date) -> str:
    lines = [f"# YouTube digest {day.isoformat()}", ""]
    if not videos:
        lines.append("No new videos.")
        return "\n".join(lines) + "\n"
    counts = {k: sum(1 for v in videos if v.summary["verdict"] == k) for k in ORDER}
    lines.append(
        f"{len(videos)} new videos: {counts['watch']} watch, {counts['skim']} skim, {counts['skip']} skip."
    )
    for verdict in ORDER:
        group = [v for v in _sorted(videos) if v.summary["verdict"] == verdict]
        if not group:
            continue
        lines += ["", f"## {HEADINGS[verdict]}", ""]
        for v in group:
            s = v.summary
            if verdict == "skip":
                lines.append(f"- [{v.title}]({v.url}) ({v.channel_title}): {s['tldr']}")
                continue
            lines.append(f"### [{v.title}]({v.url})")
            lines.append(f"*{v.channel_title}* | {v.published[:10]}{_note(v)}")
            lines.append("")
            lines.append(f"**TL;DR:** {s['tldr']}")
            if s["key_points"]:
                lines.append("")
                lines += [f"- {p}" for p in s["key_points"]]
            if s["timestamps"]:
                lines.append("")
                lines.append(
                    "**Timestamps:** "
                    + "; ".join(f"[{t['t']}]({_ts_url(v, t['seconds'])}) {t['why']}" for t in s["timestamps"])
                )
            if s.get("verdict_reason"):
                lines.append("")
                lines.append(f"_Verdict: {verdict}. {s['verdict_reason']}_")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_telegram_html(videos: list[Video], day: date) -> str:
    e = html.escape
    out = [f"<b>YouTube digest {day.isoformat()}</b>"]
    if not videos:
        out.append("No new videos.")
        return "\n".join(out)
    icons = {"watch": "▶️", "skim": "📝", "skip": "⏭"}
    for verdict in ORDER:
        group = [v for v in _sorted(videos) if v.summary["verdict"] == verdict]
        if not group:
            continue
        out.append(f"\n<b>{icons[verdict]} {e(HEADINGS[verdict])}</b>")
        for v in group:
            s = v.summary
            if verdict == "skip":
                out.append(f'• <a href="{e(v.url)}">{e(v.title)}</a> ({e(v.channel_title)})')
                continue
            block = [f'\n<a href="{e(v.url)}"><b>{e(v.title)}</b></a>', f"<i>{e(v.channel_title)}</i>{e(_note(v))}", e(s["tldr"])]
            block += [f"• {e(p)}" for p in s["key_points"][:5]]
            if s["timestamps"]:
                block.append(
                    "⏱ "
                    + " | ".join(
                        f'<a href="{e(_ts_url(v, t["seconds"]))}">{e(t["t"])}</a> {e(t["why"])}'
                        for t in s["timestamps"]
                    )
                )
            out.append("\n".join(block))
    return "\n".join(out)


TRIAGE_ORDER = ("watch", "skim", "skip")
TRIAGE_HEADINGS = {
    "watch": "Keep (worth watching)",
    "skim": "Summary is enough (can remove)",
    "skip": "Drop",
}


def render_triage_markdown(videos: list[Video], playlists: dict[str, list[str]]) -> str:
    if not videos:
        return ""
    lines = ["", "# Backlog triage", "", f"{len(videos)} videos from your saved playlists."]
    for verdict in TRIAGE_ORDER:
        group = [v for v in videos if v.summary["verdict"] == verdict]
        if not group:
            continue
        lines += ["", f"## {TRIAGE_HEADINGS[verdict]}", ""]
        for v in group:
            s = v.summary
            where = ", ".join(playlists.get(v.video_id, [])) or "?"
            lines.append(f"- [{v.title}]({v.url}) ({v.channel_title}; in {where}): {s['tldr']}")
            if verdict != "skip":
                lines += [f"  - {p}" for p in s["key_points"][:4]]
            if verdict == "watch" and s["timestamps"]:
                t = s["timestamps"][0]
                lines.append(f"  - Start at [{t['t']}]({_ts_url(v, t['seconds'])}): {t['why']}")
    return "\n".join(lines) + "\n"


def render_triage_telegram(videos: list[Video], playlists: dict[str, list[str]]) -> str:
    if not videos:
        return ""
    e = html.escape
    icons = {"watch": "✅", "skim": "📝", "skip": "🗑"}
    out = [f"<b>📚 Backlog triage ({len(videos)} saved videos)</b>"]
    for verdict in TRIAGE_ORDER:
        group = [v for v in videos if v.summary["verdict"] == verdict]
        if not group:
            continue
        out.append(f"\n<b>{icons[verdict]} {e(TRIAGE_HEADINGS[verdict])}</b>")
        for v in group:
            s = v.summary
            where = ", ".join(playlists.get(v.video_id, []))
            line = f'• <a href="{e(v.url)}">{e(v.title)}</a> <i>({e(v.channel_title)}{"; " + e(where) if where else ""})</i>'
            if verdict != "skip":
                line += "\n  " + e(s["tldr"])
            out.append(line)
    return "\n".join(out)


def build_and_deliver(
    db: DB,
    digests_dir: Path,
    notifier: TelegramNotifier | None,
    *,
    day: date | None = None,
    mark: bool = True,
    keyboards=None,
) -> tuple[Path, int, bool]:
    """Write the digest file (appending if today's exists), send via Telegram if
    configured, and mark videos as digested. Returns (path, n_videos, sent)."""
    day = day or date.today()
    videos = db.undigested()
    triage = db.triage_undigested()
    where = {v.video_id: db.playlists_of(v.video_id) for v in triage}
    everything = videos + triage
    md = render_markdown(videos, day) + render_triage_markdown(triage, where)
    digests_dir.mkdir(parents=True, exist_ok=True)
    backlog_only = "new" not in db.scope
    path = digests_dir / f"{'backlog-' if backlog_only else ''}{day.isoformat()}.md"
    if path.exists() and everything:
        with path.open("a", encoding="utf-8") as f:
            f.write("\n---\n\n" + md)
    elif everything or not path.exists():
        path.write_text(md, encoding="utf-8")

    sent = False
    if notifier is not None and notifier.configured and everything:
        parts = [render_telegram_html(videos, day)] if videos or not triage else []
        if triage:
            parts.append(render_triage_telegram(triage, where))
        sent = all([notifier.send_message(p) for p in parts])
        if sent and keyboards is not None:
            for text, rows in keyboards(videos, triage):
                notifier.send_keyboard(text, rows)
        if not sent:
            log.error("telegram delivery failed; digest is in %s", path)
    if mark and everything and (sent or notifier is None or not notifier.configured):
        db.mark_digested([v.video_id for v in everything], day.isoformat())
    delivery_failed = bool(everything) and notifier is not None and notifier.configured and not sent
    if mark and not delivery_failed and not backlog_only:
        db.set_meta("last_digest_day", day.isoformat())
    return path, len(everything), sent
