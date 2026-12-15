"""Telegram Bot API sender. Same pattern as the LinkedIn Job Matcher
(split at 4096 chars, retry once without HTML on a 400). The token is never
logged."""

from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)

TELEGRAM_MAX_CHARS = 4096
_API_BASE = "https://api.telegram.org"


def split_message(text: str, limit: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """Split text into chunks <= limit, preferring blank-line then newline boundaries."""
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 1, limit)
        if cut <= 0:
            cut = remaining.rfind("\n", 1, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str, session: requests.Session | None = None) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self._session = session or requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self._token and self._chat_id)

    def send_message(self, text: str, *, parse_mode: str | None = "HTML") -> bool:
        if not self.configured:
            log.warning("telegram: not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID unset)")
            return False
        url = f"{_API_BASE}/bot{self._token}/sendMessage"
        ok = True
        for chunk in split_message(text):
            payload: dict[str, object] = {
                "chat_id": self._chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if not self._post(url, payload):
                if parse_mode:
                    log.info("telegram: retrying chunk without parse_mode")
                    payload.pop("parse_mode", None)
                    ok = self._post(url, payload) and ok
                else:
                    ok = False
            time.sleep(0.5)
        return ok

    def _post(self, url: str, payload: dict) -> bool:
        try:
            resp = self._session.post(url, json=payload, timeout=30)
        except requests.RequestException as exc:
            # Exception text can include the URL (with the token): log the type only.
            log.error("telegram: send failed: %s", type(exc).__name__)
            return False
        if resp.status_code != 200:
            log.error("telegram: API error %d: %s", resp.status_code, resp.text[:300])
            return False
        return True

    # --- interactive bot helpers -------------------------------------------
    @property
    def chat_id(self) -> str:
        return self._chat_id

    def call(self, method: str, payload: dict, timeout: int = 30) -> dict | None:
        """Call a Bot API method; returns `result` or None. Never logs the token."""
        url = f"{_API_BASE}/bot{self._token}/{method}"
        try:
            resp = self._session.post(url, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            log.error("telegram: %s failed: %s", method, type(exc).__name__)
            return None
        if resp.status_code != 200:
            log.error("telegram: %s error %d: %s", method, resp.status_code, resp.text[:300])
            return None
        try:
            return resp.json().get("result")
        except ValueError:
            return None

    def send_keyboard(self, text: str, rows: list[list[dict]]) -> bool:
        """Send `text` with inline buttons. Telegram allows 100 buttons per
        message, so long keyboards are split over several messages."""
        if not self.configured or not rows:
            return False
        ok, per_msg = True, 40  # rows per message (2 buttons each)
        for i in range(0, len(rows), per_msg):
            part = rows[i : i + per_msg]
            res = self.call(
                "sendMessage",
                {
                    "chat_id": self._chat_id,
                    "text": text if i == 0 else text + " (cont.)",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": part},
                },
            )
            ok = ok and res is not None
            time.sleep(0.5)
        return ok

    def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict] | None:
        payload: dict = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15)

    def answer_callback(self, callback_id: str, text: str) -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})

    def reply(self, text: str) -> None:
        self.call("sendMessage", {"chat_id": self._chat_id, "text": text, "disable_web_page_preview": True})
