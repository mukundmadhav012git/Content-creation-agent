"""AI Orchestrator: decides what to make today and hands each topic to the content pipeline.

It reads the ranked topic queue, balances the content pillars against their
planned share, respects the daily job limit, and starts one content job per topic.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..brand import Brand
from ..models import ContentJob, Topic
from .research import pillar_gaps


def plan_day(s: Session, brand: Brand, limit: int | None = None) -> list[int]:
    limit = limit if limit is not None else int(brand.scoring.get("daily_content_jobs", 3))
    today = datetime.now(timezone.utc) - timedelta(hours=24)
    started = len(s.scalars(select(ContentJob.id).where(ContentJob.created_at >= today,
                                                       ContentJob.status != "failed")).all())
    budget = max(0, limit - started)
    if budget == 0:
        return []
    fresh = datetime.now(timezone.utc) - timedelta(days=3)
    candidates = s.scalars(select(Topic).where(Topic.status == "candidate", Topic.created_at >= fresh,
                                               Topic.compliance_risk != "blocked")
                           .order_by(Topic.score_total.desc())).all()
    gaps = pillar_gaps(s, brand)
    chosen: list[Topic] = []
    while candidates and len(chosen) < budget:
        # take the best topic from the pillar that is furthest behind its target; break ties by score
        best = max(candidates, key=lambda t: (round(gaps.get(t.pillar, 0.0), 2), t.score_total))
        chosen.append(best)
        candidates.remove(best)
        gaps[best.pillar] = gaps.get(best.pillar, 0.0) * 0.6   # once picked, that pillar's need shrinks
    for t in chosen:
        t.status = "selected"
    return [t.id for t in chosen]
