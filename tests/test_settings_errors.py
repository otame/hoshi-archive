"""设置校验和业务接口共用的错误定位契约。"""

import json
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import OpenerDirector

import pytest
import requests
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import MediaError, fonts, library_roots, network
from backend.schemas.errors import SettingsError
from backend.schemas.requests import SettingsPatch
from backend.settings import defaults, validated
from backend.settings_ui import PANEL_FIELDS, SECTIONS, settings_metadata
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    with TestClient(create_app(tmp_path_factory.mktemp("settings"), "live", start_worker=False)) as c:
        yield c


def check(response, status, field, section, panel, *, related=(), index=None, code=None):
    assert response.status_code == status, response.text
    body = response.json()
    assert isinstance(body["detail"], str) and re.search("[一-鿿]", body["detail"])
    expected = {
        "detail": body["detail"],
        "field": field,
        "fields": [field, *related],
        "settings": {"section": section, "panel": panel},
    }
    if index is not None:
        expected["index"] = index
    if code is not None:
        expected["code"] = code
    assert body == expected
    return body["detail"]


def test_registry_covers_each_writable_field_once():
    assert SECTIONS == {
        "metadata": "元数据", "download": "下载与字幕", "library": "目录与入库",
        "plex": "媒体服务器", "bangumi": "海报墙与收藏", "tracking": "新番追更",
        "release": "片源偏好与洗版", "proxy": "网络代理", "account": "账户管理",
    }
    fields = [name for names in PANEL_FIELDS.values() for name in names]
    assert len(fields) == len(set(fields))
    assert set(fields) == set(SettingsPatch.model_fields) | {
        "days", "url", "token", "folder", "current_password", "new_password", "confirm_password",
    }
    for (section, panel), names in PANEL_FIELDS.items():
        assert section in SECTIONS
        for name in names:
            assert settings_metadata(name)["settings"] == {"section": section, "panel": panel}


@pytest.mark.parametrize(
    "field, value, section, panel, hint",
    [
        ("default_provider", "invalid", "metadata", "preferences", "元数据源无效"),
        ("title_logo", "fr", "metadata", "logo", "标题 Logo"),
        ("poster_language", "off", "metadata", "poster", "海报语言"),
        ("tmdb_token", 12, "metadata", "tmdb", "需要文本"),
        ("tvdb_pin", False, "metadata", "tvdb", "需要文本"),
        ("qb_url", "bad", "download", "qbittorrent", "完整的 HTTP"),
        ("qb_api_key", "private-key", "download", "qbittorrent", "32 位"),
        ("prowlarr_url", "http://a?token=private-key", "download", "prowlarr", "凭据"),
        ("opensubtitles_key", [], "download", "opensubtitles", "需要文本"),
        ("plex_url", "http://[broken", "plex", "connection", "完整的 HTTP"),
        ("plex_web_url", "bad", "plex", "connection", "完整的 HTTP"),
        ("plex_token", "private-key ?", "plex", "connection", "令牌格式"),
        ("plex_scan", "true", "plex", "scan", "需要布尔开关"),
        ("plex_tracking_root", "relative", "plex", "scan", "绝对目录"),
        ("plex_section_tiers", {"1": "bad"}, "plex", "sections", "仅支持"),
        ("bangumi_token", "private-key ?", "bangumi", "account", "令牌格式"),
        ("bangumi_sync_watched", 1, "bangumi", "watched", "需要布尔开关"),
        ("mikan_base_url", "http://invalid", "tracking", "mikan", "官方 HTTPS"),
        ("rss_global_exclude", "(", "tracking", "filters", "正则无效"),
        ("rss_default_category", "a\nb", "tracking", "filters", "控制字符"),
        ("rss_v2_enabled", None, "tracking", "revisions", "布尔开关"),
        ("tracking_open", "wall", "tracking", "open", "打开方式"),
        ("proxy_mode", "invalid", "proxy", "proxy", "有效的代理"),
        ("proxy_url", "https://host/path", "proxy", "proxy", "移除路径"),
        ("release_type", "web", "release", "preferences", "片源类型"),
        ("release_resolution", "8k", "release", "preferences", "分辨率"),
        ("upgrade_web", "bad", "release", "upgrade", "洗版方式"),
        ("upgrade_groups", "g" * 65, "release", "upgrade", "组名"),
        ("tv_folder_format", "bad", "library", "naming", "剧集文件夹"),
        ("tv_episode_template", "{{title}}", "library", "naming", "季集编号"),
        ("movie_folder_format", "bad", "library", "naming", "电影文件夹"),
        ("movie_file_template", "{{unknown}}", "library", "naming", "未知变量"),
        *[(key, "relative", "library", "roots", "绝对目录") for key in (
            "download_root", "tv_root", "movie_root", "tracking_root", "font_root",
        )],
    ],
)
def test_settings_validation(client, field, value, section, panel, hint):
    response = client.put("/api/settings", json={field: value})
    assert hint in check(response, 422, field, section, panel)
    assert "private-key" not in response.text


@pytest.mark.parametrize("field", ["unexpected", "mode", "ffprobe", "token", "days"])
def test_unknown_fields_have_no_invented_destination(client, field):
    response = client.put("/api/settings", json={field: "private-key"})
    assert response.status_code == 422
    assert response.json() == {"detail": "未知或只读设置字段", "field": field, "fields": [field]}


def test_related_fields_and_first_error(client):
    config = client.app.state.config()

    def put(patch):
        return client.put("/api/settings", json=patch)

    check(put({"download_root": config["movie_root"]}), 422, "download_root", "library", "roots",
          related=["tv_root", "movie_root"])
    check(put({"movie_root": config["tv_root"]}), 422, "movie_root", "library", "roots",
          related=["download_root", "tv_root"])
    check(put({"tracking_root": config["download_root"]}), 422, "tracking_root", "library", "roots",
          related=["download_root", "tv_root", "movie_root"])
    check(put({"font_root": config["download_root"]}), 422, "font_root", "library", "roots",
          related=["download_root"])
    check(put({"font_root": config["tv_root"]}), 422, "font_root", "library", "roots",
          related=["tv_root", "movie_root", "tracking_root"])
    check(put({"proxy_mode": "custom", "proxy_url": ""}), 422, "proxy_url", "proxy", "proxy",
          related=["proxy_mode"])
    check(put({"upgrade_web": "groups", "upgrade_bd": True}), 422, "upgrade_groups", "release",
          "upgrade", related=["upgrade_web", "upgrade_bd"])
    check(put({"qb_url": "bad", "title_logo": "bad"}), 422, "title_logo", "metadata", "logo")
    assert client.app.state.config() == config


@pytest.mark.parametrize("index", [0, 1])
def test_mapping_index_for_pydantic_and_business_checks(client, index):
    config = client.app.state.config()
    valid = {"remote": "/remote", "local": config["download_root"]}
    for local, detail in (
        (32, f"字段 path_mappings[{index}].local 需要是文本"),
        ("relative", "目录映射需要 remote 和本地绝对目录 local"),
        (Path(config["tv_root"]).anchor, "目录映射的本地路径不能为根目录"),
        (config["font_root"], "目录映射的本地路径不能与媒体库或字体目录重叠"),
    ):
        mappings = [valid] * index + [{**valid, "local": local}]
        response = client.put("/api/settings", json={"path_mappings": mappings})
        assert check(response, 422, "path_mappings", "library", "mappings", index=index) == detail


def test_proxy_service_index_in_patch_and_draft(client):
    for services in (["tmdb", "invalid"], ["tmdb", 1]):
        patch = {"proxy_services": services}
        response = client.put("/api/settings", json=patch)
        check(response, 422, "proxy_services", "proxy", "services", index=1)
        response = client.post("/api/settings/test-sites", json={"draft": patch})
        check(response, 422, "proxy_services", "proxy", "services", index=1)


@pytest.mark.parametrize("days", [0, 366, True, "7", None])
def test_refresh_interval(client, days):
    response = client.put("/api/catalog-refresh", json={"days": days})
    assert "字段 days" in check(response, 422, "days", "bangumi", "catalog")


@pytest.mark.parametrize("field", ["url", "folder", "token"])
def test_openlist_errors(client, field):
    data = {"url": "http://openlist", "folder": "/115", "token": "private-key"}
    for method, path in (("put", "/api/openlist"), ("post", "/api/openlist/test")):
        response = client.request(method, path, json={**data, field: ["private-key"]})
        assert check(response, 422, field, "download", "openlist") == f"字段 {field} 需要是文本"
        response = client.request(method, path, json={**data, field: ""})
        check(response, 409, field, "download", "openlist", code="CLOUD115")
        assert "private-key" not in response.text


def test_validation_summary_does_not_expose_input_or_treat_json_offset_as_index(client):
    response = client.put("/api/openlist", json={"url": 42, "token": ["private-key"]})
    assert check(response, 422, "url", "download", "openlist") == (
        "字段 url 需要是文本；字段 token 需要是文本"
    )
    for path in ("/api/settings", "/api/catalog-refresh", "/api/openlist"):
        response = client.put(path, content=b"{oops", headers={"content-type": "application/json"})
        assert response.json() == {"detail": "请求内容不是有效的 JSON"}
    response = client.get("/api/activity", params={"before": 0})
    assert response.json() == {"detail": "查询参数 before 不能小于 1"}


@pytest.mark.parametrize(
    "body, fields",
    [
        ({"tv_episode_template": "a"}, ["tv_folder_format"]),
        ({"tv_folder_format": "title"}, ["tv_episode_template"]),
        ({"kind": "movie", "movie_folder_format": 1}, ["movie_folder_format", "movie_file_template"]),
        ({"movie_folder_format": "title"}, ["movie_file_template"]),
    ],
)
def test_naming_preview_required_fields(client, body, fields):
    response = client.post("/api/settings/naming-preview", json=body)
    check(response, 422, fields[0], "library", "naming", related=fields[1:])


def test_preview_keeps_ok_false_and_points_to_invalid_template(client):
    response = client.post(
        "/api/settings/naming-preview",
        json={"tv_folder_format": "title", "tv_episode_template": "{{title}}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert not body["ok"] and not body["examples"] and "季集编号" in body["message"]
    assert body["field"] == "tv_episode_template"
    assert body["settings"] == {"section": "library", "panel": "naming"}


def test_legacy_plex_path_does_not_block_unrelated_save(tmp_path):
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as c:
        library = c.app.state.library
        old = {"plex_tracking_root": "old/relative"}
        with library.store.tx() as run:
            run("INSERT INTO settings(id, value) VALUES(1,?)", (json.dumps(old),))
        assert c.put("/api/settings", json={"title_logo": "ja"}).is_success
        assert library.config()["plex_tracking_root"] == old["plex_tracking_root"]
        check(c.put("/api/settings", json=old), 422, "plex_tracking_root", "plex", "scan")
        assert c.put("/api/settings", json={"plex_tracking_root": ""}).is_success
        assert library.config()["plex_tracking_root"] == ""


def test_legacy_plex_type_checked_only_when_submitted(tmp_path):
    config = {**defaults(tmp_path, "demo"), "plex_tracking_root": None}
    assert validated(config, {"release_resolution": "1080p"})["plex_tracking_root"] is None
    with pytest.raises(SettingsError, match="需要文本"):
        validated(config, {"plex_tracking_root": None})


def test_missing_service_settings(client):
    for provider, field in (("tmdb", "tmdb_token"), ("tvdb", "tvdb_key")):
        response = client.get("/api/works", params={"provider": provider, "q": "Anime"})
        assert "设置 → 元数据" in check(response, 409, field, "metadata", provider)
    response = client.post("/api/bangumi/sync")
    assert "设置 → 海报墙与收藏" in check(response, 409, "bangumi_token", "bangumi", "account")
    response = client.post("/api/plex/import", json={"ids": ["id"]})
    assert "设置 → 媒体服务器" in check(response, 409, "plex_url", "plex", "connection")
    for path in ("/api/upgrade/scan", "/api/collections/missing/upgrade/check"):
        response = client.post(path)
        assert "设置 → 片源偏好与洗版" in check(
            response, 409, "upgrade_web", "release", "upgrade", related=["upgrade_bd"]
        )
    for service, field, panel in (
        ("qb", "qb_url", "qbittorrent"), ("u2", "prowlarr_url", "prowlarr"),
    ):
        response = client.post("/api/settings/test", json={"service": service})
        assert "设置 → 下载与字幕" in check(
            response, 400, field, "download", panel, code="CONFIG_REQUIRED"
        )


def test_download_and_subtitle_errors_keep_code(client, monkeypatch):
    library = client.app.state.library
    c = library.create(
        {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "123", "year": 2026},
        "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {"season_pack": True},
    )
    path = f"/api/collections/{c['id']}"
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20
    response = client.post(
        path + "/transfers", json={"downloader": "115", "public_confirmed": True, "magnet": magnet}
    )
    assert "设置 → 下载与字幕 → 115 云下载 · OpenList" in check(
        response, 409, "folder", "download", "openlist", code="CLOUD115"
    )

    def timeout(*args, **kwargs):
        raise TransferError("UPSTREAM_TIMEOUT", "超时", 503)

    monkeypatch.setattr(Http, "get", timeout)
    response = client.post("/api/settings/test", json={"service": "nyaa", "draft": {"proxy_mode": "off"}})
    assert "设置 → 网络代理" in check(
        response, 503, "proxy_services", "proxy", "services", code="UPSTREAM_TIMEOUT"
    )

    def subtitle_timeout(*args, **kwargs):
        raise requests.Timeout

    monkeypatch.setattr(network, "_read_response", subtitle_timeout)
    response = client.post(
        path + "/subtitle-packs/preview",
        json={"source": "nekomoe", "url": "https://nekomoe.xyz/pack.zip"},
    )
    assert "设置 → 网络代理" in check(
        response, 409, "proxy_services", "proxy", "services", code="SUBTITLE_TIMEOUT"
    )


def test_font_directory_issue_points_to_library():
    with pytest.raises(MediaError) as exc:
        fonts.font_root({})
    issue = exc.value.issue()
    assert issue["settings"] == {"section": "library", "panel": "roots"}
    assert "设置 → 目录与入库" in issue["message"]


def test_lost_marker_has_a_panel_without_guessing_the_root_field(tmp_path):
    root = tmp_path / "media"
    library_roots.ensure_root(tmp_path, root, demo=True)
    (root / library_roots.MARKER).unlink()
    with pytest.raises(MediaError) as exc:
        library_roots.ensure_root(tmp_path, root, demo=True)
    issue = exc.value.issue()
    assert issue["code"] == "LIBRARY_UNMOUNTED"
    assert issue["settings"] == {"section": "library", "panel": "roots"}
    assert "设置 → 目录与入库" in issue["message"] and "field" not in issue


@pytest.mark.parametrize(
    "service, section, panel",
    [
        ("tmdb", "metadata", "tmdb"), ("tvdb", "metadata", "tvdb"),
        ("plex", "plex", "connection"), ("bangumi", "bangumi", "account"),
    ],
)
def test_connection_probe_keeps_its_result_shape(client, service, section, panel):
    response = client.post("/api/settings/test", json={"service": service})
    assert response.status_code == 200
    result = response.json()
    assert not result["ok"] and SECTIONS[section] in result["message"]
    assert result["settings"] == {"section": section, "panel": panel}


def test_downloader_auth_failure_keeps_code_and_points_to_credentials(client, monkeypatch):
    def rejected(self, req, *args, **kwargs):
        raise HTTPError(req.full_url, 401, "private upstream detail", {}, None)

    monkeypatch.setattr(OpenerDirector, "open", rejected)
    key = "qbt_" + "A" * 28
    response = client.post(
        "/api/settings/test",
        json={"service": "qb", "draft": {"qb_url": "http://qb", "qb_api_key": key}},
    )
    assert "设置 → 下载与字幕 → qBittorrent" in check(
        response, 502, "qb_api_key", "download", "qbittorrent", code="AUTH_REQUIRED"
    )
    assert key not in response.text and "private upstream detail" not in response.text
