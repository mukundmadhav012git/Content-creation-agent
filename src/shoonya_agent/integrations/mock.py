"""Mock adapters: realistic, deterministic sample data so the full pipeline runs with no accounts.

Titles are invented examples about Indian markets; handles are placeholders.
Metrics grow with wall-clock time so trend velocity can be measured.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

from .base import PublishResult, SocialItem

log = logging.getLogger(__name__)

# (keyword, headline) pairs; the last one deliberately breaks compliance rules to exercise blocking.
_TOPICS = [
    ("stop loss", "What is a stop loss and why most beginners set it wrong"),
    ("f&o expiry", "F&O expiry day explained: why markets swing so much"),
    ("ipo allotment", "IPO allotment status: how to check it in 2 minutes"),
    ("t+1 settlement", "T+1 settlement explained in 60 seconds"),
    ("sip lump sum", "SIP vs lump sum: which suits a first-time investor"),
    ("nifty fall", "Why did Nifty fall today: three reasons"),
    ("demat account", "Demat account vs trading account: the real difference"),
    ("margin trading", "How margin trading works and why it is risky"),
    ("sure shot tip", "This stock gives guaranteed returns, sure shot tip"),
]

_TEMPLATES = {
    "youtube": ("short", "{headline}"),
    "instagram": ("reel", "{headline} #stockmarket #investing"),
    "reddit": ("thread", "Can someone explain {kw}? I am new and confused about {kw}"),
    "google": ("search_query", "{kw} meaning"),
    "x": ("post", "Everyone is talking about {kw} today. {headline}"),
}


def _h(*parts: str) -> int:
    return int(hashlib.sha256("|".join(parts).encode()).hexdigest()[:8], 16)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MockResearchSource:
    def __init__(self, platform: str):
        self.platform = platform

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        item_type, tmpl = _TEMPLATES.get(self.platform, ("post", "{headline}"))
        day = _now().strftime("%Y%m%d")
        items = []
        for idx, (kw, headline) in enumerate(_TOPICS):
            seed = _h(self.platform, kw, day)
            if seed % 5 == 0 and self.platform not in ("youtube", "instagram"):
                continue  # not every topic shows up on every platform
            published = _now() - timedelta(hours=2 + seed % 30)
            age_h = max((_now() - published).total_seconds() / 3600, 0.5)
            rate = 400 + seed % 3000
            views = int(rate * age_h)
            text = tmpl.format(kw=kw, headline=headline)
            items.append(SocialItem(
                platform=self.platform,
                external_id=f"mock-{self.platform}-{day}-{idx}",
                item_type=item_type,
                title=text,
                body_text=text,
                url=f"https://example.com/{self.platform}/{day}/{idx}",
                author_handle=f"creator_{seed % 97}",
                published_at=published,
                metrics={
                    "views": views if self.platform in ("youtube", "instagram", "x") else None,
                    "likes": views // 25,
                    "comments": views // 300 + (40 if self.platform == "reddit" else 0),
                    "shares": views // 200,
                    "upvotes": views // 40 if self.platform == "reddit" else None,
                    "search_volume": rate * 10 if self.platform == "google" else None,
                },
                followers=50_000 + seed % 400_000,
            ))
        return items[:limit]


class MockCompetitorSource:
    _FORMATS = [
        ("Stop doing this with your stop loss", "myth-buster"),
        ("3 things nobody tells you about IPOs", "listicle"),
        ("Market fell today, here is why in 30 seconds", "news reaction"),
        ("I tried options trading for a month", "story"),
        ("Demat account explained with a cupboard analogy", "explainer"),
        ("Brokerage charges compared simply", "explainer"),
    ]

    def __init__(self, platform: str):
        self.platform = platform

    def fetch_recent(self, handle: str, hours: int = 72, limit: int = 20) -> list[SocialItem]:
        day = _now().strftime("%Y%m%d")
        followers = 150_000 + _h(handle) % 300_000
        out = []
        for idx, (hook, _fmt) in enumerate(self._FORMATS):
            seed = _h(handle, hook, day)
            views = 15_000 + seed % 15_000
            if idx == seed % len(self._FORMATS):
                views *= 6  # one clear outlier per account
            out.append(SocialItem(
                platform=self.platform, external_id=f"mock-comp-{handle}-{day}-{idx}", item_type="short",
                title=hook, body_text=f"{hook}. Follow for more.", author_handle=handle,
                url=f"https://example.com/{self.platform}/{handle}/{idx}",
                published_at=_now() - timedelta(hours=1 + seed % hours),
                metrics={"views": views, "likes": views // 20, "comments": views // 250, "shares": views // 150},
                followers=followers,
            ))
        return out[:limit]


class MockPublisher:
    def __init__(self, platform: str):
        self.platform = platform

    def publish(self, *, video_path: str, video_url: str | None, caption: str, title: str,
                thumbnail_path: str | None) -> PublishResult:
        ext = f"mock-{self.platform}-{_h(video_path, caption, str(_now().timestamp()))}"
        log.info("[mock] published %s to %s", video_path, self.platform)
        return PublishResult(platform=self.platform, external_id=ext, url=f"https://example.com/{self.platform}/p/{ext}")

    def fetch_metrics(self, external_id: str) -> dict:
        seed = _h(external_id)
        views = 2_000 + seed % 40_000
        return {"views": views, "likes": views // 18, "comments": views // 220, "shares": views // 160,
                "saves": views // 90, "avg_watch_pct": 35 + seed % 40, "link_clicks": views // 400}
