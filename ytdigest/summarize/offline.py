"""Offline extractive summariser: no key, no network.

Scores transcript chunks by word frequency (classic Luhn-style) and by overlap
with the reader's interests. Rough, but it keeps the pipeline working with no
LLM configured.
"""

from __future__ import annotations

import re
from collections import Counter

from ytdigest.db import Video
from ytdigest.summarize.base import normalize_summary
from ytdigest.transcripts import format_timestamp

STOPWORDS = set(
    """a about above after again against all am an and any are as at be because been before
    being below between both but by can could did do does doing down during each few for from
    further had has have having he her here hers him his how i if in into is it its itself just
    me more most my no nor not now of off on once only or other our out over own really right
    same she should so some such than that the their them then there these they this those
    through to too under until up very was we were what when where which while who whom why
    will with would you your yours gonna wanna like yeah okay ok um uh know think going get got
    actually basically thing things lot also one two even well want see say said make way
    really much many still back us let go now kind sort time people""".split()
)
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9+#.-]{2,}")
CLICKBAIT = re.compile(r"(?i)\b(shocking|insane|you won't believe|destroyed|!!+)\b")


def _words(text: str) -> list[str]:
    return [w.lower().strip(".-") for w in _WORD.findall(text) if w.lower() not in STOPWORDS]


def _chunks(segments: list[tuple[float, str]], size: float = 45.0) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    start, buf = None, []
    for s, t in segments:
        if start is None:
            start = s
        if s - start >= size and buf:
            out.append((start, " ".join(buf)))
            start, buf = s, []
        buf.append(t)
    if buf:
        out.append((start or 0.0, " ".join(buf)))
    return out


def _shorten(text: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[: cut if cut > 0 else limit] + "..."


class OfflineSummarizer:
    name = "offline"

    def __init__(self, interests: str = "") -> None:
        self.interest_words = set(_words(interests))

    def summarize(self, video: Video) -> dict:
        header_words = _words(video.title + " " + (video.description or "")[:500])
        interest_hits = len(self.interest_words & set(header_words))

        if not video.transcript:
            desc = _shorten(video.description or "", 300)
            return normalize_summary(
                {
                    "tldr": f"{video.title}. " + (desc or "No description."),
                    "key_points": [],
                    "timestamps": [],
                    "verdict": "skim" if interest_hits else "skip",
                    "verdict_reason": "No transcript; offline summary from title/description only.",
                }
            )

        chunks = _chunks(video.transcript)
        freq = Counter(_words(" ".join(t for _, t in chunks)))
        top = {w for w, _ in freq.most_common(40)}
        title_set = set(header_words)

        def score(text: str) -> float:
            ws = _words(text)
            if not ws:
                return 0.0
            return (
                sum(1 for w in ws if w in top)
                + 2 * sum(1 for w in ws if w in title_set)
                + 3 * sum(1 for w in ws if w in self.interest_words)
            ) / len(ws) ** 0.5

        ranked = sorted(range(len(chunks)), key=lambda i: score(chunks[i][1]), reverse=True)
        best = sorted(ranked[:5])
        key_points = [_shorten(chunks[i][1]) for i in best]
        stamps = [
            {"t": format_timestamp(chunks[i][0]), "why": _shorten(chunks[i][1], 80)}
            for i in sorted(ranked[:3])
        ]
        transcript_hits = len(self.interest_words & set(freq))
        if CLICKBAIT.search(video.title):
            verdict = "skip"
        elif interest_hits >= 2 or transcript_hits >= 6:
            verdict = "watch"
        elif interest_hits or transcript_hits >= 2:
            verdict = "skim"
        else:
            verdict = "skip"
        keywords = ", ".join(w for w, _ in freq.most_common(6))
        return normalize_summary(
            {
                "tldr": f"{video.title}. Main topics: {keywords}.",
                "key_points": key_points,
                "timestamps": stamps,
                "verdict": verdict,
                "verdict_reason": "Offline keyword heuristic (no LLM configured).",
            }
        )
