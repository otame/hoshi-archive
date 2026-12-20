import base64
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend import auth
from backend.app import create_app

pytestmark = pytest.mark.integration


def test_login_session_persists_and_logout_revokes(tmp_path, monkeypatch):
    secret = "browser-regression-secret"
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", secret)
    body = {"username": "admin", "password": secret}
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
        signed = client.post("/api/auth/login", json=body)
        cookie = signed.cookies[auth.COOKIE]
        assert signed.json() == {"authenticated": True, "required": True}
        assert all(
            s in signed.headers["set-cookie"].lower()
            for s in ("httponly", "samesite=strict", "path=/")
        )
        assert cookie not in signed.text and secret not in signed.text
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
            "/api/auth/login", json=body, headers={"Origin": "https://testserver"}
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
        assert not client.get("/api/auth/session").json()["authenticated"]
        assert client.get("/api/settings").status_code == 401
        cookie = client.post("/api/auth/login", json=body).cookies[auth.COOKIE]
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
        assert not client.post("/api/auth/login", json={}).cookies
        assert (
            client.get("/api/auth/session", headers={"Host": "nas.invalid"}).status_code
            == 403
        )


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
        assert original not in changed.text and replacement not in changed.text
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
