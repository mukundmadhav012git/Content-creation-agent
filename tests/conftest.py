import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh database, media folder and mock integrations for every test.

    SQLite by default, so the suite needs nothing installed. Set TEST_DATABASE_URL to a
    Postgres URL and the same tests run against Postgres instead, which is how we check that
    production's database behaves like the one we develop on. Tables are dropped and rebuilt
    per test so the two paths isolate the same way.
    """
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("ENV", "local")
    monkeypatch.setenv("FORCE_MOCK", "true")
    external = os.environ.get("TEST_DATABASE_URL")
    monkeypatch.setenv("DATABASE_URL", external or f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.delenv("CHECKPOINT_DATABASE_URL", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)
    from shoonya_agent import brand, db, settings

    for fn in (settings.get_settings, brand.get_brand, db.get_engine, db._session_factory):
        fn.cache_clear()
    if external:
        from shoonya_agent.models import Base

        Base.metadata.drop_all(db.get_engine())
    yield tmp_path
    for fn in (settings.get_settings, brand.get_brand, db.get_engine, db._session_factory):
        fn.cache_clear()


@pytest.fixture()
def pipeline(env):
    from shoonya_agent.pipeline import Pipeline

    return Pipeline()


@pytest.fixture()
def brand(env):
    from shoonya_agent.brand import get_brand

    return get_brand()


os.environ.setdefault("FORCE_MOCK", "true")
