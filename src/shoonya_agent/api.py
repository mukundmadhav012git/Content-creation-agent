"""HTTP API: reviewers' decisions, Slack callbacks, manual triggers and status for the marketing team."""

from __future__ import annotations

import hmac

import json
import logging
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi import Cookie, Query
from pydantic import BaseModel

from .settings import get_settings
from sqlalchemy import select

from .db import session_scope
from .integrations.slack import REJECT_CATEGORIES, verify_slack_signature
from .models import AgentRun, Approval, ContentJob, PublishedContent, RawItem, Topic, Trend, Video
from .pipeline import Pipeline

log = logging.getLogger(__name__)

# The dashboard is shared as a link, so the access key travels in the query string and uvicorn
# writes every request line to the log, where Render keeps it and anyone who can open the Render
# dashboard can read it. On 24 Dec the key appeared in the logs dozens of times. The link has to
# keep working for the people it was shared with, so the key is removed from what gets written
# rather than from the URL.
_KEY_IN_QUERY = re.compile(r"((?:[?&])key=)[^&\s\"']+", re.I)


class _RedactAccessKey(logging.Filter):
    """Replace the value of any key= query parameter before a record reaches a handler."""

    def filter(self, record: logging.LogRecord) -> bool:      # noqa: A003 - logging's own name
        if isinstance(record.args, tuple):
            record.args = tuple(
                _KEY_IN_QUERY.sub(r"\1REDACTED", a) if isinstance(a, str) else a
                for a in record.args)
        if isinstance(record.msg, str) and "key=" in record.msg:
            record.msg = _KEY_IN_QUERY.sub(r"\1REDACTED", record.msg)
        return True


def hide_access_key_in_logs() -> None:
    """Attach the filter wherever a request line can be written. Safe to call more than once."""
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn", "httpx", ""):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactAccessKey) for f in logger.filters):
            logger.addFilter(_RedactAccessKey())
        for handler in logger.handlers:
            if not any(isinstance(f, _RedactAccessKey) for f in handler.filters):
                handler.addFilter(_RedactAccessKey())



class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    category: Literal["script", "video", "compliance", "other"] | None = None
    feedback: str | None = None
    reviewer: str | None = None


class StartJob(BaseModel):
    topic_id: int


DASHBOARD = Path(__file__).with_name("dashboard.html")


def create_app(pipeline: Pipeline | None = None) -> FastAPI:
    hide_access_key_in_logs()
    state: dict = {"pipeline": pipeline}
    build_lock = threading.Lock()

    def pipe() -> Pipeline:
        """One pipeline, built once, even when several threads ask at the same moment.

        The warm-up thread and the first request can arrive together, and two Pipelines mean two
        concurrent CREATE TABLE runs. SQLite tolerates that; Postgres raises a duplicate-key
        error from its catalogue and the request fails.
        """
        if state["pipeline"] is None:
            with build_lock:
                if state["pipeline"] is None:          # another thread may have won the race
                    state["pipeline"] = Pipeline()
        return state["pipeline"]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = threading.Event()

        def warm() -> None:
            """Build the pipeline off the request path.

            Until v1.4 the first request paid only for local work. It now opens two connections
            to a network database and runs the checkpointer's DDL, and the request that pays for
            it is whichever one wakes a sleeping instance - a health check, or a stakeholder
            opening the dashboard. Doing it here means the port is already bound and /ping already
            answers while this happens, and a database that is slow or briefly unreachable costs
            a warning instead of the whole service.
            """
            try:
                pipe()
                log.info("pipeline ready")
            except Exception:
                log.exception("pipeline could not be built at startup; it will be retried on first use")

        threading.Thread(target=warm, daemon=True, name="warm").start()

        if get_settings().run_scheduler:
            from .scheduler import run_scheduler

            threading.Thread(target=run_scheduler, args=(pipe(), stop), daemon=True, name="scheduler").start()
            log.info("scheduler running inside the API process")
        yield
        stop.set()
        built = state.get("pipeline")
        if built is not None:                 # give the database its connections back
            try:
                built.close()
            except Exception:
                log.exception("pipeline did not close cleanly")

    app = FastAPI(title="Shoonya Social Media Agent", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        """A bug in one endpoint must not reach the viewer as a blank page or a stack trace. The
        traceback goes to the logs; the viewer gets a sentence the dashboard can show."""
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={
            "detail": "The server hit an error on that one. Nothing was lost - try again.",
            "where": request.url.path})

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/dashboard")

    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        return HTMLResponse(DASHBOARD.read_text(encoding="utf-8"))

    def norm(v: str | None) -> str:
        """Tolerates copy-paste differences: spaces, quotes, a missing trailing '=', '+' read as a space."""
        return (v or "").strip().strip("'\"").replace(" ", "+").rstrip("=")

    def key_ok(given: str | None) -> bool:
        key = norm(pipe().settings.api_key)
        return bool(key) and hmac.compare_digest(norm(given).encode(), key.encode())

    def auth(x_api_key: str | None = Header(default=None), sa_access: str | None = Cookie(default=None),
             key: str | None = Query(default=None)) -> None:
        """Three ways in, so one blocked browser feature cannot lock a viewer out: the header the
        dashboard sends, the cookie the access link sets, and the key on the link itself."""
        settings = pipe().settings
        api_key = settings.api_key
        if not api_key and settings.env != "local":
            raise HTTPException(status_code=503, detail="API_KEY must be set outside local")
        if api_key and not (key_ok(x_api_key) or key_ok(sa_access) or key_ok(key)):
            raise HTTPException(status_code=401, detail="Open the dashboard with your access link")

    def budget() -> None:
        """Stops model-spending actions once today's token budget is used up."""
        from .insights import overview

        with session_scope() as s:
            o = overview(s, pipe().settings.daily_token_budget)
        if o["tokens_today"] >= o["daily_budget"]:
            raise HTTPException(429, f"Today's AI budget is used up ({o['tokens_today']:,} tokens). It resets at midnight UTC.")

    @app.get("/access", include_in_schema=False)
    def access(key: str = Query(...)):
        """The shareable link. It serves the dashboard at this URL rather than redirecting to a bare
        /dashboard, so whatever is in the address bar is a link that works for the next person."""
        if not key_ok(key):
            raise HTTPException(401, "This access link is not valid. Check that the key matches API_KEY in Render.")
        resp = HTMLResponse(DASHBOARD.read_text(encoding="utf-8"))
        resp.set_cookie("sa_access", key, max_age=60 * 60 * 24 * 30, httponly=True,
                        secure=True, samesite="lax")
        return resp

    @app.get("/ping", include_in_schema=False)
    def ping():
        """Cheapest possible answer: no key, no database, no model. This is what the keep-awake
        schedule calls, so a stakeholder opening the link rarely meets a sleeping instance."""
        return {"ok": True}

    @app.get("/share-link", dependencies=[Depends(auth)], include_in_schema=False)
    def share_link(request: Request):
        """A viewer who got in by the cookie has no key in the page, so the browser cannot build a
        link to pass on. Anyone already through the door can ask the server for one."""
        base = str(request.base_url).rstrip("/")
        return {"url": f"{base}/access?key={get_settings().api_key}"}

    @app.get("/health")
    def health():
        p = pipe()
        return {"status": "ok", "llm": "live" if p.llm.live else "mock",
                "research_sources": [type(x).__name__ for x in p.research_sources],
                "publishers": {k: type(v).__name__ for k, v in p.publishers.items()},
                "avatar": p.avatar.name, "approval": type(p.notifier).__name__}

    # ---- cycles (also run by the scheduler) -------------------------------------
    @app.post("/cycles/research", dependencies=[Depends(auth), Depends(budget)])
    def research_cycle():
        return pipe().research_cycle()

    @app.post("/cycles/plan", dependencies=[Depends(auth), Depends(budget)])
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

    @app.get("/overview", dependencies=[Depends(auth)])
    def overview_view():
        from .insights import connections, overview

        p = pipe()
        with session_scope() as s:
            return overview(s, p.settings.daily_token_budget, connections(p.research_sources, p.competitor_sources))

    @app.get("/today", dependencies=[Depends(auth)])
    def today():
        from .insights import today_view

        p = pipe()
        with session_scope() as s:
            return today_view(s, p.calendar.session().as_dict())

    @app.get("/sources", dependencies=[Depends(auth)])
    def sources():
        from .insights import source_status

        p = pipe()
        with session_scope() as s:
            return {"session": p.calendar.session().as_dict(), "providers": p.llm.usage(),
                    "feeds": source_status(s)}

    @app.post("/sources/test", dependencies=[Depends(auth)])
    def test_sources():
        """Probe every feed from this server. No model calls, so it is free to run."""
        from .integrations.feeds import probe

        p = pipe()
        results = probe(p.settings, p.brand)
        with session_scope() as s:
            from .agents.research import record_health

            for r in results:
                record_health(s, r["name"], r["platform"], r["ok"], r["items"], r["error"], r["status"])
        return {"checked": len(results), "working": sum(1 for r in results if r["ok"]), "results": results}

    @app.get("/questions", dependencies=[Depends(auth)])
    def audience_questions(limit: int = 40):
        from .insights import question_view

        with session_scope() as s:
            return question_view(s, limit)

    @app.post("/content-jobs/{job_id}/revalidate", dependencies=[Depends(auth)])
    def revalidate(job_id: str):
        return pipe().revalidate(job_id)

    @app.get("/research", dependencies=[Depends(auth)])
    def research_view(limit: int = 12):
        from .insights import research_view as rv

        with session_scope() as s:
            return rv(s, limit)

    @app.get("/competitors", dependencies=[Depends(auth)])
    def competitors_view(limit: int = 18):
        from .insights import competitor_view

        names = {c.handle: c.name for c in pipe().brand.competitors}
        with session_scope() as s:
            return competitor_view(s, limit, names)

    @app.get("/evidence/{item_id}", dependencies=[Depends(auth)])
    def evidence_view(item_id: int):
        from .insights import evidence

        with session_scope() as s:
            e = evidence(s, item_id)
        if e is None:
            raise HTTPException(404, "record not found")
        return e

    @app.post("/topics/{topic_id}/script", dependencies=[Depends(auth), Depends(budget)])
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

    @app.post("/content-jobs", dependencies=[Depends(auth), Depends(budget)])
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
                    "history": j.history, "freshness": j.freshness, "revalidation": j.revalidation,
                    "valid_until": j.valid_until,
                    "approvals": [{"decision": a.decision, "category": a.category, "feedback": a.feedback,
                                   "reviewer": a.reviewer, "at": a.created_at} for a in approvals],
                    "posts": [{"platform": p.platform, "status": p.status, "scheduled_for": p.scheduled_for,
                               "url": p.url, "error": p.error} for p in posts]}

    @app.post("/content-jobs/{job_id}/decision", dependencies=[Depends(auth), Depends(budget)])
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
