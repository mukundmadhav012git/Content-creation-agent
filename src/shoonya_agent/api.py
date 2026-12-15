"""HTTP API: reviewers' decisions, Slack callbacks, manual triggers and status for the marketing team."""

from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select

from .db import session_scope
from .integrations.slack import REJECT_CATEGORIES, verify_slack_signature
from .models import AgentRun, Approval, ContentJob, PublishedContent, RawItem, Topic, Trend, Video
from .pipeline import Pipeline

log = logging.getLogger(__name__)


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    category: Literal["script", "video", "compliance", "other"] | None = None
    feedback: str | None = None
    reviewer: str | None = None


class StartJob(BaseModel):
    topic_id: int


DASHBOARD = Path(__file__).with_name("dashboard.html")


def create_app(pipeline: Pipeline | None = None) -> FastAPI:
    state: dict = {"pipeline": pipeline}

    def pipe() -> Pipeline:
        if state["pipeline"] is None:
            state["pipeline"] = Pipeline()
        return state["pipeline"]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = threading.Event()
        from .settings import get_settings

        if get_settings().run_scheduler:
            from .scheduler import run_scheduler

            threading.Thread(target=run_scheduler, args=(pipe(), stop), daemon=True, name="scheduler").start()
            log.info("scheduler running inside the API process")
        yield
        stop.set()

    app = FastAPI(title="Shoonya Social Media Agent", version="0.1.0", lifespan=lifespan)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/dashboard")

    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        return HTMLResponse(DASHBOARD.read_text(encoding="utf-8"))

    def auth(x_api_key: str | None = Header(default=None)) -> None:
        settings = pipe().settings
        key = settings.api_key
        if not key and settings.env != "local":
            raise HTTPException(status_code=503, detail="API_KEY must be set outside local")
        if key and x_api_key != key:
            raise HTTPException(status_code=401, detail="invalid API key")

    @app.get("/health")
    def health():
        p = pipe()
        return {"status": "ok", "llm": "live" if p.llm.live else "mock",
                "research_sources": [type(x).__name__ for x in p.research_sources],
                "publishers": {k: type(v).__name__ for k, v in p.publishers.items()},
                "avatar": p.avatar.name, "approval": type(p.notifier).__name__}

    # ---- cycles (also run by the scheduler) -------------------------------------
    @app.post("/cycles/research", dependencies=[Depends(auth)])
    def research_cycle():
        return pipe().research_cycle()

    @app.post("/cycles/plan", dependencies=[Depends(auth)])
    def plan(limit: int | None = None):
        return {"started_jobs": pipe().plan_and_start(limit)}

    @app.post("/cycles/publish-due", dependencies=[Depends(auth)])
    def publish_due():
        return pipe().publish_due()

    @app.post("/cycles/analytics", dependencies=[Depends(auth)])
    def analytics_cycle():
        return pipe().analytics_cycle()

    # ---- topics and jobs ----------------------------------------------------------
    @app.get("/topics", dependencies=[Depends(auth)])
    def topics(status: str = "candidate", limit: int = 50):
        with session_scope() as s:
            rows = s.scalars(select(Topic).where(Topic.status == status)
                             .order_by(Topic.score_total.desc()).limit(limit)).all()
            return [{"id": t.id, "title": t.title, "pillar": t.pillar, "score": t.score_total,
                     "breakdown": t.score_breakdown, "risk": t.compliance_risk, "angle": t.angle} for t in rows]

    @app.get("/research", dependencies=[Depends(auth)])
    def research_view(limit: int = 12):
        """Research agent output: ranked topics with score breakdown, region, platforms and audience questions."""
        with session_scope() as s:
            rows = s.scalars(select(Topic).where(Topic.status.in_(["candidate", "selected", "scripted", "published"]))
                             .order_by(Topic.score_total.desc()).limit(limit)).all()
            out = []
            for t in rows:
                tr = s.get(Trend, t.trend_id) if t.trend_id else None
                out.append({"id": t.id, "title": t.title, "angle": t.angle, "pillar": t.pillar, "status": t.status,
                            "score": round(t.score_total, 3), "breakdown": t.score_breakdown,
                            "format": t.suggested_format, "risk": t.compliance_risk,
                            "region": tr.region if tr else None, "platforms": tr.platforms if tr else [],
                            "trend_status": tr.status if tr else None,
                            "questions": (t.evidence or {}).get("questions", [])[:3],
                            "has_draft": bool((t.evidence or {}).get("draft"))})
            blocked = s.scalars(select(Topic).where(Topic.status == "rejected")).all()
            return {"topics": out, "blocked": [{"title": b.title, "reason": b.rejection_reason} for b in blocked]}

    @app.get("/competitors", dependencies=[Depends(auth)])
    def competitors_view(limit: int = 15):
        """Competitor agent output: best-performing competitor posts and the formats that are winning."""
        with session_scope() as s:
            vids = s.scalars(select(Video).where(Video.owner_type == "competitor")
                             .order_by(Video.viral_score.desc()).limit(limit)).all()
            posts = []
            for v in vids:
                it = s.get(RawItem, v.item_id)
                m = it.metrics or {}
                posts.append({"handle": v.handle, "platform": v.platform, "title": it.title, "url": it.url,
                              "views": v.views, "likes": m.get("likes"), "comments": m.get("comments"),
                              "x_median": round(v.viral_score, 1), "viral": v.is_viral,
                              "format": v.format_label, "hook": v.hook_text})
            return {"posts": posts, "winning_formats": Pipeline.winning_formats(s)}

    @app.post("/topics/{topic_id}/script", dependencies=[Depends(auth)])
    def write_script(topic_id: int, instruction: str | None = None):
        try:
            return pipe().preview_script(topic_id, instruction)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/topics/{topic_id}/script", dependencies=[Depends(auth)])
    def get_script(topic_id: int):
        with session_scope() as s:
            t = s.get(Topic, topic_id)
            if t is None or not (t.evidence or {}).get("draft"):
                raise HTTPException(404, "no draft yet")
            return t.evidence["draft"]

    @app.post("/content-jobs", dependencies=[Depends(auth)])
    def start_job(body: StartJob):
        return {"job_id": pipe().start_job(body.topic_id)}

    @app.get("/content-jobs", dependencies=[Depends(auth)])
    def jobs(status: str | None = None, limit: int = 50):
        with session_scope() as s:
            q = select(ContentJob).order_by(ContentJob.created_at.desc()).limit(limit)
            if status:
                q = q.where(ContentJob.status == status)
            return [{"id": j.id, "topic_id": j.topic_id, "status": j.status, "title": (j.script or {}).get("title"),
                     "revisions": j.revisions, "updated_at": j.updated_at} for j in s.scalars(q).all()]

    @app.get("/content-jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: str):
        with session_scope() as s:
            j = s.get(ContentJob, job_id)
            if j is None:
                raise HTTPException(404, "job not found")
            posts = s.scalars(select(PublishedContent).where(PublishedContent.job_id == job_id)).all()
            approvals = s.scalars(select(Approval).where(Approval.job_id == job_id)).all()
            return {"id": j.id, "status": j.status, "script": j.script, "compliance": j.compliance,
                    "caption": j.caption, "final_video": j.final_video_path, "thumbnail": j.thumbnail_path,
                    "history": j.history,
                    "approvals": [{"decision": a.decision, "category": a.category, "feedback": a.feedback,
                                   "reviewer": a.reviewer, "at": a.created_at} for a in approvals],
                    "posts": [{"platform": p.platform, "status": p.status, "scheduled_for": p.scheduled_for,
                               "url": p.url, "error": p.error} for p in posts]}

    @app.post("/content-jobs/{job_id}/decision", dependencies=[Depends(auth)])
    def decide(job_id: str, body: Decision):
        try:
            status = pipe().decide(job_id, body.decision, body.category, body.feedback, body.reviewer)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"job_id": job_id, "status": status}

    @app.get("/agent-runs", dependencies=[Depends(auth)])
    def runs(limit: int = 50):
        with session_scope() as s:
            rows = s.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)).all()
            return [{"agent": r.agent, "status": r.status, "started": r.started_at, "finished": r.finished_at,
                     "items_out": r.items_out, "llm_tokens": r.llm_tokens, "error": r.error} for r in rows]

    # ---- Slack interactive buttons --------------------------------------------------
    @app.post("/slack/actions")
    async def slack_actions(request: Request, background: BackgroundTasks):
        body = await request.body()
        p = pipe()
        if not p.settings.slack_signing_secret or not verify_slack_signature(
                p.settings.slack_signing_secret, request.headers.get("X-Slack-Request-Timestamp", ""),
                body, request.headers.get("X-Slack-Signature", "")):
            raise HTTPException(401, "bad Slack signature")
        form = await request.form()
        payload = json.loads(form["payload"])
        action = payload["actions"][0]
        job_id, reviewer = action["value"], payload.get("user", {}).get("username")
        if action["action_id"] == "approve":
            background.add_task(p.decide, job_id, "approve", None, None, reviewer)
        else:
            category = REJECT_CATEGORIES.get(action["action_id"], "other")
            background.add_task(p.decide, job_id, "reject", category, f"Rejected in Slack: {category}", reviewer)
        return {"text": f"Recorded by {reviewer}. The agents are on it."}

    # ---- local media preview (production serves media from S3 presigned URLs) --------
    @app.get("/media/{path:path}")
    def media(path: str):
        root = Path(pipe().settings.media_dir).resolve()
        target = (root / path).resolve()
        if root not in target.parents or not target.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(target)

    return app


app = create_app()
