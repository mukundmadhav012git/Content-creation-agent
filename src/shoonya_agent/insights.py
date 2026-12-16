"""Explanations and provenance for the dashboard. Pure code: no model calls, no cost."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import (AgentRun, AudienceQuestion, ContentJob, MetricSnapshot, RawItem,
                     ScoringWeights, SourceHealth, Topic, Trend, Video)

FACTOR_LABELS = {
    "momentum": "Momentum", "audience_demand": "Audience demand", "freshness": "Freshness",
    "strategy_fit": "Strategy fit", "competitor_proof": "Competitor proof",
    "originality": "Originality", "corroboration": "Corroboration",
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
    # The composite scorer re-normalises weights over whichever factors had data, so the
    # shares it recorded are the ones to show rather than the configured ones.
    detail = (b.get("detail") or {}).get("factors") or {}
    factors = []
    for key, label in FACTOR_LABELS.items():
        d = detail.get(key) or {}
        v = d.get("value") if d.get("value") is not None else b.get(key)
        if v is None:
            factors.append({"key": key, "label": label, "value_pct": None, "weight_pct": 0,
                            "points": 0.0, "missing": True})
            continue
        w = d.get("weight") if d.get("weight") is not None else float(weights.get(key, 0) or 0)
        factors.append({"key": key, "label": label, "value_pct": _pct(float(v)), "weight_pct": _pct(float(w)),
                        "points": round(float(w) * float(v) * 100, 1), "missing": False})
    factors.sort(key=lambda f: f["points"], reverse=True)

    def reason(f: dict) -> str:
        k, v = f["key"], f["value_pct"]
        if k == "momentum":
            return (f"Momentum {v}%: engagement is growing by about {trend.get('velocity_per_hour', 0):,} per hour "
                    f"across {len(trend.get('platforms') or [])} platforms.")
        if k == "competitor_proof":
            return (f"Competitor proof {v}%: a similar post on {match['handle']} ({match['platform']}) got "
                    f"{match['x_median']}× that channel's usual views." if match else
                    f"Competitor proof {v}%: no competitor has proven this angle yet, so it is an open gap.")
        if k == "audience_demand":
            themes = ev.get("audience_themes") or []
            if themes:
                return (f"Audience demand {v}%: {themes[0]['count']} viewers asked about "
                        f"{themes[0]['theme'].lower()} in the tracked comment sections.")
            return (f"Audience demand {v}%: {len(qs)} real audience questions, for example \"{qs[0]}\"." if qs else
                    f"Audience demand {v}%: few direct questions found.")
        if k == "originality":
            return (f"Originality {v}%: {ev.get('trend', {}).get('reason') or 'few competitors have covered it'}.")
        if k == "corroboration":
            return (f"Corroboration {v}%: {trend.get('outlets', 1)} independent sources carried this.")
        if k == "strategy_fit":
            return f"Strategy fit {v}%: the {t.pillar} pillar is {'behind' if v >= 50 else 'close to'} its planned share."
        return (f"Freshness {v}%: {(ev.get('freshness') or {}).get('reason') or 'plenty of life left'}." if v >= 50 else
                f"Freshness {v}%: a similar topic was covered recently.")

    risk = float(b.get("risk", 0) or 0)
    lead = None
    if runner_up is not None and rank == 1:
        rb = runner_up.score_breakdown or {}
        gaps = sorted(((float(weights.get(k, 0) or 0) * (float(b.get(k) or 0) - float(rb.get(k) or 0)), k)
                       for k in FACTOR_LABELS), reverse=True)
        lead = {"points": round((t.score_total - runner_up.score_total) * 100, 1),
                "mainly": FACTOR_LABELS[gaps[0][1]], "over": runner_up.title}
    usable = [f for f in factors if not f.get("missing")]
    return {"score_pct": _pct(t.score_total), "factors": factors,
            "reasons": (t.evidence or {}).get("reasons") or [reason(f) for f in usable[:3]],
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
            # time awareness and the copy a marketer reads before deciding
            "category": t.category, "category_label": FRESH_LABELS.get(t.category, t.category),
            "lifecycle": t.lifecycle, "lifecycle_note": LIFECYCLES.get(t.lifecycle, ""),
            "why_now": t.why_now, "audience": t.audience, "language": t.language,
            "platform_fit": t.platform_fit or [], "publish_window": t.publish_window or {},
            "valid_until": t.valid_until.isoformat() if t.valid_until else None,
            "expires_in_h": (round((t.valid_until - datetime.now(timezone.utc)).total_seconds() / 3600, 1)
                             if t.valid_until else None),
            "confidence": t.confidence, "badges": badges(t),
            "freshness": ev.get("freshness") or {}, "session": ev.get("session") or {},
            "audience_themes": ev.get("audience_themes") or [],
            "reasons_plain": ev.get("reasons") or [],
        })
    blocked = s.scalars(select(Topic).where(Topic.status.in_(["rejected", "expired"]))
                        .order_by(Topic.id.desc()).limit(12)).all()
    return {"topics": out, "weights": {FACTOR_LABELS.get(k, k): _pct(v) for k, v in weights.items()},
            "weights_version": w.version if w else None,
            "blocked": [{"title": b.title, "reason": b.rejection_reason, "status": b.status} for b in blocked]}


FRESH_LABELS = {"live_market": "Live market data", "session_move": "Today's session", "breaking": "Breaking",
                "news": "News", "social_trend": "Social trend", "viral": "Viral opportunity",
                "questions": "Audience question", "competitor": "Competitor", "regulatory": "Regulatory",
                "evergreen": "Evergreen"}

LIFECYCLES = {"emerging": "Starting to move. Few people have covered it.",
              "trending": "Growing fast right now.", "peaking": "At its busiest; publish today or miss it.",
              "saturated": "Everyone has covered it already.",
              "resurgent": "An older subject people are asking about again.",
              "evergreen": "Steady demand that does not expire.", "fading": "Interest is dropping."}


def badges(t: Topic) -> list[dict]:
    """The small labels on a recommendation card, each with the fact behind it."""
    out = []
    life = {"emerging": ("Emerging opportunity", "good"), "trending": ("Trending now", "good"),
            "peaking": ("Peaking", "warn"), "resurgent": ("Trending again", "good"),
            "evergreen": ("Evergreen", "calm"), "saturated": ("Saturated", "mute"),
            "fading": ("Fading", "mute")}.get(t.lifecycle)
    if life:
        out.append({"label": life[0], "tone": life[1]})
    if t.category in ("session_move", "breaking", "live_market"):
        out.append({"label": "Time-sensitive", "tone": "warn"})
    until = t.valid_until
    if until:
        left = (until - datetime.now(timezone.utc)).total_seconds() / 3600
        if left < 0:
            out.append({"label": "Expired", "tone": "bad"})
        elif left < 6:
            out.append({"label": f"{round(left)} h left", "tone": "warn"})
    if t.compliance_risk == "review":
        out.append({"label": "Needs verification", "tone": "warn"})
    if (t.evidence or {}).get("audience_themes"):
        out.append({"label": "High audience demand", "tone": "good"})
    if t.confidence is not None and t.confidence < 0.7:
        out.append({"label": "Partial data", "tone": "mute"})
    return out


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
    LABELS = {"RSSSource": "Publisher RSS", "ExchangeSource": "NSE archive RSS",
              "GoogleTrendsSource": "Google Trends RSS (India)", "WikipediaDemandSource": "Wikimedia pageviews",
              "GoogleNewsSource": "Google News RSS", "YouTubeFeedClient": "Public channel feeds (no key)",
              "YouTubeClient": "YouTube Data API v3"}

    def mode(src) -> tuple[str, str]:
        name = type(src).__name__
        if name.startswith("Mock"):
            return "sample", "Sample data"
        if name == "GoogleNewsSource" and not getattr(src, "enabled", False):
            return "off", "Off pending a legal view on its terms"
        return "live", LABELS.get(name) or SOURCES.get(getattr(src, "platform", ""), {}).get("name", name)

    PRETTY = {"news": "News sites", "exchange": "NSE", "regulator": "SEBI / RBI",
              "google": "Google Trends", "wikipedia": "Wikipedia", "google_news": "Google News",
              "youtube": "YouTube", "instagram": "Instagram", "x": "X"}
    out = []
    for platform in ["youtube", "news", "exchange", "regulator", "google", "wikipedia", "instagram", "x"]:
        r = next((x for x in research_sources if x.platform == platform), None)
        c = competitor_sources.get(platform)
        src = r or c
        m, label = mode(src) if src else ("off", "Not connected")
        out.append({"platform": platform, "name": PRETTY.get(platform, platform.title()),
                    "mode": m, "label": label})
    if any(getattr(x, "platform", "") == "google_news" for x in list(research_sources)):
        src = next(x for x in research_sources if getattr(x, "platform", "") == "google_news")
        m, label = mode(src)
        out.append({"platform": "google_news", "name": PRETTY["google_news"], "mode": m, "label": label})
    return out


def source_status(s: Session) -> list[dict]:
    """Which feeds answered on the last run. A silent feed is reported, never hidden."""
    rows = s.scalars(select(SourceHealth).order_by(SourceHealth.platform, SourceHealth.name)).all()
    out = []
    for r in rows:
        out.append({"name": r.name, "platform": r.platform, "ok": bool(r.ok), "items": r.items,
                    "detail": r.detail, "status": r.status,
                    "checked_at": r.checked_at.isoformat() if r.checked_at else None,
                    "last_success_at": r.last_success_at.isoformat() if r.last_success_at else None})
    return out


def question_view(s: Session, limit: int = 40) -> dict:
    """What viewers are actually asking, newest and most-liked first."""
    rows = s.scalars(select(AudienceQuestion).order_by(AudienceQuestion.likes.desc()).limit(limit)).all()
    total = len(s.scalars(select(AudienceQuestion.id)).all())
    return {"total": total,
            "questions": [{"text": q.text, "likes": q.likes, "channel": q.source_handle,
                           "asked_at": q.asked_at.isoformat() if q.asked_at else None,
                           "platform": q.platform} for q in rows]}


def today_view(s: Session, session_info: dict, limit: int = 6) -> dict:
    """The first screen: what is worth doing in the next few hours, and what needs a person."""
    now = datetime.now(timezone.utc)
    topics = s.scalars(select(Topic).where(Topic.status == "candidate")
                       .order_by(Topic.score_total.desc()).limit(40)).all()

    def urgency(t: Topic) -> tuple:
        left = ((t.valid_until - now).total_seconds() / 3600) if t.valid_until else 9_999
        return (0 if t.category in ("session_move", "breaking", "live_market") else 1, left, -t.score_total)

    ordered = sorted(topics, key=urgency)
    waiting = s.scalars(select(ContentJob).where(
        ContentJob.status.in_(["awaiting_approval", "needs_reapproval"]))).all()
    expiring = [t for t in topics if t.valid_until and 0 < (t.valid_until - now).total_seconds() / 3600 <= 8]
    sources = source_status(s)
    silent = [x for x in sources if not x["ok"]]
    return {
        "session": session_info,
        "headline": ordered[0].title if ordered else None,
        "do_now": [{"id": t.id, "title": t.title, "why_now": t.why_now, "category": t.category,
                    "lifecycle": t.lifecycle, "score": round(t.score_total, 3),
                    "window": (t.publish_window or {}).get("when"),
                    "platforms": t.platform_fit or [], "badges": badges(t)}
                   for t in ordered[:limit]],
        "needs_you": [{"job_id": j.id, "status": j.status,
                       "title": (j.script or {}).get("title") or "",
                       "reason": ("research changed since it was written"
                                  if j.status == "needs_reapproval" else "waiting for approval"),
                       "issues": (j.revalidation or {}).get("issues", [])} for j in waiting],
        "expiring_soon": [{"id": t.id, "title": t.title,
                           "hours_left": round((t.valid_until - now).total_seconds() / 3600, 1)}
                          for t in expiring],
        "sources": {"total": len(sources), "silent": len(silent),
                    "silent_names": [x["name"] for x in silent][:6]},
    }
