import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh SQLite database, media folder and mock integrations for every test."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("ENV", "local")
    monkeypatch.setenv("FORCE_MOCK", "true")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.delenv("CHECKPOINT_DATABASE_URL", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)
    from shoonya_agent import brand, db, settings

    for fn in (settings.get_settings, brand.get_brand, db.get_engine, db._session_factory):
        fn.cache_clear()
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
