"""Explanations and provenance for the dashboard. Pure code: no model calls, no cost."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import AgentRun, MetricSnapshot, RawItem, ScoringWeights, Topic, Trend, Video

FACTOR_LABELS = {
    "velocity": "Momentum", "audience_fit": "Audience fit", "strategy_fit": "Strategy fit",
    "competitor_proof": "Competitor proof", "question_demand": "Questions asked", "freshness": "Freshness",
}

# Where each platform's numbers come from in live mode (shown as evidence next to every figure).
SOURCES = {
    "youtube": {"name": "YouTube Data API v3", "endpoint": "videos.list (part=statistics,snippet) + channels.list",
                "fields": ["statistics.viewCount", "statistics.likeCount", "statistics.commentCount",
                           "channel statistics.subscriberCount"]},
    "youtube_feed": {"name": "YouTube public channel feed",
                     "endpoint": "youtube.com/feeds/videos.xml?channel_id={channel}",
                     "fields": ["media:statistics views", "media:starRating count (likes)", "published", "link"],
                     "note": "Official public feed of a channel's latest 15 uploads. It has no comment or subscriber "
                             "counts; adding a YouTube Data API key adds those and keyword search."},
    "instagram": {"name": "Instagram Graph API", "endpoint": "Business Discovery / hashtag top_media",
                  "fields": ["like_count", "comments_count", "followers_count", "timestamp", "permalink"],
                  "note": "Instagram does not expose view counts for other accounts; virality uses engagement."},
    "reddit": {"name": "Reddit Data API", "endpoint": "/r/{subreddit}/hot", "fields": ["ups", "num_comments"]},
    "x": {"name": "X API v2", "endpoint": "tweets/search/recent", "fields": ["public_metrics"]},
    "google": {"name": "Search trends provider", "endpoint": "trending queries", "fields": ["search_volume"]},
}


def is_sample(item: RawItem) -> bool:
    return (item.external_id or "").startswith("mock-")


def source_for(item: RawItem) -> dict:
    live = SOURCES.get(item.platform, {"name": item.platform, "endpoint": "", "fields": []})
    if is_sample(item):
        return {"mode": "sample", "name": "Sample data generator",
                "endpoint": f"mock adapter for {item.platform}",
                "live_source": live, "note": f"Switches to {live['name']} automatically once its API key is set."}
    via = (item.metrics or {}).get("via")
    return {"mode": "live", **SOURCES.get(via, live)} if via else {"mode": "live", **live}


def thumb(item: RawItem) -> str | None:
    """Real YouTube thumbnail for real videos; none for sample data."""
    if item.platform == "youtube" and not is_sample(item) and item.external_id:
        return f"https://i.ytimg.com/vi/{item.external_id}/hqdefault.jpg"
    return None


def _pct(v: float) -> int:
    return int(round(max(0.0, min(1.0, v or 0.0)) * 100))


def explain_topic(t: Topic, weights: dict, risk_penalty: float, rank: int, runner_up: Topic | None) -> dict:
    b = t.score_breakdown or {}
    ev = t.evidence or {}
    trend = ev.get("trend") or {}
    match = ev.get("competitor_match")
    qs = ev.get("questions") or []
    factors = []
    for key, label in FACTOR_LABELS.items():
        v = float(b.get(key, 0) or 0)
        w = float(weights.get(key, 0) or 0)
        factors.append({"key": key, "label": label, "value_pct": _pct(v), "weight_pct": _pct(w),
                        "points": round(w * v * 100, 1)})
    factors.sort(key=lambda f: f["points"], reverse=True)

    def reason(f: dict) -> str:
        k, v = f["key"], f["value_pct"]
        if k == "velocity":
            return (f"Momentum {v}%: engagement is growing by about {trend.get('velocity_per_hour', 0):,} per hour "
                    f"across {len(trend.get('platforms') or [])} platforms.")
        if k == "competitor_proof":
            return (f"Competitor proof {v}%: a similar post on {match['handle']} ({match['platform']}) got "
                    f"{match['x_median']}× that channel's usual views." if match else
                    f"Competitor proof {v}%: no competitor has proven this angle yet, so it is an open gap.")
        if k == "question_demand":
            return (f"Questions asked {v}%: {len(qs)} real audience questions, for example \"{qs[0]}\"." if qs else
                    f"Questions asked {v}%: few direct questions found.")
        if k == "strategy_fit":
            return f"Strategy fit {v}%: the {t.pillar} pillar is {'behind' if v >= 50 else 'close to'} its planned share."
        if k == "audience_fit":
            return f"Audience fit {v}%: rated against Shoonya's audience of first-time investors and active traders."
        return (f"Freshness {v}%: Shoonya has not covered this in the last 14 days." if v >= 50 else
                f"Freshness {v}%: a similar topic was covered recently.")

    risk = float(b.get("risk", 0) or 0)
    lead = None
    if runner_up is not None and rank == 1:
        rb = runner_up.score_breakdown or {}
        gaps = sorted(((float(weights.get(k, 0)) * (float(b.get(k, 0) or 0) - float(rb.get(k, 0) or 0)), k)
                       for k in FACTOR_LABELS), reverse=True)
        lead = {"points": round((t.score_total - runner_up.score_total) * 100, 1),
                "mainly": FACTOR_LABELS[gaps[0][1]], "over": runner_up.title}
    return {"score_pct": _pct(t.score_total), "factors": factors, "reasons": [reason(f) for f in factors[:3]],
            "risk_points": round(risk_penalty * risk * 100, 1), "lead": lead}


def research_view(s: Session, limit: int = 12) -> dict:
    w = s.scalar(select(ScoringWeights).where(ScoringWeights.is_active.is_(True)))
    weights, penalty = (w.weights, w.risk_penalty) if w else ({}, 0.5)
    topics = s.scalars(select(Topic).where(Topic.status.in_(["candidate", "selected", "scripted", "published"]))
                       .order_by(Topic.score_total.desc()).limit(limit)).all()
    out = []
    for i, t in enumerate(topics):
        ev = t.evidence or {}
        tr = s.get(Trend, t.trend_id) if t.trend_id else None
        out.append({
            "id": t.id, "rank": i + 1, "title": t.title, "angle": t.angle, "pillar": t.pillar, "status": t.status,
            "format": t.suggested_format, "score": round(t.score_total, 3), "region": tr.region if tr else None,
            "trend_status": tr.status if tr else None, "platforms": tr.platforms if tr else [],
            "questions": (ev.get("questions") or [])[:3], "keywords": (ev.get("keywords") or [])[:8],
            "evidence": [{**e, "platform": e.get("platform")} for e in (ev.get("top_items") or [])[:5]],
            "competitor_match": ev.get("competitor_match"), "trend": ev.get("trend"),
            "has_draft": bool(ev.get("draft")),
            "why": explain_topic(t, weights, penalty, i + 1, topics[1] if len(topics) > 1 else None),
        })
    blocked = s.scalars(select(Topic).where(Topic.status == "rejected")).all()
    return {"topics": out, "weights": {FACTOR_LABELS.get(k, k): _pct(v) for k, v in weights.items()},
            "weights_version": w.version if w else None,
            "blocked": [{"title": b.title, "reason": b.rejection_reason} for b in blocked]}


def competitor_view(s: Session, limit: int = 18, names: dict[str, str] | None = None) -> dict:
    vids = s.scalars(select(Video).where(Video.owner_type == "competitor").order_by(Video.viral_score.desc())).all()
    channels: dict[str, dict] = {}
    posts = []
    for v in vids:
        it = s.get(RawItem, v.item_id)
        m = it.metrics or {}
        key = f"{v.platform}:{v.handle}"
        ch = channels.setdefault(key, {"handle": v.handle, "name": (names or {}).get(v.handle, v.handle),
                                       "platform": v.platform, "followers": v.followers,
                                       "posts": 0, "views": [], "viral": 0, "last_collected": None,
                                       "sample": is_sample(it)})
        ch["posts"] += 1
        ch["views"].append(v.views or v.engagement or 0)
        ch["viral"] += int(v.is_viral)
        last = it.last_seen_at.isoformat() if it.last_seen_at else None
        ch["last_collected"] = max(filter(None, [ch["last_collected"], last]), default=None)
        if len(posts) < limit:
            posts.append({"item_id": it.id, "handle": v.handle, "platform": v.platform, "title": it.title,
                          "hook": v.hook_text, "url": it.url, "views": v.views, "likes": m.get("likes"),
                          "comments": m.get("comments"), "shares": m.get("shares"), "followers": v.followers,
                          "x_median": round(v.viral_score, 1), "viral": v.is_viral, "name": (names or {}).get(v.handle, v.handle), "format": v.format_label,
                          "published_at": it.published_at.isoformat() if it.published_at else None,
                          "collected_at": last, "sample": is_sample(it), "source": source_for(it)["name"],
                          "thumb": thumb(it)})
    chans = []
    for ch in channels.values():
        vs = sorted(ch.pop("views"))
        med = vs[len(vs) // 2] if vs else 0
        chans.append({**ch, "usual_views": med, "viral_threshold": med * 2})
    from .pipeline import Pipeline  # local import to avoid a cycle

    return {"channels": sorted(chans, key=lambda c: c["viral"], reverse=True), "posts": posts,
            "winning_formats": Pipeline.winning_formats(s), "sample": any(c["sample"] for c in chans)}


def evidence(s: Session, item_id: int) -> dict | None:
    it = s.get(RawItem, item_id)
    if it is None:
        return None
    snaps = s.scalars(select(MetricSnapshot).where(MetricSnapshot.item_id == item_id)
                      .order_by(MetricSnapshot.captured_at)).all()
    v = s.scalar(select(Video).where(Video.item_id == item_id))
    return {
        "item_id": it.id, "platform": it.platform, "external_id": it.external_id, "url": it.url,
        "title": it.title, "author": it.author_handle,
        "published_at": it.published_at.isoformat() if it.published_at else None,
        "first_collected": it.first_seen_at.isoformat() if it.first_seen_at else None,
        "last_collected": it.last_seen_at.isoformat() if it.last_seen_at else None,
        "source": source_for(it), "metrics": it.metrics,
        "snapshots": [{"at": x.captured_at.isoformat(), **(x.metrics or {})} for x in snaps],
        "viral_calc": {"usual_views_of_channel": None, "x_median": round(v.viral_score, 2) if v else None,
                       "rule": "viral when views are at least 2× the channel's own median"} if v else None,
        "compliance_flags": it.compliance_flags,
    }


def overview(s: Session, daily_budget: int, connections: list[dict] | None = None) -> dict:
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    items = s.scalars(select(RawItem)).all()
    comp_ids = set(s.scalars(select(Video.item_id)).all())
    tokens = s.scalar(select(func.coalesce(func.sum(AgentRun.llm_tokens), 0)).where(AgentRun.started_at >= today))
    last = s.scalar(select(func.max(AgentRun.finished_at)).where(AgentRun.agent == "researcher.topic_ranker"))
    ticker = []
    newest = sorted(items, key=lambda i: i.last_seen_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    by_pf: dict[str, list] = {}
    for it in newest:
        by_pf.setdefault(it.platform, []).append(it)
    mixed = [lst[i] for i in range(3) for lst in by_pf.values() if i < len(lst)]   # round-robin across platforms
    for it in mixed[:15]:
        m = it.metrics or {}
        metric = (f"{m['views']:,} views" if m.get("views") else f"{m['upvotes']:,} upvotes" if m.get("upvotes")
                  else f"{m['search_volume']:,} searches" if m.get("search_volume") else f"{m.get('likes', 0):,} likes")
        ticker.append({"platform": it.platform, "who": it.author_handle or it.platform, "metric": metric,
                       "source": source_for(it)["name"], "competitor": it.id in comp_ids,
                       "at": it.last_seen_at.isoformat() if it.last_seen_at else None})
    return {
        "signals": len([i for i in items if i.id not in comp_ids]), "competitor_posts": len(comp_ids),
        "platforms": sorted({i.platform for i in items}),
        "topics": s.scalar(select(func.count(Topic.id)).where(Topic.status != "rejected")) or 0,
        "blocked": s.scalar(select(func.count(Topic.id)).where(Topic.status == "rejected")) or 0,
        "last_research": last.isoformat() if last else None,
        "sample": any(is_sample(i) for i in items),
        "tokens_today": int(tokens or 0), "daily_budget": daily_budget, "ticker": ticker,
        "connections": connections or [],
    }


def connections(research_sources, competitor_sources) -> list[dict]:
    """What each platform is reading right now, so the dashboard never overstates what is real."""
    def mode(src) -> tuple[str, str]:
        name = type(src).__name__
        if name.startswith("Mock"):
            return "sample", "Sample data"
        if name == "YouTubeFeedClient":
            return "live", "Public channel feeds (no key)"
        return "live", SOURCES.get(src.platform, {}).get("name", name)

    out = []
    for platform in ["youtube", "instagram", "reddit", "x", "google"]:
        r = next((x for x in research_sources if x.platform == platform), None)
        c = competitor_sources.get(platform)
        src = r or c
        m, label = mode(src) if src else ("off", "Not connected")
        out.append({"platform": platform, "mode": m, "label": label})
    return out
