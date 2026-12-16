"""Group 6: Approval Taker agents (approval, feedback, scheduling, uploading).

Approval Desk   -> request_approval()   (Slack card or log; nothing publishes without a human approval)
Feedback Fixer  -> plan_revision()      (turns reviewer notes into an instruction and a route)
Scheduler       -> schedule()           (posting windows, daily caps, blackout dates)
Auto Uploader   -> publish_due()        (publishes due posts, retries failures)
Analytics Loop  -> see analytics.py
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..brand import Brand
from ..integrations.base import ApprovalNotifier, IntegrationNotReady, Publisher
from ..llm import LLM
from ..models import ContentJob, PublishedContent, Topic

log = logging.getLogger(__name__)

MAX_REVISIONS = 3
MAX_PUBLISH_ATTEMPTS = 3


def request_approval(notifier: ApprovalNotifier, storage, job: ContentJob, compliance_notes: list[str]) -> dict:
    video_key = storage.save(job.final_video_path, f"jobs/{job.id}/final.mp4")
    thumb_key = storage.save(job.thumbnail_path, f"jobs/{job.id}/thumbnail.jpg")
    urls = {"video_url": storage.url(video_key), "thumbnail_url": storage.url(thumb_key)}
    script = job.script or {}
    notifier.request_approval(
        job_id=job.id, title=script.get("title", ""), hook=script.get("hook", ""),
        script_text="\n".join(f"[{s['label']}] {s['voiceover']}" for s in script.get("sections", [])),
        caption=job.caption or "", compliance_notes=compliance_notes, **urls)
    return urls


def plan_revision(llm: LLM, brand: Brand, decision: dict, revisions: int) -> dict:
    """Returns {route: script|video|stop, instruction}."""
    if revisions >= MAX_REVISIONS:
        return {"route": "stop", "instruction": f"stopped after {revisions} revisions"}
    category = (decision.get("category") or "").lower()
    feedback = decision.get("feedback") or ""
    if category == "video":
        return {"route": "video", "instruction": feedback or "Re-render the video"}
    if category == "compliance":
        return {"route": "script", "instruction": f"Fix the compliance problem the reviewer raised: {feedback}"}
    if category == "script" or not feedback:
        return {"route": "script", "instruction": feedback or "Rewrite the script with a stronger, shorter hook"}

    def mock():
        return {"route": "script", "instruction": feedback}

    prompt = ("A reviewer rejected a short video with this note. Decide whether the script must change (route 'script') "
              "or only the visuals (route 'video'), and rewrite the note as a precise instruction. "
              f"Return JSON {{route, instruction}}.\nNote: {feedback}")
    res = llm.json(agent="feedback_fixer", system=brand.system_context(), prompt=prompt, mock=mock)
    return res if res.get("route") in ("script", "video") else {"route": "script", "instruction": feedback}


def _blackouts(brand: Brand) -> set[date]:
    return {date.fromisoformat(str(d)) for d in brand.posting.get("blackout_dates", [])}


def schedule(s: Session, brand: Brand, platforms: list[str], now: datetime | None = None,
             days_ahead: int = 14) -> dict[str, datetime]:
    """Next free slot per platform inside its posting windows, under its daily cap, outside blackout dates."""
    tz = ZoneInfo(brand.posting.get("timezone", "Asia/Kolkata"))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    cfg = brand.platform_posting()
    blackout = _blackouts(brand)
    out = {}
    for p in platforms:
        pc = cfg.get(p)
        if not pc:
            continue
        taken = s.scalars(select(PublishedContent.scheduled_for).where(
            PublishedContent.platform == p, PublishedContent.status != "failed",
            PublishedContent.scheduled_for >= now.astimezone(timezone.utc) - timedelta(days=1))).all()
        taken_local = [t.astimezone(tz) for t in taken]
        for offset in range(days_ahead):
            day = (now + timedelta(days=offset)).date()
            if day in blackout:
                continue
            if sum(1 for t in taken_local if t.date() == day) >= pc.max_per_day:
                continue
            slot = None
            for w in sorted(pc.windows):
                hh, mm = map(int, w.split(":"))
                cand = datetime.combine(day, time(hh, mm), tz)
                if cand > now and all(abs((cand - t).total_seconds()) > 60 for t in taken_local):
                    slot = cand
                    break
            if slot:
                out[p] = slot.astimezone(timezone.utc)
                break
    return out


def create_schedule(s: Session, brand: Brand, job: ContentJob, platforms: list[str],
                    now: datetime | None = None) -> list[PublishedContent]:
    """Idempotent: a job that is approved twice keeps the slots it already holds.

    Re-approval happens for real -- a reviewer accepts a staleness warning, or an
    operator retries -- and booking a second set of slots would post the same video twice.
    """
    existing = s.scalars(select(PublishedContent).where(PublishedContent.job_id == job.id,
                                                        PublishedContent.status != "failed")).all()
    if existing:
        log.info("job %s already has %d scheduled slots; not booking more", job.id, len(existing))
        return list(existing)
    rows = []
    for platform, when in schedule(s, brand, platforms, now).items():
        row = PublishedContent(job_id=job.id, topic_id=job.topic_id, hook_id=job.hook_id,
                               platform=platform, scheduled_for=when, status="scheduled")
        s.add(row)
        rows.append(row)
    return rows


def publish_due(s: Session, publishers: dict[str, Publisher], storage, now: datetime | None = None,
                hold: set[str] | None = None) -> dict:
    """`hold` carries job ids that failed re-validation; their slots wait for a human."""
    now = now or datetime.now(timezone.utc)
    due = [r for r in s.scalars(select(PublishedContent).where(PublishedContent.status == "scheduled",
                                                               PublishedContent.scheduled_for <= now)).all()
           if r.job_id not in (hold or set())]
    result = {"published": 0, "failed": 0}
    for row in due:
        pub = publishers.get(row.platform)
        job = s.get(ContentJob, row.job_id)
        if pub is None or job is None:
            continue
        row.attempts += 1
        try:
            key = f"jobs/{job.id}/final.mp4"
            res = pub.publish(video_path=job.final_video_path, video_url=storage.url(key), caption=job.caption or "",
                              title=(job.script or {}).get("title", ""), thumbnail_path=job.thumbnail_path)
            row.status, row.external_id, row.url, row.published_at, row.error = \
                "published", res.external_id, res.url, now, None
            result["published"] += 1
        except IntegrationNotReady as exc:
            row.status, row.error = "failed", str(exc)
            result["failed"] += 1
        except Exception as exc:  # noqa: BLE001
            log.exception("publishing %s to %s failed", row.job_id, row.platform)
            row.error = f"{type(exc).__name__}: {exc}"
            if row.attempts >= MAX_PUBLISH_ATTEMPTS:
                row.status = "failed"
                result["failed"] += 1
    for job_id in {r.job_id for r in due}:
        rows = s.scalars(select(PublishedContent).where(PublishedContent.job_id == job_id)).all()
        job = s.get(ContentJob, job_id)
        if job and rows and all(r.status in ("published", "failed") for r in rows):
            ok = any(r.status == "published" for r in rows)
            job.status = "published" if ok else "failed"
            topic = s.get(Topic, job.topic_id)
            if topic and ok:
                topic.status = "published"
    return result
