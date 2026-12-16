"""Turning raw numbers from different platforms into one comparable score.

A YouTube view, a Google Trends traffic bucket and an NSE filing are not the same unit,
so nothing is compared raw. Each metric is ranked inside its own source first, and only
the ranks are combined. Everything here is plain arithmetic: no model is asked to score,
so the number on the dashboard can always be traced back to the inputs.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

RECENCY_HALFLIFE_H = 36.0          # a short-form topic earns most of its views in three days


def engagement(metrics: dict | None) -> float | None:
    """One comparable number per item, or None when the source reports no engagement at all.

    None matters: an RSS article has no likes, and treating that as zero would push every
    news item to the bottom. Callers re-weight around the missing component instead.
    """
    m = metrics or {}
    if m.get("views") is not None:
        return float(m["views"])
    if m.get("search_volume") is not None:
        return float(m["search_volume"])
    likes, comments = m.get("likes"), m.get("comments")
    if likes is not None or comments is not None:
        return float(likes or 0) * 25 + float(comments or 0) * 50
    if m.get("upvotes") is not None:
        return float(m["upvotes"]) * 20 + float(m.get("comments") or 0) * 50
    return None


def percentile(value: float, population: list[float]) -> float:
    """Where this value sits inside its own source, 0..1."""
    vals = [v for v in population if v is not None]
    if not vals:
        return 0.5
    below = sum(1 for v in vals if v < value)
    equal = sum(1 for v in vals if v == value)
    return (below + 0.5 * equal) / len(vals)


def recency_factor(age_hours: float) -> float:
    return math.exp(-max(age_hours, 0.0) / RECENCY_HALFLIFE_H)


@dataclass
class Velocity:
    per_hour: float
    estimated: bool                 # True when only one snapshot exists, so it is views/age
    window_hours: float
    accelerating: bool | None = None

    def as_dict(self) -> dict:
        return {"per_hour": round(self.per_hour, 1), "estimated": self.estimated,
                "window_hours": round(self.window_hours, 2), "accelerating": self.accelerating}


def velocity_from_snapshots(snapshots: list[tuple[datetime, dict]], published_at: datetime | None,
                            now: datetime | None = None, min_window_h: float = 0.5) -> Velocity:
    """Growth per hour between the two most recent usable snapshots.

    Using the newest pair rather than first-versus-last means a topic that took off this
    morning shows as fast even if the item has been tracked for a week.
    """
    now = now or datetime.now(timezone.utc)
    pairs = [(t if t.tzinfo else t.replace(tzinfo=timezone.utc), engagement(m)) for t, m in snapshots]
    pairs = [(t, v) for t, v in pairs if v is not None]
    pairs.sort(key=lambda p: p[0])
    if len(pairs) >= 2:
        (t1, v1), (t0, v0) = pairs[-1], pairs[-2]
        window = (t1 - t0).total_seconds() / 3600
        if window >= min_window_h and v1 >= v0:
            accel = None
            if len(pairs) >= 3:
                (tp, vp) = pairs[-3]
                prev_w = (t0 - tp).total_seconds() / 3600
                if prev_w >= min_window_h:
                    accel = ((v1 - v0) / window) > ((v0 - vp) / prev_w) * 1.1
            return Velocity(per_hour=(v1 - v0) / window, estimated=False, window_hours=window, accelerating=accel)
    latest = pairs[-1][1] if pairs else None
    if latest is None:
        return Velocity(per_hour=0.0, estimated=True, window_hours=0.0)
    pub = published_at or (pairs[0][0] if pairs else now)
    pub = pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
    age = max((now - pub).total_seconds() / 3600, 1.0)
    return Velocity(per_hour=latest / age, estimated=True, window_hours=age)


# --------------------------------------------------------------------------- lifecycle
LIFECYCLES = {
    "emerging":  "Starting to move. Few people have covered it.",
    "trending":  "Growing fast right now.",
    "peaking":   "At its busiest; publish today or miss it.",
    "saturated": "Everyone has covered it already.",
    "resurgent": "An older subject people are asking about again.",
    "evergreen": "Steady demand that does not expire.",
    "fading":    "Interest is dropping.",
}


def lifecycle(*, age_hours: float, velocity: Velocity, prev_velocity: float | None,
              competitor_count: int, our_recent_count: int, category: str) -> tuple[str, str]:
    """Which stage a topic is at, and the one-line reason shown on the card."""
    if category == "evergreen":
        if competitor_count >= 6:
            return "saturated", f"{competitor_count} competitor videos already cover this."
        return "evergreen", "Steady demand; no expiry date on it."
    growing = prev_velocity is None or velocity.per_hour > prev_velocity * 1.15
    shrinking = prev_velocity is not None and velocity.per_hour < prev_velocity * 0.6
    if our_recent_count or competitor_count >= 8:
        return "saturated", (f"{competitor_count} competitor videos on it"
                             + (" and we posted on it recently" if our_recent_count else "") + ".")
    if age_hours > 336 and growing:
        return "resurgent", "Older subject, but engagement is climbing again."
    if age_hours <= 24 and competitor_count <= 2:
        return "emerging", "Under a day old and barely covered yet."
    if shrinking:
        return "fading", "Engagement is falling off."
    if velocity.accelerating:
        return "peaking", "Engagement is accelerating; today is the day."
    if growing:
        return "trending", "Engagement is climbing steadily."
    return "trending", "Holding a steady level of engagement."


# --------------------------------------------------------------------------- composite
DEFAULT_WEIGHTS = {
    "momentum": 0.22,            # how fast it is growing, ranked within its own source
    "audience_demand": 0.20,     # real questions and search interest
    "freshness": 0.16,           # how much life the topic has left
    "strategy_fit": 0.14,        # pillar gaps and live campaigns
    "competitor_proof": 0.12,    # someone has shown the angle works
    "originality": 0.10,         # nobody has flooded it yet
    "corroboration": 0.06,       # independent sources saying the same thing
}


@dataclass
class Scored:
    total: float
    factors: dict[str, dict]      # name -> {value, weight, points, why}
    penalties: dict[str, float]
    confidence: float             # how much of the scoring actually had data behind it

    def as_dict(self) -> dict:
        return {"total": round(self.total, 4), "factors": self.factors,
                "penalties": self.penalties, "confidence": round(self.confidence, 2)}


def combine(values: dict[str, float | None], weights: dict[str, float] | None = None,
            penalties: dict[str, float] | None = None, why: dict[str, str] | None = None) -> Scored:
    """Weighted sum over whichever factors have data, re-normalised so missing data is not a zero."""
    w = dict(weights or DEFAULT_WEIGHTS)
    present = {k: v for k, v in values.items() if v is not None and k in w}
    live_weight = sum(w[k] for k in present) or 1.0
    factors: dict[str, dict] = {}
    total = 0.0
    for key, value in present.items():
        share = w[key] / live_weight
        points = share * float(value)
        total += points
        factors[key] = {"value": round(float(value), 3), "weight": round(share, 3),
                        "points": round(points * 100, 1), "why": (why or {}).get(key, "")}
    for key in w:
        if key not in present:
            factors[key] = {"value": None, "weight": 0.0, "points": 0.0,
                            "why": (why or {}).get(key, "no data from the sources available")}
    pen = penalties or {}
    total -= sum(pen.values())
    confidence = sum(w[k] for k in present) / (sum(w.values()) or 1.0)
    return Scored(total=max(total, 0.0), factors=factors, penalties={k: round(v, 3) for k, v in pen.items()},
                  confidence=confidence)


def top_reasons(scored: Scored, limit: int = 3) -> list[str]:
    """The sentences shown under 'Why this ranks here', built from the numbers themselves."""
    ranked = sorted((f for f in scored.factors.values() if f["value"] is not None),
                    key=lambda f: f["points"], reverse=True)
    out = []
    for f in ranked[:limit]:
        if f["points"] <= 0:
            continue
        out.append(f"{f['why']} ({round(f['value'] * 100)}% of the maximum, {f['points']} points)"
                   if f["why"] else f"{round(f['value'] * 100)}% ({f['points']} points)")
    return out
