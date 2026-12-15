"""Approval notifications: Slack interactive messages in production, a log-only notifier locally."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time

import httpx

log = logging.getLogger(__name__)

REJECT_CATEGORIES = {"reject_script": "script", "reject_video": "video", "reject_compliance": "compliance"}


class SlackNotifier:
    def __init__(self, bot_token: str, channel: str):
        self.channel = channel
        self.http = httpx.Client(timeout=30, headers={"Authorization": f"Bearer {bot_token}"})

    def _post(self, payload: dict) -> None:
        r = self.http.post("https://slack.com/api/chat.postMessage", json={"channel": self.channel, **payload})
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"Slack error: {body.get('error')}")

    def notify(self, text: str) -> None:
        self._post({"text": text})

    def request_approval(self, *, job_id: str, title: str, hook: str, script_text: str, caption: str,
                         video_url: str, thumbnail_url: str, compliance_notes: list[str]) -> None:
        notes = "\n".join(f"• {n}" for n in compliance_notes) or "No issues found"

        def button(text: str, action: str, style: str | None = None) -> dict:
            b = {"type": "button", "text": {"type": "plain_text", "text": text}, "action_id": action,
                 "value": job_id}
            if style:
                b["style"] = style
            return b

        self._post({
            "text": f"Approval needed: {title}",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"Approval needed: {title[:140]}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Hook:* {hook}\n*Video:* <{video_url}|watch>  |  <{thumbnail_url}|thumbnail>"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Script*\n{script_text[:2500]}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Caption*\n{caption[:1500]}"}},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*Compliance check:* {notes}"}]},
                {"type": "actions", "elements": [
                    button("Approve", "approve", "primary"),
                    button("Fix script", "reject_script"),
                    button("Fix video", "reject_video"),
                    button("Compliance issue", "reject_compliance", "danger"),
                ]},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Job `{job_id}`. Detailed feedback: reply via the API or reviewer dashboard."}]},
            ],
        })


class LogNotifier:
    """Local development: approvals are given through the API (POST /content-jobs/{id}/decision)."""

    def notify(self, text: str) -> None:
        log.info("[notify] %s", text)

    def request_approval(self, *, job_id: str, title: str, **_) -> None:
        log.info("[approval] job %s ready for review: %s. POST /content-jobs/%s/decision", job_id, title, job_id)


def verify_slack_signature(signing_secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    if not timestamp or abs(time.time() - int(timestamp)) > 300:
        return False
    base = f"v0:{timestamp}:{body.decode()}".encode()
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")
