"""Runtime settings, read from environment variables or a .env file.

Every external integration runs in MOCK mode until its credentials are set,
so the whole pipeline works end to end on a laptop with no accounts at all.
Set FORCE_MOCK=true to keep everything mocked even when keys are present.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "local"                      # local | staging | prod
    brand_config: str = "config/brand/shoonya.yaml"
    api_key: str | None = None              # required header X-API-Key for the internal API (set in prod)

    # Storage
    database_url: str = "sqlite:///./data/shoonya.db"
    checkpoint_database_url: str | None = None   # Postgres URL for LangGraph checkpoints (required in prod)
    media_dir: str = "./data/media"
    s3_bucket: str | None = None
    aws_region: str = "ap-south-1"
    public_base_url: str = "http://localhost:8000"

    # LLM. Gemini does the high-volume mechanical work; Claude writes the scripts people read.
    anthropic_api_key: str | None = None
    llm_model: str = "claude-haiku-5-5"
    llm_max_tokens: int = 4000
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"       # fast and cheap: labelling, clustering, questions
    gemini_quality_model: str = "gemini-3.5-flash-lite"   # used when Claude is unavailable for writing

    # Research and competitor data
    youtube_api_key: str | None = None
    x_bearer_token: str | None = None
    google_news_enabled: bool = False   # Google News' feed terms describe personal, non-commercial use;
                                        # publisher RSS covers the same ground, so this stays off until legal says yes
    research_feeds_enabled: bool = True
    exchange_feeds_enabled: bool = False   # NSE/Moneycontrol/Business Standard refuse cloud addresses;
                                           # switch on only if this runs from an Indian connection
    youtube_comments_enabled: bool = True
    market_holidays: list[str] = []     # official NSE holiday dates (YYYY-MM-DD) for the current year

    # Publishing (Meta: Instagram + Facebook, LinkedIn, YouTube upload)
    meta_access_token: str | None = None
    instagram_user_id: str | None = None
    facebook_page_id: str | None = None
    linkedin_access_token: str | None = None
    linkedin_org_id: str | None = None
    youtube_oauth_refresh_token: str | None = None
    youtube_oauth_client_id: str | None = None
    youtube_oauth_client_secret: str | None = None

    # Video generation
    avatar_vendor: str = "mock"
    avatar_api_key: str | None = None

    # Approval
    slack_bot_token: str | None = None
    slack_signing_secret: str | None = None
    slack_approval_channel: str | None = None

    force_mock: bool = False
    real_data: bool = True                  # true: never use sample data; YouTube falls back to public feeds without a key
    daily_token_budget: int = 150_000        # model tokens per day; costly buttons stop when reached (protects credit)
    run_scheduler: bool = False             # run all agent cycles inside the API process (single-instance hosting)

    @field_validator("database_url", mode="after")
    @classmethod
    def _sqlalchemy_driver(cls, value: str) -> str:
        """Hosting providers hand out postgres:// or postgresql:// URLs. SQLAlchemy 2 refuses the
        first outright and reaches for psycopg2 on the second, which this project does not ship -
        so a perfectly good connection string would take the service down on boot. Name the driver
        we actually depend on, and leave every other kind of URL alone."""
        if not value:
            return value
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix):]
        return value

    @field_validator("checkpoint_database_url", mode="after")
    @classmethod
    def _libpq_url(cls, value: str | None) -> str | None:
        """This one goes to psycopg's own connection pool, not to SQLAlchemy, and psycopg does not
        understand SQLAlchemy's +driver suffix. Same provider URL, opposite treatment: plain
        postgresql://, with any suffix taken back off."""
        if not value:
            return value
        if value.startswith("postgresql+psycopg://"):
            return "postgresql://" + value[len("postgresql+psycopg://"):]
        if value.startswith("postgres://"):
            return "postgresql://" + value[len("postgres://"):]
        return value

    @field_validator("*", mode="before")
    @classmethod
    def _clean(cls, v):
        """Pasted secrets often carry spaces, line breaks or quotes; strip them."""
        if isinstance(v, str):
            v = v.strip().strip('"').strip("'").strip()
            return v
        return v

    def live(self, *values: str | None) -> bool:
        """True when every given credential is set and mocks are not forced."""
        return (not self.force_mock) and all(bool(v) for v in values)


@lru_cache
def get_settings() -> Settings:
    return Settings()
