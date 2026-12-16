"""Group 1: Researcher agents.

Trend Spotter / Reddit Miner / YouTube Scout / Keyword Finder -> collect()      (plain code, every run)
Trend analysis (clustering + LLM naming, pillar, risk)        -> analyze_trends()
Topic Ranker                                                  -> rank_topics()
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..brand import Brand
from ..integrations.base import IntegrationNotReady, ResearchSource, SocialItem
from ..llm import LLM, num
from ..models import MetricSnapshot, PublishedContent, RawItem, ScoringWeights, Source, Topic, Trend, Video
from . import text as tx

log = logging.getLogger(__name__)


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def engagement_value(m: dict) -> float:
    """One comparable number across platforms."""
    if m.get("views"):
        return float(m["views"])
    if m.get("search_volume"):
        return float(m["search_volume"])
    if m.get("upvotes"):
        return float(m["upvotes"]) * 20 + float(m.get("comments") or 0) * 50
    return float(m.get("likes") or 0) * 25 + float(m.get("comments") or 0) * 50


def compliance_flags(text: str, brand: Brand) -> list[str]:
    low = (text or "").lower()
    banned = brand.compliance.get("banned_phrases", []) + brand.keywords.get("banned", [])
    return [p for p in banned if p.lower() in low]


def upsert_item(s: Session, item: SocialItem, brand: Brand, source_type: str = "discovered") -> RawItem:
    handle = item.author_handle or item.platform
    src = s.scalar(select(Source).where(Source.platform == item.platform, Source.handle == handle))
    if src is None:
        src = Source(platform=item.platform, handle=handle, source_type=source_type)
        s.add(src)
        s.flush()
    row = s.scalar(select(RawItem).where(RawItem.platform == item.platform, RawItem.external_id == item.external_id))
    now = datetime.now(timezone.utc)
    metrics = {k: v for k, v in item.metrics.items() if v is not None}
    if item.followers:
        metrics["followers"] = item.followers
    if row is None:
        row = RawItem(platform=item.platform, external_id=item.external_id, item_type=item.item_type, url=item.url,
                      title=item.title, body_text=item.body_text, author_handle=item.author_handle,
                      published_at=item.published_at, source_id=src.id, metrics=metrics,
                      compliance_flags=compliance_flags(f"{item.title} {item.body_text}", brand))
        s.add(row)
        s.flush()
    else:
        row.metrics, row.last_seen_at = metrics, now
    s.add(MetricSnapshot(item_id=row.id, metrics=metrics, captured_at=now))
    return row


def collect(s: Session, sources: list[ResearchSource], brand: Brand) -> int:
    restricted = {r.lower() for r in brand.restricted_sources}
    keywords = list(brand.keywords.get("seeds", []))
    for c in brand.campaigns:
        keywords = list(c.get("keywords", [])) + keywords   # campaign keywords first
    count = 0
    for src in sources:
        try:
            items = src.fetch_trending(keywords)
        except IntegrationNotReady as exc:
            log.warning("%s", exc)
            continue
        except Exception:  # noqa: BLE001  one failing platform must not stop the others
            log.exception("research source %s failed", src.platform)
            continue
        for it in items:
            if (it.author_handle or "").lower() in restricted:
                continue
            upsert_item(s, it, brand)
            count += 1
    return count


def _velocity(s: Session, item: RawItem) -> float:
    snaps = s.scalars(select(MetricSnapshot).where(MetricSnapshot.item_id == item.id)
                      .order_by(MetricSnapshot.captured_at)).all()
    if len(snaps) >= 2:
        first, last = snaps[0], snaps[-1]
        hours = max((_utc(last.captured_at) - _utc(first.captured_at)).total_seconds() / 3600, 0.25)
        delta = engagement_value(last.metrics) - engagement_value(first.metrics)
        if delta > 0:
            return delta / hours
    pub = _utc(item.published_at) or _utc(item.first_seen_at)
    hours = max((datetime.now(timezone.utc) - pub).total_seconds() / 3600, 1.0)
    return engagement_value(item.metrics) / hours


def _mock_pillar(name: str, brand: Brand) -> str:
    n = name.lower()
    names = brand.pillar_names
    if any(w in n for w in ("fall", "nifty", "sensex", "budget", "rally", "crash")) and "Market updates" in names:
        return "Market updates"
    if any(w in n for w in (" vs ", "sip", "myth", "lump")) and "Myth-busting" in names:
        return "Myth-busting"
    if any(w in n for w in ("app", "how to check", "allotment", "shoonya")) and "Product demos" in names:
        return "Product demos"
    return names[0]


def analyze_trends(s: Session, llm: LLM, brand: Brand, hours: int = 72) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    competitor_ids = set(s.scalars(select(Video.item_id)).all())
    items = [i for i in s.scalars(select(RawItem).where(RawItem.last_seen_at >= since)).all()
             if i.id not in competitor_ids]
    by_id = {i.id: i for i in items}
    groups = tx.cluster([(i.id, f"{i.title} {i.body_text or ''}"[:400]) for i in items])
    clusters = []
    for gid, ids in enumerate(groups):
        members = [by_id[i] for i in ids]
        texts = [m.title or "" for m in members]
        flags = sorted({f for m in members for f in (m.compliance_flags or [])})
        clusters.append({
            "cluster_id": gid, "ids": ids, "titles": texts[:6],
            "platforms": sorted({m.platform for m in members}),
            "velocity": sum(_velocity(s, m) for m in members),
            "engagement": sum(engagement_value(m.metrics) for m in members),
            "questions": [t for t in texts if tx.is_question(t)][:5],
            "flags": flags,
        })
    clusters = [c for c in clusters if len(c["ids"]) >= 2 or c["engagement"] > 20_000]
    clusters = sorted(clusters, key=lambda c: c["engagement"], reverse=True)[:25]   # cap model cost
    if not clusters:
        return 0

    def mock():
        out = []
        for c in clusters:
            top = set(tx.top_terms(c["titles"], 2))
            first = [w for w in re.findall(r"[a-z0-9][a-z0-9&+]*", c["titles"][0].lower()) if w in top]
            name = " ".join(dict.fromkeys(first)).upper() if all(len(w) <= 3 for w in first) else \
                " ".join(w.upper() if len(w) <= 3 else w.capitalize() for w in dict.fromkeys(first))
            name = name or c["titles"][0][:60]
            out.append({"cluster_id": c["cluster_id"], "name": name,
                        "description": c["titles"][0], "pillar": _mock_pillar(" ".join(c["titles"]), brand),
                        "niche": tx.top_terms(c["titles"], 1)[0] if tx.top_terms(c["titles"], 1) else "general",
                        "compliance_risk": "blocked" if c["flags"] else "low",
                        "questions": c["questions"],
                        "region": "Hindi belt" if any(w in " ".join(c["titles"]).lower()
                                                      for w in ("kya", "kaise", "kyun", "hai")) else "Pan-India"})
        return out

    prompt = (
        "Name and classify these clusters of social posts about Indian markets.\n"
        f"Allowed pillars: {brand.pillar_names}. compliance_risk: low | review | blocked "
        "(blocked if the subject is a stock tip, promised returns or anything in the blocked topics).\n"
        "Return a JSON list of {cluster_id, name (max 6 words), description (1 sentence), pillar, niche, "
        "compliance_risk, questions (real audience questions, max 3), region (where in India this is most likely "
        "discussed, judged only from language and content: Pan-India, Hindi belt, Metros, South India, West India)}. "
        "Keep text short.\n\n"
        + "\n".join(f"cluster {c['cluster_id']} ({', '.join(c['platforms'])}; flags: {c['flags']}): "
                    + " | ".join(c["titles"]) for c in clusters)
    )
    labels = {r.get("cluster_id"): r for r in llm.json(agent="trend_analyst", system=brand.system_context(),
                                                         prompt=prompt, mock=mock) if isinstance(r, dict)}
    max_v = max(c["velocity"] for c in clusters) or 1.0
    written = 0
    for c in clusters:
        lab = labels.get(c["cluster_id"])
        if not lab or not lab.get("name"):
            continue
        risk = "blocked" if c["flags"] else lab.get("compliance_risk", "low")
        trend = s.scalar(select(Trend).where(Trend.name == lab["name"]))
        if trend is None:
            trend = Trend(name=lab["name"])
            s.add(trend)
        rel = c["velocity"] / max_v
        trend.description = lab.get("description")
        trend.pillar = lab.get("pillar") if lab.get("pillar") in brand.pillar_names else brand.pillar_names[0]
        trend.niche = lab.get("niche")
        trend.compliance_risk = risk
        trend.item_ids = c["ids"]
        trend.platforms = c["platforms"]
        trend.questions = lab.get("questions") or c["questions"]
        trend.region = str(lab.get("region") or "Pan-India")[:64]
        trend.velocity = c["velocity"]
        trend.engagement = c["engagement"]
        trend.status = "rising" if rel >= 0.5 else "emerging" if rel >= 0.15 else "fading"
        trend.last_seen_at = datetime.now(timezone.utc)
        written += 1
    return written


# ------------------------------------------------------------------ Topic Ranker
def active_weights(s: Session) -> ScoringWeights:
    return s.scalar(select(ScoringWeights).where(ScoringWeights.is_active.is_(True)))


def pillar_gaps(s: Session, brand: Brand, days: int = 30) -> dict[str, float]:
    """How far each pillar is below its planned share (0 = on target, 1 = nothing published)."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = s.execute(select(Topic.pillar).join(PublishedContent, PublishedContent.topic_id == Topic.id)
                     .where(PublishedContent.scheduled_for >= since)).scalars().all()
    total = len(rows)
    gaps = {}
    for p in brand.pillars:
        actual = (100.0 * rows.count(p.name) / total) if total else 0.0
        gaps[p.name] = max(0.0, (p.target_share - actual) / p.target_share)
    return gaps


def rank_topics(s: Session, llm: LLM, brand: Brand) -> int:
    weights = active_weights(s)
    since = datetime.now(timezone.utc) - timedelta(days=14)
    taken = {t.trend_id for t in s.scalars(select(Topic).where(Topic.created_at >= since)).all()}
    trends = [t for t in s.scalars(select(Trend).where(Trend.last_seen_at >= datetime.now(timezone.utc) - timedelta(hours=72))).all()
              if t.id not in taken]
    if not trends:
        return 0
    recent_titles = [tx.tokens(t.title) for t in s.scalars(select(Topic).where(Topic.created_at >= since)).all()]
    viral = s.scalars(select(Video).where(Video.is_viral.is_(True))).all()
    viral_hooks = [(v, tx.tokens(v.hook_text or "")) for v in viral]
    gaps = pillar_gaps(s, brand)
    campaign_terms = {w for c in brand.campaigns for k in c.get("keywords", []) for w in tx.tokens(k)}
    max_v = max(t.velocity for t in trends) or 1.0

    def mock():
        fmt = {"Market updates": "news reaction", "Myth-busting": "myth-buster", "Product demos": "screen demo"}
        return [{"trend_id": t.id, "title": f"{t.name}: explained in 45 seconds",
                 "angle": f"Answer the most common beginner question about {t.name.lower()} in under 45 seconds",
                 "suggested_format": fmt.get(t.pillar, "explainer"),
                 "audience_fit": 0.5 if t.pillar == "Market updates" else 0.75} for t in trends]

    prompt = ("For each trend propose one short-form video topic for our brand. Return a JSON list of "
              "{trend_id, title, angle, suggested_format, audience_fit (0-1 fit with our audience)}.\n\n"
              + "\n".join(f"trend {t.id}: {t.name} | pillar {t.pillar} | {t.description} | questions: {t.questions}"
                          for t in trends))
    proposals = {p.get("trend_id"): p for p in llm.json(agent="topic_ranker", system=brand.system_context(),
                                                          prompt=prompt, mock=mock) if isinstance(p, dict)}
    created = 0
    for t in trends:
        p = proposals.get(t.id)
        if not p or not p.get("title"):
            continue
        tk = tx.tokens(f"{t.name} {t.description or ''}")
        scored = sorted(((tx.overlap(tk, h), v) for v, h in viral_hooks), key=lambda x: x[0], reverse=True)
        comp = scored[0][0] if scored else 0.0
        match = scored[0][1] if scored and scored[0][0] > 0 else None
        factors = {
            "velocity": round(t.velocity / max_v, 3),
            "audience_fit": num(p.get("audience_fit"), 0.6),
            "strategy_fit": round(0.7 * gaps.get(t.pillar, 0.5) + 0.3 * (1.0 if tk & campaign_terms else 0.0), 3),
            "competitor_proof": round(min(1.0, comp), 3),
            "question_demand": round(min(1.0, len(t.questions or []) / 5), 3),
            "freshness": 0.0 if any(tx.overlap(tk, r) >= 0.6 for r in recent_titles) else 1.0,
        }
        risk = {"low": 0.0, "review": 0.5, "blocked": 1.0}.get(t.compliance_risk, 0.5)
        score = sum(weights.weights.get(k, 0) * v for k, v in factors.items()) - weights.risk_penalty * risk
        members = s.scalars(select(RawItem).where(RawItem.id.in_(t.item_ids or []))).all()
        members.sort(key=lambda m: engagement_value(m.metrics), reverse=True)
        evidence = {
            "top_items": [{"platform": m.platform, "title": m.title, "url": m.url, "author": m.author_handle,
                           "metrics": m.metrics, "sample": (m.external_id or "").startswith("mock-")} for m in members[:5]],
            "questions": t.questions or [],
            "competitor_hooks": [v.hook_text for v, h in viral_hooks if tx.overlap(tk, h) > 0][:5],
            "competitor_match": {"handle": match.handle, "platform": match.platform, "hook": match.hook_text,
                                 "x_median": round(match.viral_score, 1), "views": match.views} if match else None,
            "trend": {"velocity_per_hour": round(t.velocity), "engagement": round(t.engagement),
                      "platforms": t.platforms, "region": t.region, "items": len(t.item_ids or [])},
            "keywords": sorted(tk)[:10],
        }
        s.add(Topic(
            title=p["title"], angle=p.get("angle"), pillar=t.pillar, trend_id=t.id,
            suggested_format=p.get("suggested_format"), score_total=round(score, 4),
            score_breakdown={**factors, "risk": risk}, weights_version=weights.version,
            compliance_risk=t.compliance_risk, evidence=evidence,
            status="rejected" if t.compliance_risk == "blocked" else "candidate",
            rejection_reason="compliance: blocked topic" if t.compliance_risk == "blocked" else None,
        ))
        created += 1
    return created
