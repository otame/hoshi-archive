import json
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler

import pytest
from fastapi.testclient import TestClient
from http_fixtures import FakeConnection, FakeResponse

from backend import site_checks
from backend.app import create_app
from backend.catalog import common, metadata
from backend.library.diagnostics import queues
from backend.settings import defaults, validated
from backend.transfers import search
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http
from tests.test_public_sources import finish
from tests.test_transfers import C


@pytest.mark.integration
def test_install_that_searched_u2_through_prowlarr_starts_as_direct_and_not_logged_in(
    tmp_path, monkeypatch
):
    # U2 只剩直连。升级前选了 Prowlarr 的安装，设置库和环境变量里还留着已移除的键。
    removed = {
        "u2_mode": "prowlarr", "prowlarr_url": "http://indexer:9696",
        "prowlarr_key": "example-key", "u2_indexer": "5",
    }
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        fresh = client.get("/api/settings").json()
        assert fresh["u2_retention"] == "keep_seeding" and not removed.keys() & fresh.keys()
        with client.app.state.library.store.tx() as run:
            run(
                "INSERT INTO settings(id, value) VALUES(1,?)",
                (json.dumps({**removed, "u2_retention": "hours"}),),
            )
    for key, value in removed.items():
        monkeypatch.setenv("ANIMEBD_" + key.upper(), value)
    monkeypatch.setattr(Http, "_request", lambda *a, **kw: pytest.fail("访问了外部服务"))
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        library = client.app.state.library
        # 旧密钥一启动就从设置库里抹掉，不等用户下次保存；别的设置原样留着。
        stored = json.loads(library.store.one("SELECT value FROM settings WHERE id=1")["value"])
        assert stored == {"u2_retention": "hours"}
        shown = client.get("/api/settings")
        assert shown.status_code == 200 and "example-key" not in shown.text
        known = shown.json().keys() | shown.json()["configured"].keys() | library.config().keys()
        assert not removed.keys() & known and shown.json()["u2_retention"] == "hours"
        assert client.get("/api/u2").json() == {"connected": False}
        # 搜索 U2 时提示去登录，不去找原来的索引器。
        config = library.config()
        found = search.start(tmp_path, config, C, {"sources": ["u2"], "query": "BDRip"})
        [state] = finish(tmp_path, config, found)["sources"]
        assert state["status"] == "config_required" and not state["has_more"]
        assert state["message"] == "请在「设置 → 下载与字幕 → U2 分享园」登录 U2，也可以上传原始种子"
        # 这些键不再是设置项；保存别的设置后，它们也从设置库里清掉。
        unknown = client.put("/api/settings", json={"u2_mode": "direct"})
        assert unknown.status_code == 422 and unknown.json()["field"] == "u2_mode"
        assert client.put("/api/settings", json={"u2_retention": "ratio"}).status_code == 200
        stored = json.loads(library.store.one("SELECT value FROM settings WHERE id=1")["value"])
        assert not removed.keys() & stored.keys() and stored["u2_retention"] == "ratio"
        invalid = client.put("/api/settings", json={"u2_seed_hours": "0"})
        assert invalid.status_code == 422 and invalid.json()["field"] == "u2_seed_hours"
        assert library.config()["u2_seed_hours"] == "72"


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


def test_custom_proxy_targets_selected_metadata_hosts_only(monkeypatch):
    routes = []

    def opener(*handlers):
        """urllib 一路：带着的代理处理器说明这次怎么走。"""
        proxies = next((h.proxies for h in handlers if isinstance(h, ProxyHandler)), None)
        via = "inherit" if proxies is None else urlsplit(proxies.get("https", "")).netloc or "direct"

        def fetch(request, timeout):
            routes.append((request.host, via))
            return BytesIO(b"{}")

        return SimpleNamespace(open=fetch)

    def connection(host, port, proxy, timeout):
        """留着连接的一路：元数据接口的普通读取。"""
        routes.append((host, f"{proxy[0]}:{proxy[1]}" if proxy else "direct"))
        return FakeConnection({"replies": [FakeResponse(200, b"{}")], "fail": []}, host, port, proxy, timeout)

    monkeypatch.setattr(common, "build_opener", opener)
    monkeypatch.setattr(common, "_new_connection", connection)
    monkeypatch.setattr(common, "_pool", {})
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
    # 自定义代理只用于勾选的来源；没勾选的直连，不归这里管的地址不受影响。
    assert routes == [
        ("api.bgm.tv", "direct"),
        ("api.themoviedb.org", "lan-proxy:8080"),
        ("api4.thetvdb.com", "lan-proxy:8080"),
        ("qbittorrent.lan", "inherit"),
    ]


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


@pytest.mark.integration
def test_install_that_signed_in_to_qb_with_a_password_is_asked_for_an_api_key(tmp_path, monkeypatch):
    # qBittorrent 只用 API Key 连接。升级前用账号密码登录的安装，设置库和环境变量里还留着已移除的键。
    removed = {"qb_username": "old-user", "qb_password": "old-password"}
    url = "http://qb.example:8080"
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        with client.app.state.library.store.tx() as run:
            run(
                "INSERT INTO settings(id, value) VALUES(1,?)",
                (json.dumps({**removed, "qb_url": url}),),
            )
    for name, value in removed.items():
        monkeypatch.setenv("ANIMEBD_" + name.upper(), value)
    monkeypatch.setattr(Http, "_request", lambda *a, **kw: pytest.fail("访问了下载器"))
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        library = app.state.library
        # 旧账号密码一启动就从设置库里抹掉。
        stored = library.store.one("SELECT value FROM settings WHERE id=1")["value"]
        assert json.loads(stored) == {"qb_url": url}
        shown = client.get("/api/settings")
        assert shown.status_code == 200 and "old-" not in shown.text
        body = shown.json()
        assert body["qb_url"] == url and not body["configured"]["qb_api_key"]
        assert not removed.keys() & (body.keys() | body["configured"].keys() | app.state.config().keys())
        # 连接测试和后台指令都只提示去填 API Key，不拿旧账号去登录。
        tested = client.post("/api/settings/test", json={"service": "qb"})
        assert tested.status_code == 409 and tested.json() == {
            "detail": "请在「设置 → 下载与字幕 → qBittorrent」填写 qBittorrent WebUI 的 API Key",
            "code": "CONFIG_REQUIRED",
            "field": "qb_api_key",
            "fields": ["qb_api_key"],
            "settings": {"section": "download", "panel": "qbittorrent"},
        }
        c = library.create(
            {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "123", "year": 2026},
            "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {"season_pack": True},
        )
        queued = client.post(
            f"/api/collections/{c['id']}/transfers",
            json={"magnet": "magnet:?xt=urn:btih:" + "ab" * 20, "public_confirmed": True},
        )
        assert queued.status_code == 202
        library.downloads.commands.run(manual=True)
        assert queues(library)["qb"] == {
            "status": "unavailable", "errors": {"CONFIG_REQUIRED": 1}, "last_observed_at": None,
        }
        unknown = client.put("/api/settings", json={"qb_username": "old-user"})
        assert unknown.status_code == 422 and unknown.json()["field"] == "qb_username"
        # 填好 API Key 之前，写错的 Key 或地址都不改动已保存的连接。
        assert (
            client.put("/api/settings", json={"qb_api_key": "unfinished"}).status_code
            == 422
        )
        assert (
            client.put("/api/settings", json={"qb_url": "http://[broken"}).status_code
            == 422
        )
        assert app.state.config()["qb_url"] == url and not app.state.config()["qb_api_key"]
        key = "qbt_" + "A" * 28
        saved = client.put("/api/settings", json={"qb_api_key": f"  {key} ", "qb_url": url})
        assert saved.status_code == 200 and saved.json()["configured"]["qb_api_key"]
        assert key not in saved.text and "old-" not in saved.text
        # 保存过一次设置，已移除的键也从设置库里清掉。
        stored = json.loads(library.store.one("SELECT value FROM settings WHERE id=1")["value"])
        assert not removed.keys() & stored.keys() and stored["qb_api_key"] == key
        # 仅追加 URL 结尾斜杠，仍是同一个下载器，保留已保存的 Key。
        assert client.put("/api/settings", json={"qb_url": url + "/"}).is_success
        config = app.state.config()
        assert config["qb_api_key"] == key and config["qb_url"] == url + "/"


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
    saved = {**base, "qb_url": "http://qb:80/api"}
    key = saved["qb_api_key"]
    assert validated(saved, {"qb_url": "http://qb/api/"})["qb_api_key"] == key
    assert not validated(saved, {"qb_url": "http://new:1"})["qb_api_key"]
    assert validated(saved, {"qb_url": "http://new:1", "qb_api_key": key})["qb_api_key"] == key
