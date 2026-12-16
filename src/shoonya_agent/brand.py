"""Brand context (the 'Context & Memory' + 'Business Info' + 'Your Voice' components).

Loaded once from config/brand/<brand>.yaml and shared by every agent. Swapping
the YAML is all it takes to run the same agents for another brand.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator

from .settings import get_settings


class Pillar(BaseModel):
    name: str
    target_share: float
    description: str = ""


class Competitor(BaseModel):
    name: str
    platform: str
    handle: str
    tier: str = "core"
    channel_id: str | None = None      # YouTube channel id (UC...), used by the public feed


class PlatformPosting(BaseModel):
    enabled: bool = True
    max_per_day: int = 1
    windows: list[str] = Field(default_factory=lambda: ["18:00"])


class Brand(BaseModel):
    brand: dict[str, Any]
    voice: dict[str, Any]
    audience: dict[str, Any] = Field(default_factory=dict)
    pillars: list[Pillar]
    product_facts: dict[str, Any] = Field(default_factory=dict)
    campaigns: list[dict[str, Any]] = Field(default_factory=list)
    competitors: list[Competitor] = Field(default_factory=list)
    research_channels: list[Competitor] = Field(default_factory=list)   # stock-market creators the researcher reads
    own_channels: list[Competitor] = Field(default_factory=list)
    keywords: dict[str, list[str]] = Field(default_factory=dict)
    restricted_sources: list[str] = Field(default_factory=list)
    compliance: dict[str, Any]
    cta: list[str] = Field(default_factory=list)
    avatar: dict[str, Any] = Field(default_factory=dict)
    posting: dict[str, Any] = Field(default_factory=dict)
    approval: dict[str, Any] = Field(default_factory=dict)
    scoring: dict[str, Any] = Field(default_factory=dict)
    market_calendar: dict[str, Any] = Field(default_factory=dict)   # {holidays: [YYYY-MM-DD, ...]}

    @model_validator(mode="after")
    def _check(self) -> "Brand":
        total = sum(p.target_share for p in self.pillars)
        if abs(total - 100) > 0.01:
            raise ValueError(f"pillar target_share values must add up to 100, got {total}")
        if self.avatar.get("real_person") and not self.avatar.get("consent_on_file"):
            raise ValueError("avatar.real_person is true: set avatar.consent_on_file only after a signed consent agreement exists")
        return self

    # ---- convenience accessors -------------------------------------------------
    @property
    def market_holidays(self) -> list[str] | None:
        """Official NSE holidays, when the marketing team has pasted this year's list in."""
        days = self.market_calendar.get("holidays") or []
        return [str(d) for d in days] or None

    @property
    def name(self) -> str:
        return self.brand["name"]

    @property
    def pillar_names(self) -> list[str]:
        return [p.name for p in self.pillars]

    def platform_posting(self) -> dict[str, PlatformPosting]:
        raw = self.posting.get("platforms", {})
        return {k: PlatformPosting(**v) for k, v in raw.items()}

    def enabled_platforms(self) -> list[str]:
        return [k for k, v in self.platform_posting().items() if v.enabled]

    def system_context(self) -> str:
        """Shared system prompt: who we are, how we sound, what we must never say."""
        c = self.compliance
        lines = [
            f"You work for {self.name}, a SEBI-registered stock broker's brand in India, creating social media content.",
            f"Voice: {self.voice.get('tone', '')}",
            f"Language: {self.voice.get('language_mix', '')}",
            "Do: " + "; ".join(self.voice.get("do", [])),
            "Don't: " + "; ".join(self.voice.get("dont", [])),
            "Audience: " + "; ".join(self.audience.get("segments", [])),
            "Content pillars: " + "; ".join(f"{p.name} ({p.description})" for p in self.pillars),
            "Approved claims about the brand (make no other claims about it): "
            + "; ".join(self.product_facts.get("approved_claims", [])),
            "Never use these phrases: " + ", ".join(c.get("banned_phrases", [])),
            "Never give stock tips, buy/sell calls, target prices or promises of returns.",
            "Blocked topics: " + ", ".join(c.get("blocked_topics", [])),
            "Topics needing compliance review: " + ", ".join(c.get("review_topics", [])),
        ]
        examples = self.voice.get("examples", [])
        if examples:
            lines.append("Example posts in our voice:\n- " + "\n- ".join(examples))
        return "\n".join(lines)


def load_brand(path: str | Path) -> Brand:
    with open(path, encoding="utf-8") as fh:
        return Brand(**yaml.safe_load(fh))


@lru_cache
def get_brand() -> Brand:
    return load_brand(get_settings().brand_config)
