"""接口契约：文档里的响应形状与真实响应一致；请求体模型不改变原有行为；422 是中文。"""

import json
import os
import re
import subprocess
import sys
import time
import types
import typing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend.app import create_app
from backend.clock import AdjustableClock
from backend.schemas import requests as rq
from backend.schemas import responses as rs
from backend.schemas import uploads
from backend.schemas.base import JsonBody
from backend.schemas.errors import describe, summary

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]
WORK = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
KEYS = [f"S01E{i:02d}" for i in range(1, 13)]
TRACKED = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
    "order": "aired",
    "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
    "feeds": [
        {
            "type": "mikan",
            "bangumi_id": "9004",
            "subgroup_id": "382",
            "subgroup_name": "喵萌奶茶屋",
            "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
        }
    ],
    "rules": {"skip_batches": True},
}


def drain(library):
    for _ in range(60):
        if not library._work_once():
            return
    raise AssertionError("后台任务没有处理完")


@pytest.fixture(scope="module")
def seeded(tmp_path_factory, request):
    """演示数据：一张下载并整理完的收藏片单，一张拉过订阅源的追番片单。"""
    # 虚构的当季番在 2026 年 10 月开播：把日期固定在那个秋天，首页货架才不随真实日期变空。
    autumn = AdjustableClock(datetime(2026, 11, 7, 12).timestamp() - time.time())
    app = create_app(
        tmp_path_factory.mktemp("contract"), "demo", start_worker=False, clock=autumn
    )
    request.addfinalizer(app.state.library.close)
    client = TestClient(app)
    library = app.state.library
    archive = client.post("/api/collections", json={"work_ref": WORK, "keys": KEYS}).json()
    search = client.post(
        f"/api/collections/{archive['id']}/searches", json={"sources": ["nyaa"]}
    ).json()
    release = next(item for item in search["items"] if item["type"] == "bdrip")
    submitted = client.post(
        f"/api/collections/{archive['id']}/transfers", json={"release_id": release["id"]}
    )
    assert submitted.status_code == 202, submitted.text
    drain(library)
    tracking = client.post("/api/subscriptions", json=TRACKED)
    assert tracking.status_code == 200, tracking.text
    tid = tracking.json()["collection"]["id"]
    assert client.post(f"/api/collections/{tid}/subscription/poll").json()["submitted"]
    drain(library)
    # 收藏片单是别的组的 BD：开启「BD 换成指定压制组」后出现在洗版总览里。
    upgrades = {"upgrade_web": "any", "upgrade_bd": True, "upgrade_groups": "Moozzi2"}
    assert client.put("/api/settings", json=upgrades).status_code == 200
    return SimpleNamespace(client=client, app=app, archive=archive["id"], tracking=tid)


# ---- 响应形状 ----


def _options(annotation):
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return [a for a in typing.get_args(annotation) if a is not type(None)]
    return [annotation]


def _undocumented(annotation, value, path, found):
    """响应里有、模型里没写的字段（模型允许额外字段，校验本身发现不了）。"""
    for option in _options(annotation):
        origin = typing.get_origin(option)
        if isinstance(option, type) and issubclass(option, BaseModel) and isinstance(value, dict):
            for key, item in value.items():
                if key in option.model_fields:
                    _undocumented(option.model_fields[key].annotation, item, f"{path}.{key}", found)
                else:
                    found.add(f"{path}.{key}")
        elif origin is list and isinstance(value, list):
            (inner,) = typing.get_args(option) or (typing.Any,)
            for item in value:
                _undocumented(inner, item, path + "[]", found)
        elif origin is dict and isinstance(value, dict) and typing.get_args(option):
            for item in value.values():
                _undocumented(typing.get_args(option)[1], item, path + "{}", found)


def check_shape(model, data):
    model.model_validate(data)
    found = set()
    _undocumented(model, data, model.__name__, found)
    assert not found, f"响应里有文档没写的字段，请补进 backend/schemas/responses.py：{sorted(found)}"


def documented_get(seeded, route, model, *, cid=None, params=None):
    response = seeded.client.get(route.format(cid=cid), params=params)
    assert response.status_code == 200, response.text
    data = response.json()
    check_shape(model, data)
    documented = seeded.app.openapi()["paths"][route]["get"]["responses"]["200"]
    schema = documented["content"]["application/json"]["schema"]
    assert schema == {"$ref": f"#/components/schemas/{model.__name__}"}
    return data


def test_only_a_syncing_wall_page_can_have_an_unknown_page_count(seeded, monkeypatch):
    from backend.catalog import discovery

    wall = documented_get(seeded, "/api/discovery", rs.WallPage)
    assert wall["items"] and wall["complete"] is True and wall["total_pages"] > 0
    airing = documented_get(seeded, "/api/discovery/airing", rs.AiringPage)
    assert airing["complete"] is True and isinstance(airing["total_pages"], int)

    # 演示目录总是完整的；不让它同步，取一个还没有目录的年份，就是 live 首次打开时的样子。
    monkeypatch.setattr(discovery, "refresh", lambda *args, **kwargs: None)
    data = documented_get(seeded, "/api/discovery", rs.WallPage, params={"year": 1999})
    assert data["complete"] is False and data["total_pages"] is None
    assert data["status"] == "syncing"
    schemas = seeded.app.openapi()["components"]["schemas"]
    assert {"type": "null"} in schemas["WallPage"]["properties"]["total_pages"]["anyOf"]
    # 当季在播总是完整的，文档里照旧是整数。
    assert schemas["AiringPage"]["properties"]["total_pages"]["type"] == "integer"
    with pytest.raises(ValueError):
        rs.AiringPage.model_validate({**data, "today_weekday": 1})


@pytest.mark.parametrize(
    "route, model, filled",
    [
        ("/api/collections", rs.CollectionList, ["items"]),
        ("/api/tracking/dashboard", rs.TrackingDashboard, ["schedule", "recent_arrivals"]),
        ("/api/tracking/badges", rs.NavBadges, []),
        ("/api/tracking/season-end", rs.SeasonEndOverview, ["items"]),
        ("/api/activity", rs.ActivityPage, ["items"]),
        ("/api/spotlight", rs.Spotlight, ["shelves"]),
        ("/api/upgrade", rs.UpgradeOverview, ["items", "groups"]),
        ("/api/plex/status", rs.PlexStatus, []),
        ("/api/catalog-refresh", rs.CatalogRefreshStatus, []),
        ("/api/bangumi/status", rs.BangumiStatus, []),
    ],
)
def test_documented_responses_match_real_ones(seeded, route, model, filled):
    data = documented_get(seeded, route, model)
    for key in filled:
        assert data[key], f"演示数据里 {key} 是空的，校验不到形状"


def test_collection_responses(seeded):
    archive = documented_get(seeded, "/api/collections/{cid}", rs.CollectionDetail, cid=seeded.archive)
    tracking = documented_get(seeded, "/api/collections/{cid}", rs.CollectionDetail, cid=seeded.tracking)
    assert archive["history"] and tracking["history"]
    assert "favorited_at" not in archive and "favorited_at" not in tracking
    assert "/api/collections/{cid}/favorite" not in seeded.app.openapi()["paths"]
    # responses= 只写文档，不应过滤整理报告的字段。
    row = archive["report"]["rows"][0]
    assert row["candidates"] and "covering_transfers" in row
    route = "/api/collections/{cid}/subscription"
    documented_get(seeded, route, rs.CollectionSubscription, cid=seeded.archive)
    documented_get(seeded, route, rs.CollectionSubscription, cid=seeded.tracking)
    documented_get(seeded, "/api/collections/{cid}/media-review", rs.MediaReviewOverview, cid=seeded.archive)
    documented_get(seeded, "/api/collections/{cid}/subtitle-only", rs.SubtitleOnlyOverview, cid=seeded.archive)
    dup_route = "/api/collections/{cid}/duplicates"
    audit = documented_get(seeded, dup_route, rs.DuplicateAudit, cid=seeded.archive)
    assert audit["read_only"] is True
    assert set(seeded.app.openapi()["paths"][dup_route]) == {"get"}


def test_settings_and_write_responses_match_the_documented_ones(seeded):
    settings = documented_get(seeded, "/api/settings", rs.SettingsView)
    assert set(settings) == set(rs.SettingsView.model_fields)
    writable = set(seeded.app.state.library.config()) - {"mode", "ffprobe"}
    assert set(rq.SettingsPatch.model_fields) == writable

    documented_get(seeded, "/api/updates", rs.UpdateStatus)
    client = seeded.client
    check_shape(rs.SettingsView, client.put("/api/settings", json={}).json())
    route = "/api/discovery/{subject_id}/favorite"
    endpoint = route.format(subject_id=3303)
    response = seeded.app.openapi()["paths"][route]["put"]["responses"]["200"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SubjectFavoriteState"
    }
    marked = client.put(endpoint, json={"favorite": True})
    assert marked.status_code == 200, marked.text
    check_shape(rs.SubjectFavoriteState, marked.json())
    assert marked.json()["subject_id"] == 3303 and marked.json()["favorited_at"]
    cleared = client.put(endpoint, json={"favorite": False})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"subject_id": 3303, "favorited_at": None}
    upgrade = f"/api/collections/{seeded.archive}/upgrade"
    check_shape(rs.UpgradeWatch, client.put(upgrade, json={"disabled": True}).json())
    check_shape(rs.UpgradeWatch, client.put(upgrade, json={"disabled": False}).json())
    queued = client.post(upgrade + "/check")
    assert queued.status_code == 202, queued.text
    check_shape(rs.UpgradeWatch, queued.json())


# ---- 请求体 ----

# (方法, 路由, 模型)
MODELLED = [
    ("post", "/api/source-cleanup/preview", rq.SourceCleanupPreview),
    ("post", "/api/source-cleanup", rq.SourceCleanupRun),
    ("post", "/api/collections", rq.CollectionCreate),
    ("put", "/api/discovery/{subject_id}/favorite", rq.SubjectFavorite),
    ("post", "/api/work-transfers", rq.WorkImport),
    ("post", "/api/collections/{cid}/archive-scope", rq.ArchiveExpansion),
    ("post", "/api/collections/{cid}/media-review/volumes", rq.VolumeConfirm),
    ("post", "/api/collections/{cid}/subtitle-only", rq.SubtitleOnlyJson),
    ("post", "/api/collections/{cid}/subtitle-only/parts", rq.MoviePartSubtitles),
    ("post", "/api/collections/{cid}/subtitle-timing", rq.SubtitleTimingApply),
    ("post", "/api/collections/{cid}/compare-order", rq.CompareOrderRequest),
    ("post", "/api/issues/{issue_id}/resolve", rq.IssueDecision),
    ("post", "/api/plans/{pid}/apply", rq.PlanApply),
    ("post", "/api/collections/{cid}/subtitle-inputs", rq.SubtitleInputJson),
    ("put", "/api/settings", rq.SettingsPatch),
    ("post", "/api/settings/naming-preview", rq.NamingPreviewRequest),
    ("post", "/api/settings/test-sites", rq.SiteTest),
    ("post", "/api/settings/test", rq.ConnectionTest),
    ("post", "/api/subscriptions/preview", rq.SubscriptionPreviewRequest),
    ("post", "/api/subscriptions", rq.SubscriptionUpsert),
    ("put", "/api/collections/{cid}/subscription", rq.SubscriptionUpsert),
    ("post", "/api/demo/tracking/advance", rq.DemoTrackingAdvance),
    ("post", "/api/collections/{cid}/searches", rq.SearchStart),
    ("post", "/api/searches/{sid}/more", rq.SearchMore),
    ("post", "/api/work-searches", rq.WorkSearchStart),
    ("post", "/api/work-searches/{sid}/download", rq.WorkSearchDownload),
    ("post", "/api/collections/{cid}/transfers", rq.TransferSubmit),
    ("post", "/api/collections/{cid}/transfers/{tid}/reconcile", rq.TransferReconcile),
    ("post", "/api/collections/{cid}/transfers/{tid}/confirm-season", rq.SeasonManifestConfirm),
    ("put", "/api/collections/{cid}/upgrade", rq.UpgradeToggle),
    ("post", "/api/collections/{cid}/subtitle-packs/preview", rq.PackPreviewJson),
    ("post", "/api/collections/{cid}/subtitle-packs/confirm", rq.PackConfirm),
]
UPLOADS = {
    "/api/collections/{cid}/subtitle-inputs",
    "/api/collections/{cid}/subtitle-packs/preview",
    "/api/collections/{cid}/subtitle-only",
}


def test_request_bodies_are_documented(seeded):
    paths = seeded.app.openapi()["paths"]
    for method, route, model in MODELLED:
        content = paths[route][method]["requestBody"]["content"]
        schema = content["application/json"]["schema"]
        if route in UPLOADS:
            assert schema["title"] == model.__name__
            assert content["multipart/form-data"]["schema"]["required"] == ["file"]
        else:
            assert schema == {"$ref": f"#/components/schemas/{model.__name__}"}
    artwork = paths["/api/artwork/custom"]["post"]["requestBody"]["content"]
    assert set(artwork) == {"multipart/form-data", "application/json"}
    feeds = seeded.app.openapi()["components"]["schemas"]["SubscriptionUpsert"]["properties"]
    assert feeds["feeds"]["anyOf"][0]["items"] == {"$ref": "#/components/schemas/FeedSpec"}


# FastAPI 自动解析与 file_or_json 手动解析各选一条真实路由。
@pytest.mark.parametrize("address", ["/api/collections", "/api/collections/{archive}/subtitle-inputs"])
def test_non_object_bodies_are_still_rejected(seeded, address):
    address = address.format(archive=seeded.archive)

    def post(**kwargs):
        response = seeded.client.post(address, **kwargs)
        assert response.status_code == 422, response.text
        return response.json()["detail"]

    for body in ([], None, "text"):
        sent = json.dumps(body).encode()
        assert post(content=sent, headers={"content-type": "application/json"}) == (
            "请求体需要是 JSON 对象"
        )
    assert post() == "缺少请求体"
    assert post(content=b"{bad", headers={"content-type": "application/json"}) == (
        "请求内容不是有效的 JSON"
    )
    assert post(content=b"{}", headers={"content-type": "text/plain"}) == "请求体需要是 JSON 对象"
    broken = seeded.client.post(
        address, content=b'{"a": "\xff"}', headers={"content-type": "application/json"}
    )
    assert broken.status_code == 400


def test_json_bodies_reach_handlers_unchanged():
    raw = {"order": 5, "source_id": "12", "provider": None, "extra": {"kept": [1]}}
    model = rq.CompareOrderRequest.model_validate(raw)
    # 声明的类型只写文档：不转换、不拒绝，缺省和显式 null 照旧分得开。
    assert model.raw() is raw
    assert list(model.raw()) == ["order", "source_id", "provider", "extra"]
    assert rq.PlanApply.model_validate({}).raw() == {}
    submit = {"seed_ratio": "x", "target_keys": "S01E01", "role": 7}
    assert rq.TransferSubmit.model_validate(submit).raw() == submit
    feeds = {"feeds": [{"type": "nope"}], "rules": "x", "work_ref": 3}
    assert rq.SubscriptionUpsert.model_validate(feeds).raw() == feeds
    for cls in (rq.SettingsPatch, rq.SearchStart, rq.PackConfirm):
        assert issubclass(cls, JsonBody)


def test_handlers_keep_their_own_messages(seeded):
    client, cid = seeded.client, seeded.archive
    upgrade = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": "yes"})
    assert upgrade.status_code == 422 and upgrade.json() == {"detail": "disabled 需要布尔值"}
    season = client.post(
        f"/api/collections/{cid}/transfers/nope/confirm-season",
        json={"confirm_season_pack": "true"},
    )
    assert season.status_code == 422 and season.json() == {"detail": "请核对文件后再确认"}
    page = client.post(
        f"/api/collections/{cid}/subtitle-inputs", json={"search_forum": True, "page": True}
    )
    assert page.status_code == 422 and page.json() == {"detail": "页码格式无效"}
    # 没有请求体时照旧按空对象处理。
    assert client.post(f"/api/collections/{cid}/searches").status_code == 200


# ---- 供脚本和 agent 调用 ----


def test_every_operation_is_catalogued_and_self_contained(seeded):
    client = seeded.client
    paths = seeded.app.openapi()["paths"]
    documented = {
        f"{method.upper()} {path}": operation["operationId"]
        for path, methods in paths.items() if path.startswith("/api/")
        for method, operation in methods.items()
    }
    index = client.get("/api/operations").json()
    check_shape(rs.OperationIndex, index)
    listed = {f"{item['method']} {item['path']}": item["name"] for item in index["items"]}
    assert listed == documented, "接口和 backend/operations.py 对不上"
    # 名称直接用作 agent 的工具名：不能重复，字符和长度也有限制。
    assert len(set(listed.values())) == len(listed)
    assert all(re.fullmatch(r"[a-z0-9_]{1,64}", name) for name in listed.values())
    # 删除接口默认按破坏性处理；例外只有停止任务，它们不删文件和记录。
    harmless = {i["name"] for i in index["items"] if i["method"] == "DELETE" and i["effect"] != "destructive"}
    assert harmless == {"cancel_other_videos_scan", "stop_baidu_job"}
    # 说明里提到的接口都要真实存在。
    mentioned = set(re.findall(r"\b(?:search|list|get|create|apply|resume|download)_[a-z_]+", index["guide"]))
    assert mentioned and mentioned <= set(listed.values())

    chosen = client.get("/api/operations", params={"group": "library", "effect": "destructive"}).json()
    assert {item["name"] for item in chosen["items"]} == {"apply_plan", "resolve_issue"}

    transfer = client.get("/api/operations/create_transfer").json()
    check_shape(rs.OperationDetail, transfer)
    assert "TransferSubmit" in transfer["schemas"] and "responses" not in transfer["operation"]
    assert "Idempotency-Key" in {p["name"] for p in transfer["operation"]["parameters"]}
    full = client.get("/api/operations/get_collection", params={"response": True}).json()
    referenced = set(re.findall(r'#/components/schemas/(\w+)', json.dumps(full)))
    assert "ReportRow" in referenced and referenced == set(full["schemas"])
    assert client.get("/api/operations/nope").status_code == 404


def test_fields_keep_only_what_was_asked_for(seeded):
    client, address = seeded.client, f"/api/collections/{seeded.archive}"
    whole = client.get(address).json()
    assert client.get(address, params={"fields": "id, progress, report.rows.key"}).json() == {
        "id": whole["id"],
        "progress": whole["progress"],
        "report": {"rows": [{"key": row["key"]} for row in whole["report"]["rows"]]},
    }
    listed = client.get("/api/collections", params={"fields": "id,state"}).json()
    assert {tuple(item) for item in listed["items"]} == {("id", "state")}
    # 只取几项的请求不能顶掉完整列表的缓存。
    assert "readiness" in client.get("/api/collections").json()["items"][0]
    plan = client.post(address + "/plans", params={"fields": "id,plan_version"})
    assert plan.status_code == 200 and set(plan.json()) == {"id", "plan_version"}
    wrong = client.get(address, params={"fields": "id,staet"})
    assert wrong.status_code == 422 and wrong.json()["detail"].startswith("没有字段 staet，可用的有")
    # 问题清单这类深层字段有时没有，省略而不报错。
    assert client.get(address, params={"fields": "report.nope"}).json() == {"report": {}}


def test_conflicts_carry_a_code_next_to_the_message(seeded):
    client, address = seeded.client, f"/api/collections/{seeded.archive}"
    plan = client.post(address + "/plans", params={"fields": "id"}).json()
    stale = client.post(f"/api/plans/{plan['id']}/apply", json={"plan_version": "old"})
    assert stale.status_code == 409
    assert stale.json() == {"detail": "计划或集序已变化，请重新预览", "code": "PLAN_STALE"}
    # 原来就把 code 放在 detail 里的接口保持不变，顶层另给一份。
    search = client.get("/api/searches/nope")
    assert search.status_code == 404 and search.json() == {
        "detail": {"code": "NOT_FOUND", "message": "搜索记录不存在"}, "code": "NOT_FOUND",
    }
    assert client.post(address + "/pause").status_code == 200
    try:
        paused = client.post(address + "/retry")
        assert paused.status_code == 409 and paused.json()["code"] == "INACTIVE"
    finally:
        assert client.post(address + "/resume").status_code == 200


# ---- 422 的中文说明 ----


@pytest.mark.parametrize("body", [{"favorite": "true"}, {}])
def test_favorite_requires_a_json_boolean(seeded, body):
    response = seeded.client.put("/api/discovery/3303/favorite", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "字段 favorite 需要是 true 或 false" if body else "缺少字段 favorite"}


def test_validation_errors_name_the_field_in_chinese(seeded):
    response = seeded.client.get("/api/activity", params={"before": 0})
    assert response.status_code == 422
    assert response.json() == {"detail": "查询参数 before 不能小于 1"}
    wall = seeded.client.get("/api/discovery", params={"year": "abc"})
    assert wall.json() == {"detail": "查询参数 year 需要是整数"}
    season = seeded.client.get("/api/discovery", params={"favorite": "invalid"})
    airing = seeded.client.get("/api/discovery/airing", params={"favorite": "invalid"})
    assert season.status_code == airing.status_code == 422
    assert season.json() == airing.json() == {
        "detail": "查询参数 favorite 只能是 'all'、'yes'、'no'"
    }


def test_describe_covers_common_pydantic_errors():
    assert describe({"type": "missing", "loc": ("body", "feeds", 0, "type")}) == (
        "缺少字段 feeds[0].type"
    )
    assert describe(
        {"type": "literal_error", "loc": ("query", "kind"), "ctx": {"expected": "'tv' or 'movie'"}}
    ) == "查询参数 kind 只能是 'tv'、'movie'"
    assert describe({"type": "string_type", "loc": ("body", "content_base64")}) == (
        "字段 content_base64 需要是文本"
    )
    assert describe({"type": "something_new", "loc": ("path", "cid")}) == "路径参数 cid 格式无效"
    many = [{"type": "missing", "loc": ("body", f"f{i}")} for i in range(8)]
    assert summary(many).count("；") == 4
    assert summary([]) == "请求参数有误"


# ---- 上传 ----


def test_upload_reads_at_most_one_byte_past_the_limit():
    class Body(JsonBody):
        pass

    app = FastAPI()

    @app.post("/up")
    def up(payload: Annotated[object, Depends(uploads.file_or_json(Body, 10))]):
        if isinstance(payload, uploads.Upload):
            return {"name": payload.filename, "size": len(payload.data), "over": payload.too_large}
        return {"json": payload.raw()}

    client = TestClient(app)
    assert client.post("/up", files={"file": ("a.srt", b"x" * 10)}).json() == {
        "name": "a.srt",
        "size": 10,
        "over": False,
    }
    assert client.post("/up", files={"file": ("a.srt", b"x" * 500)}).json() == {
        "name": "a.srt",
        "size": 11,
        "over": True,
    }
    assert client.post("/up", files={"other": ("a.srt", b"x")}).json() == {
        "name": "",
        "size": 0,
        "over": False,
    }
    assert client.post("/up", json={"k": None}).json() == {"json": {"k": None}}
    two = client.post("/up", files=[("file", ("a", b"1")), ("file", ("b", b"2"))])
    assert two.status_code == 400


def test_favorite_requires_login_when_password_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "test-owner-password")
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        response = client.put("/api/discovery/3303/favorite", json={"favorite": True})
        assert response.status_code == 401
        wall = client.get("/api/discovery?year=2023&favorite=yes", auth=("admin", "test-owner-password"))
        assert wall.json()["items"] == []


def test_json_writes_and_multipart_uploads_need_a_same_origin_page(seeded):
    favorite = seeded.client.put(
        "/api/discovery/3303/favorite",
        json={"favorite": True},
        headers={"Origin": "https://evil.example"},
    )
    assert favorite.status_code == 403
    assert favorite.json() == {"detail": "请从本应用页面提交操作"}
    response = seeded.client.post(
        "/api/artwork/custom",
        files={"file": ("a.png", b"\x89PNG\r\n\x1a\n")},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "请从本应用页面提交操作"}
    cross = seeded.client.post(
        f"/api/collections/{seeded.archive}/subtitle-packs/preview",
        files={"file": ("a.srt", b"1")},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403


# ---- 导出 OpenAPI ----


@pytest.mark.slow
def test_export_openapi_is_deterministic(tmp_path):
    script = ROOT / "scripts" / "export_openapi.py"
    target = tmp_path / "nested" / "openapi.json"
    env = {"PATH": "/usr/bin:/bin", "ANIMEBD_BIND": "0.0.0.0", "ANIMEBD_MODE": "live"}
    if sys.platform == "win32":
        # asyncio imports Winsock, which requires SystemRoot even in an isolated child.
        env["SystemRoot"] = os.environ["SystemRoot"]
    subprocess.run([sys.executable, str(script), str(target)], check=True, cwd=tmp_path, env=env)
    printed = subprocess.run(
        [sys.executable, str(script)], check=True, cwd=tmp_path, capture_output=True, env=env
    ).stdout
    text = target.read_text(encoding="utf-8")
    assert printed.decode("utf-8") == text and text.endswith("}\n")
    schema = json.loads(text)
    assert text == json.dumps(schema, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    assert all(path.startswith("/api/") for path in schema["paths"])
    assert {"SettingsView", "CollectionDetail", "TransferSubmit"} <= set(
        schema["components"]["schemas"]
    )
    assert not list(tmp_path.glob(".state*"))
