"""One JSON-returning call, routed to whichever model is cheapest for the job.

Routing, in order:
  1. Gemini Flash Lite  -- the default worker: fast, cheap, good enough for labelling,
                           clustering names, pulling questions out of comments.
  2. Claude             -- used when a call asks for `quality` (writing a script) or when
                           Gemini is unavailable or returns nothing usable.
  3. The caller's `mock` -- deterministic rule-based output, so the pipeline still finishes
                           when no model is reachable at all.

Every call declares the shape it wants. Gemini is given a response schema so the API
enforces it; Claude is given a forced tool call for the same reason. Free text is only
parsed as a last resort.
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


# Gemini schemas are declared per agent so the API refuses to return the wrong shape.
def array_of(properties: dict, required: list[str]) -> dict:
    return {"type": "ARRAY", "items": {"type": "OBJECT", "properties": properties, "required": required}}


class LLM:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        s = self.settings
        self.tokens_used = 0
        self.by_provider: dict[str, int] = {"gemini": 0, "anthropic": 0}
        self.calls: dict[str, int] = {"gemini": 0, "anthropic": 0, "mock": 0}
        self.fallbacks = 0
        self._gemini = None
        self._client = None

        if s.live(s.gemini_api_key):
            from .integrations.gemini import GeminiClient

            self._gemini = GeminiClient(s.gemini_api_key, model=s.gemini_model)
        if s.live(s.anthropic_api_key):
            import anthropic

            self._client = anthropic.Anthropic(api_key=s.anthropic_api_key)
        self.live = bool(self._gemini or self._client)

    @property
    def providers(self) -> list[str]:
        return [n for n, c in (("gemini", self._gemini), ("anthropic", self._client)) if c]

    _temperature_ok = True          # cleared once if the installed SDK build rejects it

    _TOOL = {
        "name": "respond",
        "description": "Return your complete answer in the 'data' field, in exactly the JSON shape the user asked for.",
        "input_schema": {"type": "object", "properties": {"data": {"description": "The answer (JSON object or array)"}},
                         "required": ["data"]},
    }

    # ------------------------------------------------------------------ providers
    def _try_gemini(self, agent: str, system: str, prompt: str, schema: dict | None,
                    max_tokens: int, temperature: float, model: str | None) -> Any | None:
        if not self._gemini:
            return None
        from .integrations.gemini import GeminiError

        for attempt in range(2):
            try:
                data = self._gemini.generate_json(system=system, prompt=prompt, schema=schema,
                                                  max_tokens=max_tokens, temperature=temperature, model=model)
            except (GeminiError, json.JSONDecodeError, Exception) as exc:  # noqa: BLE001
                log.warning("agent %s: gemini attempt %s failed: %s", agent, attempt + 1, str(exc)[:200])
                continue
            used = self._gemini.tokens_used - self.by_provider["gemini"]
            self.by_provider["gemini"] = self._gemini.tokens_used
            self.tokens_used += max(used, 0)
            self.calls["gemini"] += 1
            return data
        return None

    def _try_anthropic(self, agent: str, system: str, prompt: str, max_tokens: int,
                       temperature: float) -> Any | None:
        if not self._client:
            return None
        kwargs = {"model": self.settings.llm_model, "max_tokens": max_tokens, "system": system,
                  "tools": [self._TOOL], "tool_choice": {"type": "tool", "name": "respond"},
                  "messages": [{"role": "user", "content": prompt}]}
        if self._temperature_ok:
            kwargs["temperature"] = temperature
        for attempt in range(2):
            try:
                resp = self._client.messages.create(**kwargs)
            except TypeError as exc:
                # Some SDK builds do not take every argument. Drop the optional one and retry
                # rather than losing the call: this is a client mismatch, not a model failure.
                if "temperature" in str(exc) and "temperature" in kwargs:
                    LLM._temperature_ok = False
                    kwargs.pop("temperature")
                    log.info("this anthropic SDK build does not accept temperature; continuing without it")
                    continue
                log.warning("agent %s: claude attempt %s failed: %s", agent, attempt + 1, str(exc)[:200])
                continue
            except Exception as exc:  # noqa: BLE001  auth errors must surface
                name = type(exc).__name__.lower()
                if "authentication" in name or "permission" in name:
                    raise
                log.warning("agent %s: claude attempt %s failed: %s", agent, attempt + 1, str(exc)[:200])
                continue
            used = resp.usage.input_tokens + resp.usage.output_tokens
            self.tokens_used += used
            self.by_provider["anthropic"] += used
            self.calls["anthropic"] += 1
            for block in resp.content:
                if getattr(block, "type", "") == "tool_use":
                    data = (block.input or {}).get("data")
                    if isinstance(data, str):
                        try:
                            data = parse_json(data)
                        except (json.JSONDecodeError, ValueError):
                            data = None
                    if data is not None:
                        return data
            text = "".join(getattr(b, "text", "") for b in resp.content)
            try:
                return parse_json(text)
            except (json.JSONDecodeError, ValueError):
                log.warning("agent %s: claude output unusable (stop=%s)", agent, resp.stop_reason)
        return None

    # ------------------------------------------------------------------ public
    def json(self, *, agent: str, system: str, prompt: str, mock: Callable[[], Any],
             schema: dict | None = None, max_tokens: int | None = None,
             temperature: float = 0.3, quality: bool = False) -> Any:
        """Ask for JSON. `quality=True` prefers Claude, because the output is read by people."""
        if not self.live:
            self.calls["mock"] += 1
            return mock()
        cap = max_tokens or self.settings.llm_max_tokens
        order = ["anthropic", "gemini"] if quality else ["gemini", "anthropic"]
        for provider in order:
            data = (self._try_gemini(agent, system, prompt, schema, cap, temperature,
                                     self.settings.gemini_quality_model if quality else None)
                    if provider == "gemini" else
                    self._try_anthropic(agent, system, prompt, cap, temperature))
            if data is not None:
                return data
        log.error("agent %s: every provider failed, using rule-based output", agent)
        self.fallbacks += 1
        self.calls["mock"] += 1
        return mock()

    def usage(self) -> dict:
        return {"tokens": self.tokens_used, "by_provider": dict(self.by_provider),
                "calls": dict(self.calls), "fallbacks": self.fallbacks, "providers": self.providers}
