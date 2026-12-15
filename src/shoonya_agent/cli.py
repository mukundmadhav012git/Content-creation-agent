"""Command line entry points. The ECS scheduled tasks run these commands.

  shoonya-agent research       Researcher + Competitor cycle
  shoonya-agent plan           Orchestrator picks today's topics and starts content jobs
  shoonya-agent publish-due    Auto Uploader
  shoonya-agent analytics      Analytics Loop
  shoonya-agent decide ID approve|reject   Record a reviewer decision
  shoonya-agent serve          HTTP API (reviewers, Slack callbacks)
  shoonya-agent scheduler      Runs all cycles on a timer (single machine)
  shoonya-agent demo           Full end-to-end run in mock mode
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime, timedelta, timezone


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def demo() -> None:
    from sqlalchemy import select

    from .db import session_scope
    from .models import ContentJob, PublishedContent, Topic
    from .pipeline import Pipeline

    p = Pipeline()
    print("\n1) Research + competitor cycle")
    _print(p.research_cycle())
    with session_scope() as s:
        tops = s.scalars(select(Topic).order_by(Topic.score_total.desc())).all()
        print("\nRanked topics:")
        for t in tops:
            print(f"  [{t.status:9}] {t.score_total:6.3f}  {t.pillar:15} {t.title}")
    print("\n2) Orchestrator plans the day (1 job for the demo)")
    jobs = p.plan_and_start(limit=1)
    if not jobs:
        print("No topic selected.")
        return
    job_id = jobs[0]
    with session_scope() as s:
        j = s.get(ContentJob, job_id)
        print(f"  job {job_id}: {j.status}\n  hook: {j.script['hook']}\n  video: {j.final_video_path}")
    print("\n3) Reviewer rejects: 'Make the hook shorter'")
    print("  status:", p.decide(job_id, "reject", "script", "Make the hook shorter", "demo-reviewer"))
    print("\n4) Reviewer approves the revision")
    print("  status:", p.decide(job_id, "approve", reviewer="demo-reviewer"))
    print("\n5) Auto Uploader runs (clock moved forward past the scheduled slot)")
    _print(p.publish_due(now=datetime.now(timezone.utc) + timedelta(days=15)))
    print("\n6) Analytics Loop runs two days later")
    _print(p.analytics_cycle(now=datetime.now(timezone.utc) + timedelta(days=17)))
    with session_scope() as s:
        for row in s.scalars(select(PublishedContent).where(PublishedContent.job_id == job_id)).all():
            print(f"  {row.platform}: {row.status} {row.url}")
        j = s.get(ContentJob, job_id)
        print(f"\nFinal video: {j.final_video_path}\nThumbnail:   {j.thumbnail_path}\nJob status:  {j.status}")


def scheduler() -> None:
    """Single-machine scheduler (docker-compose / one VM). On AWS, EventBridge Scheduler runs these instead."""
    from .pipeline import Pipeline
    from .scheduler import run_scheduler

    p = Pipeline()
    try:
        run_scheduler(p)
    finally:
        p.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="shoonya-agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    sub.add_parser("research")
    pl = sub.add_parser("plan")
    pl.add_argument("--limit", type=int, default=None)
    sub.add_parser("publish-due")
    sub.add_parser("analytics")
    dc = sub.add_parser("decide", help="approve or reject a job waiting for approval")
    dc.add_argument("job_id")
    dc.add_argument("decision", choices=["approve", "reject"])
    dc.add_argument("--category", choices=["script", "video", "compliance", "other"])
    dc.add_argument("--feedback")
    dc.add_argument("--reviewer", default="cli")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    sub.add_parser("demo")
    sub.add_parser("scheduler")
    args = ap.parse_args()

    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("shoonya_agent.api:app", host=args.host, port=args.port)
        return
    if args.cmd == "demo":
        demo()
        return
    if args.cmd == "scheduler":
        scheduler()
        return
    if args.cmd == "init-db":
        from .db import init_db

        init_db()
        print("database ready")
        return
    from .pipeline import Pipeline

    p = Pipeline()
    try:
        if args.cmd == "research":
            _print(p.research_cycle())
        elif args.cmd == "plan":
            _print({"started_jobs": p.plan_and_start(args.limit)})
        elif args.cmd == "publish-due":
            _print(p.publish_due())
        elif args.cmd == "analytics":
            _print(p.analytics_cycle())
        elif args.cmd == "decide":
            _print({"job_id": args.job_id, "status": p.decide(args.job_id, args.decision, args.category,
                                                              args.feedback, args.reviewer)})
    finally:
        p.close()


if __name__ == "__main__":
    main()
