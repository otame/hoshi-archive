import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import site_checks
from backend.app import create_app
from backend.catalog import common, metadata
from backend.settings import defaults, validated
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http


@pytest.mark.integration
def test_u2_existing_indexer_keeps_working_until_explicit_switch(tmp_path):
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        library = client.app.state.library
        fresh = client.get("/api/settings").json()
        assert fresh["u2_mode"] == "direct" and fresh["u2_retention"] == "keep_seeding"
        old = {"prowlarr_url": "http://indexer", "prowlarr_key": "example", "u2_indexer": "5"}
        with library.store.tx() as run:
            run("INSERT INTO settings(id, value) VALUES(1,?)", (json.dumps(old),))
        assert client.get("/api/settings").json()["u2_mode"] == "prowlarr"
        response = client.put("/api/settings", json={"u2_mode": "direct", "u2_retention": "hours"})
        assert response.status_code == 200 and "prowlarr_key" not in response.json()
        assert library.config()["u2_mode"] == "direct" and library.config()["prowlarr_key"] == "example"
        invalid = client.put("/api/settings", json={"u2_seed_hours": "0"})
        assert invalid.status_code == 422 and invalid.json()["field"] == "u2_seed_hours"
        assert library.config()["u2_seed_hours"] == "72"


@pytest.mark.integration
def test_legacy_publish_mode_is_retired_on_existing_installations(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_PUBLISH_MODE", "hardlink")
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        library = client.app.state.library
        with library.store.tx() as run:
            run(
                "INSERT INTO settings(id, value) VALUES(1,?)",
                ('{"publish_mode":"copy","release_group":"VCB-Studio"}',),
            )
        settings = client.get("/api/settings").json()
        assert settings["release_group"] == "VCB-Studio"
        assert "publish_mode" not in settings and "publish_mode" not in library.config()
        assert client.put("/api/settings", json={"publish_mode": "hardlink"}).status_code == 422
        assert client.put("/api/settings", json={"release_resolution": "1080p"}).status_code == 200
        saved = library.store.one("SELECT value FROM settings WHERE id=1")
        assert "publish_mode" not in json.loads(saved["value"])


@pytest.mark.integration
def test_tmdb_draft_uses_correct_authentication_without_persisting(
    tmp_path, monkeypatch
):
    calls = []

    def provider(url, params, *, headers, config, timeout):
        calls.append((url, params, headers, timeout))
        return {"success": True}

    monkeypatch.setattr(metadata, "http_json", provider)
    v3 = "a" * 32
    v4 = "ey.test.signature"
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        for credential in (v3, v4):
            result = client.post(
                "/api/settings/test",
                json={"service": "tmdb", "draft": {"tmdb_token": credential}},
            )
            assert result.json()["ok"] and credential not in result.text
            assert not client.get("/api/settings").json()["configured"]["tmdb_token"]
        assert client.put("/api/settings", json={"tmdb_token": v3}).status_code == 200
        assert client.post("/api/settings/test", json={"service": "tmdb"}).json()["ok"]

        def failed(*args, **kwargs):
            raise common.CatalogError("授权失效，请检查连接设置", 401)

        monkeypatch.setattr(metadata, "http_json", failed)
        assert not client.post(
            "/api/settings/test",
            json={"service": "tmdb", "draft": {"tmdb_token": "unknown"}},
        ).json()["ok"]
        assert client.get("/api/settings").json()["configured"]["tmdb_token"]
    assert calls[0][0].endswith("/3/authentication")
    assert calls[0][1]["api_key"] == v3 and not calls[0][2]
    assert "api_key" not in calls[1][1] and calls[1][2] == {
        "Authorization": "Bearer " + v4
    }
    assert calls[0][3] <= 10 and calls[2][1]["api_key"] == v3


@pytest.mark.integration
def test_proxy_inherits_then_overrides_disables_and_redacts(tmp_path, monkeypatch):
    inherited = "http://private:deployment-password@host.example:8123"
    custom = "http://user:custom-password@proxy.example:8080"
    monkeypatch.setenv("ANIMEBD_BANGUMI_PROXY", inherited)
    routes = []

    def provider(*args, config, **kw):
        from backend.settings import proxy_address

        routes.append(proxy_address(config))
        return {"id": 10404}

    monkeypatch.setattr(common, "http_json", provider)
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        public = client.get("/api/settings")
        assert public.json()["proxy_mode"] == "inherit"
        assert public.json()["proxy_inherited_address"] == "http://host.example:8123"
        assert "deployment-password" not in public.text
        assert client.post("/api/settings/test", json={"service": "proxy"}).json()["ok"]
        patch = {
            "proxy_mode": "custom",
            "proxy_url": custom,
            "proxy_services": ["tmdb"],
        }
        assert client.post(
            "/api/settings/test", json={"service": "proxy", "draft": patch}
        ).json()["ok"]
        assert client.get("/api/settings").json()["proxy_mode"] == "inherit"
        saved = client.put("/api/settings", json=patch)
        assert saved.json()["proxy_custom_address"] == "http://proxy.example:8080"
        assert (
            "custom-password" not in saved.text
            and saved.json()["configured"]["proxy_url"]
        )
        assert (
            client.put("/api/settings", json={"proxy_mode": "off"}).status_code == 200
        )
        assert client.post("/api/settings/test", json={"service": "proxy"}).json()["ok"]
        assert (
            client.put(
                "/api/settings",
                json={"proxy_url": "http://user:hidden@host.invalid/?token=hidden"},
            ).status_code
            == 422
        )
    assert routes == [inherited, custom, ""]
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        assert client.get("/api/settings").json()["proxy_mode"] == "off"


def test_custom_proxy_targets_selected_metadata_hosts_only(monkeypatch):
    seen = []

    def opener(handler):
        def call(req, timeout):
            seen.append((req.host, handler.proxies))
            return BytesIO(b"{}")

        return SimpleNamespace(open=call)

    monkeypatch.setattr(common, "build_opener", opener)
    monkeypatch.setattr(common, "urlopen", lambda req, timeout: BytesIO(b"{}"))
    cfg = {
        "proxy_mode": "custom",
        "proxy_url": "http://lan-proxy:8080",
        "proxy_services": ["tmdb", "tvdb"],
    }
    for host in (
        "api.bgm.tv",
        "api.themoviedb.org",
        "api4.thetvdb.com",
        "qbittorrent.lan",
    ):
        common.read_url("https://" + host + "/", config=cfg)
    assert seen == [
        ("api.bgm.tv", {}),
        ("api.themoviedb.org", {"https": cfg["proxy_url"]}),
        ("api4.thetvdb.com", {"https": cfg["proxy_url"]}),
    ]


@pytest.mark.integration
def test_qb_key_migration_preserves_previous_login_until_valid_key_saved(tmp_path):
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        old = {
            "qb_url": "http://qb.example:8080",
            "qb_username": "old-user",
            "qb_password": "old-password",
        }
        assert client.put("/api/settings", json=old).status_code == 200
        assert (
            client.put("/api/settings", json={"qb_api_key": "unfinished"}).status_code
            == 422
        )
        assert app.state.config()["qb_password"] == "old-password"
        assert (
            client.put("/api/settings", json={"qb_url": "http://[broken"}).status_code
            == 422
        )
        key = "qbt_" + "A" * 28
        # 仅追加 URL 结尾斜杠、提交空 Key 时，保留原登录信息。
        assert client.put("/api/settings", json={"qb_url": old["qb_url"] + "/", "qb_api_key": ""}).is_success
        assert app.state.config()["qb_password"] == old["qb_password"]
        saved = client.put("/api/settings", json={"qb_api_key": f"  {key} ", "qb_url": old["qb_url"]})
        assert saved.status_code == 200 and saved.json()["configured"]["qb_api_key"]
        assert (
            key not in saved.text
            and "old-user" not in saved.text
            and "old-password" not in saved.text
        )
        config = app.state.config()
        assert config["qb_api_key"] == key and config["qb_url"] == old["qb_url"]
        assert not config["qb_username"] and not config["qb_password"]


def test_site_check_reports_each_site_independently(monkeypatch, tmp_path):
    cfg = {
        **defaults(tmp_path, "demo"),
        "mode": "live",
        "proxy_mode": "custom",
        "proxy_url": "http://127.0.0.1:7890",
        "proxy_services": ["mikan"],
    }

    def boom(config):
        raise TransferError("UPSTREAM_REDIRECT", "来源转向其他主机（evil.example）", 502)

    def crash(config):
        raise RuntimeError()

    seen = []
    checks = {service: (lambda config, s=service: (seen.append(config["probe_timeout"]), (True, s))[1]) for service, _ in site_checks.SITES}
    checks["mikan"] = boom
    checks["tvdb"] = crash
    monkeypatch.setattr(site_checks, "_CHECKS", checks)

    items = {row["service"]: row for row in site_checks.check_sites(cfg, "live")["items"]}
    assert list(items) == [service for service, _ in site_checks.SITES]
    assert items["mikan"]["ok"] is False
    assert items["mikan"]["message"] == "来源转向其他主机（evil.example）"
    assert items["mikan"]["route"] == "代理"
    assert items["tvdb"] == {**items["tvdb"], "ok": False, "message": "检测失败", "route": "直连"}
    assert items["bangumi"]["ok"] is True and items["bangumi"]["message"] == "bangumi"
    assert seen and set(seen) == {8}


@pytest.mark.integration
def test_settings_test_sites_endpoint_in_demo_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(Http, "get", lambda *a, **kw: pytest.fail("演示模式访问了外部站点"))
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False)
    client = TestClient(app)
    res = client.post(
        "/api/settings/test-sites",
        json={"draft": {"proxy_mode": "custom", "proxy_url": "http://127.0.0.1:7890", "proxy_services": ["anibt"]}},
    )
    assert res.status_code == 200
    items = res.json()["items"]
    assert [row["service"] for row in items] == [service for service, _ in site_checks.SITES]
    assert all(row["ok"] for row in items)
    routes = {row["service"]: row["route"] for row in items}
    assert routes["anibt"] == "代理" and routes["bangumi"] == "直连"

    bad = client.post("/api/settings/test-sites", json={"draft": ["not", "a", "dict"]})
    assert bad.status_code == 422

    mikan_test = client.post("/api/settings/test", json={"service": "mikan", "draft": {}})
    assert mikan_test.status_code == 200 and mikan_test.json()["ok"] is True
    assert client.get("/api/u2").json() == {"connected": False}
    assert client.post("/api/u2/captcha").status_code == 409
    assert client.put("/api/u2", json={"method": "cookie", "cookie": "uid=test"}).status_code == 409


def test_saved_credentials_are_bound_to_normalized_endpoints(tmp_path):
    base = {**defaults(tmp_path, "live"), "qb_url": "", "qb_api_key": "qbt_" + "A" * 28}
    assert not validated(base, {"qb_url": "http://qb:8080"})["qb_api_key"]
    saved = {
        **base, "qb_url": "http://qb:80/api", "qb_username": "admin",
        "prowlarr_url": "http://prowlarr:9696", "prowlarr_key": "indexer",
    }
    key = saved["qb_api_key"]
    assert validated(saved, {"qb_url": "http://qb/api/"})["qb_api_key"] == key
    changed = validated(saved, {"qb_url": "http://new:1", "qb_password": "new"})
    assert not changed["qb_api_key"] and not changed["qb_username"] and changed["qb_password"] == "new"
    assert validated(saved, {"qb_url": "http://new:1", "qb_api_key": key})["qb_api_key"] == key
    assert not validated(saved, {"prowlarr_url": "http://attacker:9696"})["prowlarr_key"]
    assert not validated(saved, {"prowlarr_url": ""})["prowlarr_key"]
