import base64
import hashlib
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend import auth, operations
from backend.app import create_app

pytestmark = pytest.mark.integration


def test_login_session_persists_and_logout_revokes(tmp_path, monkeypatch):
    # 上限内最长的初始密码，网页登录和命令行认证都应接受。
    secret = "browser-regression-secret".ljust(1024, "a")
    body = {"username": "admin", "password": secret}
    # 多一个字节时，即使输入值和环境配置完全相同也不能登录。
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", secret + "x")
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        oversized = client.post("/api/auth/login", json={**body, "password": secret + "x"})
        assert oversized.status_code == 401 and not oversized.cookies
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", secret)
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        status = client.get("/api/auth/session")
        assert status.json() == {"authenticated": False, "required": True}
        assert status.headers["Cache-Control"] == "no-store"
        page = client.get("/")
        assert page.status_code in (200, 503) and "www-authenticate" not in page.headers
        for path in ("/api/settings", "/api/health", "/openapi.json"):
            denied = client.get(path)
            assert (
                denied.status_code == 401
                and denied.headers["X-Hoshi-Auth"] == "required"
            )
            assert "www-authenticate" not in denied.headers
        bad = client.post("/api/auth/login", json={**body, "password": "wrong"})
        assert (
            bad.status_code == 401
            and not bad.cookies
            and "www-authenticate" not in bad.headers
        )
        signed = client.post("/api/auth/login", json=body, headers={"Origin": "http://localhost:80"})
        cookie = signed.cookies[auth.COOKIE]
        assert signed.json() == {"authenticated": True, "required": True}
        assert all(
            s in signed.headers["set-cookie"].lower()
            for s in ("httponly", "samesite=strict", "path=/")
        )
        assert cookie not in signed.text and "browser-regression-secret" not in signed.text
        assert client.get("/api/settings").status_code == 200
        assert client.get("/api/auth/session").json()["authenticated"]
        with client.app.state.library.store.tx() as run:
            stored = run("SELECT token_key FROM browser_sessions").scalar_one()
        assert stored not in (cookie, secret)

    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        client.cookies.set(auth.COOKIE, cookie)
        assert client.get("/api/settings").status_code == 200
        assert client.post("/api/auth/logout").json() == {
            "authenticated": False,
            "required": True,
        }
        assert (
            client.get(
                "/api/settings", headers={"Cookie": f"{auth.COOKIE}={cookie}"}
            ).status_code
            == 401
        )
        basic = base64.b64encode(("admin:" + secret).encode()).decode()
        old_browser_headers = {
            "Authorization": "Basic " + basic,
            "X-Hoshi-Client": "browser",
        }
        assert not client.get("/api/auth/session", headers=old_browser_headers).json()[
            "authenticated"
        ]
        assert (
            client.get("/api/settings", headers=old_browser_headers).status_code == 401
        )
        assert (
            client.get(
                "/api/health", headers={"Authorization": "Basic " + basic}
            ).status_code
            == 200
        )


def test_session_expiry_password_rotation_and_cross_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "before-rotation")
    body = {"username": "admin", "password": "before-rotation"}
    with TestClient(
        create_app(tmp_path, start_worker=False), base_url="https://testserver"
    ) as client:
        for bad_headers in (
            {"Origin": "https://other.invalid"},
            {"Origin": "http://testserver:80"},
            {"Origin": "http://testserver"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert (
                client.post(
                    "/api/auth/login", headers=bad_headers, json=body
                ).status_code
                == 403
            )
        signed = client.post(
            "/api/auth/login", json=body, headers={"Origin": "https://testserver:443"}
        )
        assert (
            signed.status_code == 200
            and "secure" in signed.headers["set-cookie"].lower()
        )
        assert (
            client.post(
                "/api/auth/logout", headers={"Origin": "https://outside.invalid"}
            ).status_code
            == 403
        )
        assert client.get("/api/settings").status_code == 200
        with client.app.state.library.store.tx() as run:
            run("UPDATE browser_sessions SET expires=?", (time.time() - 1,))
        # 数据库变更记号暂时不可读时也要查库，不能沿用过期前的登录状态。
        with monkeypatch.context() as patch:
            patch.setattr(auth, "change_stamp", lambda _: None)
            assert not client.get("/api/auth/session").json()["authenticated"]
        assert client.get("/api/settings").status_code == 401
        cookie = client.post(
            "/api/auth/login", json=body, headers={"Origin": "https://testserver"}
        ).cookies[auth.COOKIE]
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "after-rotation")
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        client.cookies.set(auth.COOKIE, cookie)
        assert client.get("/api/settings").status_code == 401


def test_loopback_without_password_keeps_its_existing_behavior(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMEBD_ADMIN_PASSWORD", raising=False)
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        assert client.get("/api/auth/session").json() == {
            "authenticated": True,
            "required": False,
        }
        assert client.get("/api/settings").status_code == 200
        assert client.post("/api/auth/password", json={}).status_code == 409
        assert client.post("/api/auth/tokens", json={"name": "a", "scope": "read"}).status_code == 409
        assert not client.post("/api/auth/login", json={}).cookies
        assert (
            client.get("/api/auth/session", headers={"Host": "nas.invalid"}).status_code
            == 403
        )


@pytest.fixture
def owner(tmp_path, monkeypatch):
    """已登录的管理员，和一个按档位建令牌、返回请求头的函数。"""
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "token-owner-password")
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        login = {"username": "admin", "password": "token-owner-password"}
        client.post("/api/auth/login", json=login).raise_for_status()

        def issue(scope, **extra):
            body = {"name": f"{scope} agent", "scope": scope, **extra}
            reply = client.post("/api/auth/tokens", json=body)
            assert reply.status_code == 200, reply.text
            assert reply.headers["Cache-Control"] == "no-store"
            return {"Authorization": "Bearer " + reply.json()["token"]}, reply.json()["item"]["id"]

        yield client, issue


def test_token_scopes_are_enforced_by_the_server(owner):
    client, issue = owner
    read, operate, full = (issue(scope)[0] for scope in ("read", "operate", "full"))
    work = {
        "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "keys": [f"S01E{i:02d}" for i in range(1, 13)],
    }

    def refused(method, path, headers, needed, **kwargs):
        reply = client.request(method, path, headers=headers, **kwargs)
        assert reply.status_code == 403, reply.text
        assert (reply.json()["code"], reply.json()["required"]) == ("TOKEN_SCOPE", needed)

    # 客户端同时带着管理员的 Cookie：令牌的权限不会因此变大。
    index = client.get("/api/operations", headers=read)
    assert index.json()["scope"] == "read" and client.get("/api/operations").json()["scope"] == "login"
    assert client.head("/openapi.json", headers=read).status_code != 403
    refused("POST", "/api/collections", read, "operate", json=work)
    made = client.post("/api/collections", headers=operate, json=work)
    assert made.status_code == 200, made.text
    cid = made.json()["id"]
    assert client.get(f"/api/collections/{cid}", headers=read).status_code == 200
    assert client.post(f"/api/collections/{cid}/pause", headers=operate).status_code == 200
    history = client.get("/api/activity").json()["items"]
    assert any("来自访问令牌「operate agent」" in item["detail"] for item in history)
    refused("DELETE", f"/api/collections/{cid}", operate, "full")
    # 只看不改的接口里，会把已保存密钥发往指定地址的，也要完全控制。
    refused("POST", "/api/settings/test", operate, "full", json={"service": "qb"})
    refused("PUT", "/api/settings", operate, "full", json={})
    refused("GET", "/api/not-listed", operate, "full")
    assert client.put("/api/settings", headers=full, json={}).status_code == 200
    assert client.delete(f"/api/collections/{cid}", headers=full).status_code == 200
    refused("GET", "/api/auth/tokens", full, "login")
    refused("POST", "/api/auth/tokens", full, "login", json={"name": "x", "scope": "full"})
    refused("POST", "/api/auth/password", full, "login", json={})

    # 目录里标的档位就是拦截用的档位，而且不低于影响程度要求的。
    floor = {"read": 0, "write": 1, "destructive": 2}
    rank = {"read": 0, "operate": 1, "full": 2, "login": 3}
    for item in index.json()["items"]:
        path = item["path"].replace("{", "").replace("}", "")
        enforced = operations.required_access(item["method"], path)
        assert rank[enforced] >= rank[item["access"]] >= floor[item["effect"]], item["name"]


def test_tokens_are_hashed_expire_and_can_be_revoked(owner):
    client, issue = owner
    store = client.app.state.library.store
    headers, ident = issue("read")
    token = headers["Authorization"].removeprefix("Bearer ")
    row = store.one("SELECT * FROM access_tokens WHERE id=?", (ident,))
    assert row["token_key"] == hashlib.sha256(token.encode()).hexdigest()
    listed = client.get("/api/auth/tokens")
    assert token not in listed.text and row["token_key"] not in listed.text
    assert token not in client.get("/api/activity").text
    assert 89 < (listed.json()["items"][0]["expires"] - time.time()) / 86400 <= 90
    for body in ({"name": " ", "scope": "read"}, {"name": "a", "scope": "root"}, {"name": "a"}):
        assert client.post("/api/auth/tokens", json=body).status_code == 422

    # 换了密码、清掉 Cookie 以后令牌照常可用；并发请求不会像 Basic 那样被限次。
    change = {"current_password": "token-owner-password", "new_password": "another-password",
              "confirm_password": "another-password"}
    assert client.post("/api/auth/password", json=change).status_code == 200
    cookie = client.cookies[auth.COOKIE]
    client.cookies.clear()
    with ThreadPoolExecutor(20) as pool:
        replies = pool.map(lambda _: client.get("/api/health", headers=headers).status_code, range(20))
        assert set(replies) == {200}
    assert store.one("SELECT last_used FROM access_tokens WHERE id=?", (ident,))["last_used"]
    session = client.get("/api/auth/session", headers=headers).json()
    assert session == {"required": True, "authenticated": True, "scope": "read"}

    def rejected(value):
        reply = client.get("/api/health", headers={"Authorization": "Bearer " + value})
        return reply.status_code == 401 and reply.json().get("code") == "TOKEN_INVALID"

    assert rejected("hoshi_made-up")
    client.cookies.set(auth.COOKIE, cookie)
    # 反向代理自己加的 Bearer 不是访问令牌，不影响网页登录。
    assert client.get("/api/health", headers={"Authorization": "Bearer proxy"}).status_code == 200
    with store.tx() as run:
        run("UPDATE access_tokens SET expires=? WHERE id=?", (time.time() - 1, ident))
    assert rejected(token)
    lasting, second = issue("read", expires_days=None)
    assert client.get("/api/health", headers=lasting).status_code == 200
    assert client.delete(f"/api/auth/tokens/{second}").status_code == 200
    assert rejected(lasting["Authorization"].removeprefix("Bearer "))
    assert client.delete(f"/api/auth/tokens/{second}").status_code == 404


@pytest.mark.slow
def test_account_password_rotation_revokes_sessions_and_persists(tmp_path, monkeypatch):
    original, replacement = "bootstrap-pass", "新🔑p@ssword:21"
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", original)
    monkeypatch.setenv("ANIMEBD_BIND", "0.0.0.0")
    body = dict(
        current_password=original,
        new_password=replacement,
        confirm_password=replacement,
    )
    login = dict(username="admin", password=original)
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/api/health").status_code == 401
        assert client.post("/api/auth/password", json=body).status_code == 401
        first = client.post("/api/auth/login", json=login).cookies[auth.COOKIE]
        client.cookies.clear()
        second = client.post("/api/auth/login", json=login).cookies[auth.COOKIE]
        assert first != second
        device = client.cookies.get(auth.DEVICE_COOKIE, path="/api/auth")
        sessions = auth.AdminSessions(client.app.state.library.store, original)
        old_key = sessions.device_key(device, sessions.credential())
        for patch, status in (
            ({"current_password": "wrong"}, 400),
            ({"new_password": "short"}, 422),
            ({"confirm_password": "different"}, 422),
            ({"new_password": original, "confirm_password": original}, 422),
        ):
            reply = client.post("/api/auth/password", json={**body, **patch})
            assert reply.status_code == status
            assert reply.json()["settings"] == {"section": "account", "panel": "password"}
            assert reply.json()["field"] == next(iter(patch))
            assert original not in reply.text and replacement not in reply.text
        rejected = client.post("/api/auth/password", json=[replacement])
        assert rejected.status_code == 422 and replacement not in rejected.text
        assert (
            client.post(
                "/api/auth/password",
                json=body,
                headers={"Origin": "https://other.invalid"},
            ).status_code
            == 403
        )
        assert client.get("/api/auth/session").json()["authenticated"]
        changed = client.post("/api/auth/password", json=body)
        assert (
            changed.status_code == 200
            and changed.headers["Cache-Control"] == "no-store"
        )
        third = changed.cookies[auth.COOKIE]
        assert third not in {first, second}
        new_key = sessions.device_key(device, sessions.credential())
        assert old_key and new_key and old_key != new_key
        assert original not in changed.text and replacement not in changed.text

        # 改密后两个浏览器同时刷新登录状态，只有收到新 Cookie 的浏览器仍可访问。
        both = threading.Barrier(2, timeout=5)
        read = sessions.store.one

        def concurrent_read(sql, *args):
            if "admin_password" in sql:
                both.wait()
            return read(sql, *args)

        def authenticated(cookie):
            headers = {"Cookie": f"{auth.COOKIE}={cookie}"}
            return client.get("/api/auth/session", headers=headers).json()["authenticated"]

        with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
            patch.setattr(sessions.store, "one", concurrent_read)
            assert list(pool.map(authenticated, (first, third))) == [False, True]
        assert client.get("/api/auth/session").json()["authenticated"]
        with client.app.state.library.store.tx() as run:
            assert run("SELECT count(*) FROM browser_sessions").scalar_one() == 1
            salt, verifier = run("SELECT salt,verifier FROM admin_password").one()
            assert (
                len(salt) >= 16
                and len(verifier) == 32
                and verifier != replacement.encode()
            )
        client.cookies.clear()
        for stale in (first, second):
            assert (
                client.get(
                    "/api/settings", headers={"Cookie": f"{auth.COOKIE}={stale}"}
                ).status_code
                == 401
            )
        assert client.get("/api/settings", auth=("admin", original)).status_code == 401
        assert client.post("/api/auth/login", json=login).status_code == 401
    for env in ("stale-bootstrap-secret", None):
        if env:
            monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", env)
        else:
            monkeypatch.delenv("ANIMEBD_ADMIN_PASSWORD")
        with TestClient(create_app(tmp_path, start_worker=False)) as client:
            assert client.get("/api/auth/session").json() == {
                "required": True,
                "authenticated": False,
            }
            assert (
                client.get(
                    "/api/settings", headers={"Cookie": f"{auth.COOKIE}={third}"}
                ).status_code
                == 200
            )
            assert (
                client.get("/api/settings", auth=("admin", env or original)).status_code
                == 401
            )
            assert (
                client.get("/api/settings", auth=("admin", replacement)).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/auth/login", json={**login, "password": replacement}
                ).status_code
                == 200
            )


def test_account_password_checks_throttled(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "current")
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        client.post(
            "/api/auth/login", json={"username": "admin", "password": "current"}
        ).raise_for_status()
        body = dict(
            current_password="incorrect",
            new_password="long-password",
            confirm_password="long-password",
        )
        for _ in range(8):
            assert client.post("/api/auth/password", json=body).status_code == 400
        limited = client.post("/api/auth/password", json=body)
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
        assert client.get("/api/health").status_code == 200
        # A browser that has signed in before is counted apart from its address.
        client.cookies.clear()
        for _ in range(8):
            assert (
                client.get("/api/health", auth=("admin", "incorrect")).status_code
                == 401
            )
        assert client.get("/api/health", auth=("admin", "incorrect")).status_code == 429


def test_upgrade_from_existing_pre_login_database(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL

    from backend import storage

    state = tmp_path / "live"
    state.mkdir()
    engine = create_engine(
        URL.create("sqlite", database=str(state / "library.sqlite3"))
    )
    config = Config()
    config.set_main_option(
        "script_location", str(Path(storage.__file__).with_name("migrations"))
    )
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "0001")
        conn.exec_driver_sql(
            "INSERT INTO settings(id,value) VALUES (1,?)",
            ('{"default_provider":"tvdb"}',),
        )
    engine.dispose()
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "migration-test")
    with TestClient(create_app(tmp_path, mode="live", start_worker=False)) as client:
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "migration-test"},
            ).status_code
            == 200
        )
        assert client.get("/api/settings").json()["default_provider"] == "tvdb"


@pytest.mark.slow
def test_chrome_login_deep_link_reload_and_logout(tmp_path, monkeypatch):
    import os

    binary = os.environ.get("ANIMEBD_ACCEPTANCE_CHROME")
    if not binary:
        pytest.skip("set ANIMEBD_ACCEPTANCE_CHROME to exercise the browser login")
    playwright = pytest.importorskip("playwright.sync_api")
    assert Path(binary).is_file()
    for key in list(os.environ):
        if key.startswith("ANIMEBD_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "browser-login-only")
    app = create_app(tmp_path, "demo", start_worker=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert time.monotonic() < deadline
                time.sleep(0.03)
            with playwright.sync_playwright() as pw:
                with pw.chromium.launch(
                    executable_path=binary, headless=True
                ) as browser:
                    page = browser.new_page(viewport={"width": 390, "height": 844})
                    page.goto(base + "/#/wall")
                    expect = playwright.expect
                    heading = page.get_by_role("heading", name="星轨片库")
                    expect(heading).to_be_visible()
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    )
                    password = page.get_by_label("密码", exact=True)
                    password.fill("wrong")
                    page.get_by_role("button", name="登录", exact=True).click()
                    expect(page.get_by_role("alert")).to_have_text("密码不正确")
                    password.fill("browser-login-only")
                    page.get_by_role("button", name="显示密码").click()
                    expect(password).to_have_attribute("type", "text")
                    page.get_by_role("button", name="登录", exact=True).click()
                    expect(
                        page.get_by_role("heading", name="新番海报墙")
                    ).to_be_visible()
                    page.reload()
                    expect(
                        page.get_by_role("heading", name="新番海报墙")
                    ).to_be_visible()
                    assert auth.COOKIE not in page.evaluate("document.cookie")
                    page.goto(base + "/#/settings")
                    # 窄屏分区收在顶部的选择抽屉里。
                    page.get_by_role("button", name="切换设置分区").click()
                    page.get_by_role("dialog", name="设置分区").get_by_role(
                        "button", name="账户管理", exact=True
                    ).click()
                    current = page.get_by_label("当前密码", exact=True)
                    new = page.get_by_label("新密码", exact=True)
                    confirm = page.get_by_label("确认新密码", exact=True)
                    submit = page.get_by_role("button", name="修改登录密码")
                    current.fill("browser-login-only")
                    new.fill("updated-browser-secret")
                    confirm.fill("mismatch")
                    submit.click()
                    expect(page.get_by_role("alert")).to_have_text(
                        "两次输入的新密码不一致"
                    )
                    confirm.fill("updated-browser-secret")
                    submit.click()
                    expect(page.get_by_text("登录密码已修改。")).to_be_visible()
                    expect(current).to_have_value("")
                    expect(new).to_have_value("")
                    expect(confirm).to_have_value("")
                    assert page.request.get(base + "/api/settings").status == 200
                    # 退出登录收在顶栏的「更多」菜单里。
                    page.get_by_label("更多", exact=True).click()
                    page.get_by_role("button", name="退出登录").click()
                    expect(heading).to_be_visible()
                    assert page.request.get(base + "/api/settings").status == 401
                    password.fill("browser-login-only")
                    page.get_by_role("button", name="登录", exact=True).click()
                    expect(page.get_by_role("alert")).to_have_text("密码不正确")
                    password.fill("updated-browser-secret")
                    page.get_by_role("button", name="登录", exact=True).click()
                    expect(
                        page.get_by_role("heading", name="设置", exact=True)
                    ).to_be_visible()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
