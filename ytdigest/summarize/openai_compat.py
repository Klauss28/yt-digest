"""Any OpenAI-compatible /v1/chat/completions endpoint (Ollama, LM Studio,
vLLM, OpenRouter...). Plain `requests`, no vendor SDK.

Ollama example: LLM_BASE_URL=http://ollama:11434/v1  LLM_MODEL=qwen2.5:7b
"""

from __future__ import annotations

import requests

from ytdigest.db import Video
from ytdigest.summarize.base import SYSTEM_PROMPT, build_user_prompt, parse_summary_json


class OpenAICompatSummarizer:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        interests: str = "",
        max_chars: int = 60_000,
        timeout: int = 600,
        session: requests.Session | None = None,
    ) -> None:
        if not base_url or not model:
            raise ValueError("LLM_BASE_URL and LLM_MODEL are required")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.name = f"openai:{model}"
        self.api_key = api_key
        self.system = SYSTEM_PROMPT.format(interests=interests)
        self.max_chars = max_chars
        self.timeout = timeout
        self.session = session or requests.Session()

    def summarize(self, video: Video) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": self.system},
                {"role": "user", "content": build_user_prompt(video, self.max_chars)},
            ],
        }
        resp = self.session.post(self.url, json=payload, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"]
        return parse_summary_json(text)
