"""Transcripts via youtube-transcript-api (1.x instance API).

Statuses written to the DB:
  ok           transcript stored
  none         video has transcripts, but none usable (no language match, no
               translatable track)
  disabled     creator disabled captions
  unavailable  video private / deleted / age-restricted / unplayable / live
  blocked      YouTube blocked this IP (retried next run). Happens on cloud IPs.
  error        anything else (retried next run)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from youtube_transcript_api import (
    AgeRestricted,
    InvalidVideoId,
    IpBlocked,
    NoTranscriptFound,
    PoTokenRequired,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeTranscriptApi,
)

from ytdigest.db import DB

log = logging.getLogger(__name__)


@dataclass
class TranscriptResult:
    status: str
    lang: str | None = None
    segments: list[tuple[float, str]] | None = None
    error: str | None = None


def fetch_transcript(
    video_id: str, languages: tuple[str, ...] = ("en",), api: YouTubeTranscriptApi | None = None
) -> TranscriptResult:
    api = api or YouTubeTranscriptApi()
    try:
        tlist = api.list(video_id)
        try:
            transcript = tlist.find_transcript(list(languages))
        except NoTranscriptFound:
            # Fall back to any track; translate to the first wanted language if possible.
            tracks = list(tlist)
            if not tracks:
                return TranscriptResult("none", error="no transcript tracks")
            transcript = tracks[0]
            if transcript.is_translatable and languages:
                try:
                    transcript = transcript.translate(languages[0])
                except Exception:  # keep original language
                    pass
        fetched = transcript.fetch()
        segments = [(float(s.start), s.text.replace("\n", " ").strip()) for s in fetched]
        segments = [(s, t) for s, t in segments if t]
        if not segments:
            return TranscriptResult("none", error="empty transcript")
        return TranscriptResult("ok", lang=transcript.language_code, segments=segments)
    except TranscriptsDisabled:
        return TranscriptResult("disabled")
    except NoTranscriptFound as exc:
        return TranscriptResult("none", error=str(exc).splitlines()[0][:200])
    except (VideoUnavailable, VideoUnplayable, AgeRestricted, InvalidVideoId) as exc:
        return TranscriptResult("unavailable", error=type(exc).__name__)
    except (IpBlocked, RequestBlocked, PoTokenRequired) as exc:
        return TranscriptResult("blocked", error=type(exc).__name__)
    except Exception as exc:  # network etc.
        return TranscriptResult("error", error=f"{type(exc).__name__}: {str(exc)[:200]}")


def fetch_pending_transcripts(
    db: DB,
    languages: tuple[str, ...],
    fetch=fetch_transcript,
    *,
    delay: float = 0.0,
    max_per_run: int | None = None,
    give_up_hours: float | None = None,
    sleep=time.sleep,
) -> dict:
    """Fetch transcripts newest first. YouTube blocks an IP after a burst of
    requests, so wait `delay` seconds between videos and stop after
    `max_per_run`; the rest are picked up next run."""
    stats: dict[str, int] = {}
    if give_up_hours:
        gave_up = db.give_up_stalled_transcripts(give_up_hours)
        if gave_up:
            stats["gave_up"] = gave_up
            log.warning("transcript: %d new videos waited >%sh; summarising them from title/description", gave_up, give_up_hours)
    pending = sorted(db.videos_needing_transcript(), key=lambda v: v.published, reverse=True)
    pending.sort(key=lambda v: v.status != "new")  # stable: new uploads first, then backlog triage
    if max_per_run is not None and len(pending) > max_per_run:
        stats["deferred"] = len(pending) - max_per_run
        pending = pending[:max_per_run]
    for i, v in enumerate(pending):
        if i and delay:
            sleep(delay)
        res = fetch(v.video_id, languages)
        db.set_transcript(v.video_id, res.status, lang=res.lang, segments=res.segments, error=res.error)
        stats[res.status] = stats.get(res.status, 0) + 1
        if res.status in ("blocked", "error"):
            log.warning("transcript: %s %s: %s", v.video_id, res.status, res.error)
            if res.status == "blocked":
                log.warning("transcript: YouTube is blocking this IP; stopping this round")
                break
        else:
            log.info("transcript: %s -> %s", v.video_id, res.status)
    return stats


def format_timestamp(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def transcript_to_text(segments: list[tuple[float, str]], every: float = 30.0) -> str:
    """Join segments into paragraphs, each prefixed with a [m:ss] marker roughly
    every `every` seconds, so an LLM can cite timestamps."""
    lines: list[str] = []
    buf: list[str] = []
    mark_at = None
    for start, text in segments:
        if mark_at is None:
            mark_at = start
        if start - mark_at >= every and buf:
            lines.append(f"[{format_timestamp(mark_at)}] " + " ".join(buf))
            buf, mark_at = [], start
        buf.append(text)
    if buf:
        lines.append(f"[{format_timestamp(mark_at or 0)}] " + " ".join(buf))
    return "\n".join(lines)
