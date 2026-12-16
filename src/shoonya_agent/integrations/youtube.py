"""YouTube Data API v3: trending research, competitor tracking, Shorts upload and metrics.

Research and competitor tracking need YOUTUBE_API_KEY (Google Cloud project with
YouTube Data API v3 enabled). Uploading needs OAuth for the brand channel
(YOUTUBE_OAUTH_CLIENT_ID / _SECRET / _REFRESH_TOKEN). Watch the daily quota:
search calls and uploads are the expensive operations.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import httpx

from .base import PublishResult, SocialItem

API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _int(v) -> int | None:
    return int(v) if v is not None else None


class YouTubeClient:
    platform = "youtube"

    def __init__(self, api_key: str, research_handles: list[str] | None = None, timeout: float = 30):
        self.key = api_key
        self.research_handles = research_handles or []
        self.http = httpx.Client(timeout=timeout)

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(f"{API}/{path}", params={**params, "key": self.key})
        r.raise_for_status()
        return r.json()

    def _videos(self, ids: list[str]) -> list[SocialItem]:
        if not ids:
            return []
        data = self._get("videos", part="snippet,statistics", id=",".join(ids[:50]))
        channel_ids = list({v["snippet"]["channelId"] for v in data.get("items", [])})
        subs = {}
        if channel_ids:
            ch = self._get("channels", part="statistics", id=",".join(channel_ids))
            subs = {c["id"]: _int(c["statistics"].get("subscriberCount")) for c in ch.get("items", [])}
        out = []
        for v in data.get("items", []):
            sn, st = v["snippet"], v.get("statistics", {})
            out.append(SocialItem(
                platform="youtube", external_id=v["id"], item_type="video", title=sn["title"],
                body_text=sn.get("description", "")[:2000], url=f"https://www.youtube.com/watch?v={v['id']}",
                author_handle=sn.get("channelTitle"), published_at=_ts(sn.get("publishedAt")),
                metrics={"views": _int(st.get("viewCount")), "likes": _int(st.get("likeCount")),
                         "comments": _int(st.get("commentCount")), "via": "youtube_api"},
                followers=subs.get(sn["channelId"]),
            ))
        return out

    # ResearchSource
    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        after = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ids: list[str] = []
        for kw in keywords[:3]:  # each search costs quota; keep it small and rotate keywords per run
            res = self._get("search", part="id", q=kw, type="video", order="viewCount", regionCode="IN",
                            publishedAfter=after, maxResults=10, videoDuration="short")
            ids += [i["id"]["videoId"] for i in res.get("items", []) if i["id"].get("videoId")]
        found = self._videos(list(dict.fromkeys(ids)))[:limit]
        creators = [v for h in self.research_handles for v in self.fetch_recent(h, hours=24 * 10, limit=10)]
        return found + creators

    # CompetitorSource
    def fetch_recent(self, handle: str, hours: int = 72, limit: int = 20) -> list[SocialItem]:
        ch = self._get("channels", part="contentDetails", forHandle=handle)
        if not ch.get("items"):
            return []
        uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        pl = self._get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=limit)
        ids = [i["contentDetails"]["videoId"] for i in pl.get("items", [])]
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(hours, 24 * 30))
        return [v for v in self._videos(ids) if v.published_at and v.published_at >= cutoff]


class YouTubePublisher:
    platform = "youtube"

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, api_key: str | None = None):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.api_key = api_key
        self.http = httpx.Client(timeout=300)

    def _token(self) -> str:
        r = self.http.post("https://oauth2.googleapis.com/token", data={
            "client_id": self.client_id, "client_secret": self.client_secret,
            "refresh_token": self.refresh_token, "grant_type": "refresh_token"})
        r.raise_for_status()
        return r.json()["access_token"]

    def publish(self, *, video_path: str, video_url: str | None, caption: str, title: str,
                thumbnail_path: str | None) -> PublishResult:
        token = self._token()
        meta = {
            "snippet": {"title": f"{title[:90]} #Shorts", "description": caption, "categoryId": "27"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True},  # AI-generated presenter/voice disclosure
        }
        size = os.path.getsize(video_path)
        init = self.http.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"},
                              headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                                       "X-Upload-Content-Length": str(size), "Content-Type": "application/json"},
                              content=json.dumps(meta))
        init.raise_for_status()
        with open(video_path, "rb") as fh:
            up = self.http.put(init.headers["Location"], content=fh.read(),
                               headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"})
        up.raise_for_status()
        vid = up.json()["id"]
        if thumbnail_path:
            with open(thumbnail_path, "rb") as fh:
                self.http.post("https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                               params={"videoId": vid}, headers={"Authorization": f"Bearer {token}"},
                               files={"media": fh})  # needs a verified channel; failure is non-fatal
        return PublishResult(platform="youtube", external_id=vid, url=f"https://www.youtube.com/shorts/{vid}")

    def fetch_metrics(self, external_id: str) -> dict:
        headers, params = {}, {"part": "statistics", "id": external_id}
        if self.api_key:
            params["key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self._token()}"
        r = self.http.get(f"{API}/videos", params=params, headers=headers)
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items:
            return {}
        st = items[0]["statistics"]
        return {"views": _int(st.get("viewCount")), "likes": _int(st.get("likeCount")),
                "comments": _int(st.get("commentCount"))}
