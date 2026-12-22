"""Google Gemini over plain HTTP.

Used as the default worker for the mechanical calls (naming clusters, labelling formats,
pulling questions out of comments, second-opinion compliance) so that Anthropic credit is
spent only where writing quality matters, or when Gemini is unavailable.

Called through httpx rather than the google SDK: one less dependency to install on a
512 MB instance, and the REST surface we need is three fields wide.
"""

from __future__ import annotations

import logging

import httpx

from .. import jsonsalvage

log = logging.getLogger(__name__)

BASE = "https://generativelanguage.googleapis.com/v1beta/models"


def _size(data) -> str:
    if isinstance(data, list):
        return f"{len(data)} items"
    if isinstance(data, dict):
        lists = [(k, v) for k, v in data.items() if isinstance(v, list)]
        if lists:
            return ", ".join(f"{len(v)} {k}" for k, v in lists)
        return f"{len(data)} fields"
    return "a value"


class GeminiError(RuntimeError):
    """Carries the API's reason but never the key, which travels in the request URL."""


class GeminiTruncated(GeminiError):
    """The model hit its output ceiling, so the answer stops mid-structure.

    This arrives as a JSON syntax error at the last character the model managed to write, which
    reads like a quoting fault and is not one. Whatever parsed is kept in `partial` so a caller
    that cannot afford another call still has the records that did arrive.
    """

    def __init__(self, message: str, partial=None):
        super().__init__(message)
        self.partial = partial


class GeminiClient:
    def __init__(self, api_key: str, model: str = "gemini-3.5-flash-lite", timeout: float = 60.0):
        self.key = api_key
        self.model = model
        self.http = httpx.Client(timeout=timeout)
        self.tokens_used = 0

    def generate_json(self, *, system: str, prompt: str, schema: dict | None = None,
                      max_tokens: int = 2500, temperature: float = 0.3, model: str | None = None):
        cfg: dict = {"temperature": temperature, "maxOutputTokens": max_tokens,
                     "responseMimeType": "application/json"}
        if schema:
            cfg["responseSchema"] = schema
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": cfg,
        }
        url = f"{BASE}/{model or self.model}:generateContent"
        r = self.http.post(url, params={"key": self.key},
                           headers={"content-type": "application/json"}, json=body)
        if r.status_code >= 400:
            try:
                err = r.json().get("error", {})
                reason = f"{err.get('status', r.status_code)}: {str(err.get('message', ''))[:200]}"
            except ValueError:
                reason = f"HTTP {r.status_code}"
            raise GeminiError(f"gemini {model or self.model} -> {reason}")
        data = r.json()
        usage = data.get("usageMetadata") or {}
        self.tokens_used += int(usage.get("totalTokenCount") or 0)
        candidates = data.get("candidates") or []
        if not candidates:
            raise GeminiError(f"gemini returned no candidates ({data.get('promptFeedback')})")
        cand = candidates[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts).strip()
        finish = cand.get("finishReason")
        if not text:
            raise GeminiError(f"gemini returned empty text (finish={finish})")

        try:
            salvaged = jsonsalvage.loads(text, where=f"gemini {model or self.model} output")
        except jsonsalvage.JSONUnsalvageable as exc:
            if finish == "MAX_TOKENS":
                raise GeminiTruncated(
                    f"gemini stopped at the {max_tokens}-token ceiling with nothing recoverable"
                ) from exc
            raise GeminiError(str(exc)) from exc

        if finish == "MAX_TOKENS":
            # Report it even though the salvage worked: the answer is short by however much the
            # model still had to say, and the caller can decide whether to pay for a bigger one.
            raise GeminiTruncated(
                f"gemini stopped at the {max_tokens}-token ceiling; "
                f"{_size(salvaged.data)} recovered from the part that arrived",
                partial=salvaged.data)
        if salvaged.repaired:
            log.info("gemini output needed repair (%s)", salvaged.note)
        return salvaged.data

    def ping(self) -> bool:
        try:
            r = self.http.get(f"{BASE}/{self.model}", params={"key": self.key})
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    def close(self) -> None:
        self.http.close()
