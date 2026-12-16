"""Operational data model (SQLAlchemy). Runs on SQLite locally and Postgres in production.

Table names follow the Research database design (db/research_schema_full.sql).
That file is the fuller analytical schema (pgvector, snapshots per trend, views);
these models are the subset the running agents read and write.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores UTC as naive timestamps and returns timezone-aware values, identically on SQLite and Postgres."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- research layer
class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("platform", "handle"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    platform: Mapped[str] = mapped_column(String(32))
    handle: Mapped[str] = mapped_column(String(255))
    source_type: Mapped[str] = mapped_column(String(32), default="discovered")  # discovered|competitor|own|restricted
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class RawItem(Base):
    __tablename__ = "raw_items"
    __table_args__ = (UniqueConstraint("platform", "external_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), nullable=True)
    platform: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(255))
    item_type: Mapped[str] = mapped_column(String(32))
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_handle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)          # latest metrics
    compliance_flags: Mapped[list] = mapped_column(JSON, default=list)


class MetricSnapshot(Base):
    __tablename__ = "item_metrics_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("raw_items.id", ondelete="CASCADE"))
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)


class Trend(Base):
    __tablename__ = "trends"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    pillar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    niche: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="emerging")      # emerging|rising|peaking|fading
    compliance_risk: Mapped[str] = mapped_column(String(16), default="low")  # low|review|blocked
    item_ids: Mapped[list] = mapped_column(JSON, default=list)
    platforms: Mapped[list] = mapped_column(JSON, default=list)
    questions: Mapped[list] = mapped_column(JSON, default=list)
    region: Mapped[str | None] = mapped_column(String(64), nullable=True)   # estimated from post language/content
    velocity: Mapped[float] = mapped_column(Float, default=0.0)
    velocity_prev: Mapped[float | None] = mapped_column(Float, nullable=True)   # last run, for acceleration
    engagement: Mapped[float] = mapped_column(Float, default=0.0)
    lifecycle: Mapped[str] = mapped_column(String(16), default="emerging")      # see scoring.LIFECYCLES
    lifecycle_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(24), default="news")           # freshness.POLICIES key
    event_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)   # when it actually happened
    freshness: Mapped[dict] = mapped_column(JSON, default=dict)
    sources_count: Mapped[int] = mapped_column(Integer, default=0)              # independent outlets saying it
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Video(Base):
    """Own and competitor videos (Competitor Researcher group)."""
    __tablename__ = "videos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("raw_items.id"), unique=True)
    owner_type: Mapped[str] = mapped_column(String(16))   # own|competitor
    platform: Mapped[str] = mapped_column(String(32))
    handle: Mapped[str] = mapped_column(String(255))
    views: Mapped[int | None] = mapped_column(Integer, nullable=True)
    engagement: Mapped[int] = mapped_column(Integer, default=0)
    followers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    viral_score: Mapped[float] = mapped_column(Float, default=0.0)
    is_viral: Mapped[bool] = mapped_column(Boolean, default=False)
    format_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    hook_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class Hook(Base):
    __tablename__ = "hooks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(16))      # competitor|own|generated
    pattern: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pillar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score: Mapped[float] = mapped_column(Float, default=0.5)
    times_used: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ScoringWeights(Base):
    __tablename__ = "scoring_weights"
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    weights: Mapped[dict] = mapped_column(JSON)
    risk_penalty: Mapped[float] = mapped_column(Float, default=0.5)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(64), default="default")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Topic(Base):
    __tablename__ = "topics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    angle: Mapped[str | None] = mapped_column(Text, nullable=True)
    pillar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trend_id: Mapped[int | None] = mapped_column(ForeignKey("trends.id"), nullable=True)
    suggested_format: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score_total: Mapped[float] = mapped_column(Float, default=0.0)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    weights_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    compliance_risk: Mapped[str] = mapped_column(String(16), default="low")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)   # research pack for the Script group
    status: Mapped[str] = mapped_column(String(16), default="candidate")  # candidate|selected|rejected|scripted|published|expired
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(24), default="news")      # freshness.POLICIES key
    lifecycle: Mapped[str] = mapped_column(String(16), default="emerging")
    why_now: Mapped[str | None] = mapped_column(Text, nullable=True)
    audience: Mapped[str | None] = mapped_column(String(160), nullable=True)
    platform_fit: Mapped[list] = mapped_column(JSON, default=list)          # ["youtube_shorts", "instagram_reels"]
    language: Mapped[str] = mapped_column(String(16), default="hinglish")
    valid_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    publish_window: Mapped[dict] = mapped_column(JSON, default=dict)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)           # share of factors that had data
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


# ---------------------------------------------------------------- content pipeline
class ContentJob(Base):
    __tablename__ = "content_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"))
    status: Mapped[str] = mapped_column(String(32), default="created")
    # created|scripting|compliance_failed|video|editing|awaiting_approval|revising|approved|scheduled|published|rejected|failed
    script: Mapped[dict] = mapped_column(JSON, default=dict)
    compliance: Mapped[dict] = mapped_column(JSON, default=dict)
    hook_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw_video_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_video_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumbnail_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    revisions: Mapped[int] = mapped_column(Integer, default=0)
    history: Mapped[list] = mapped_column(JSON, default=list)
    freshness: Mapped[dict] = mapped_column(JSON, default=dict)      # freshness.ScriptCheck at generation time
    valid_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revalidated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revalidation: Mapped[dict] = mapped_column(JSON, default=dict)   # what changed since it was written
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("content_jobs.id"))
    decision: Mapped[str] = mapped_column(String(16))     # approve|reject
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)  # script|video|compliance|other
    feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class PublishedContent(Base):
    __tablename__ = "published_content"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("content_jobs.id"))
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id"), nullable=True)
    hook_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    platform: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled|published|failed
    scheduled_for: Mapped[datetime] = mapped_column(UTCDateTime())
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class ContentPerformance(Base):
    __tablename__ = "content_performance"
    __table_args__ = (UniqueConstraint("content_id", "hours_since_post"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_id: Mapped[int] = mapped_column(ForeignKey("published_content.id", ondelete="CASCADE"))
    hours_since_post: Mapped[int] = mapped_column(Integer)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    items_out: Mapped[int] = mapped_column(Integer, default=0)
    llm_tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class AudienceQuestion(Base):
    """A real question a viewer asked, kept in their own words."""

    __tablename__ = "audience_questions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128), unique=True)
    platform: Mapped[str] = mapped_column(String(32), default="youtube")
    text: Mapped[str] = mapped_column(Text)
    normalised: Mapped[str | None] = mapped_column(Text, nullable=True)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    asked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    source_item_id: Mapped[int | None] = mapped_column(ForeignKey("raw_items.id"), nullable=True)
    source_handle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    collected_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class SourceHealth(Base):
    """Whether each research feed answered on the last run. An empty feed is an error,
    not an absence of news, so the dashboard has to be able to say which ones were silent."""

    __tablename__ = "source_health"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    platform: Mapped[str] = mapped_column(String(32))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    items: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
