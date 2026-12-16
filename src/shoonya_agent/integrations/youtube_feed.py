"""Real YouTube data without an API key, from YouTube's public channel feeds.

Every YouTube channel publishes an official Atom feed of its latest 15 uploads at
https://www.youtube.com/feeds/videos.xml?channel_id=UC...
Each entry carries the video id, title, link, publish time, thumbnail, view count
(media:statistics views) and like count (media:starRating count). It has no
comment or subscriber counts; the YouTube Data API key adds those plus keyword
search across all of YouTube.

Used for research (stock-market creators) and competitor tracking (brokers) when
YOUTUBE_API_KEY is not set and REAL_DATA=true.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx

from .base import SocialItem

log = logging.getLogger(__name__)

FEED = "https://www.youtube.com/feeds/videos.xml"
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "m": "http://search.yahoo.com/mrss/"}
SOURCE = "youtube_feed"


def parse_feed(xml_text: str, handle: str | None = None) -> list[SocialItem]:
    root = ET.fromstring(xml_text)
    out = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", namespaces=NS)
        if not vid:
            continue
        link = e.find("a:link", NS)
        url = link.get("href") if link is not None else f"https://www.youtube.com/watch?v={vid}"
        group = e.find("m:group", NS)
        stats = group.find("m:community/m:statistics", NS) if group is not None else None
        rating = group.find("m:community/m:starRating", NS) if group is not None else None
        desc = group.findtext("m:description", default="", namespaces=NS) if group is not None else ""
        pub = e.findtext("a:published", namespaces=NS)
        out.append(SocialItem(
            platform="youtube", external_id=vid, item_type="short" if "/shorts/" in url else "video",
            title=e.findtext("a:title", default="", namespaces=NS), body_text=desc[:2000], url=url,
            author_handle=handle or e.findtext("a:author/a:name", namespaces=NS),
            published_at=datetime.fromisoformat(pub) if pub else None,
            metrics={"views": int(stats.get("views")) if stats is not None and stats.get("views") else None,
                     "likes": int(rating.get("count")) if rating is not None and rating.get("count") else None,
                     "via": SOURCE},
        ))
    return out


class YouTubeFeedClient:
    """ResearchSource and CompetitorSource backed by public channel feeds."""

    platform = "youtube"

    def __init__(self, channels: dict[str, str], research_handles: list[str] | None = None,
                 gap_sec: float = 0.5, timeout: float = 20, research_days: int = 7):
        self.channels = channels                      # handle -> channel id
        self.research_handles = research_handles or []
        self.gap, self.research_days = gap_sec, research_days
        self.http = httpx.Client(timeout=timeout, headers={"User-Agent": "Mozilla/5.0 (shoonya-content-agent)"},
                                 follow_redirects=True)
        self._cache: dict[str, tuple[float, list[SocialItem]]] = {}
        self._last = 0.0

    def _feed(self, handle: str) -> list[SocialItem]:
        cid = self.channels.get(handle)
        if not cid:
            log.warning("no channel id configured for %s", handle)
            return []
        hit = self._cache.get(cid)
        if hit and time.monotonic() - hit[0] < 600:
            return hit[1]
        for attempt in range(3):                      # YouTube answers 5xx when feeds are fetched too fast
            wait = self.gap - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            r = self.http.get(FEED, params={"channel_id": cid})
            if r.status_code == 200:
                items = parse_feed(r.text, handle)
                self._cache[cid] = (time.monotonic(), items)
                return items
            if r.status_code < 500 and r.status_code != 429:
                break
            time.sleep(2 * (attempt + 1))
        log.warning("youtube feed for %s failed (HTTP %s)", handle, r.status_code)
        return []

    def fetch_trending(self, keywords: list[str], limit: int = 80, per_channel: int = 4) -> list[SocialItem]:
        """Each channel's best recent videos, so big news channels don't drown out smaller creators."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.research_days)
        items = []
        for h in self.research_handles:
            recent = [i for i in self._feed(h) if i.published_at and i.published_at >= cutoff]
            items += sorted(recent, key=lambda i: i.metrics.get("views") or 0, reverse=True)[:per_channel]
        return sorted(items, key=lambda i: i.metrics.get("views") or 0, reverse=True)[:limit]

    def fetch_recent(self, handle: str, hours: int = 72, limit: int = 20) -> list[SocialItem]:
        # Broker channels post a few times a week, so look back far enough for a fair channel median.
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(hours, 24 * 30))
        return [i for i in self._feed(handle) if i.published_at and i.published_at >= cutoff][:limit]
