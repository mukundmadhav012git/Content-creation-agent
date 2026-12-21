"""The orchestration layer: wires every agent group together.

Three scheduled cycles + one content graph per topic:

  research_cycle()   Researcher + Competitor groups -> ranked topics           (every 2h)
  plan_and_start()   Orchestrator picks today's topics -> starts content jobs   (daily)
  content graph      Script -> Compliance -> Video -> Edit -> [human approval] -> Schedule
                     (LangGraph; pauses at approval and resumes when a reviewer decides)
  publish_due()      Auto Uploader publishes scheduled posts                    (every 15 min)
  analytics_cycle()  Analytics Loop -> hook scores + ranking weights            (hourly)
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from . import integrations
from .agents import analytics, approval, competitor, orchestrator, questions, research, script, video
from .brand import Brand, get_brand
from .db import init_db, session_scope, track_run
from . import freshness
from .llm import LLM
from .models import Approval, ContentJob, Hook, PublishedContent, RawItem, Topic, Video
from .settings import Settings, get_settings

log = logging.getLogger(__name__)

MAX_COMPLIANCE_RETRIES = 2


class JobState(TypedDict, total=False):
    job_id: str
    topic_id: int
    instruction: str | None
    route: str
    compliance_retries: int
    revisions: int


def _checkpointer(settings: Settings):
    if settings.checkpoint_database_url:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        # Shares a small free database with the application's own pool; see db.get_engine.
        # min_size must be set too: psycopg_pool defaults it to 4 and refuses to start when
        # max_size is below it, which takes the whole service down on boot.
        pool = ConnectionPool(settings.checkpoint_database_url, min_size=1, max_size=3, open=True,
                              kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        saver = PostgresSaver(pool)
        saver.setup()
        return saver, pool
    if settings.env != "local":
        raise RuntimeError("CHECKPOINT_DATABASE_URL is required outside local: paused jobs must survive restarts")
    from langgraph.checkpoint.memory import InMemorySaver

    return InMemorySaver(), None


class Pipeline:
    def __init__(self, settings: Settings | None = None, brand: Brand | None = None):
        self.settings = settings or get_settings()
        self.brand = brand or get_brand()
        init_db()
        self.llm = LLM(self.settings)
        self.calendar = freshness.MarketCalendar(self.settings.market_holidays or self.brand.market_holidays)
        self.research_sources = integrations.research_sources(self.settings, self.brand)
        self.competitor_sources = integrations.competitor_sources(self.settings, self.brand)
        self.publishers = integrations.publishers(self.settings, self.brand)
        self.avatar = integrations.avatar_vendor(self.settings, self.brand)
        self.notifier = integrations.notifier(self.settings)
        self.storage = integrations.storage(self.settings)
        self.media_dir = self.settings.media_dir
        saver, self._pool = _checkpointer(self.settings)
        self.graph = self._build_graph().compile(checkpointer=saver)
        if self._pool is None:
            self._recover_after_restart()

    def _recover_after_restart(self) -> None:
        """Without durable checkpoints (local / free hosting), jobs that were mid-render when the process
        stopped cannot continue. Mark them failed so they don't block the daily budget."""
        with session_scope() as s:
            for job in s.scalars(select(ContentJob).where(
                    ContentJob.status.in_(["created", "scripting", "video", "editing", "revising"]))).all():
                job.status = "failed"
                self._log(job, "process_restarted")

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
        fetcher = getattr(integrations, "_FETCHER", None)
        if fetcher is not None:
            fetcher.close()

    def session_now(self, now: datetime | None = None):
        return self.calendar.session(now)

    # ------------------------------------------------------------------ helpers
    def _tokens(self, record: dict, before: int) -> None:
        record["llm_tokens"] = self.llm.tokens_used - before

    @staticmethod
    def _log(job: ContentJob, event: str, **data) -> None:
        job.history = [*(job.history or []), {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **data}]

    # ------------------------------------------------------------------ scheduled cycles
    def research_cycle(self) -> dict:
        out = {}
        steps = [
            ("researcher.collect", lambda s: research.collect(s, self.research_sources, self.brand)),
            ("competitor.track", lambda s: competitor.track(s, self.competitor_sources, self.brand)),
            ("competitor.virality", lambda s: competitor.score_virality(s)),
            ("competitor.format_decoder", lambda s: competitor.decode_formats(s, self.llm, self.brand)),
            ("researcher.question_miner", lambda s: questions.collect(
                s, self.competitor_sources.get("youtube"), self.brand)
             if self.settings.youtube_comments_enabled else 0),
            ("researcher.trend_analyst", lambda s: research.analyze_trends(
                s, self.llm, self.brand, calendar=self.calendar)),
            ("researcher.topic_ranker", lambda s: research.rank_topics(
                s, self.llm, self.brand, calendar=self.calendar)),
            ("researcher.expiry", lambda s: research.expire_topics(s)),
        ]
        errors = []
        for name, fn in steps:
            try:
                out[name] = self._run_step(name, fn)
            except Exception as exc:  # noqa: BLE001
                # One agent failing is not the whole run failing. The steps that did work keep
                # their results, and the dashboard names what broke instead of showing a dead page.
                log.exception("research step %s failed", name)
                out[name] = 0
                errors.append({"step": name, "error": f"{type(exc).__name__}: {exc}"})
        if errors:
            out["errors"] = errors
        return out

    def _run_step(self, name, fn):
        """Runs one agent, retrying once if SQLite was briefly locked by another request."""
        for attempt in (1, 2):
            before = self.llm.tokens_used
            try:
                with track_run(name) as rec, session_scope() as s:
                    res = fn(s)
                    rec["items_out"] = res if isinstance(res, int) else len(res)
                    self._tokens(rec, before)
                return res
            except OperationalError as exc:
                if attempt == 2 or "locked" not in str(exc).lower():
                    raise
                log.warning("step %s hit a locked database; retrying once", name)
                time.sleep(2)

    def plan_and_start(self, limit: int | None = None) -> list[str]:
        with track_run("orchestrator.plan") as rec, session_scope() as s:
            topic_ids = orchestrator.plan_day(s, self.brand, limit)
            rec["items_out"] = len(topic_ids)
        return [self.start_job(t) for t in topic_ids]

    def publish_due(self, now: datetime | None = None) -> dict:
        """Nothing goes out without being re-checked against the newest research first."""
        now = now or datetime.now(timezone.utc)
        held = []
        with session_scope() as s:
            due = sorted({r.job_id for r in s.scalars(select(PublishedContent).where(
                PublishedContent.status == "scheduled", PublishedContent.scheduled_for <= now)).all()})
        for job_id in due:
            with session_scope() as s:
                job = s.get(ContentJob, job_id)
                if (job.revalidation or {}).get("accepted_at"):
                    continue                       # a reviewer already looked at this and said go
            verdict = self.revalidate(job_id, now)
            if not verdict["ok"]:
                held.append({"job_id": job_id, "issues": verdict.get("issues", [])})
        hold = {h["job_id"] for h in held}
        with track_run("approval.auto_uploader") as rec, session_scope() as s:
            res = approval.publish_due(s, self.publishers, self.storage, now, hold=hold)
            rec["items_out"] = res["published"]
        if held:
            res = {**res, "held_for_reapproval": held}
        return res

    def analytics_cycle(self, now: datetime | None = None) -> dict:
        with track_run("approval.analytics_loop") as rec, session_scope() as s:
            collected = analytics.collect(s, self.publishers, now)
            s.flush()
            summary = analytics.learn(s)
            rec["items_out"] = collected
        return {"collected": collected, **summary}

    # ------------------------------------------------------------------ script preview (no video, no job)
    @staticmethod
    def winning_formats(s, limit: int = 4) -> list[dict]:
        """Formats and hooks that are beating competitors' own averages right now."""
        vids = s.scalars(select(Video).where(Video.is_viral.is_(True)).order_by(Video.viral_score.desc())).all()
        out, seen = [], set()
        for v in vids:
            key = v.format_label or "other"
            if key in seen:
                continue
            seen.add(key)
            out.append({"format": key, "example_hook": v.hook_text, "x_median": round(v.viral_score, 1),
                        "platform": v.platform})
            if len(out) >= limit:
                break
        return out

    def _draft(self, s, topic: Topic, instruction: str | None = None, previous: dict | None = None) -> dict:
        library = s.scalars(select(Hook).order_by(Hook.score.desc()).limit(20)).all()
        hooks = script.score_hooks(self.llm, self.brand, script.generate_hooks(self.llm, self.brand, topic, library),
                                   library)
        draft = script.write_script(self.llm, self.brand, topic, hooks[0], script.style_examples(s, self.brand),
                                    instruction, previous, self.winning_formats(s),
                                    session=self.calendar.session().describe())
        draft["hook_options"] = [{"text": h["text"], "pattern": h.get("pattern"), "score": h["score"]} for h in hooks]
        draft["inputs"] = self._lineage(s, topic, hooks[0], draft)
        draft["compliance"] = script.compliance_check(self.llm, self.brand, draft)
        draft["freshness"] = self._freshness_of(topic, draft)
        return draft

    def _freshness_of(self, topic: Topic, draft: dict, now: datetime | None = None) -> dict:
        """Is this script still true? Checked against the research it was built from, not against a date."""
        spoken = " ".join(sec.get("voiceover", "") for sec in draft.get("sections", []))
        text = f"{draft.get('hook', '')} {spoken} {draft.get('caption', '')}"
        sources = [{"published_at": e.get("published_at"), "title": e.get("title"),
                    "summary": (e.get("metrics") or {}).get("source_name", "")}
                   for e in ((topic.evidence or {}).get("top_items") or [])]
        check = freshness.check_script(script_text=text, sources=sources, at=now,
                                       calendar=self.calendar, category=topic.category)
        out = check.as_dict()
        out["session"] = self.calendar.session(now).as_dict()
        return out

    def revalidate(self, job_id: str, now: datetime | None = None) -> dict:
        """Run before publishing. A script written at 11 AM may be wrong by 2 PM."""
        now = now or datetime.now(timezone.utc)
        with session_scope() as s:
            job = s.get(ContentJob, job_id)
            if job is None:
                raise ValueError("job not found")
            topic = s.get(Topic, job.topic_id)
            check = self._freshness_of(topic, job.script or {}, now) if topic else {}
            previous = (job.freshness or {}).get("severity", "none")
            changed = check.get("severity") != previous
            job.revalidated_at = now
            job.revalidation = {"checked_at": now.isoformat(), "was": previous,
                                "now": check.get("severity"), "issues": check.get("issues", []),
                                "changed": changed}
            if check.get("severity") == "block" and job.status in ("scheduled", "approved", "awaiting_approval"):
                job.status = "needs_reapproval"
                self._log(job, "revalidation_failed", issues=check.get("issues", []))
            return {"job_id": job_id, "ok": check.get("severity") != "block", **job.revalidation}

    def _lineage(self, s, topic: Topic, hook: dict, draft: dict) -> dict:
        """Records which research and competitor signals the script used, so reviewers can trace it."""
        ev = topic.evidence or {}
        formats = self.winning_formats(s)
        comp_patterns = {h.pattern for h in s.scalars(select(Hook).where(Hook.origin == "competitor")).all()}
        match = ev.get("competitor_match")
        fmt = draft.get("format_used")
        fmt_row = next((f for f in formats if f["format"] == fmt), None)
        qs = ev.get("questions") or []
        return {
            "research": {"topic": topic.title, "score_pct": int(round(topic.score_total * 100)), "pillar": topic.pillar,
                         "region": (ev.get("trend") or {}).get("region"), "questions": qs[:2],
                         "keywords": (ev.get("keywords") or [])[:6],
                         "sources": [{"platform": e.get("platform"), "title": e.get("title")} for e in
                                     (ev.get("top_items") or [])[:3]]},
            "competitor": {"winning_formats": formats[:3], "matched_post": match,
                           # What the script writer was actually given, so the panel cannot claim
                           # an influence the prompt never carried.
                           "supplied": "matched_post" if match else ("winning_formats" if formats else "none"),
                           "hook_patterns_seen": sorted(p for p in comp_patterns if p)},
            "mapping": [
                {"part": "Topic and angle", "from": "research",
                 "detail": f"Scored {int(round(topic.score_total * 100))}% in the {topic.pillar} pillar"},
                {"part": "Opening hook", "from": "competitor" if hook.get("pattern") in comp_patterns else "research",
                 "detail": (f"'{hook.get('pattern')}' pattern, which is winning on competitor channels"
                            if hook.get("pattern") in comp_patterns else
                            f"'{hook.get('pattern')}' pattern scored highest for this audience")},
                *([{"part": "Angle", "from": "competitor",
                    "detail": (f"{match['handle']} reached {match['x_median']}x their usual views on this "
                               f"same angle, so it is proven with this audience")}] if match else []),
                {"part": "Main point", "from": "research",
                 "detail": f"Answers the audience question: \"{qs[0]}\"" if qs else "Built from the trend summary"},
                {"part": "Format", "from": "competitor" if fmt_row else "research",
                 "detail": (f"{fmt} is getting {fmt_row['x_median']}× usual views on {fmt_row['platform']}"
                            if fmt_row else f"{fmt} suggested by the topic ranker")},
                {"part": "Proof it can work", "from": "competitor" if match else "research",
                 "detail": (f"Similar post on {match['handle']} got {match['x_median']}× usual views"
                            if match else "Open gap: no competitor has covered this angle yet")},
                {"part": "Rules and disclaimer", "from": "brand",
                 "detail": "Brand voice, banned phrases and SEBI disclaimer from the brand config"},
            ],
        }

    def preview_script(self, topic_id: int, instruction: str | None = None) -> dict:
        """Script agent on demand: research + competitor data -> hooks -> viral script -> compliance. No video."""
        before = self.llm.tokens_used
        with track_run("script.preview", topic_id=topic_id) as rec, session_scope() as s:
            topic = s.get(Topic, topic_id)
            if topic is None:
                raise ValueError("topic not found")
            draft = self._draft(s, topic, instruction, (topic.evidence or {}).get("draft"))
            topic.evidence = {**(topic.evidence or {}), "draft": draft}     # reassign so the JSON change is saved
            rec["items_out"] = 1
            self._tokens(rec, before)
        return draft

    # ------------------------------------------------------------------ content jobs
    def _config(self, job_id: str) -> dict:
        return {"configurable": {"thread_id": job_id}}

    def start_job(self, topic_id: int) -> str:
        with session_scope() as s:
            job = ContentJob(topic_id=topic_id, status="created")
            s.add(job)
            s.flush()
            job_id = job.id
        self.graph.invoke({"job_id": job_id, "topic_id": topic_id, "instruction": None,
                           "compliance_retries": 0, "revisions": 0}, self._config(job_id))
        return job_id

    def decide(self, job_id: str, decision: Literal["approve", "reject"], category: str | None = None,
               feedback: str | None = None, reviewer: str | None = None) -> str:
        cfg = self._config(job_id)
        with session_scope() as s:
            job = s.get(ContentJob, job_id)
            if job is None:
                raise ValueError(f"job {job_id} not found")
            # A job held back by re-validation goes to the reviewer again, with its
            # scheduled slots put back so an approval re-releases them.
            reopened = job.status == "needs_reapproval"
            if reopened:
                job.status = "awaiting_approval"
                self._log(job, "reopened_for_reapproval", reason="research changed since it was written")
            if decision == "approve" and (reopened or (job.revalidation or {}).get("now") == "block"):
                # The reviewer saw the staleness warning and accepted it: recorded, and not re-raised.
                job.revalidation = {**(job.revalidation or {}), "accepted_by": reviewer or "unknown",
                                    "accepted_at": datetime.now(timezone.utc).isoformat()}
        snapshot = self.graph.get_state(cfg)
        if reopened or not snapshot.next:
            # No checkpoint (process restarted without durable checkpoints): rebuild the paused state
            # from the database, since everything before approval is already stored on the job.
            with session_scope() as s:
                job = s.get(ContentJob, job_id)
                if job is None or job.status != "awaiting_approval":
                    raise ValueError(f"job {job_id} is not waiting for approval")
                values = {"job_id": job.id, "topic_id": job.topic_id, "instruction": None,
                          "compliance_retries": 0, "revisions": job.revisions}
            self.graph.update_state(cfg, values, as_node="editing")
            self.graph.invoke(None, cfg)              # runs up to the approval interrupt again
            snapshot = self.graph.get_state(cfg)
        if not snapshot.next or "approval" not in snapshot.next:
            raise ValueError(f"job {job_id} is not waiting for approval")
        self.graph.invoke(Command(resume={"decision": decision, "category": category,
                                          "feedback": feedback, "reviewer": reviewer}), self._config(job_id))
        with session_scope() as s:
            return s.get(ContentJob, job_id).status

    # ------------------------------------------------------------------ graph nodes
    def _build_graph(self) -> StateGraph:
        g = StateGraph(JobState)
        g.add_node("scripting", self._n_scripting)
        g.add_node("compliance", self._n_compliance)
        g.add_node("video", self._n_video)
        g.add_node("editing", self._n_editing)
        g.add_node("approval", self._n_approval)
        g.add_node("schedule", self._n_schedule)
        g.add_node("stop", self._n_stop)
        g.add_edge(START, "scripting")
        g.add_edge("scripting", "compliance")
        g.add_conditional_edges("compliance", lambda st: st["route"], {"video": "video", "script": "scripting", "stop": "stop"})
        g.add_edge("video", "editing")
        g.add_edge("editing", "approval")
        g.add_conditional_edges("approval", lambda st: st["route"],
                                {"publish": "schedule", "script": "scripting", "video": "video", "stop": "stop"})
        g.add_edge("schedule", END)
        g.add_edge("stop", END)
        return g

    def _n_scripting(self, st: JobState) -> dict:
        before = self.llm.tokens_used
        with track_run("script.writer", job_id=st["job_id"]) as rec, session_scope() as s:
            job, topic = s.get(ContentJob, st["job_id"]), s.get(Topic, st["topic_id"])
            job.status = "scripting"
            topic.status = "scripted"
            ready = (topic.evidence or {}).get("draft")
            if ready and not st.get("instruction") and not job.script and ready.get("compliance", {}).get("passed"):
                draft = {k: v for k, v in ready.items() if k != "compliance"}   # reuse the approved preview: no extra cost
            else:
                draft = self._draft(s, topic, st.get("instruction"), job.script or None)
                draft.pop("compliance", None)
            best = (draft.get("hook_options") or [{"text": draft.get("hook", ""), "pattern": None, "score": 0.5}])[0]
            hook_row = Hook(text=best["text"], origin="generated", pattern=best.get("pattern"),
                            pillar=topic.pillar, score=best.get("score", 0.5), times_used=1)
            s.add(hook_row)
            s.flush()
            job.script, job.hook_id = draft, hook_row.id
            check = draft.get("freshness") or self._freshness_of(topic, draft)
            job.freshness = check
            until = check.get("valid_until")
            job.valid_until = datetime.fromisoformat(until) if isinstance(until, str) and until else None
            self._log(job, "script_written", hook=best["text"], instruction=st.get("instruction"),
                      freshness=check.get("severity"))
            rec["items_out"] = 1
            self._tokens(rec, before)
        return {"instruction": None}

    def _n_compliance(self, st: JobState) -> dict:
        before = self.llm.tokens_used
        with track_run("script.compliance_checker", job_id=st["job_id"]) as rec, session_scope() as s:
            job = s.get(ContentJob, st["job_id"])
            draft = dict(job.script)
            result = script.compliance_check(self.llm, self.brand, draft)
            job.script, job.compliance = draft, result     # caption may have been auto-fixed
            self._log(job, "compliance", passed=result["passed"], issues=result["issues"])
            self._tokens(rec, before)
        retries = st.get("compliance_retries", 0) + 1
        fixes = [i["issue"] for i in result["issues"] if i["severity"] == "fix"]
        if result["passed"] and fixes and retries == 1:
            # one automatic polish pass, so reviewers see a cleaner draft
            return {"route": "script", "compliance_retries": retries,
                    "instruction": "Apply these compliance suggestions: " + "; ".join(fixes)}
        if result["passed"]:
            return {"route": "video"}
        if retries > MAX_COMPLIANCE_RETRIES:
            return {"route": "stop", "compliance_retries": retries}
        issues = "; ".join(i["issue"] for i in result["issues"] if i["severity"] == "block")
        return {"route": "script", "compliance_retries": retries,
                "instruction": f"Remove these compliance problems: {issues}"}

    def _n_video(self, st: JobState) -> dict:
        with track_run("video.generator", job_id=st["job_id"]), session_scope() as s:
            job = s.get(ContentJob, st["job_id"])
            job.status = "video"
            res = video.generate(job.id, job.script, self.brand, self.avatar, self.media_dir)
            job.raw_video_path = res["raw_video"]
            self._log(job, "video_generated", vendor=res["vendor"], duration=res["duration"], broll=res["broll"])
        return {}

    def _n_editing(self, st: JobState) -> dict:
        with track_run("video.editor", job_id=st["job_id"]), session_scope() as s:
            job = s.get(ContentJob, st["job_id"])
            job.status = "editing"
            res = video.edit(job.id, job.raw_video_path, job.script, self.brand, self.media_dir)
            job.final_video_path, job.thumbnail_path = res["final_video"], res["thumbnail"]
            sc = job.script
            job.caption = (f"{sc.get('caption', '').rstrip()}\n\n{' '.join(sc.get('hashtags', []))}\n"
                           f"{self.brand.compliance.get('ai_label', 'AI-generated')} video.")
            notes = [i["issue"] for i in (job.compliance or {}).get("issues", [])] + (job.compliance or {}).get("fixed", [])
            urls = approval.request_approval(self.notifier, self.storage, job, notes)
            job.status = "awaiting_approval"
            self._log(job, "sent_for_approval", **urls)
        return {}

    def _n_approval(self, st: JobState) -> dict:
        decision = interrupt({"job_id": st["job_id"], "waiting_for": "human approval"})
        before = self.llm.tokens_used
        with session_scope() as s:
            job = s.get(ContentJob, st["job_id"])
            s.add(Approval(job_id=job.id, decision=decision["decision"], category=decision.get("category"),
                           feedback=decision.get("feedback"), reviewer=decision.get("reviewer")))
            self._log(job, "decision", **decision)
            if decision["decision"] == "approve":
                job.status = "approved"
                return {"route": "publish"}
            revisions = st.get("revisions", 0) + 1
            job.revisions = revisions
            plan = approval.plan_revision(self.llm, self.brand, decision, revisions - 1)
            job.status = "revising" if plan["route"] != "stop" else "rejected"
        with track_run("approval.feedback_fixer", job_id=st["job_id"]) as rec:
            self._tokens(rec, before)
        return {"route": plan["route"], "instruction": plan["instruction"], "revisions": revisions,
                "compliance_retries": 0}

    def _n_schedule(self, st: JobState) -> dict:
        with track_run("approval.scheduler", job_id=st["job_id"]) as rec, session_scope() as s:
            job = s.get(ContentJob, st["job_id"])
            rows = approval.create_schedule(s, self.brand, job, list(self.publishers))
            job.status = "scheduled" if rows else "approved"
            self._log(job, "scheduled", slots={r.platform: r.scheduled_for.isoformat() for r in rows})
            rec["items_out"] = len(rows)
        return {}

    def _n_stop(self, st: JobState) -> dict:
        with session_scope() as s:
            job, topic = s.get(ContentJob, st["job_id"]), s.get(Topic, st["topic_id"])
            if job.status not in ("rejected",):
                job.status = "compliance_failed" if st.get("compliance_retries", 0) > MAX_COMPLIANCE_RETRIES else "rejected"
            topic.status, topic.rejection_reason = "rejected", f"content job ended: {job.status}"
            self._log(job, "stopped", status=job.status)
        self.notifier.notify(f"Content job {st['job_id']} stopped ({job.status}).")
        return {}
