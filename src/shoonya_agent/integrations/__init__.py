"""Builds the right adapter for each platform: real when credentials exist, mock in local development.

Rule: a platform with credentials uses its real adapter. Without credentials it
uses a mock only when ENV=local (or FORCE_MOCK=true); in staging/prod it is
skipped, so sample data never mixes with real data.
"""

from __future__ import annotations

import logging
import os

from ..brand import Brand
from ..settings import Settings
from .avatar import MockAvatarVendor, VendorAvatar
from .base import ApprovalNotifier, AvatarVendor, CompetitorSource, Publisher, ResearchSource
from .meta import FacebookReelsPublisher, InstagramClient, InstagramPublisher
from .mock import MockCompetitorSource, MockPublisher, MockResearchSource
from .other_platforms import NotReadyPublisher, RedditResearchClient, XResearchClient
from .slack import LogNotifier, SlackNotifier
from .storage import LocalStorage, S3Storage
from .youtube import YouTubeClient, YouTubePublisher
from .youtube_feed import YouTubeFeedClient

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)   # request URLs can carry API keys


def _mock_ok(s: Settings) -> bool:
    """May this run invent data?

    Only ever when asked to. The deployed service runs with ENV=local because of how the free
    plan is configured, so ENV alone is not evidence that nobody is watching: a service that
    requires an API key is serving real people, whatever its ENV says. Invented competitor
    numbers reaching a stakeholder's screen is the one failure this product cannot have, so
    sample data needs FORCE_MOCK said out loud once a key is set.
    """
    if s.force_mock:
        return True
    if s.api_key:                      # reachable by someone other than a developer
        return False
    return s.env == "local" and not s.real_data


def _channel_ids(brand: Brand) -> dict[str, str]:
    return {c.handle: c.channel_id for c in brand.competitors + brand.research_channels + brand.own_channels
            if c.platform == "youtube" and c.channel_id}


def feed_client(s: Settings, brand: Brand) -> YouTubeFeedClient | None:
    """Keyless real YouTube data, used when REAL_DATA=true and no YouTube API key is set."""
    if s.force_mock or not s.real_data or s.live(s.youtube_api_key):
        return None
    chans = [c for c in brand.competitors + brand.research_channels if c.platform == "youtube" and c.channel_id]
    return YouTubeFeedClient({c.handle: c.channel_id for c in chans},
                             [c.handle for c in brand.research_channels if c.platform == "youtube"])


def research_sources(s: Settings, brand: Brand) -> list[ResearchSource]:
    out: list[ResearchSource] = []
    plan = {
        "youtube": YouTubeClient(s.youtube_api_key, [c.handle for c in brand.research_channels if c.platform == "youtube"],
                                 _channel_ids(brand))
        if s.live(s.youtube_api_key) else feed_client(s, brand),
        "instagram": InstagramClient(s.meta_access_token, s.instagram_user_id)
        if s.live(s.meta_access_token, s.instagram_user_id) else None,
        "x": XResearchClient(s.x_bearer_token) if s.live(s.x_bearer_token) else None,
    }
    # Reddit's anonymous JSON closed in May 2026, its RSS in November 2026 and the public
    # API ends in March 2027, so it is not listed at all, not even as a sample source.
    for platform, client in plan.items():
        if client is not None:
            out.append(client)
        elif _mock_ok(s):
            out.append(MockResearchSource(platform))
        else:
            log.info("research source %s not configured", platform)
    if s.research_feeds_enabled and not s.force_mock:
        from .feeds import build_sources

        feeds, fetcher = build_sources(s, brand)
        out.extend(feeds)
        globals()["_FETCHER"] = fetcher        # kept so the pipeline can close it
    return out


def competitor_sources(s: Settings, brand: Brand | None = None) -> dict[str, CompetitorSource]:
    out: dict[str, CompetitorSource] = {}
    feed = feed_client(s, brand) if brand is not None else None
    if s.live(s.youtube_api_key):
        out["youtube"] = YouTubeClient(s.youtube_api_key, channels=_channel_ids(brand) if brand else None)
    elif feed is not None:
        out["youtube"] = feed
    elif _mock_ok(s):
        out["youtube"] = MockCompetitorSource("youtube")
    if s.live(s.meta_access_token, s.instagram_user_id):
        out["instagram"] = InstagramClient(s.meta_access_token, s.instagram_user_id)
    elif _mock_ok(s):
        out["instagram"] = MockCompetitorSource("instagram")
    return out


def publishers(s: Settings, brand: Brand) -> dict[str, Publisher]:
    live = {
        "instagram": InstagramPublisher(s.meta_access_token, s.instagram_user_id)
        if s.live(s.meta_access_token, s.instagram_user_id) else None,
        "facebook": FacebookReelsPublisher(s.meta_access_token, s.facebook_page_id)
        if s.live(s.meta_access_token, s.facebook_page_id) else None,
        "youtube": YouTubePublisher(s.youtube_oauth_client_id, s.youtube_oauth_client_secret,
                                    s.youtube_oauth_refresh_token, s.youtube_api_key)
        if s.live(s.youtube_oauth_client_id, s.youtube_oauth_client_secret, s.youtube_oauth_refresh_token) else None,
        "linkedin": NotReadyPublisher("linkedin", "needs Community Management API approval and video upload flow")
        if s.live(s.linkedin_access_token) else None,
        "x": NotReadyPublisher("x", "posting with media is not built yet") if s.live(s.x_bearer_token) else None,
    }
    out: dict[str, Publisher] = {}
    for platform in brand.enabled_platforms():
        if live.get(platform) is not None:
            out[platform] = live[platform]
        elif _mock_ok(s):
            out[platform] = MockPublisher(platform)
        else:
            log.warning("publisher %s skipped: no credentials", platform)
    return out


def avatar_vendor(s: Settings, brand: Brand) -> AvatarVendor:
    if s.avatar_vendor != "mock" and s.live(s.avatar_api_key):
        return VendorAvatar(s.avatar_vendor, s.avatar_api_key)
    return MockAvatarVendor(brand.brand.get("colors", {}).get("primary", "#1F3A5F"), brand.brand.get("font_file"))


def notifier(s: Settings) -> ApprovalNotifier:
    if s.live(s.slack_bot_token, s.slack_approval_channel):
        return SlackNotifier(s.slack_bot_token, s.slack_approval_channel)
    return LogNotifier()


def storage(s: Settings):
    if s.s3_bucket:
        return S3Storage(s.s3_bucket, s.aws_region)
    base = s.public_base_url
    if base == "http://localhost:8000" and os.environ.get("RENDER_EXTERNAL_URL"):
        base = os.environ["RENDER_EXTERNAL_URL"]   # Render sets this to the service's public https URL
    return LocalStorage(s.media_dir, base)
