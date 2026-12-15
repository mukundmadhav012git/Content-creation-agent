"""Thin wrapper around the Anthropic API that returns JSON.

In mock mode (no ANTHROPIC_API_KEY) each call returns the output of the
`mock` function the agent supplies, so the pipeline runs without an API key
and tests are deterministic.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from .settings import Settings, get_settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


def num(value: Any, default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Model output can contain null, strings or out-of-range numbers; coerce to a float in [lo, hi]."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, v))


def parse_json(text: str) -> Any:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
        if not starts:
            raise
        start = min(starts)
        end = max(text.rfind("}"), text.rfind("]"))
        return json.loads(text[start : end + 1])


class LLM:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.live = self.settings.live(self.settings.anthropic_api_key)
        self.tokens_used = 0
        self._client = None
        if self.live:
            import anthropic

            self._client = anthropic.Anthropic(api_key=self.settings.anthropic_api_key)

    def json(self, *, agent: str, system: str, prompt: str, mock: Callable[[], Any],
             max_tokens: int | None = None) -> Any:
        if not self.live:
            return mock()
        last_error: Exception | None = None
        for attempt in range(2):
            resp = self._client.messages.create(
                model=self.settings.llm_model,
                max_tokens=max_tokens or self.settings.llm_max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt + "\n\nRespond with valid JSON only, no commentary."}],
            )
            self.tokens_used += resp.usage.input_tokens + resp.usage.output_tokens
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            try:
                return parse_json(text)
            except (json.JSONDecodeError, ValueError) as exc:
                last_error = exc
                log.warning("agent %s returned invalid JSON (attempt %s)", agent, attempt + 1)
        raise LLMError(f"{agent}: model did not return valid JSON: {last_error}")
