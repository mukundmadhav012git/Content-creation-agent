"""Database engine, sessions and the agent run log."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import AgentRun, Base, ScoringWeights, utcnow
from .settings import get_settings

log = logging.getLogger(__name__)


@lru_cache
def get_engine() -> Engine:
    url = get_settings().database_url
    if not url.startswith("sqlite:///"):
        # A free Postgres allows few connections and this service shares them with LangGraph's
        # own pool. Keep the ceiling low and deliberate: one small web instance never needs
        # more, and exhausting the server's slots would take the dashboard down for everyone.
        # pool_recycle keeps us from handing out a connection the server has already dropped.
        # connect_timeout matters more than it looks: without it a TCP connect to a database
        # that is not answering blocks for the operating system's default, which is minutes.
        # This runs while a request is waiting, so it must fail fast and let the caller retry.
        return create_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2,
                             pool_recycle=300, pool_timeout=30,
                             connect_args={"connect_timeout": 10})
    Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    # One web process serves several requests at once, and a research run holds a write
    # transaction for a while. Default SQLite gives up immediately and raises "database is
    # locked"; WAL lets readers carry on during a write and busy_timeout makes writers wait
    # their turn instead of failing. A minute covers the longest write a research run holds.
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=60000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    return engine


@lru_cache
def _session_factory() -> sessionmaker:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def init_db(attempts: int = 4) -> None:
    """Create the schema, waiting out a database that is not ready yet.

    Before v1.4 this was a local file and could not fail. It is now a network call, and the
    moment it runs is the worst one: a container that has just started, on a host that may not
    have its private networking up yet. One refused connection must not take the service down,
    so try a few times before giving up.
    """
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            _init_db_once()
            return
        except IntegrityError:
            return          # another process created the tables first; that is success, not failure
        except ProgrammingError as exc:
            if "already exists" in str(exc).lower():
                return
            raise
        except OperationalError as exc:
            last = exc
            if attempt == attempts:
                break
            wait = 2 ** (attempt - 1)
            log.warning("database not ready (attempt %d/%d), retrying in %ds", attempt, attempts, wait)
            time.sleep(wait)
    raise last if last else RuntimeError("init_db failed")


def _init_db_once() -> None:
    Base.metadata.create_all(get_engine())
    try:
        added = ensure_columns()
        if added:
            log.info("added missing columns: %s", ", ".join(added))
    except Exception:  # noqa: BLE001  a self-heal failing must not stop the service booting
        log.exception("could not add missing columns")
    with session_scope() as s:
        if s.scalar(select(ScoringWeights).limit(1)) is None:
            from .brand import get_brand

            sc = get_brand().scoring
            s.add(ScoringWeights(version=1, weights=sc["default_weights"],
                                 risk_penalty=sc.get("risk_penalty", 0.5), is_active=True, created_by="brand_config"))


@contextmanager
def session_scope() -> Iterator[Session]:
    session = _session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def track_run(agent: str, **details):
    """Record every agent run (status, output count, tokens, errors) in agent_runs."""
    with session_scope() as s:
        run = AgentRun(agent=agent, details=details)
        s.add(run)
        s.flush()
        run_id = run.id
    record = {"items_out": 0, "llm_tokens": 0}
    try:
        yield record
        status, error = "success", None
    except Exception as exc:  # noqa: BLE001
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        log.exception("agent %s failed", agent)
        raise
    finally:
        with session_scope() as s:
            run = s.get(AgentRun, run_id)
            run.finished_at = utcnow()
            run.status = status
            run.error = error
            run.items_out = record["items_out"]
            run.llm_tokens = record["llm_tokens"]


def ensure_columns(engine=None) -> list[str]:
    """Add columns that newer code expects to a database created by an older version.

    SQLAlchemy's create_all makes missing tables but never alters existing ones, and this
    service redeploys onto whatever database is configured. Adding a nullable column is
    safe on both SQLite and Postgres; anything more complex is left to a real migration.
    """
    from sqlalchemy import inspect, text as sql_text

    from .models import Base

    eng = engine or get_engine()
    inspector = inspect(eng)
    existing = set(inspector.get_table_names())
    added: list[str] = []
    with eng.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing:
                continue
            have = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in have or column.primary_key:
                    continue
                ddl = column.type.compile(eng.dialect)
                default = ""
                if column.default is not None and getattr(column.default, "is_scalar", False):
                    value = column.default.arg
                    default = f" DEFAULT {value!r}" if isinstance(value, str) else f" DEFAULT {value}"
                conn.execute(sql_text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {ddl}{default}'))
                added.append(f"{table.name}.{column.name}")
    return added
