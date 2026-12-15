"""Analytics Loop (Group 6): collects performance and feeds it back into ranking and hook scores."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from statistics import median

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..integrations.base import IntegrationNotReady, Publisher
from ..models import ContentPerformance, Hook, PublishedContent, ScoringWeights, Topic

log = logging.getLogger(__name__)

CHECKPOINTS_H = [1, 24, 72, 168]
MIN_SAMPLES_TO_LEARN = 5
LEARNING_RATE = 0.10
MIN_WEIGHT = 0.05


def collect(s: Session, publishers: dict[str, Publisher], now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    rows = s.scalars(select(PublishedContent).where(PublishedContent.status == "published")).all()
    n = 0
    for row in rows:
        pub = publishers.get(row.platform)
        if pub is None or row.published_at is None:
            continue
        age_h = (now - row.published_at).total_seconds() / 3600
        have = set(s.scalars(select(ContentPerformance.hours_since_post)
                             .where(ContentPerformance.content_id == row.id)).all())
        for cp in CHECKPOINTS_H:
            if age_h >= cp and cp not in have:
                try:
                    metrics = pub.fetch_metrics(row.external_id)
                except IntegrationNotReady:
                    break
                except Exception:  # noqa: BLE001
                    log.exception("metrics for %s on %s failed", row.external_id, row.platform)
                    break
                s.add(ContentPerformance(content_id=row.id, hours_since_post=cp, metrics=metrics, captured_at=now))
                n += 1
                break  # one checkpoint per run is enough; the next run picks up the rest
    return n


def _latest_views(s: Session, content_id: int) -> float | None:
    perf = s.scalars(select(ContentPerformance).where(ContentPerformance.content_id == content_id)
                     .order_by(ContentPerformance.hours_since_post.desc())).first()
    return float((perf.metrics or {}).get("views") or 0) if perf else None


def learn(s: Session) -> dict:
    rows = s.scalars(select(PublishedContent).where(PublishedContent.status == "published")).all()
    data = [(r, v) for r in rows if (v := _latest_views(s, r.id)) is not None]
    if not data:
        return {"samples": 0}
    base = median(v for _r, v in data) or 1.0
    perf = {r.id: v / base for r, v in data}            # 1.0 = typical post

    # Hook scores: exponential moving average toward observed performance
    for r, _v in data:
        if r.hook_id and (hook := s.get(Hook, r.hook_id)):
            hook.score = round(0.7 * hook.score + 0.3 * min(1.0, perf[r.id] / 2), 3)

    summary = {"samples": len(data), "weights_updated": False}
    if len(data) < MIN_SAMPLES_TO_LEARN:
        return summary
    active = s.scalar(select(ScoringWeights).where(ScoringWeights.is_active.is_(True)))
    weights = dict(active.weights)
    pairs = []
    for r, _v in data:
        topic = s.get(Topic, r.topic_id) if r.topic_id else None
        if topic and topic.score_breakdown:
            pairs.append((topic.score_breakdown, perf[r.id]))
    if len(pairs) < MIN_SAMPLES_TO_LEARN:
        return summary
    mean_p = sum(p for _b, p in pairs) / len(pairs)
    for factor in weights:
        vals = [b.get(factor, 0.0) for b, _p in pairs]
        mean_f = sum(vals) / len(vals)
        cov = sum((f - mean_f) * (p - mean_p) for f, (_b, p) in zip(vals, pairs))
        if cov > 0:
            weights[factor] *= 1 + LEARNING_RATE
        elif cov < 0:
            weights[factor] *= 1 - LEARNING_RATE
    weights = {k: max(MIN_WEIGHT, v) for k, v in weights.items()}
    total = sum(weights.values())
    weights = {k: round(v / total, 4) for k, v in weights.items()}
    s.execute(update(ScoringWeights).values(is_active=False))
    s.add(ScoringWeights(version=active.version + 1, weights=weights, risk_penalty=active.risk_penalty,
                         is_active=True, created_by="analytics_loop"))
    summary.update(weights_updated=True, new_weights=weights, version=active.version + 1)
    return summary
