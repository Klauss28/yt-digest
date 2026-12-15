"""Summariser selection and the summarise step."""

from __future__ import annotations

import logging

from ytdigest.config import Settings
from ytdigest.db import DB
from ytdigest.summarize.base import Summarizer
from ytdigest.summarize.offline import OfflineSummarizer

log = logging.getLogger(__name__)


def make_summarizer(settings: Settings) -> Summarizer:
    choice = settings.summarizer
    if choice == "auto":
        if settings.anthropic_api_key:
            choice = "anthropic"
        elif settings.llm_base_url and settings.llm_model:
            choice = "openai"
        else:
            choice = "offline"
    if choice == "anthropic":
        from ytdigest.summarize.anthropic_llm import AnthropicSummarizer

        return AnthropicSummarizer(
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model,
            interests=settings.interests,
            max_chars=settings.max_transcript_chars,
        )
    if choice == "openai":
        from ytdigest.summarize.openai_compat import OpenAICompatSummarizer

        return OpenAICompatSummarizer(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=settings.llm_api_key,
            interests=settings.interests,
            max_chars=min(settings.max_transcript_chars, 60_000),
        )
    if choice == "offline":
        return OfflineSummarizer(settings.interests)
    raise ValueError(f"unknown SUMMARIZER={choice!r} (auto|offline|anthropic|openai)")


def summarize_pending(
    db: DB, summarizer: Summarizer, *, max_attempts: int = 3, interests: str = ""
) -> dict:
    """Summarise every video whose transcript step is final. An LLM failure is
    retried on the next run; after `max_attempts` failures the offline
    summariser is used so the video still reaches the digest."""
    stats = {"ok": 0, "failed": 0, "fallback": 0}
    fallback = OfflineSummarizer(interests)
    for v in db.videos_needing_summary():
        try:
            summary = summarizer.summarize(v)
            db.set_summary(v.video_id, summary, summarizer.name)
            stats["ok"] += 1
            log.info("summary: %s [%s] %s", v.video_id, summary["verdict"], v.title)
        except Exception as exc:
            attempts = db.record_summary_failure(v.video_id, f"{type(exc).__name__}: {exc}")
            log.warning("summary: %s failed (%d/%d): %s", v.video_id, attempts, max_attempts, exc)
            if attempts >= max_attempts and summarizer.name != fallback.name:
                db.set_summary(v.video_id, fallback.summarize(v), "offline(fallback)")
                stats["fallback"] += 1
            else:
                stats["failed"] += 1
    return stats
