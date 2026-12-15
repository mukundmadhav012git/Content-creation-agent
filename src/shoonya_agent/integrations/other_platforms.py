"""X, Reddit, LinkedIn and Google adapters.

Status per platform (see docs/ACCOUNTS_SETUP.md):
- X research: works with X_BEARER_TOKEN (pay-per-use billing). Posting to X: not built yet.
- Reddit research: works with approved Reddit API credentials. Commercial use needs Reddit's
  written approval and a contract before switching this on.
- LinkedIn posting: needs LinkedIn Community Management API approval; not built yet.
- Google Trends: no general-access API wired; use a licensed data provider and implement here.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from .base import IntegrationNotReady, PublishResult, SocialItem


class XResearchClient:
    platform = "x"

    def __init__(self, bearer: str):
        self.http = httpx.Client(timeout=30, headers={"Authorization": f"Bearer {bearer}"})

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        query = "(" + " OR ".join(f'"{k}"' for k in keywords[:5]) + ") lang:en -is:retweet"
        r = self.http.get("https://api.x.com/2/tweets/search/recent", params={
            "query": query, "max_results": min(max(limit, 10), 100),
            "tweet.fields": "public_metrics,created_at,author_id"})
        r.raise_for_status()
        out = []
        for t in r.json().get("data", []):
            m = t.get("public_metrics", {})
            out.append(SocialItem(
                platform="x", external_id=t["id"], item_type="post", title=t["text"][:200], body_text=t["text"],
                url=f"https://x.com/i/web/status/{t['id']}", author_handle=t.get("author_id"),
                published_at=datetime.fromisoformat(t["created_at"].replace("Z", "+00:00")),
                metrics={"views": m.get("impression_count"), "likes": m.get("like_count"),
                         "comments": m.get("reply_count"), "shares": m.get("retweet_count")}))
        return out[:limit]


class RedditResearchClient:
    platform = "reddit"
    USER_AGENT = "shoonya-social-agent/0.1 (research)"

    def __init__(self, client_id: str, client_secret: str, subreddits: list[str]):
        self.auth = (client_id, client_secret)
        self.subreddits = subreddits
        self.http = httpx.Client(timeout=30, headers={"User-Agent": self.USER_AGENT})

    def _token(self) -> str:
        r = self.http.post("https://www.reddit.com/api/v1/access_token", auth=self.auth,
                           data={"grant_type": "client_credentials"})
        r.raise_for_status()
        return r.json()["access_token"]

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        if not self.subreddits:
            return []
        headers = {"Authorization": f"bearer {self._token()}"}
        out = []
        for sub in self.subreddits:
            r = self.http.get(f"https://oauth.reddit.com/r/{sub}/hot", params={"limit": 25}, headers=headers)
            r.raise_for_status()
            for c in r.json()["data"]["children"]:
                d = c["data"]
                out.append(SocialItem(
                    platform="reddit", external_id=d["id"], item_type="thread", title=d["title"],
                    body_text=(d.get("selftext") or "")[:2000], url=f"https://www.reddit.com{d['permalink']}",
                    author_handle=None,  # usernames are not stored
                    published_at=datetime.fromtimestamp(d["created_utc"], tz=timezone.utc),
                    metrics={"upvotes": d.get("ups"), "comments": d.get("num_comments")}))
        return out[:limit]


class GoogleTrendsSource:
    platform = "google"

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        raise IntegrationNotReady("Google Trends: choose a licensed search-trends data provider and implement here")


class NotReadyPublisher:
    def __init__(self, platform: str, reason: str):
        self.platform, self.reason = platform, reason

    def publish(self, **_) -> PublishResult:
        raise IntegrationNotReady(f"{self.platform}: {self.reason}")

    def fetch_metrics(self, external_id: str) -> dict:
        raise IntegrationNotReady(f"{self.platform}: {self.reason}")
