"""Common summary format, prompt and JSON parsing shared by all summarisers."""

from __future__ import annotations

import json
import re
from typing import Protocol

from ytdigest.db import Video
from ytdigest.transcripts import format_timestamp, transcript_to_text

VERDICTS = ("skip", "skim", "watch")

SYSTEM_PROMPT = """You summarise YouTube tech videos for a busy engineer who will not watch most of them.
Reader's interests: {interests}

Return ONLY a JSON object, no prose, no markdown fences, with exactly these keys:
{{
  "tldr": "1-2 sentences: what the video actually says or claims",
  "key_points": ["3-6 concrete points: facts, numbers, names, releases, claims"],
  "timestamps": [{{"t": "m:ss", "why": "what is worth watching there"}}],
  "verdict": "skip" | "skim" | "watch",
  "verdict_reason": "one short sentence"
}}
Rules:
- Be specific; no filler like "the video discusses".
- timestamps: 0-4 entries, only moments worth watching (demos, visuals, key arguments). Use the [m:ss] markers from the transcript. Empty list if no transcript.
- verdict: "watch" only if the video needs visuals/demo or is unusually relevant to the reader's interests; "skim" if the summary mostly covers it; "skip" for low-signal, clickbait, sponsor-heavy or off-interest videos.
- If there is no transcript, work from the title and description only and say so in verdict_reason.
- Write in English."""


class Summarizer(Protocol):
    name: str

    def summarize(self, video: Video) -> dict: ...


class SummaryParseError(ValueError):
    pass


def build_user_prompt(video: Video, max_chars: int) -> str:
    parts = [
        f"Channel: {video.channel_title}",
        f"Title: {video.title}",
        f"Published: {video.published}",
        f"Description:\n{(video.description or '').strip()[:2000] or '(none)'}",
    ]
    if video.transcript:
        text = transcript_to_text(video.transcript)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n[... transcript cut here: too long ...]"
        parts.append(f"Transcript ({video.transcript_lang or '?'}):\n{text}")
    else:
        parts.append(f"Transcript: not available ({video.transcript_status or 'unknown'})")
    return "\n\n".join(parts)


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)
_TS_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


def ts_to_seconds(t: str) -> int | None:
    m = _TS_RE.match(t.strip().strip("[]"))
    if not m:
        return None
    h, mm, ss = m.groups()
    return int(h or 0) * 3600 + int(mm) * 60 + int(ss)


def normalize_summary(data: dict) -> dict:
    """Validate/clean a summary dict into the canonical shape."""
    if not isinstance(data, dict):
        raise SummaryParseError("summary is not an object")
    tldr = str(data.get("tldr", "")).strip()
    if not tldr:
        raise SummaryParseError("missing tldr")
    points = [str(p).strip() for p in data.get("key_points") or [] if str(p).strip()][:8]
    stamps = []
    for item in data.get("timestamps") or []:
        if isinstance(item, dict):
            t, why = str(item.get("t", "")), str(item.get("why", "")).strip()
        elif isinstance(item, str) and " " in item:
            t, why = item.split(" ", 1)
        else:
            continue
        secs = ts_to_seconds(t)
        if secs is None:
            continue
        stamps.append({"t": format_timestamp(secs), "seconds": secs, "why": why})
    verdict = str(data.get("verdict", "skim")).strip().lower()
    if verdict not in VERDICTS:
        verdict = "skim"
    return {
        "tldr": tldr,
        "key_points": points,
        "timestamps": stamps[:6],
        "verdict": verdict,
        "verdict_reason": str(data.get("verdict_reason", "")).strip(),
    }


def parse_summary_json(text: str) -> dict:
    if not text or not text.strip():
        raise SummaryParseError("empty response")
    candidate = text.strip()
    m = _FENCE_RE.search(candidate)
    if m:
        candidate = m.group(1)
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        raise SummaryParseError(f"no JSON object in response: {text[:200]!r}")
    try:
        data = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError as exc:
        raise SummaryParseError(f"invalid JSON: {exc}") from exc
    return normalize_summary(data)
