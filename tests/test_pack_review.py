import base64
import errno
import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_media import MOVIE
from test_upgrade import _drain

from backend.app import create_app
from backend.clock import ManualClock
from backend.media import network, pack_review, pack_routes, pack_sources, publish
from backend.media.adoption import adopt
from backend.media.core import stamp
from backend.media.subtitle_only import _write_sidecar
from backend.media.subtitles import pool
from backend.media.workflow import _collect_candidates, _select
from backend.schemas import responses as rs

pytestmark = pytest.mark.integration


def client_and_order(folder):
    client = TestClient(create_app(folder, "demo", start_worker=False))
    lib = client.app.state.library
    response = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        },
    )
    response.raise_for_status()
    c = response.json()
    return client, lib, c, "/api/collections/" + c["id"] + "/subtitle-packs"


def archive(files):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as zipped:
        for i, name in enumerate(files):
            zipped.writestr(
                name, f"1\n00:00:00,100 --> 00:00:02,000\n这是第{i}份字幕。\n"
            )
    return result.getvalue()


def pack(files, filename="整季.chs.zip"):
    """multipart/form-data 上传的字幕包（client.post 的 files=）。"""
    return {"file": (filename, archive(files), "application/zip")}


def test_draft_not_visible_to_worker_and_atomic_confirm(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    upload = pack([f"{i:02d}.chs.srt" for i in range(1, 13)])
    draft = client.post(base + "/preview", files=upload).json()
    choices = {r["key"]: r["selected"] for r in draft["rows"]}
    assert len(choices) == 12 and all(choices.values())
    assert not pool(lib.folder, c)
    assert not lib.collection(c["id"])["decisions"].get("subtitles")
    assert client.get(base + "/preview").json()["draft"]["id"] == draft["id"]
    assert all("path" not in item for item in draft["items"])
    wrong = dict(choices, S01E01=choices["S01E02"])
    assert (
        client.post(
            base + "/confirm", json={"id": draft["id"], "choices": wrong}
        ).status_code
        == 422
    )
    assert not pool(lib.folder, c)
    wrong["S01E02"] = choices["S01E01"]
    body = {"id": draft["id"], "choices": wrong, "overrides": ["S01E01", "S01E02"]}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 12}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 12}
    c = lib.collection(c["id"])
    active = pool(lib.folder, c)
    assert len(active) == 12
    for key in choices:
        video = Path(tmp_path) / (key + ".mkv")
        options = _collect_candidates(
            key,
            video,
            {},
            {"streams": [], "format": {}},
            active,
            [tmp_path],
            c["decisions"],
            c,
        )
        chosen = _select(options, key, c["decisions"], {})
        assert chosen and chosen["id"] == c["decisions"]["subtitles"][key]
        if key == "S01E01":
            assert chosen["label"] == "02.chs.srt"
    assert client.get(base + "/preview").json()["draft"]["confirmed"]
    assert client.post(base + "/preview", files=upload).json()["rows"][0]["keep"]


def test_selections_scope_ambiguity_and_stale_drafts(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    first = client.post(
        base + "/preview",
        files=pack(["S01E01.chs.srt", "S01E01.v2.chs.srt", "S01E02.cht.srt"]),
    ).json()
    assert not first["rows"][0]["selected"] and first["rows"][1]["selected"]
    second = client.post(base + "/preview", files=pack(["S01E03.chs.srt"])).json()
    assert (
        client.post(
            base + "/confirm",
            json={
                "id": first["id"],
                "choices": {"S01E02": first["rows"][1]["selected"]},
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            base + "/confirm",
            json={"id": second["id"], "choices": {"S01E99": second["items"][0]["id"]}},
        ).status_code
        == 422
    )
    assert not pool(lib.folder, c)
    single = base.replace("subtitle-packs", "subtitle-inputs")
    old = client.post(single, files=pack(["S01E01.chs.srt"]))
    assert old.status_code == 409 and not pool(lib.folder, c)


def test_cross_season_subtitles_require_manual_override(tmp_path):
    client, _, _, base = client_and_order(tmp_path)
    payload = pack(["01.chs.srt", "Season 01/02.chs.srt"], "第二季.chs.zip")
    draft = client.post(base + "/preview", files=payload).json()
    assert len(draft["rows"]) == 12 and not any(r["selected"] for r in draft["rows"])
    items = {i["label"]: i for i in draft["items"]}
    assert "不属于" in items["01.chs.srt"]["review_reason"]
    assert "不一致" in items["Season 01/02.chs.srt"]["review_reason"]
    decision = {"id": draft["id"], "choices": {"S01E01": items["01.chs.srt"]["id"]}}
    assert client.post(base + "/confirm", json=decision).status_code == 422
    assert (
        client.post(
            base + "/confirm", json={**decision, "overrides": ["S01E01"]}
        ).status_code
        == 200
    )


def test_multi_season_archive_selects_only_labels_with_proven_membership(tmp_path):
    client, _, _, base = client_and_order(tmp_path)
    names = [f"第一季/{i:02d}.chs.srt" for i in range(1, 13)]
    names.extend(["01.chs.srt", "Season 02/01.chs.srt", "OP/01.chs.srt", "Extras/01.chs.srt"])
    draft = client.post(
        base + "/preview", files=pack(names, "Show S01-S02 + Extras.zip")
    ).json()
    assigned = {r["selected"] for r in draft["rows"]}
    first_season = {i["id"] for i in draft["items"] if i["label"].startswith("第一季/")}
    assert len(assigned) == 12 and all(assigned)
    assert assigned == first_season
    review = {i["label"]: i["review_reason"] for i in draft["items"] if i["id"] not in assigned}
    assert "多个季度" in review["01.chs.srt"]
    assert "不属于" in review["Season 02/01.chs.srt"]
    assert "特典" in review["OP/01.chs.srt"]
    assert review["Extras/01.chs.srt"] == review["OP/01.chs.srt"]


def test_bonus_archive_requires_review_even_with_plain_file_names(tmp_path):
    client, _, _, base = client_and_order(tmp_path)
    draft = client.post(base + "/preview", files=pack(["01.chs.srt"], "Show OP.chs.zip")).json()
    item, = draft["items"]
    assert item["review_reason"] and not item["unavailable"]
    assert not draft["rows"][0]["selected"]


def test_searches_whole_forum_when_latest_index_unreachable(tmp_path, monkeypatch):
    def read(url, *_):
        if "forum-37-" in url:
            raise network.MediaError("SUBTITLE_TIMEOUT", "字幕站点响应超时")
        if "search.php" in url:
            return b"<h3 class='xs3'><a href='thread-123-1-1.html'>Shana BD</a></h3>"
        return (
            '<title>Shana</title><a href="attachment.php?id=1">全集SC.zip</a>'.encode()
        )

    monkeypatch.setattr(network, "_read", read)
    result = pack_sources.forum_packages(tmp_path, {"work": {"title": "Shana"}})
    assert result["items"][0]["label"] == "全集SC.zip" and not result["issues"]


def test_failures_distinguished_from_no_hits(tmp_path, monkeypatch):
    def offline(*_):
        raise network.MediaError("SUBTITLE_CONNECTION", "无法连接字幕站点")

    monkeypatch.setattr(network, "_read", offline)
    work = {"work": {"title": "Shana"}}
    issues = pack_sources.forum_packages(tmp_path, work)["issues"]
    assert issues and all(i["code"] == "SUBTITLE_CONNECTION" for i in issues)
    monkeypatch.setattr(network, "_read", lambda *_: b"<div>zero titles</div>")
    clean = pack_sources.forum_packages(tmp_path / "empty", work)
    assert clean == {"items": [], "issues": []}


def test_pack_search_notices_keep_their_details_without_a_pending_task(tmp_path, monkeypatch):
    client, _, _, base = client_and_order(tmp_path)
    # 一次搜索读多个帖子，搜索结果保留全部提示，日志只记一次。
    issues = [
        {"code": "FORUM_SEARCH_WAIT", "message": "论坛暂停搜索"},
        {"code": "SUBTITLE_REQUEST_PENDING", "message": "附件请求已提交"},
        {"code": "FORUM_MANUAL", "message": "原帖没有附件"},
        {"code": "SUBTITLE_RATE_LIMIT", "message": "站点暂时限流"},
    ]
    monkeypatch.setattr(pack_sources, "forum_packages", lambda *a, **kw: {"items": [], "issues": issues})
    result = client.get(base, params={"post": "https://bbs.acgrip.com/thread-1-1-1.html"}).json()
    assert result["issues"] == issues
    assert client.get("/api/pending").json() == {"items": [], "total": 0}
    history = client.get("/api/activity?category=subtitle").json()
    entry, = history["items"]
    assert entry["detail"] == issues[0]["message"] and not entry["attention"]
    assert history["attention_count"] == 0


def test_pack_search_notice_does_not_mask_an_actionable_error(tmp_path, monkeypatch):
    client, _, _, base = client_and_order(tmp_path)
    notice = {"code": "FORUM_MANUAL", "message": "原帖没有附件"}
    auth = {"code": "SUBTITLE_AUTH", "message": "请检查登录权限"}
    issues = [notice, auth]
    monkeypatch.setattr(pack_sources, "forum_packages", lambda *a, **kw: {"items": [], "issues": issues})
    params = {"post": "https://bbs.acgrip.com/thread-1-1-1.html"}
    assert client.get(base, params=params).json()["issues"] == [notice, auth]
    issues = [notice]
    assert client.get(base, params=params).json()["issues"] == [notice]
    todo, = client.get("/api/pending").json()["items"]
    assert (todo["kind"], todo["message"]) == ("subtitle", auth["message"])
    history = client.get("/api/activity?category=subtitle").json()
    assert [(r["detail"], r["attention"]) for r in history["items"]] == [
        (notice["message"], False), (auth["message"], True),
    ]


def test_slow_source_is_asked_once_and_its_outcomes_are_told_apart(tmp_path, monkeypatch):
    """字幕站很慢时：重复点击只问一次，片单照常打开；刷新才重新问，失败时说明上次什么时候成功。"""
    from backend.routes import collections as collection_routes

    client, _, c, base = client_and_order(tmp_path)
    release, asked = Event(), []
    page = '<title>星轨档案</title><a href="attachment.php?id=1">全集SC.zip</a>'.encode()
    # 耗时按假时钟算：只有字幕站那一趟走了 3 秒，其余不走表，机器再忙分账也是这两个数。
    clock, started, everyone_waits = ManualClock(), {}, Event()

    def now():
        # 每个请求第一次看表，就是它开始等字幕站的那一刻。
        started.setdefault(get_ident(), clock.monotonic())
        if len(started) == 3:
            everyone_waits.set()
        return clock.monotonic()

    def slow(url, *_):
        asked.append(url)
        assert release.wait(60)
        clock.advance(3)
        return page

    def search(**extra):
        params = {"source": "vcb", "post": "https://bbs.acgrip.com/thread-1-1-1.html", **extra}
        response = client.get(base, params=params)
        assert response.status_code == 200, response.text
        rs.SubtitlePackSearch.model_validate(response.json())
        return response

    monkeypatch.setattr(network, "_read", slow)
    monkeypatch.setattr(network, "monotonic", now)
    monkeypatch.setattr(pack_routes, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(
        collection_routes, "time", SimpleNamespace(perf_counter=clock.monotonic)
    )
    with ThreadPoolExecutor(3) as pool_:
        waiting = [pool_.submit(search) for _ in range(3)]
        try:
            # 三个请求都开始等了才放行：一个在问字幕站，另外两个等它的结果。
            assert everyone_waits.wait(60)
            assert sum(f["waiting"] for f in network._flights.values()) == 2
            assert client.get(f"/api/collections/{c['id']}").status_code == 200
        finally:
            release.set()
        answers = [w.result() for w in waiting]
    assert len(asked) == 1
    for answer in answers:
        body = answer.json()
        assert [i["label"] for i in body["items"]] == ["全集SC.zip"] and not body["issues"]
        assert body["elapsed"] == 3 and body["last_success"] and not body["cached"]
        spent = dict(part.split(";dur=") for part in answer.headers["Server-Timing"].split(", "))
        assert (float(spent["source"]), float(spent["local"])) == (3000, 0)

    cached = search().json()
    assert cached["cached"] and cached["last_success"] and len(asked) == 1
    fresh = search(refresh=True).json()
    assert not fresh["cached"] and len(asked) == 2

    def offline(*_):
        raise network.MediaError("SUBTITLE_TIMEOUT", "字幕站点响应超时")

    monkeypatch.setattr(network, "_read", offline)
    failed = search(refresh=True).json()
    assert [i["code"] for i in failed["issues"]] == ["SUBTITLE_TIMEOUT"]
    assert failed["last_success"] == fresh["last_success"]


def test_upload_limit_and_file_name_are_checked_before_unpacking(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    big = b"\0" * (pack_routes.UPLOAD_LIMIT + 1)
    over = client.post(base + "/preview", files={"file": ("big.zip", big, "application/zip")})
    assert over.status_code == 413
    assert over.json() == {"detail": "单次上传上限为 36 MiB"}
    for name in ["", "a/b.zip", "a\\b.zip", "x" * 301 + ".zip"]:
        refused = client.post(base + "/preview", files=pack(["01.chs.srt"], name))
        assert refused.status_code == 422 and refused.json()["detail"] == "上传文件名无效"
    missing = client.post(base + "/preview", files={"other": ("a.zip", archive(["01.srt"]))})
    assert missing.status_code == 422 and missing.json()["detail"] == "上传文件名无效"
    # 字幕包只收 multipart 的 file 字段，放进 JSON 的 base64 不再接受。
    encoded = {
        "source": "upload",
        "filename": "整季.chs.zip",
        "content_base64": base64.b64encode(archive(["01.chs.srt"])).decode(),
    }
    refused = client.post(base + "/preview", json=encoded)
    assert refused.status_code == 422 and refused.json()["detail"] == "请选择在线字幕包或上传文件"
    assert not pack_review.latest(lib.folder, c["id"])
    client.post(f"/api/collections/{c['id']}/pause")
    paused = client.post(base + "/preview", files=pack(["01.chs.srt"]))
    assert paused.status_code == 409 and paused.json()["detail"] == "请先恢复片单"


def test_auto_satisfied_episodes_still_preselect_pack_matches(tmp_path):
    """每集都已有自动选中的内封简体时，读整季包仍要预选；用户确认过的才保留。"""
    client, lib, c, base = client_and_order(tmp_path)
    embedded = {"id": "track:2", "label": "chs[iQIYI]", "source": "embedded"}
    report = {
        **lib.collection(c["id"])["report"],
        "rows": [
            {
                "key": f"S01E{i:02d}",
                "downloaded": True,
                "subtitle_satisfied": True,
                "local_simplified": True,
                "subtitle": embedded,
            }
            for i in range(1, 13)
        ],
    }
    with lib.store.tx() as run:
        run(
            "UPDATE collections SET report=? WHERE id=?",
            (json.dumps(report, ensure_ascii=False), c["id"]),
        )
    upload = pack(
        [f"Show S01E{i:02d} {s}.srt" for i in range(1, 13) for s in ("SC", "TC")]
    )
    draft = client.post(base + "/preview", files=upload).json()
    labels = {i["id"]: i["label"] for i in draft["items"]}
    assert all(r["keep"] and r["existing"] == "chs[iQIYI]" for r in draft["rows"])
    assert [labels.get(r["selected"]) for r in draft["rows"]] == [
        f"Show S01E{i:02d} SC.srt" for i in range(1, 13)
    ]
    choices = {"S01E01": draft["rows"][0]["selected"]}
    body = {"id": draft["id"], "choices": choices, "overrides": []}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 1}
    again = client.post(base + "/preview", files=upload).json()["rows"]
    assert not again[0]["selected"] and all(r["selected"] for r in again[1:])


def test_multi_season_arc_subtitle_pack_preview_and_selective_review(tmp_path):
    """跨季故事篇目字幕包按篇名 1 对 1 预排，缺集或字幕标题冲突只暂停有疑问的条目。"""
    from test_media_planning import _ARC_SPEC, _ARC_WORK, _arc_targets

    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    lib = client.app.state.library
    c = lib.create(_ARC_WORK, "aired", _arc_targets(), {"preview": False})
    base = f"/api/collections/{c['id']}/subtitle-packs"

    clean_members = [
        f"{folder}/{idx:02d}.chs.srt"
        for folder, _, _, _, parts in _ARC_SPEC
        for idx in range(1, len(parts) + 1)
    ]
    draft = client.post(
        base + "/preview",
        files=pack(clean_members, "Starlight Chronicle S01-S02.chs.zip"),
    ).json()
    selected = {r["key"]: r["selected"] for r in draft["rows"]}
    assert len(selected) == 52 and all(selected.values())
    assert sum(1 for k, v in selected.items() if k.startswith("S01") and v) == 24
    assert sum(1 for k, v in selected.items() if k.startswith("S02") and v) == 28

    # 仅在篇目 08 缺第 2 集，且在篇目 02 第 2 集引入字幕标题冲突：其余 49 集仍自动预选。
    flawed = [
        (
            "Storyline 02 銀白之谷/02 绯红钟楼.chs.srt"
            if name == "Storyline 02 銀白之谷/02.chs.srt"
            else name
        )
        for name in clean_members
        if name != "Storyline 08 终末星图/02.chs.srt"
    ]
    partial = client.post(
        base + "/preview",
        files=pack(flawed, "Starlight Chronicle S01-S02.chs.zip"),
    ).json()
    rows = {r["key"]: r["selected"] for r in partial["rows"]}
    items = {i["label"]: i for i in partial["items"]}
    paused_keys = {"S01E02", "S02E27", "S02E28"}
    assert all(not rows[k] for k in paused_keys)
    assert all(rows[k] for k in rows if k not in paused_keys)
    assert items["Storyline 02 銀白之谷/02 绯红钟楼.chs.srt"]["review_reason"]
    assert items["Storyline 08 终末星图/01.chs.srt"]["review_reason"]
    # 未声明 overrides 时拒绝确认冲突条目，声明 overrides 后可确认。
    bad_id = items["Storyline 02 銀白之谷/02 绯红钟楼.chs.srt"]["id"]
    assert (
        client.post(
            base + "/confirm",
            json={"id": partial["id"], "choices": {"S01E02": bad_id}},
        ).status_code
        == 422
    )
    assert (
        client.post(
            base + "/confirm",
            json={
                "id": partial["id"],
                "choices": {"S01E02": bad_id},
                "overrides": ["S01E02"],
            },
        ).status_code
        == 200
    )


def test_subtitle_only_entry_for_s00_and_missing_plex_season(tmp_path, monkeypatch):
    """只补字幕入口：Plex 认领快照缺失 S00 和 S02 时，仍可直接为 S00/单集补写字幕且不改动视频。"""
    from backend import plex
    from backend.media.adoption import adopt
    from backend.media.core import stamp

    client, lib, c, base = client_and_order(tmp_path)
    cid = c["id"]
    tv_root = Path(c["library_root"])
    show = tv_root / "星轨档案 (2023) {tmdb-900001}"
    (show / "S01").mkdir(parents=True, exist_ok=True)
    (show / "S00").mkdir(parents=True, exist_ok=True)
    (show / "S02").mkdir(parents=True, exist_ok=True)

    s01_video = show / "S01" / "S01E01 - 星轨档案 (2023).mkv"
    s00_video = show / "S00" / "星轨档案 - S00E01.mkv"
    s02_video = show / "S02" / "星轨档案 - S02E01.mkv"
    for p, tag in ((s01_video, b"vid-s01"), (s00_video, b"vid-s00"), (s02_video, b"vid-s02")):
        p.write_bytes(tag)

    adopt(lib.folder, lib._config_for(c), c, [{"key": "S01E01", "path": s01_video, "tier": "bdrip"}])
    # 模拟 Plex 认领快照只含 S01，不包含 S00 和 S02。
    monkeypatch.setattr(
        plex,
        "snapshot",
        lambda *a, **kw: (
            {"state": "ready", "updated": 100.0},
            [{"kind": "tv", "ids": ["tmdb:900001"], "seasons": {"1": [1]}}],
        ),
    )

    overview = client.get(f"/api/collections/{cid}/subtitle-only")
    assert overview.status_code == 200, overview.text
    body = overview.json()
    by_key = {ep["key"]: ep for ep in body["episodes"]}
    assert by_key["S00E01"]["in_collection"] is False
    assert by_key["S00E01"]["in_plex_snapshot"] is False
    assert by_key["S00E01"]["video_path"] == str(s00_video.resolve())
    assert by_key["S02E01"]["in_collection"] is False
    assert by_key["S02E01"]["video_path"] == str(s02_video.resolve())

    # 1. 为 S00E01 上传单份字幕：写入视频旁，且视频字节与 stat 丝毫未动。
    before_stamp = stamp(s00_video)
    before_bytes = s00_video.read_bytes()
    srt_v1 = b"1\n00:00:00,100 --> 00:00:02,000\n\xe7\x89\xb9\xe5\x88\xab\xe7\xaf\x87\xe7\xac\xac\xe4\xb8\x80\xe7\x89\x88\xe5\xad\x97\xe5\xb9\x95\xe3\x80\x82\n"
    res = client.post(
        f"/api/collections/{cid}/subtitle-only",
        files={"file": ("S00E01.chs.srt", srt_v1, "text/plain")},
        data={"key": "S00E01"},
    )
    assert res.status_code == 200, res.text
    written = Path(res.json()["subtitle_path"])
    assert written == s00_video.with_name("星轨档案 - S00E01.zh.srt")
    assert written.read_bytes() == srt_v1
    assert stamp(s00_video) == before_stamp and s00_video.read_bytes() == before_bytes

    # 已有不同内容的同名字幕时默认保护返回 409，显式 replace=true 后才覆盖。
    srt_v2 = b"1\n00:00:00,100 --> 00:00:02,500\n\xe7\x89\xb9\xe5\x88\xab\xe7\xaf\x87\xe4\xbf\xae\xe8\xae\xa2\xe7\x89\x88\xe5\xad\x97\xe5\xb9\x95\xe3\x80\x82\n"
    blocked = client.post(
        f"/api/collections/{cid}/subtitle-only",
        files={"file": ("S00E01.chs.srt", srt_v2, "text/plain")},
        data={"key": "S00E01"},
    )
    assert blocked.status_code == 409 and written.read_bytes() == srt_v1
    replaced = client.post(
        f"/api/collections/{cid}/subtitle-only",
        files={"file": ("S00E01.chs.srt", srt_v2, "text/plain")},
        data={"key": "S00E01", "replace": "true"},
    )
    assert replaced.status_code == 200 and replaced.json()["replaced"] is True
    assert written.read_bytes() == srt_v2

    # 2. 从字幕包预览草稿里选一份字幕直接补给不在 Plex 快照里的 S02E01。
    draft = client.post(base + "/preview", files=pack(["S02E01.chs.srt"])).json()
    draft_item_id = draft["items"][0]["id"]
    s02_res = client.post(
        f"/api/collections/{cid}/subtitle-only",
        json={"key": "S02E01", "draft_item_id": draft_item_id},
    )
    assert s02_res.status_code == 200, s02_res.text
    assert Path(s02_res.json()["subtitle_path"]).is_file()
    assert s02_video.read_bytes() == b"vid-s02"

    # 单集入口的繁中也写成 .zh，和字幕包预览的后缀一致；旁边不是片库写的繁中如实列出。
    own = s02_video.with_suffix(".chi.srt")
    own.write_text("1\n00:00:00,100 --> 00:00:02,000\n使用者自己放的\n", encoding="utf-8")
    hant = client.post(
        f"/api/collections/{cid}/subtitle-only",
        json={"key": "S02E01", "draft_item_id": draft_item_id, "language": "zh-Hant", "replace": True},
    ).json()
    assert Path(hant["subtitle_path"]).name == s02_video.stem + ".zh.srt"
    assert hant["kept"] == [own.name] and hant["removed"] == [] and own.is_file()

    # 3. 媒体库外的视频路径被拒绝。
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"other")
    escaped = client.post(
        f"/api/collections/{cid}/subtitle-only",
        json={"key": "S02E01", "video_path": str(outside), "draft_item_id": draft_item_id},
    )
    assert escaped.status_code == 422


def library_season(lib, c, keys, suffix, subtitle):
    """媒体库里已有的一季，每集旁边有一份片库写的字幕。返回 ``{集: 视频}``。"""
    root = Path(c["library_root"])
    season = root / "星轨档案 (2023) {tmdb-900001}" / "S01"
    season.mkdir(parents=True)
    videos = {key: season / f"Hoshi Kiroku - {key}.mkv" for key in keys}
    for key, video in videos.items():
        video.write_bytes(MOVIE.read_bytes())
        _write_sidecar(lib.folder, root, video.with_suffix(suffix), subtitle(key))
    entries = [{"key": key, "path": video, "tier": "bdrip"} for key, video in videos.items()]
    adopt(lib.folder, lib._config_for(c), c, entries)
    _drain(lib)
    return videos


def tv_version(key):
    return (
        "[Script Info]\nScriptType: v4.00+\n[Events]\nFormat: Start, End, Style, Text\n"
        f"Dialogue: 0:00:00.10,0:00:00.90,Default,电视版{key}的简体对白\n"
    ).encode()


def confirm_pack(client, base, keys, **options):
    draft = client.post(
        base + "/preview", files=pack([f"{key}.BD.chs.srt" for key in keys])
    ).json()
    choices = {row["key"]: row["selected"] for row in draft["rows"] if row["selected"]}
    assert set(choices) == set(keys)
    body = {"id": draft["id"], "choices": choices, "overrides": [], **options}
    assert client.post(base + "/confirm", json=body).status_code == 200


def test_switching_a_season_keeps_one_managed_subtitle_and_every_user_file(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    keys = [f"S01E{n:02d}" for n in range(1, 13)]
    videos = library_season(lib, c, keys, ".zh.ass", tv_version)
    for key, video in videos.items():
        video.with_suffix(".sc.srt").write_text(
            f"1\n00:00:00,100 --> 00:00:00,900\n用户自己放的{key}简体字幕\n", encoding="utf-8"
        )
    english = videos["S01E02"].with_suffix(".en.srt")
    _write_sidecar(
        lib.folder, Path(c["library_root"]), english,
        b"1\n00:00:00,100 --> 00:00:00,900\nAn independent language\n",
    )
    before = {p: p.read_bytes() for p in videos["S01E01"].parent.iterdir()}
    kept = {p: raw for p, raw in before.items() if p.suffixes[-2:] != [".zh", ".ass"]}

    confirm_pack(client, base, keys, keep_old=["S01E12"])
    _drain(lib)
    after = {p: p.read_bytes() for p in videos["S01E01"].parent.rglob("*") if p.is_file()}
    both = videos["S01E12"].with_suffix(".zh.ass")
    # 每集只剩新选的一份；用户的 12 份、英文字幕、视频和明确要两份都留的那集不动。
    assert after == {
        **kept,
        both: tv_version("S01E12"),
        **{
            video.with_suffix(".zh.srt"):
                f"1\n00:00:00,100 --> 00:00:02,000\n这是第{i}份字幕。\n".encode()
            for i, video in enumerate(videos.values())
        },
    }
    # 重试不生成副本。
    client.post(f"/api/collections/{c['id']}/retry")
    _drain(lib)
    assert {p for p in videos["S01E01"].parent.rglob("*") if p.is_file()} == set(after)


def test_failed_subtitle_write_leaves_the_old_one_in_place(tmp_path, monkeypatch):
    client, lib, c, base = client_and_order(tmp_path)
    videos = library_season(lib, c, ["S01E01"], ".zh.ass", tv_version)
    old = videos["S01E01"].with_suffix(".zh.ass")
    new = videos["S01E01"].with_suffix(".zh.srt")
    with monkeypatch.context() as full:
        def refuse(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        full.setattr(publish, "_write", refuse)
        confirm_pack(client, base, ["S01E01"])
        _drain(lib)
        assert old.read_bytes() == tv_version("S01E01") and not new.exists()
        assert lib.collection(c["id"])["report"]["issues"]
    client.post(f"/api/collections/{c['id']}/retry")
    _drain(lib)
    assert new.is_file() and not old.exists()


def test_misordered_library_subtitles_are_listed_and_put_right_after_confirmation(tmp_path):
    """第 010–012 集按文字排在 02 前面，库里除第 1 集外都装错了集。时长都对得上，只能看内容。"""
    client, lib, c, base = client_and_order(tmp_path)
    keys = [f"S01E{n:02d}" for n in range(1, 13)]

    def text(n):
        lines = (f"第{n:03d}集的第{word}句对白，出发去星港" for word in "一二三四")
        return "\n".join(
            f"{i + 1}\n00:00:00,{i}00 --> 00:00:00,{i}90\n{line}\n" for i, line in enumerate(lines)
        ).encode()

    names = {n: f"[Orbit] Hoshi Kiroku - 0{n}.chs.srt" for n in range(1, 13)}
    # 文字顺序：01、010、011、012、02……09，当成第 1、2、3……集装进了媒体库。
    wrong = sorted(names, key=lambda n: names[n].replace(".chs", ""))
    videos = library_season(lib, c, keys, ".zh.srt", lambda key: text(wrong[keys.index(key)]))
    before = {key: stamp(video) for key, video in videos.items()}

    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as zipped:
        for n, name in names.items():
            zipped.writestr(name, text(n))
    draft = client.post(
        base + "/preview", files={"file": ("整季.chs.zip", result.getvalue(), "application/zip")}
    ).json()
    items = {item["id"]: item["hint"] for item in draft["items"]}
    rows = {row["key"]: row for row in draft["rows"]}
    # 第 1 集装的就是它自己，不动；其余 11 集写明现在这份其实是哪一集的，并选中正确的一份。
    assert rows["S01E01"]["selected"] == ""
    assert rows["S01E01"]["existing_files"][0]["content_key"] is None
    assert {
        key: rows[key]["existing_files"][0]["content_key"] for key in keys[1:]
    } == {key: f"S01E{n:02d}" for key, n in zip(keys[1:], wrong[1:])}
    choices = {key: rows[key]["selected"] for key in keys[1:]}
    assert {key: items[aid] for key, aid in choices.items()} == {key: key for key in keys[1:]}
    assert videos["S01E02"].with_suffix(".zh.srt").read_bytes() == text(10)  # 预览不写文件。

    confirmed = client.post(
        base + "/confirm", json={"id": draft["id"], "choices": choices, "overrides": []}
    )
    assert confirmed.status_code == 200, confirmed.text
    written = lambda: {  # noqa: E731
        row["key"]: row.get("written") for row in client.get(base + "/preview").json()["draft"]["rows"]
    }
    # 匹配确认了还不算写入；第 3 集的字幕这时被用户换成了自己的，写不进去要说清。
    assert set(written().values()) == {None, "pending"}
    own = videos["S01E03"].with_suffix(".zh.srt")
    own.write_text("1\n00:00:00,100 --> 00:00:00,900\n用户自己改过的字幕\n", encoding="utf-8")
    _drain(lib)
    states = written()
    assert states.pop("S01E01") is None and states.pop("S01E03") == "blocked"
    assert set(states.values()) == {"written"}
    assert "用户自己改过" in own.read_text(encoding="utf-8")
    for n, key in enumerate(keys, 1):
        if n != 3:
            assert videos[key].with_suffix(".zh.srt").read_bytes() == text(n)
    assert {key: stamp(video) for key, video in videos.items()} == before


def test_season_pack_with_specials_is_picked_by_language_and_unlabelled_files_can_be_named(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    names = [f"[Orbit] Hoshi Kiroku [{n:02d}].{tag}.srt" for n in range(1, 13) for tag in ("GB", "BIG5")]
    upload = pack([*names, "SP/[Orbit] Hoshi Kiroku [SP01].GB.srt"], "[Orbit] Hoshi Kiroku BDRip TV SP.zip")
    draft = client.post(base + "/preview", files=upload).json()
    items = draft["items"]
    counted = [(i["language"], i["bonus"], bool(i["review_reason"])) for i in items]
    # 包名里的 SP 说的是那一份特典，24 份正片不用逐份确认。
    assert {kind: counted.count(kind) for kind in counted} == {
        ("zh-Hans", False, False): 12, ("zh-Hant", False, False): 12, ("zh-Hans", True, True): 1,
    }
    traditional = {i["hint"]: i["id"] for i in items if i["language"] == "zh-Hant"}
    body = {"id": draft["id"], "choices": traditional, "overrides": []}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 12}

    # 只含汉字、没有标记的一份：不猜成中文，由用户指定，写成 .zh，原始内容不变。
    raw = "1\n00:00:00,100 --> 00:00:00,900\n緊急事態\n".encode()
    videos = library_season(lib, c, ["S01E01"], ".zh.ass", tv_version)
    upload = {"file": ("[Orbit] Hoshi Kiroku [01].srt", raw, "text/plain")}
    draft = client.post(base + "/preview", files=upload).json()
    [item] = draft["items"]
    assert (item["language"], item["written_as"]) == ("und", ".und.srt")
    body = {"id": draft["id"], "choices": {"S01E01": item["id"]}, "overrides": []}
    assert client.post(
        base + "/confirm", json={**body, "languages": {item["id"]: "ja"}}
    ).status_code == 422
    assert client.post(
        base + "/confirm", json={**body, "languages": {item["id"]: "zh-Hant"}}
    ).status_code == 200
    _drain(lib)
    assert videos["S01E01"].with_suffix(".zh.srt").read_bytes() == raw
    assert len(list(videos["S01E01"].parent.glob("*.srt"))) == 1
    [item] = client.post(base + "/preview", files=upload).json()["items"]
    assert (item["language"], item["language_source"]) == ("zh-Hant", "inherited")


def test_specials_pack_trusts_the_same_release_and_refuses_regular_numbers(tmp_path):
    client, lib, _, _ = client_and_order(tmp_path)
    keys = ["S00E01", "S00E02", "S00E03"]
    work = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "title": "星轨档案", "year": 2023}
    c = lib.create(work, "aired", [
        {"key": key, "season": 0, "episode": n, "title": f"特别篇 {n}"} for n, key in enumerate(keys, 1)
    ], {})
    name = "[Orbit] Hoshi Kiroku [Mini Anime {:02d}][1080p]"
    rows = [
        {"key": key, "published": True, "downloaded": True, "duration_seconds": length,
         "destination": str(tmp_path / f"{key}-{name.format(n) if n < 3 else '03'}.mkv")}
        # 第三集读不出片长，原文件名只有编号。
        for n, (key, length) in enumerate(zip(keys, (2.5, 2.5, None), strict=True), 1)
    ]
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps({"rows": rows}), c["id"]))
    address = f"/api/collections/{c['id']}/subtitle-packs/preview"

    def preview(names, end="00:00:02,000", archive="特别篇.chs.zip"):
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            for i, label in enumerate(names):
                z.writestr(label, f"1\n00:00:00,100 --> {end}\n这是第{i}份字幕。\n")
        sent = {"file": (archive, packed.getvalue(), "application/zip")}
        draft = client.post(address, files=sent).json()
        return draft["items"], [row["selected"] for row in draft["rows"]]

    # 同一个集号写了两遍不是冲突；两个数不同才是，要说明并留给用户选。
    items, picked = preview(["Hoshi - S00E01 - 第01集.chs.srt", "Hoshi - S00E02 - 第03集.chs.srt"])
    by_label = {i["label"][:14]: i for i in items}
    assert by_label["Hoshi - S00E01"]["hint"] == "S00E01" and not by_label["Hoshi - S00E01"]["review_reason"]
    assert by_label["Hoshi - S00E02"]["hint"] is None
    assert "互相矛盾" in by_label["Hoshi - S00E02"]["review_reason"]
    assert picked[0] and not any(picked[1:])

    # 压制组按原来的季分目录，成品登记在第 0 季：和成品的原文件同名就直接对上，并写明两个依据。
    # 只有编号的名字哪部作品都对得上，不算同名。
    items, picked = preview([*(f"字幕/S0{n}/{name.format(n)}.sc.srt" for n in (1, 2)), "字幕/S02/03.sc.srt"])
    assert [i["hint"] for i in items[:2]] == ["S00E01", "S00E02"] and all(picked[:2])
    assert [bool(i["review_reason"]) for i in items] == [False, False, True] and not picked[2]
    assert "同名" in items[1]["match_note"] and "第 2 季" in items[1]["match_note"]

    # 只有编号、没写明是特别篇的，片长装得下或读不出都不预选；整包都是特别篇的，有片长的照常。
    whole = "[Orbit] Hoshi Kiroku TV+SP.chs.zip"
    items, picked = preview(
        [f"[Orbit] Hoshi Kiroku [{n:02d}].chs.srt" for n in (1, 2, 3)], "00:00:01,000", whole
    )
    assert not any(picked) and [i["hint"] for i in items] == keys
    assert all("可能是同号的正篇" in i["review_reason"] for i in items)
    items, picked = preview(
        [f"[Orbit] Hoshi Kiroku OVA [{n:02d}].chs.srt" for n in (1, 2, 3)], "00:00:01,000", whole
    )
    assert not any(picked) and [i["hint"] for i in items] == keys
    assert all("特别篇的编号" in i["review_reason"] for i in items)
    items, picked = preview([f"Hoshi [{n:02d}].chs.srt" for n in (1, 2, 3)], "00:00:01,000")
    assert all(picked[:2]) and not picked[2] and "没有片长" in items[2]["review_reason"]

    # 第 13 话就是库里 S00E02 现在的字幕：指向它自己那一份，不改选同号的第 02 话。
    beside = Path(rows[1]["destination"]).with_suffix(".zh.srt")
    beside.write_text("1\n00:00:00,100 --> 00:00:01,000\n这是第1份字幕。\n", encoding="utf-8")
    items, picked = preview(["Hoshi [02].chs.srt", "Hoshi [13].chs.srt"], "00:00:01,000")
    assert items[1]["hint"] == "S00E02" and "完全相同" in items[1]["match_note"]
    assert not any(picked) and "S00E02" in items[0]["review_reason"]
    beside.unlink()

    # 第二季的 SP 从 01 重新编号，集表接在后面：挪过去片长都差一样多才给出集号，仍要人工核对。
    later = lib.create({**work, "source_id": "900002"}, "aired", [
        {"key": f"S00E{n:02d}", "season": 0, "episode": n, "title": f"特别篇 {n}"} for n in range(1, 8)
    ], {})
    lengths = (120, 190, 150, 178, 192, 200, 173)
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps({"rows": [
            {"key": f"S00E{n:02d}", "duration_seconds": length} for n, length in enumerate(lengths, 1)
        ]}), later["id"]))
    first, address = address, f"/api/collections/{later['id']}/subtitle-packs/preview"
    for shift, hints in ((31, ["S00E04", "S00E05", "S00E06", "S00E07"]), (None, [None] * 4)):
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            for n, length in enumerate(lengths[3:], 1):
                end = length - shift if shift else 100 + 9 * n
                z.writestr(f"[Orbit] Hoshi Kiroku 2 [SP{n:02d}].chs.srt",
                           f"1\n00:00:01,000 --> 00:{end // 60:02d}:{end % 60:02d},000\n第二季特别篇{n}\n")
        draft = client.post(address, files={
            "file": ("[星轨档案 第二季 SPs].chs.zip", packed.getvalue(), "application/zip")}).json()
        assert [i["hint"] for i in draft["items"]] == hints
        assert not any(row["selected"] for row in draft["rows"])
        assert all("第 2 季的 SP" in i["review_reason"] for i in draft["items"])
    assert "每集片长" not in draft["items"][0]["review_reason"]
    # 同一目标有两份，一份的对白远超片长：分组照样能选，写明排除了另一份。
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as z:
        for part, end in (("Side A", "01:40"), ("Side B", "50:00")):
            z.writestr(f"[Orbit] Hoshi S00E01 {part}.chs.srt", f"1\n00:00:01,000 --> 00:{end},000\n第{part}段对白\n")
    draft = client.post(address, files={"file": ("a.chs.zip", packed.getvalue(), "application/zip")}).json()
    [group] = draft["groups"]
    assert group["assignments"]["S00E01"] == draft["rows"][0]["selected"] and not group["duplicate_keys"]
    assert any("超出片长" in text for text in group["conflicts"])
    address = first

    # 24 分钟的正篇只有编号碰巧对得上：片长不符，读不出片长的那一集也不能预选。
    items, picked = preview([f"[Orbit] Hoshi Kiroku [{n:02d}].chs.srt" for n in (1, 2, 3)], "00:23:40,000")
    assert not any(picked) and [i["hint"] for i in items] == [None] * 3
    assert all("像是正篇的字幕" in i["review_reason"] for i in items)


def test_short_utf16_subtitle_written_for_one_episode_still_counts_after_a_rescan(tmp_path):
    client, lib, c, _ = client_and_order(tmp_path)
    videos = library_season(lib, c, ["S01E01", "S01E02"], ".en.srt", lambda key: (
        b"1\n00:00:00,100 --> 00:00:00,900\nHello there\n"
    ))
    before = {key: stamp(video) for key, video in videos.items()}
    # 只有一句、分不出简繁也认不出用途的短篇字幕，UTF-16 编码。
    text = (
        "[Script Info]\n[Events]\nFormat: Start, End, Style, Text\n"
        "Dialogue: 0:00:00.10,0:00:00.90,ED,晚安\n"
    )
    sent = client.post(
        f"/api/collections/{c['id']}/subtitle-only",
        files={"file": ("迷你动画 01.ass", text.encode("utf-16"), "text/plain")},
        data={"key": "S01E01", "language": "zh-Hans"},
    )
    assert sent.status_code == 200, sent.text
    written = Path(sent.json()["subtitle_path"])
    # Plex 认不出部分 UTF-16 字幕：按原文写成 UTF-8，一个字都不变。
    assert sent.json()["converted_from"] == "UTF-16"
    assert written.read_bytes() == text.encode("utf-8-sig")
    for _ in range(2):
        _drain(lib)
        with lib.store.tx() as run:
            run("UPDATE collections SET next_run=0,media_revision=media_revision+1 WHERE id=?", (c["id"],))
    _drain(lib)
    first, second = lib.collection(c["id"])["report"]["rows"][:2]
    assert first["subtitle_satisfied"] and first["subtitle_published"]
    assert (first["subtitle"]["language"], first["subtitle"]["language_source"]) == ("zh-Hans", "user")
    assert not second["subtitle_satisfied"]

    # 文件头损坏的中文字幕播放器打不开：不算有字幕；照原文只修文件头，原件留底。
    def broken(head):
        return (head + text.partition("\n")[2].replace("ED", "Default")).encode()

    own = videos["S01E02"].with_suffix(".zh.ass")
    base = f"/api/collections/{c['id']}/subtitle-only"
    for head, fixed in (
        ("\ufeff\ufeff[Script Info]\n", "[Script Info]\n"),
        ("Script Info]\n", "[Script Info]\n"),
        ("0[Script Info]\n", "[Script Info]\n"),
        ("星港字幕组[Script Info]\n", "[Script Info]\n; 星港字幕组\n"),
        ("", "[Script Info]\n"),
    ):
        own.write_bytes(broken(head))
        client.post(f"/api/collections/{c['id']}/retry")
        _drain(lib)
        row = lib.collection(c["id"])["report"]["rows"][1]
        assert not row["subtitle_satisfied"]
        assert any("文件头损坏" in (o.get("invalid") or "") for o in row["candidates"])
        listed = {v["path"]: v["unplayable_subtitles"] for v in client.get(base).json()["videos"]}
        assert listed == {str(videos["S01E01"]): [], str(videos["S01E02"]): [own.name]}
        mended = client.post(
            base + "/repair", json={"video_path": str(videos["S01E02"]), "name": own.name}
        )
        assert mended.status_code == 200, mended.text
        assert own.read_bytes().removeprefix(b"\xef\xbb\xbf") == broken(fixed)
        assert Path(mended.json()["backup"]).read_bytes() == broken(head)
        _drain(lib)
        assert lib.collection(c["id"])["report"]["rows"][1]["subtitle_satisfied"]
    assert client.post(
        base + "/repair", json={"video_path": str(videos["S01E02"]), "name": own.name}
    ).status_code == 409
    assert {key: stamp(video) for key, video in videos.items()} == before


def test_numbers_alone_do_not_pass_for_a_later_season(tmp_path, monkeypatch):
    client, lib, first, _ = client_and_order(tmp_path)

    def text(season, n):
        lines = (f"第{season}季第{n}集的第{word}句对白，出发去星港" for word in "一二三四")
        return "\n".join(
            f"{i + 1}\n00:00:00,{i}00 --> 00:00:00,{i}90\n{line}\n" for i, line in enumerate(lines)
        ).encode()

    keys = [f"S01E{n:02d}" for n in range(1, 4)]
    videos = library_season(lib, first, keys, ".zh.srt", lambda key: text(1, int(key[-2:])))
    targets = [
        {"key": f"S02E{n:02d}", "season": 2, "episode": n, "title": f"第{n}集"} for n in range(1, 4)
    ]
    c = lib.create(first["work"], "aired", targets, {"preview": False})
    folder = videos["S01E01"].parent.with_name("S02")
    folder.mkdir()
    video = folder / "Hoshi Kiroku - S02E01.mkv"
    video.write_bytes(MOVIE.read_bytes())
    adopt(lib.folder, lib._config_for(c), c, [{"key": "S02E01", "path": video, "tier": "bdrip"}])
    _drain(lib)
    base = f"/api/collections/{c['id']}/subtitle-packs"

    def preview(season, name="字幕.chs.zip"):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w") as zipped:
            for n in range(1, 4):
                zipped.writestr(f"{n:02d}.chs.srt", text(season, n))
        upload = {"file": (name, result.getvalue(), "application/zip")}
        return client.post(base + "/preview", files=upload).json()

    # 集号和片长都对得上，内容却是第一季的：说出是哪一集，一集也不预选。
    draft = preview(1)
    assert not any(row["selected"] for row in draft["rows"])
    assert "S01E01" in draft["items"][0]["review_reason"]
    # 包名没写季号、内容也没得比：同样不预选，用户核对后才能用。
    draft = preview(2)
    assert not any(row["selected"] for row in draft["rows"])
    assert all(i["season_open"] and "第几季" in i["review_reason"] for i in draft["items"])
    chosen = draft["items"][0]["id"]
    beside = client.get(base + "/opening", params={"key": "S02E01", "item": chosen}).json()
    rs.SubtitleOpening.model_validate(beside)
    assert beside["candidate"]["lines"][0]["text"].startswith("第2季第1集")
    assert not beside["current"]["lines"] and beside["current"]["message"]
    # 内封有几条时先读完整对白，招牌歌词轨排在后面，可以指定改读。
    report = lib.collection(c["id"])["report"]
    report["rows"][0]["candidates"] = [
        {"id": f"track:{n}", "source": "embedded", "label": label, "purpose": "unknown"}
        for n, label in ((3, "Signs & Songs"), (4, "Full Subtitles"))
    ]
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"]))
    with monkeypatch.context() as patch:
        patch.setattr(pack_review, "opening_lines", lambda path, config, track=None: [
            {"start": 1.0, "text": f"轨 {track}"}
        ])
        asked = {"key": "S02E01", "item": chosen}
        first = client.get(base + "/opening", params=asked).json()
        other = client.get(base + "/opening", params={**asked, "source": "track:3"}).json()
    assert [first["current"]["id"], other["current"]["id"]] == ["track:4", "track:3"]
    assert [x["id"] for x in first["choices"]] == ["track:4", "track:3"]
    assert "4" in first["current"]["label"]
    body = {"id": draft["id"], "choices": {"S02E01": chosen}}
    assert client.post(base + "/confirm", json=body).status_code == 422
    assert client.post(base + "/confirm", json={**body, "overrides": ["S02E01"]}).status_code == 200
    # 写明第二季的包照常预选，已经确认过的那一集不动。
    draft = preview(2, "第二季.chs.zip")
    assert [bool(row["selected"]) for row in draft["rows"]] == [False, True, True]
    assert draft["rows"][0]["keep"]


def test_unreadable_online_pack_keeps_the_previous_preview_and_is_remembered(tmp_path, monkeypatch):
    from rar_builder import rar5

    client, lib, _, base = client_and_order(tmp_path)
    post = "https://bbs.acgrip.com/thread-1-1-1.html"
    good = [f"{n:02d}.chs.srt" for n in range(1, 13)]
    blobs = {
        "1": ("第一版.chs.zip", archive(good)),
        "2": ("合集.rar", rar5(("说明.txt", b"readme"), ("第一季/BD.rar", rar5(("01.chs.srt", b"x"))))),
        "3": ("第二版.chs.zip", archive([*good[:11], "12.v2.chs.srt"])),
    }
    page = "<title>星轨档案</title>" + "".join(
        f'<a href="attachment.php?aid={aid}">{name}</a>' for aid, (name, _) in blobs.items()
    )

    def read(url, *_):
        aid = next((a for a in blobs if f"aid={a}" in url), None)
        return blobs[aid][1] if aid else page.encode()

    monkeypatch.setattr(network, "_read", read)
    search = lambda: client.get(base, params={"source": "vcb", "post": post}).json()["items"]  # noqa: E731
    found = {item["label"]: item for item in search()}
    assert len(found) == 3 and not any(item.get("last_failure") for item in found.values())

    def preview(name):
        body = {"source": "vcb", "post": post, "url": found[name]["url"]}
        return client.post(base + "/preview", json=body)

    first = preview("第一版.chs.zip").json()
    refused = preview("合集.rar")
    assert refused.status_code == 422
    message = refused.json()["detail"]
    assert "第一季/BD.rar" in message and "不会自动展开" in message
    # 上一次的预览和选择原样留着，仍然可以确认。
    assert client.get(base + "/preview").json()["draft"] == first
    marked = {item["label"]: item.get("last_failure") for item in search()}
    assert marked["合集.rar"]["at"] and "第一季/BD.rar" in marked["合集.rar"]["message"]
    assert [name for name, failure in marked.items() if not failure] == ["第一版.chs.zip", "第二版.chs.zip"]
    second = preview("第二版.chs.zip")
    assert second.status_code == 200 and all(row["selected"] for row in second.json()["rows"])


def test_pack_preview_blocks_remake_year_and_count_mismatch_but_allows_reissue_review(tmp_path):
    """H72：2000 年 12 集老版预览 2019 年 18 集重制版字幕包时阻止预选并列出对照，而蓝光再版年份可人工复核选用。"""
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    client = TestClient(app)

    work_2000 = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "34152",
        "title": "幻影死神",
        "original_title": "Boogiepop Phantom",
        "year": 2000,
    }
    work_2019 = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "84163",
        "title": "幻影死神",
        "original_title": "Boogiepop and Others",
        "year": 2019,
    }
    t12 = [{"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"老版第{n}集", "date": "2000-01-05"} for n in range(1, 13)]
    t18 = [{"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"新版第{n}集", "date": "2019-01-04"} for n in range(1, 19)]
    c2000 = lib.create(work_2000, "aired", t12, {"preview": True})
    c2019 = lib.create(work_2019, "aired", t18, {"preview": True})

    # 36 份（18 集简繁）文件名均含 2019。
    srt_sc = "1\n00:00:01,000 --> 00:00:04,000\n简体中文对白测试\n"
    srt_tc = "1\n00:00:01,000 --> 00:00:04,000\n繁體中文對白測試\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in range(1, 19):
            zf.writestr(f"Boogiepop (2019) - {n:02d}.chs.srt", srt_sc)
            zf.writestr(f"Boogiepop (2019) - {n:02d}.cht.srt", srt_tc)
    blob = buf.getvalue()

    draft_2000 = client.post(
        f"/api/collections/{c2000['id']}/subtitle-packs/preview",
        files={"file": ("Boogiepop.zip", blob, "application/zip")},
    ).json()
    assert draft_2000["pack_conflict"]["blocking"] is True
    assert 2019 in draft_2000["pack_conflict"]["pack_years"]
    assert draft_2000["pack_conflict"]["pack_episode_count"] == 18
    assert any(w["source_id"] == "84163" for w in draft_2000["pack_conflict"]["competing_works"])
    assert all(row["selected"] == "" for row in draft_2000["rows"])

    # 同一份 36 字幕包预览 2019 年 18 集版时正常展示 18 组候选并无版本冲突。
    draft_2019 = client.post(
        f"/api/collections/{c2019['id']}/subtitle-packs/preview",
        files={"file": ("Boogiepop.zip", blob, "application/zip")},
    ).json()
    assert not draft_2019.get("pack_conflict")
    assert all(row["selected"] for row in draft_2019["rows"])

    # 仅含蓝光再版年份（12 集）的样例标为再版年份提示而非阻塞冲突，允许用户复核后选用。
    reissue = io.BytesIO()
    with zipfile.ZipFile(reissue, "w") as zf:
        for n in range(1, 13):
            zf.writestr(f"Boogiepop [2019 BDRip] - {n:02d}.chs.srt", srt_sc)
    draft_reissue = client.post(
        f"/api/collections/{c2000['id']}/subtitle-packs/preview",
        files={"file": ("Boogiepop_2019_BDRip.zip", reissue.getvalue(), "application/zip")},
    ).json()
    assert draft_reissue["pack_conflict"]["reissue_year_only"] is True
    assert draft_reissue["pack_conflict"]["blocking"] is False
    chosen = {r["key"]: r["selected"] for r in draft_reissue["rows"] if r["selected"]}
    assert len(chosen) == 12
    assert client.post(
        f"/api/collections/{c2000['id']}/subtitle-packs/confirm",
        json={"id": draft_reissue["id"], "choices": chosen, "overrides": []},
    ).status_code == 200


def test_series_pack_groups_by_folder_and_layout_with_missing_and_revision_conflicts(tmp_path):
    """系列包按子目录和版式分组，首集保留多候选不误选；删一集加修订版时分别提示缺集和版本冲突且不跨目录填补。"""
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    client = TestClient(app)
    work = {"provider": "tmdb", "kind": "tv", "source_id": "55001", "title": "超时空要塞", "year": 1982}
    targets = [{"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"第{n}集"} for n in range(1, 7)]
    c = lib.create(work, "aired", targets, {"preview": True})

    def ass_with_res(w, h, line):
        return (
            f"[Script Info]\nPlayResX: {w}\nPlayResY: {h}\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            f"Dialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,{line}\n"
        ).encode()

    # 四个子目录对应初代(960x720)、Zero、II、7；首集同时命中 4 个候选，系统安全留空。
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in range(1, 7):
            zf.writestr(f"Macross_1982/[SubA] Macross [{n:02d}].chs.ass", ass_with_res(960, 720, f"初代第{n}集"))
            zf.writestr(f"Macross_Zero/[SubB] Macross Zero [{n:02d}].chs.ass", ass_with_res(1920, 1080, f"Zero第{n}集"))
        zf.writestr("Macross_II/[SubC] Macross II [01].chs.ass", ass_with_res(1440, 1080, "II第1集"))
        zf.writestr("Macross_7/[SubD] Macross 7 [01].chs.ass", ass_with_res(960, 720, "7第1集"))

    draft = client.post(
        f"/api/collections/{c['id']}/subtitle-packs/preview",
        files={"file": ("Macross_Series.zip", buf.getvalue(), "application/zip")},
    ).json()
    assert all(r["selected"] == "" for r in draft["rows"])
    e01_items = [i for i in draft["items"] if i["hint"] == "S01E01"]
    assert len(e01_items) == 4
    first_gen = next(g for g in draft["groups"] if g["folder"] == "Macross_1982" and g["layout"] == "960x720")
    assert first_gen["covered_count"] == 6 and not first_gen["missing_keys"] and not first_gen["duplicate_keys"]
    assert len(set(first_gen["assignments"].values())) == 6

    # 删除第 4 集并为第 2 集增加 v2 修订版：提示缺 S01E04 与 S01E02 版本冲突，绝不跨目录从 Macross_Zero 填补。
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        for n in (1, 2, 3, 5, 6):
            zf.writestr(f"Macross_1982/[SubA] Macross [{n:02d}].chs.ass", ass_with_res(960, 720, f"初代第{n}集"))
        zf.writestr("Macross_1982/[SubA] Macross [02v2].chs.ass", ass_with_res(960, 720, "初代第2集修订版"))
        for n in range(1, 7):
            zf.writestr(f"Macross_Zero/[SubB] Macross Zero [{n:02d}].chs.ass", ass_with_res(1920, 1080, f"Zero第{n}集"))
    draft2 = client.post(
        f"/api/collections/{c['id']}/subtitle-packs/preview",
        files={"file": ("Macross_Series_v2.zip", buf2.getvalue(), "application/zip")},
    ).json()
    g2 = next(g for g in draft2["groups"] if g["folder"] == "Macross_1982")
    assert g2["missing_keys"] == ["S01E04"]
    assert "S01E02" in g2["duplicate_keys"] and len(g2["duplicate_keys"]["S01E02"]) == 2
    assert "S01E04" not in g2["assignments"] and "S01E02" not in g2["assignments"]
    assert set(g2["assignments"]) == {"S01E01", "S01E03", "S01E05", "S01E06"}

    # 四集 OVA 的片单：目录和文件名写着这部作品的才算数，别的作品集数再多也不拦预选；
    # OVA 01–04 就是这四集，剧场版不对应单集。单部附送的 OVA 数量对不上整季，仍是特典。
    plus = lib.create(
        {"provider": "tmdb", "kind": "tv", "source_id": "21733", "title": "超时空要塞 PLUS", "year": 1994},
        "aired", targets[:4], {},
    )

    def series(ova):
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            for n in range(1, ova + 1):
                z.writestr(f"[超时空要塞 PLUS][10bit][字幕包]/[YYDM][Macross plus][OVA{n:02d}][BDRIP].SC.ass",
                           ass_with_res(384, 288, f"PLUS 第{n}集的对白"))
            z.writestr("[超时空要塞 PLUS][10bit][字幕包]/[YYDM][Macross plus][MOVIE][BDRIP].SC.ass",
                       ass_with_res(384, 288, "这是剧场版的对白"))
            for n in range(1, 8):
                z.writestr(f"[超时空要塞 7][10bit][字幕包][YY]/[YYDM][Macross 7][{n:02d}][BDRIP].SC.ass",
                           ass_with_res(384, 288, f"七第{n}集的对白"))
        return client.post(
            f"/api/collections/{plus['id']}/subtitle-packs/preview",
            files={"file": ("超时空要塞系列.zip", packed.getvalue(), "application/zip")},
        ).json()

    whole = series(4)
    assert not whole.get("pack_conflict")
    chosen = {i["id"]: i["label"] for i in whole["items"]}
    assert [f"OVA{n:02d}" in chosen[r["selected"]] for n, r in enumerate(whole["rows"], 1)] == [True] * 4
    assert [i["other_work"] for i in whole["items"] if i.get("other_work")] == ["超时空要塞 7"] * 7
    assert [i["label"].rsplit("/", 1)[1] for i in whole["items"] if i.get("film")] == [
        "[YYDM][Macross plus][MOVIE][BDRIP].SC.ass"]
    assert [g["covered_count"] for g in whole["groups"]] == [4]
    bundled = series(2)
    assert not any(r["selected"] for r in bundled["rows"])
    assert [i["bonus"] for i in bundled["items"] if "OVA" in i["label"]] == [True, True]
