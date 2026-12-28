"""The suite runs offline, on the fictional records and simulated downloads."""

from functools import partialmethod

import api_shapes
import pytest
from starlette.testclient import TestClient

from backend import app, directory_probe, storage
from backend.catalog import matching, plex_matches, posters
from backend.media import publish

# A server always runs for real; only code can start the offline simulation. The suite
# pins the default here so that a bare create_app() in a test gets the simulation.
app.DEFAULT_MODE = "demo"
# Poster-language lookups run in background threads; a test must not reach TMDB through them.
posters.BACKGROUND = False
# Likewise the TMDB episode lists that Plex shows numbered by TheTVDB are matched through.
plex_matches.BACKGROUND = False
# And the Bangumi-to-TMDB id table, which a real-mode match would start downloading from GitHub.
matching.BACKGROUND = False
# 临时目录不在挂载卷上；在容器里跑测试时，不按「目录没挂载」拦下来。
directory_probe._in_container = lambda: False
# 测试客户端默认自称 testclient、访问 http://testserver；改成本机浏览器的样子（127.0.0.1 打开
# http://localhost），应用就不用专门认识测试。个别用例自己传 base_url 或 client 时以它们为准。
TestClient.__init__ = partialmethod(
    TestClient.__init__, base_url="http://localhost", client=("127.0.0.1", 50000)
)

_send = TestClient.request


def _send_and_check(self, method, url, *args, **kwargs):
    """每个 200 响应都和路由文档里写的形状对一遍：接口只写文档不校验，改了返回值要有人发现。"""
    response = _send(self, method, url, *args, **kwargs)
    api_shapes.check_documented(self.app, method, response)
    return response


TestClient.request = _send_and_check


@pytest.fixture(autouse=True)
def close_library_engines(monkeypatch, request):
    """直接创建片库的测试不会进入 FastAPI 的 lifespan，用完也要释放连接池。"""
    create_engine = storage.create_engine

    def test_engine(*args, **kwargs):
        engine = create_engine(*args, **kwargs)
        request.addfinalizer(engine.dispose)
        return engine

    monkeypatch.setattr(storage, "create_engine", test_engine)


@pytest.fixture
def buffered_copy(monkeypatch):
    """这里没有核内复制（copy_file_range）：暂存副本用缓冲读写来写，用例才能在复制中途插手。"""
    monkeypatch.setattr(publish, "_copy_file_range_all", lambda source, out, size: None)
