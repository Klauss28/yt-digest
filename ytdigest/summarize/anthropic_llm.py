"""Claude summariser via the official Anthropic SDK (default model: Claude Haiku 5.5)."""

from __future__ import annotations

import anthropic

from ytdigest.db import Video
from ytdigest.summarize.base import (
    SYSTEM_PROMPT,
    SummaryParseError,
    build_user_prompt,
    parse_summary_json,
)


class AnthropicSummarizer:
    def __init__(
        self,
        api_key: str,
        model: str = "claude-haiku-5-5",
        interests: str = "",
        max_chars: int = 200_000,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.model = model
        self.name = f"anthropic:{model}"
        self.system = SYSTEM_PROMPT.format(interests=interests)
        self.max_chars = max_chars
        self.client = client or anthropic.Anthropic(api_key=api_key or None)

    def summarize(self, video: Video) -> dict:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=4000,
            # Summaries are a simple task: low effort keeps thinking (and cost) small.
            output_config={"effort": "low"},
            system=self.system,
            messages=[{"role": "user", "content": build_user_prompt(video, self.max_chars)}],
        )
        if response.stop_reason == "refusal":
            raise SummaryParseError("model refused")
        text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        return parse_summary_json(text)
