"""Meta Graph API: Instagram (research, competitors, Reels publishing, insights) and Facebook Page Reels.

Needs a Meta developer app that has passed App Review for content publishing,
an Instagram professional account linked to a Facebook Page, and a long-lived
access token (META_ACCESS_TOKEN). Instagram publishing fetches the video from a
public URL, so S3_BUCKET must be configured in live mode.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import httpx

from .base import IntegrationNotReady, PublishResult, SocialItem

GRAPH = os.environ.get("META_GRAPH_URL", "https://graph.facebook.com/v25.0")


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    return datetime.strptime(v, "%Y-%m-%dT%H:%M:%S%z")


class _Graph:
    def __init__(self, token: str):
        self.token = token
        self.http = httpx.Client(timeout=60)

    def get(self, path: str, **params) -> dict:
        r = self.http.get(f"{GRAPH}/{path}", params={**params, "access_token": self.token})
        r.raise_for_status()
        return r.json()

    def post(self, path: str, **data) -> dict:
        r = self.http.post(f"{GRAPH}/{path}", data={**data, "access_token": self.token})
        r.raise_for_status()
        return r.json()


_MEDIA_FIELDS = "id,caption,like_count,comments_count,permalink,timestamp,media_product_type"


def _item(m: dict, handle: str | None, followers: int | None = None) -> SocialItem:
    caption = m.get("caption") or ""
    return SocialItem(
        platform="instagram", external_id=m["id"], item_type="reel" if m.get("media_product_type") == "REELS" else "post",
        title=caption.split("\n")[0][:200], body_text=caption, url=m.get("permalink"), author_handle=handle,
        published_at=_ts(m.get("timestamp")),
        metrics={"views": None, "likes": m.get("like_count"), "comments": m.get("comments_count")},
        followers=followers,
    )


class InstagramClient:
    """Research via hashtag top media; competitors via Business Discovery (public business/creator accounts).
    The official API does not return view counts for other accounts' reels, so viral scoring falls back
    to engagement for Instagram competitors."""

    platform = "instagram"

    def __init__(self, token: str, ig_user_id: str):
        self.g, self.ig = _Graph(token), ig_user_id

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        out: list[SocialItem] = []
        for kw in keywords[:3]:  # Meta limits unique hashtag queries per 7 days
            tag = kw.replace(" ", "").replace("&", "").lower()
            found = self.g.get("ig_hashtag_search", user_id=self.ig, q=tag).get("data", [])
            if not found:
                continue
            media = self.g.get(f"{found[0]['id']}/top_media", user_id=self.ig, fields=_MEDIA_FIELDS, limit=10)
            out += [_item(m, None) for m in media.get("data", [])]
        return out[:limit]

    def fetch_recent(self, handle: str, hours: int = 72, limit: int = 20) -> list[SocialItem]:
        fields = f"business_discovery.username({handle}){{followers_count,media.limit({limit}){{{_MEDIA_FIELDS}}}}}"
        bd = self.g.get(self.ig, fields=fields).get("business_discovery", {})
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        items = [_item(m, handle, bd.get("followers_count")) for m in bd.get("media", {}).get("data", [])]
        return [i for i in items if i.published_at and i.published_at >= cutoff]


class InstagramPublisher:
    platform = "instagram"

    def __init__(self, token: str, ig_user_id: str, poll_seconds: int = 10, max_polls: int = 60):
        self.g, self.ig = _Graph(token), ig_user_id
        self.poll_seconds, self.max_polls = poll_seconds, max_polls

    def publish(self, *, video_path: str, video_url: str | None, caption: str, title: str,
                thumbnail_path: str | None) -> PublishResult:
        if not video_url or video_url.startswith("http://localhost"):
            raise IntegrationNotReady("Instagram needs a public video URL: configure S3_BUCKET for live publishing")
        container = self.g.post(f"{self.ig}/media", media_type="REELS", video_url=video_url,
                                caption=caption[:2200], share_to_feed="true")["id"]
        for _ in range(self.max_polls):
            status = self.g.get(container, fields="status_code").get("status_code")
            if status == "FINISHED":
                break
            if status in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram container {container} status {status}")
            time.sleep(self.poll_seconds)
        else:
            raise TimeoutError(f"Instagram container {container} not ready")
        media_id = self.g.post(f"{self.ig}/media_publish", creation_id=container)["id"]
        link = self.g.get(media_id, fields="permalink").get("permalink")
        return PublishResult(platform="instagram", external_id=media_id, url=link)

    def fetch_metrics(self, external_id: str) -> dict:
        data = self.g.get(f"{external_id}/insights", metric="views,reach,likes,comments,shares,saved").get("data", [])
        return {d["name"]: (d.get("values") or [{}])[0].get("value", d.get("total_value", {}).get("value"))
                for d in data}


class FacebookReelsPublisher:
    """Facebook Page Reels. META_ACCESS_TOKEN must be a Page access token for FACEBOOK_PAGE_ID."""

    platform = "facebook"

    def __init__(self, token: str, page_id: str):
        self.g, self.page = _Graph(token), page_id

    def publish(self, *, video_path: str, video_url: str | None, caption: str, title: str,
                thumbnail_path: str | None) -> PublishResult:
        start = self.g.post(f"{self.page}/video_reels", upload_phase="start")
        video_id, upload_url = start["video_id"], start["upload_url"]
        size = os.path.getsize(video_path)
        with open(video_path, "rb") as fh:
            r = self.g.http.post(upload_url, content=fh.read(), headers={
                "Authorization": f"OAuth {self.g.token}", "offset": "0", "file_size": str(size)})
        r.raise_for_status()
        self.g.post(f"{self.page}/video_reels", upload_phase="finish", video_id=video_id,
                    video_state="PUBLISHED", description=caption[:2200])
        return PublishResult(platform="facebook", external_id=video_id, url=f"https://www.facebook.com/reel/{video_id}")

    def fetch_metrics(self, external_id: str) -> dict:
        d = self.g.get(external_id, fields="likes.summary(true).limit(0),comments.summary(true).limit(0)")
        return {"likes": d.get("likes", {}).get("summary", {}).get("total_count"),
                "comments": d.get("comments", {}).get("summary", {}).get("total_count")}
