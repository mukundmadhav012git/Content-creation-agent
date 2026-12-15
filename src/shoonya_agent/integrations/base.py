"""Interfaces every platform adapter implements. Agents only talk to these."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable


@dataclass
class SocialItem:
    platform: str
    external_id: str
    item_type: str                  # post|reel|short|video|thread|search_query
    title: str
    body_text: str = ""
    url: str | None = None
    author_handle: str | None = None
    published_at: datetime | None = None
    metrics: dict = field(default_factory=dict)   # views, likes, comments, shares, upvotes, search_volume
    followers: int | None = None


@dataclass
class PublishResult:
    platform: str
    external_id: str
    url: str | None = None


@dataclass
class RenderResult:
    video_path: str
    duration_sec: float
    has_voice: bool


class IntegrationNotReady(RuntimeError):
    """Raised by a live adapter that still needs vendor-specific work or approval."""


@runtime_checkable
class ResearchSource(Protocol):
    platform: str

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]: ...


@runtime_checkable
class CompetitorSource(Protocol):
    platform: str

    def fetch_recent(self, handle: str, hours: int = 72, limit: int = 20) -> list[SocialItem]: ...


@runtime_checkable
class Publisher(Protocol):
    platform: str

    def publish(self, *, video_path: str, video_url: str | None, caption: str, title: str,
                thumbnail_path: str | None) -> PublishResult: ...

    def fetch_metrics(self, external_id: str) -> dict: ...


@runtime_checkable
class AvatarVendor(Protocol):
    name: str

    def render(self, *, script_text: str, persona: dict, out_path: str) -> RenderResult: ...


@runtime_checkable
class ApprovalNotifier(Protocol):
    def request_approval(self, *, job_id: str, title: str, hook: str, script_text: str, caption: str,
                         video_url: str, thumbnail_url: str, compliance_notes: list[str]) -> None: ...

    def notify(self, text: str) -> None: ...
