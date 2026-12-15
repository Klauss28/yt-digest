"""Settings from environment variables (and `.env` if present).

Secrets (API keys, bot token) are only ever read from the environment and are
never logged or printed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_INTERESTS = (
    "security (vulnerabilities, incidents, appsec), identity and access management "
    "(Entra ID, Okta, OAuth/OIDC, passkeys), AI and LLMs, self-hosting and homelab, "
    "developer tools, big tech news"
)


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    load_dotenv(override=False)


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


@dataclass
class Settings:
    data_dir: Path = Path("data")
    subscriptions_csv: Path = Path("data/subscriptions.csv")
    summarizer: str = "auto"  # auto | offline | anthropic | openai
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_model: str = "claude-haiku-5-5"
    llm_base_url: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    transcript_languages: tuple[str, ...] = ("en",)
    max_age_days: int = 3
    max_transcript_chars: int = 200_000
    max_summary_attempts: int = 3
    interests: str = DEFAULT_INTERESTS
    fetch_interval_hours: int = 3
    digest_hour: int = 8
    transcript_delay_seconds: float = 15.0
    max_transcripts_per_run: int = 20
    transcript_give_up_hours: float = 24.0
    backlog_in_daily: bool = False
    skip_channels_file: Path = Path("data/skip_channels.txt")
    channels_file: Path = Path("data/channels.txt")
    must_playlist: str = "Must"
    later_playlist: str = "Later"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ytdigest.sqlite3"

    @property
    def digests_dir(self) -> Path:
        return self.data_dir / "digests"

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @classmethod
    def from_env(cls, *, load_dotenv: bool = True) -> "Settings":
        if load_dotenv:
            _load_dotenv()
        data_dir = Path(os.getenv("DATA_DIR", "data"))
        langs = tuple(
            x.strip() for x in os.getenv("TRANSCRIPT_LANGUAGES", "en").split(",") if x.strip()
        ) or ("en",)
        return cls(
            data_dir=data_dir,
            subscriptions_csv=Path(
                os.getenv("SUBSCRIPTIONS_CSV", "") or data_dir / "subscriptions.csv"
            ),
            summarizer=os.getenv("SUMMARIZER", "auto").strip().lower() or "auto",
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            anthropic_model=os.getenv("ANTHROPIC_MODEL", "").strip() or "claude-haiku-5-5",
            llm_base_url=os.getenv("LLM_BASE_URL", "").strip(),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=os.getenv("LLM_MODEL", "").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            transcript_languages=langs,
            max_age_days=_int("MAX_AGE_DAYS", 3),
            max_transcript_chars=_int("MAX_TRANSCRIPT_CHARS", 200_000),
            max_summary_attempts=_int("MAX_SUMMARY_ATTEMPTS", 3),
            interests=os.getenv("INTERESTS", "").strip() or DEFAULT_INTERESTS,
            fetch_interval_hours=_int("FETCH_INTERVAL_HOURS", 3),
            digest_hour=_int("DIGEST_HOUR", 8),
            transcript_delay_seconds=float(os.getenv("TRANSCRIPT_DELAY_SECONDS", "") or 15),
            max_transcripts_per_run=_int("MAX_TRANSCRIPTS_PER_RUN", 20),
            transcript_give_up_hours=float(os.getenv("TRANSCRIPT_GIVE_UP_HOURS", "") or 24),
            backlog_in_daily=os.getenv("BACKLOG_IN_DAILY", "").strip().lower() in ("1", "true", "yes"),
            must_playlist=os.getenv("MUST_PLAYLIST", "").strip() or "Must",
            later_playlist=os.getenv("LATER_PLAYLIST", "").strip() or "Later",
            channels_file=Path(os.getenv("CHANNELS_FILE", "") or data_dir / "channels.txt"),
            skip_channels_file=Path(
                os.getenv("SKIP_CHANNELS_FILE", "") or data_dir / "skip_channels.txt"
            ),
        )
