"""容器启动与服务关闭、健康探测和身份校验。"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from backend import auth, healthcheck, reset_password, server
from backend.app import create_app
from backend.selfupdate.layout import Layout

ROOT = Path(__file__).resolve().parent.parent


def _repo_file(name):
    for base in (ROOT, Path("/src")):
        candidate = base / name
        if candidate.is_file():
            return candidate
    pytest.skip(f"{name} is not present in this test layout")


def test_container_entrypoint_lf_and_safe_ownership():
    raw = _repo_file("entrypoint.sh").read_bytes()
    assert b"\r\n" not in raw, "entrypoint.sh must use LF line endings"
    text = raw.decode("utf-8")
    assert "chown -R" not in text
    assert "-xdev" in text
    assert 'export HOME=/tmp' in text
    assert 'gid="${PGID:-1000}"' in text


def test_compose_has_stop_grace_period():
    text = _repo_file("compose.yaml").read_text(encoding="utf-8")
    assert "stop_grace_period:" in text


def test_healthcheck_bypasses_env_proxy(monkeypatch):
    seen = {}

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeOpener:
        def open(self, url, timeout=None):
            seen["url"] = url
            seen["timeout"] = timeout
            return FakeResp()

    def fake_build_opener(*handlers):
        seen["handlers"] = handlers
        return FakeOpener()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ANIMEBD_LISTEN_HOST", "127.0.0.1")
    monkeypatch.setattr(healthcheck.urllib.request, "build_opener", fake_build_opener)
    assert healthcheck.main() == 0
    assert seen["url"].startswith("http://127.0.0.1:")
    assert any(
        isinstance(h, healthcheck.urllib.request.ProxyHandler) and h.proxies == {}
        for h in seen["handlers"]
    )


def test_origin_normalization_and_device_key_rotation():
    assert auth._origin_key("http", "example.com", 80) == auth._origin_key("http", "example.com", None)
    assert auth._origin_key("https", "example.com", 443) == auth._origin_key("https", "example.com", None)
    assert auth._origin_key("http", "example.com", 80) != auth._origin_key("https", "example.com", 443)

    store = Mock()
    store.one.return_value = None
    request = Mock(cookies={}, client=None)
    password = "a" * 1024
    sessions = auth.AdminSessions(store, password)
    assert sessions.verify(request, password.encode(), None)
    oversized = auth.AdminSessions(store, password + "a")
    assert not oversized.verify(request, (password + "a").encode(), None)
    tok = "A" * 43
    k1 = sessions.device_key(tok, None)
    k2 = sessions.device_key(tok, {"verifier": b"new-verifier"})
    assert k1 and k2 and k1 != k2


def test_server_shutdown_safe_before_serve_forever(monkeypatch):
    listener = Mock()
    shutdown = AsyncMock()
    monkeypatch.setattr(server.uvicorn.Server, "shutdown", shutdown)
    srv = server.SharedPortServer(None, listener, None)
    asyncio.run(srv.shutdown())
    listener.close.assert_called_once_with()
    shutdown.assert_awaited_once()


@pytest.mark.integration
def test_strangers_cannot_lock_out_a_known_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "owner-password")
    app = create_app(tmp_path, start_worker=False)
    good = {"username": "admin", "password": "owner-password"}
    bad = {**good, "password": "guess"}
    with TestClient(app) as owner, TestClient(app) as stranger:
        assert owner.post("/api/auth/login", json=good).status_code == 200
        assert owner.cookies.get("hoshi_device", path="/api/auth")
        owner.post("/api/auth/logout")
        for _ in range(8):
            assert stranger.post("/api/auth/login", json=bad).status_code == 401
        assert stranger.post("/api/auth/login", json=good).status_code == 429
        assert owner.post("/api/auth/login", json=good).status_code == 200
        # The device cookie alone opens nothing, and it has a limit of its own.
        owner.post("/api/auth/logout")
        assert owner.get("/api/settings").status_code == 401
        for _ in range(8):
            assert owner.post("/api/auth/login", json=bad).status_code == 401
        assert owner.post("/api/auth/login", json=good).status_code == 429
        stranger.cookies.set("hoshi_device", "x" * 43, path="/api/auth")
        assert stranger.post("/api/auth/login", json=good).status_code == 429


@pytest.mark.integration
def test_forgotten_web_password_can_be_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "bootstrap")
    login = {"username": "admin", "password": "bootstrap"}
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        assert client.post("/api/auth/login", json=login).status_code == 200
        change = {
            "current_password": "bootstrap",
            "new_password": "forgotten-one",
            "confirm_password": "forgotten-one",
        }
        assert client.post("/api/auth/password", json=change).status_code == 200
        token = client.post("/api/auth/tokens", json={"name": "agent", "scope": "full"}).json()["token"]
        bearer = {"Authorization": "Bearer " + token}
        client.post("/api/auth/logout")
        assert client.get("/api/health", headers=bearer).status_code == 200
        assert client.post("/api/auth/login", json=login).status_code == 401
    assert reset_password.reset(tmp_path / "live")
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        assert client.get("/api/health", headers=bearer).status_code == 401
        assert client.post("/api/auth/login", json=login).status_code == 200

    # 数据已由应用内更新的版本升级过：镜像自带的命令要转给那个版本执行。
    layout = Layout(tmp_path)
    package = layout.slot("99.0.0") / "app/backend"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "reset_password.py").write_text(
        "import os, pathlib, sys; pathlib.Path('ran').write_text(' '.join(sys.argv[1:])); sys.exit(7)"
    )
    (layout.slot("99.0.0") / "slot.json").write_text('{"version": "99.0.0"}')
    layout.point("current", "99.0.0")
    monkeypatch.setenv("ANIMEBD_STATE", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["reset_password", "--mode", "live"])
    monkeypatch.setattr(reset_password, "reset", Mock())
    with pytest.raises(SystemExit) as stopped:
        reset_password.main()
    assert stopped.value.code == 7 and (package.parent / "ran").read_text() == "--mode live"
    reset_password.reset.assert_not_called()


@pytest.mark.integration
def test_probe_program_cannot_be_chosen_from_the_web(tmp_path, monkeypatch):
    monkeypatch.setenv("FFPROBE_PATH", "/usr/bin/ffprobe")
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        assert client.put("/api/settings", json={"ffprobe": "/data/x"}).status_code == 422
        with app.state.library.store.tx() as run:
            run("INSERT OR REPLACE INTO settings VALUES(1,?)", ('{"ffprobe":"/data/x"}',))
        assert app.state.config()["ffprobe"] == "/usr/bin/ffprobe"
