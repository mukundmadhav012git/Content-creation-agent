"""Google Gemini over plain HTTP.

Used as the default worker for the mechanical calls (naming clusters, labelling formats,
pulling questions out of comments, second-opinion compliance) so that Anthropic credit is
spent only where writing quality matters, or when Gemini is unavailable.

Called through httpx rather than the google SDK: one less dependency to install on a
512 MB instance, and the REST surface we need is three fields wide.
"""

from __future__ import annotations

import json
import logging

import httpx

log = logging.getLogger(__name__)

BASE = "https://generativelanguage.googleapis.com/v1beta/models"


class GeminiError(RuntimeError):
    """Carries the API's reason but never the key, which travels in the request URL."""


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
        if not text:
            raise GeminiError(f"gemini returned empty text (finish={cand.get('finishReason')})")
        return json.loads(text)

    def ping(self) -> bool:
        try:
            r = self.http.get(f"{BASE}/{self.model}", params={"key": self.key})
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    def close(self) -> None:
        self.http.close()
