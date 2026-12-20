"""The suite runs on the fictional demo records, not on the scraped showcase."""

import pytest

from backend import storage
from backend.catalog import fixtures, plex_matches, posters

fixtures.PACK = "fixtures"
# Poster-language lookups run in background threads; a test must not reach TMDB through them.
posters.BACKGROUND = False
# Likewise the TMDB episode lists that Plex shows numbered by TheTVDB are matched through.
plex_matches.BACKGROUND = False


@pytest.fixture(autouse=True)
def close_library_engines(monkeypatch, request):
    """直接创建片库的测试不会进入 FastAPI 的 lifespan，用完也要释放连接池。"""
    create_engine = storage.create_engine

    def test_engine(*args, **kwargs):
        engine = create_engine(*args, **kwargs)
        request.addfinalizer(engine.dispose)
        return engine

    monkeypatch.setattr(storage, "create_engine", test_engine)
