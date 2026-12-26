"""U2 登录的离线回归。模拟简版入口、验证码与登录后主页。"""

from collections import deque
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

from backend import site_checks
from backend.app import create_app
from backend.transfers import search, u2_auth
from backend.transfers.torrents import TransferError
from tests.http_fixtures import serve_http
from tests.test_public_sources import finish
from tests.test_transfers import C

pytestmark = pytest.mark.integration

PORTAL = b"""<form method="post" action="takelogin.php" id="form-login">
<input type="hidden" name="login_type" value="email"/>
<img src="captcha.php?sid=12345678901234567890123456789012"/>
</form>"""
HOME = b"""<div id="info_block"><a href="userdetails.php?id=12">Example</a>
<a href="logout.php?key=test-signature">Logout</a></div>"""


@pytest.fixture
def u2_server(monkeypatch, tmp_path):
    posts = []
    active = {"uid=test-session", "uid=temporary-session"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, body, cookie=""):
            self.send_response(200)
            if cookie:
                self.send_header("Set-Cookie", cookie + "; HttpOnly; Path=/")
            self.end_headers()
            self.wfile.write(body)

        def redirect(self, location, cookie=""):
            self.send_response(302)
            self.send_header("Location", location)
            if cookie:
                self.send_header("Set-Cookie", cookie + "; HttpOnly; Path=/")
            self.end_headers()

        def do_GET(self):
            if self.path == "/portalbc.php":
                return self.answer(PORTAL, "PHPSESSID=test-challenge")
            if self.path == "/portal.php":
                return self.answer(PORTAL)
            if self.path.startswith("/captcha.php?sid="):
                assert self.headers["Cookie"] == "PHPSESSID=test-challenge"
                return self.answer(b"\x89PNG\r\n\x1a\nmock")
            if self.path == "/index.php" and active.intersection(self.headers.get("Cookie", "").split("; ")):
                active.discard("uid=temporary-session")
                return self.answer(HOME)
            self.redirect("/portal.php")

        def do_POST(self):
            assert self.path == "/takelogin.php"
            assert self.headers["Cookie"] == "PHPSESSID=test-challenge"
            if self.headers.get("Content-Type") != "application/x-www-form-urlencoded":
                return self.send_error(415)
            body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            posts.append(body)
            if body["captcha"] == ["ABCD"]:
                return self.redirect("/index.php", "uid=test-session")
            self.redirect("/portal.php")

    monkeypatch.setattr(u2_auth, "_ATTEMPTS", deque())
    monkeypatch.setattr(u2_auth, "_CHALLENGES", {})
    with serve_http(Handler) as base:
        monkeypatch.setattr(u2_auth, "BASE", base)
        monkeypatch.setattr(u2_auth, "_PORTAL", base + "/portalbc.php")
        with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
            yield client, client.app.state.data_dir, posts


def test_login_reuses_challenge_once_and_keeps_only_verified_session(u2_server):
    client, root, posts = u2_server
    challenge = client.post("/api/u2/captcha").json()
    assert challenge["image"].startswith("data:image/png;base64,")
    assert "test-challenge" not in str(challenge)
    login = {
        "method": "account", "challenge_id": challenge["challenge_id"], "captcha": "ABCD",
        "email": "example@example.invalid", "password": "private + 登录", "otp": "123456",
    }
    expected = {"connected": True, "method": "account", "username": "Example"}
    assert client.put("/api/u2", json=login).json() == expected
    assert client.post("/api/u2/test").json() == expected
    assert client.get("/api/u2").json() == expected
    saved = u2_auth.read(root)
    assert "uid=test-session" in saved["cookie"]
    assert not any(value in str(saved) for value in (login["email"], login["password"], login["otp"]))
    assert "test-session" not in client.get("/api/settings").text
    assert client.put("/api/u2", json=login).json()["code"] == "CAPTCHA_EXPIRED"
    assert posts == [{
        "login_type": ["email"], "username": [login["email"]], "password": [login["password"]],
        "otp_code": [login["otp"]], "captcha": [login["captcha"]],
    }]


def test_direct_u2_requests_follow_the_proxy_choice(u2_server, monkeypatch):
    client, root, _ = u2_server
    http, proxies = u2_auth.Http, []

    def record(**kwargs):
        proxies.append(kwargs.pop("proxy"))
        return http(**kwargs)

    monkeypatch.setattr(u2_auth, "Http", record)
    proxy = "http://lan-proxy:8080"
    for services, expected in ((["u2"], proxy), (["dmhy"], "")):
        proxies.clear()
        patch = {"proxy_mode": "custom", "proxy_url": proxy, "proxy_services": services}
        assert client.put("/api/settings", json=patch).is_success
        login = {
            "method": "account", "email": "example@example.invalid", "password": "test-only", "captcha": "ABCD",
            "challenge_id": client.post("/api/u2/captcha").json()["challenge_id"],
        }
        assert client.put("/api/u2", json=login).is_success
        assert client.post("/api/u2/test").is_success
        config = client.app.state.config()
        finish(root, config, search.start(root, config, C, {"sources": ["u2"], "query": "BDRip"}))
        assert site_checks._CHECKS["u2"](config)[0]
        # 验证码、提交登录、验证登录、测试、搜索、站点检测
        assert proxies == [expected] * 6


def test_failed_rebinding_preserves_cookie_and_expiry_removes_it(u2_server):
    client, root, _ = u2_server
    valid = {"method": "cookie", "cookie": "uid=temporary-session; pref=abc%20=="}
    assert client.put("/api/u2", json=valid).json() == {
        "connected": True, "method": "cookie", "username": "Example",
    }
    saved = u2_auth.read(root)
    bad = client.put("/api/u2", json={**valid, "cookie": "uid=bad\r\nAuthorization: test"})
    assert bad.status_code == 422 and "Authorization" not in bad.text
    invalid = client.put("/api/u2", json={**valid, "cookie": "uid=invalid-session"})
    assert invalid.status_code == 409 and "invalid-session" not in invalid.text
    assert u2_auth.read(root) == saved
    # 首次搜索被重定向到登录页后应立即停下，不再用失效凭据尝试其他别名。
    config = client.app.state.library.config()
    with patch.object(u2_auth, "get", wraps=u2_auth.get) as fetch:
        result = finish(root, config, search.start(root, config, C, {"sources": ["u2"]}))
    [state] = result["sources"]
    assert len(state["queries"]) > 1 and fetch.call_count == 1
    assert state["status"] == "auth_required" and not state["has_more"]
    assert "cookie" not in u2_auth.read(root)
    failure = client.post("/api/u2/test")
    assert failure.status_code == 409 and failure.json()["code"] == "AUTH_REQUIRED"
    assert "重新登录" in failure.json()["detail"]
    assert client.get("/api/u2").json() == {"connected": False, "method": "cookie", "expired": True}
    assert client.delete("/api/u2").json() == {"connected": False}
    assert not u2_auth.read(root)


def test_expiry_from_old_request_cannot_invalidate_new_session(u2_server, monkeypatch):
    client, root, _ = u2_server
    login = {"method": "cookie", "cookie": "uid=test-session"}
    assert client.put("/api/u2", json=login).is_success
    old = u2_auth.read(root)
    get = u2_auth.Http.get

    def rebind_before_reply(self, url, **kwargs):
        if url.endswith("/torrents.php"):
            assert client.put("/api/u2", json=login).is_success
        return get(self, url, **kwargs)

    monkeypatch.setattr(u2_auth.Http, "get", rebind_before_reply)
    with pytest.raises(TransferError) as error:
        u2_auth.get(old, "/torrents.php", {})
    assert error.value.code == "AUTH_REQUIRED"
    current = u2_auth.read(root)
    assert old["id"] != current["id"] and not current.get("expired")
    with pytest.raises(TransferError) as error:
        u2_auth.get(old, "/torrents.php", {})
    assert error.value.code == "CONFIG_CHANGED"
    assert u2_auth.read(root) == current


def test_login_failure_is_not_retried_and_limits_attempts(u2_server):
    client, root, posts = u2_server
    login = {
        "method": "account", "email": "example@example.invalid",
        "password": "test-only-no-retry", "captcha": "ABCE",
    }
    for _ in range(5):
        login["challenge_id"] = client.post("/api/u2/captcha").json()["challenge_id"]
        failure = client.put("/api/u2", json=login)
        assert failure.json()["code"] == "AUTH_REQUIRED" and login["password"] not in failure.text
    login["challenge_id"] = client.post("/api/u2/captcha").json()["challenge_id"]
    assert client.put("/api/u2", json=login).status_code == 429
    assert len(posts) == 5 and not u2_auth.read(root)
