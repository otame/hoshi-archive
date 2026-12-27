"""TMDB 剧集组当集序用：集号按 Plex 给剧集组编的号，海报条目核实过的范围按单集编号带过去。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import plex, plex_orders, subtitle_autofill
from backend.app import create_app
from backend.catalog import discovery, metadata, router
from backend.catalog.common import CatalogError
from backend.catalog.plex_matches import _plex_ordering_compatible
from backend.db import library_path
from backend.media.source_files import _inferred_keys
from backend.orders import follows_broadcast

pytestmark = pytest.mark.integration

SPLIT_ID = "6400000000000000000a0001"
SPLIT = "group:" + SPLIT_ID
WHOLE = "group:6400000000000000000a0002"
EPISODES = "/api/works/tmdb/tv/900001/episodes"


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    app.state.data_dir = tmp_path
    app.state.config = lambda: {"mode": "demo"}
    app.include_router(router, prefix="/api")
    return TestClient(app)


def keys(season, first, last):
    return [f"S{season:02}E{e:02}" for e in range(first, last + 1)]


def test_groups_are_listed_for_tmdb_series_only(client):
    groups = client.get("/api/works/tmdb/tv/900001/episode-groups").json()["items"]
    assert [
        (g["id"], g["name"], g["type_label"], g["group_count"], g["episode_count"])
        for g in groups
    ] == [
        (SPLIT_ID, "分段放送", "电视播出", 4, 16),
        ("6400000000000000000a0002", "连续编排", "绝对集序", 1, 14),
    ]
    for path in (
        "/api/works/tvdb/tv/810001/episode-groups",
        "/api/works/tmdb/movie/900002/episode-groups",
        "/api/works/tmdb/tv/900003/episode-groups",
    ):
        assert client.get(path).json()["items"] == []


def test_group_order_numbers_episodes_the_way_plex_does(client):
    original = client.get(EPISODES).json()
    assert original["episode_group"] is None
    assert "aired_key" not in original["items"][0]
    aired = {e["provider_episode_id"]: e for e in original["items"]}
    data = client.get(EPISODES, params={"order": SPLIT}).json()
    assert data["episode_group"]["name"] == "分段放送"
    assert data["season_names"] == {"0": "特别篇", "1": "第一部分", "2": "第二部分", "3": "续篇"}
    rows = {e["key"]: e for e in data["items"]}
    assert list(rows) == [*keys(0, 1, 2), *keys(1, 1, 6), *keys(2, 1, 6), *keys(3, 1, 2)]
    # 剧集组第 2 季第 1 集就是播出集序的 S01E07：同一个 TMDB 单集，标题和首播日照搬。
    second = rows["S02E01"]
    assert second["provider_episode_id"] == "900001-1-7"
    assert (second["title"], second["date"]) == (
        aired["900001-1-7"]["title"],
        aired["900001-1-7"]["date"],
    )
    whole = client.get(EPISODES, params={"order": WHOLE}).json()["items"]
    assert [e["key"] for e in whole] == keys(1, 1, 14)
    assert whole[-1]["provider_episode_id"] == "900001-2-2"
    assert [rows[k]["aired_key"] for k in ("S00E01", "S01E06", "S02E01", "S03E02")] == [
        "S00E01", "S01E06", "S01E07", "S02E02"
    ]


def test_group_orders_are_checked(client):
    assert client.get(EPISODES, params={"order": "group:6400000000000000000a0009"}).status_code == 404
    # 别的剧的剧集组对不上这部剧。
    other = client.get("/api/works/tmdb/tv/900003/episodes", params={"order": SPLIT})
    assert other.status_code == 404
    for bad in ("group:xyz", "group:", "group:6400000000000000000A0001", "6400000000000000000a0001"):
        assert client.get(EPISODES, params={"order": bad}).status_code == 422
    for work in ("tvdb/tv/810001", "tmdb/movie/900002"):
        assert client.get(f"/api/works/{work}/episodes", params={"order": SPLIT}).status_code == 422


def test_verified_cour_carries_over_to_the_group_by_episode_id(client):
    split = client.get(EPISODES, params={"order": SPLIT, "subject_id": 3304}).json()
    assert split["mapped_season_keys"] == keys(2, 1, 6)
    assert split["suggested_season"] is None
    # 连续编排把两季排成一季：这六集是其中一段，照样带过去。
    whole = client.get(EPISODES, params={"order": WHOLE, "subject_id": 3304}).json()
    assert whole["mapped_season_keys"] == keys(1, 7, 12)
    # 没有核实范围时按首播日选剧集组里的季。
    first = client.get(EPISODES, params={"order": SPLIT, "subject_id": 3301}).json()
    assert first["mapped_season_keys"] == []
    assert first["suggested_season"] == {"season": 1, "reason": "date"}


def test_collections_keep_the_group_order(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    ref = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
    body = {"work_ref": ref, "order": SPLIT, "keys": keys(2, 1, 6)}
    created = client.post("/api/collections", json=body)
    assert created.status_code == 200, created.text
    collection = client.get("/api/collections/" + created.json()["id"]).json()
    assert collection["order"] == SPLIT
    assert [t["key"] for t in collection["targets"]] == keys(2, 1, 6)
    assert collection["targets"][0]["provider_episode_id"] == "900001-1-7"
    # 剧集组的一季也要整季选；播出集序的集号在剧集组里不算数。
    for wrong in (keys(2, 1, 3), ["S01E07"]):
        response = client.post("/api/collections", json={**body, "keys": wrong})
        assert response.status_code == 422, wrong
    # 播出集序的片单可以和剧集组对照，同一个 TMDB 单集对得上。
    aired = client.post(
        "/api/collections", json={"work_ref": ref, "keys": keys(1, 1, 12)}
    ).json()
    diff = client.post(f"/api/collections/{aired['id']}/compare-order", json={"order": SPLIT})
    assert diff.status_code == 200, diff.text
    moved = {r["from"]: r["to"] for r in diff.json()["changes"]}
    assert (moved["S01E06"], moved["S01E07"], moved["S01E12"]) == ("S01E06", "S02E01", "S02E06")


def test_plex_numbers_count_only_when_the_show_uses_that_group():
    compatible = _plex_ordering_compatible
    assert compatible({"show_ordering": "tmdb:" + SPLIT_ID}, "tmdb", SPLIT)
    assert compatible({"show_ordering": SPLIT_ID.upper()}, "tmdb", SPLIT)
    for ordering in ("", "tmdbAiring", "tmdb:6400000000000000000a0002"):
        assert not compatible({"show_ordering": ordering}, "tmdb", SPLIT)
    assert not compatible({"show_ordering": SPLIT_ID}, "tvdb", SPLIT)
    # Plex 这部剧选了剧集组时，播出集序的集号不能拿来对。
    assert not compatible({"show_ordering": SPLIT_ID}, "tmdb", "aired")
    assert compatible({"show_ordering": "tmdbAiring"}, "tmdb", "aired")


def test_live_group_reads_the_tmdb_shape(monkeypatch):
    group, foreign = "5f0000000000000000000001", "5f0000000000000000000002"
    calls = []

    def episode(n):
        return {"id": 700 + n, "episode_number": n, "name": f"第{n}话", "air_date": f"2020-01-0{n}"}

    def fake(config, path, **params):
        calls.append(path)
        if path == "/tv/77":
            raw = {"id": 77, "name": "测试剧", "first_air_date": "2020-01-01",
                   "seasons": [{"season_number": 1}]}
            if params.get("append_to_response") == "season/1":
                raw["season/1"] = {"episodes": [episode(n) for n in (1, 2, 3)]}
            return raw
        if path == "/tv/77/episode_groups":
            return {"results": [
                {"id": group, "name": "Cours", "type": 6, "group_count": 2, "episode_count": 3},
                {"id": "not-a-group", "name": "坏数据"},
            ]}
        if path in ("/tv/episode_group/" + group, "/tv/episode_group/" + foreign):
            show = 77 if path.endswith(group) else 99
            return {"id": path.rsplit("/", 1)[1], "name": "Cours", "type": 6, "groups": [
                {"name": "Part 2", "order": 2, "episodes": [{"id": 703, "show_id": show, "order": 0}]},
                {"name": "Part 1", "order": 1, "episodes": [
                    {"id": 702, "show_id": show, "order": 1},
                    {"id": 701, "show_id": show, "order": 0},
                ]},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(metadata, "tmdb", fake)
    config = {"mode": "live"}
    listed = metadata.episode_groups(config, "tmdb", "tv", "77")
    assert [(g["id"], g["type_label"]) for g in listed] == [(group, "制作季")]
    rows = metadata.get_episodes(config, "tmdb", "tv", "77", "group:" + group)
    assert [(r["key"], r["provider_episode_id"], r["title"]) for r in rows] == [
        ("S01E01", "701", "第1话"),
        ("S01E02", "702", "第2话"),
        ("S02E01", "703", "第3话"),
    ]
    assert metadata.season_names(config, "77", "group:" + group) == {"1": "Part 1", "2": "Part 2"}
    with pytest.raises(CatalogError) as raised:
        metadata.get_episodes(config, "tmdb", "tv", "77", "group:" + foreign)
    assert raised.value.status == 404


# ---- Plex 里的剧自动改成同一个剧集组 -------------------------------------------------

OPTIONS = (
    "tmdbAiring:The Movie Database (Aired)|aired:TheTVDB (Aired)"
    f"|tmdb_{SPLIT_ID}:The Movie Database (分段放送)"
    "|tmdb_6400000000000000000a0002:The Movie Database (连续编排)"
)


def test_plex_choice_is_the_option_naming_the_group():
    choice = plex_orders.choice_for
    assert choice({"enumValues": OPTIONS}, SPLIT_ID, "分段放送") == "tmdb_" + SPLIT_ID
    # 只在名称里写编号，或者只写名字（且只有一项）的也认。
    assert choice({"enumValues": f"tmdbAiring:TMDB|g1:Group {SPLIT_ID}"}, SPLIT_ID, "") == "g1"
    assert choice({"enumValues": "tmdbAiring:TMDB|g1:TMDB (分段放送)"}, SPLIT_ID, "分段放送") == "g1"
    # 名字对上两项、名字只对上 Plex 自带的集序、没有这一项：都不改。
    assert choice({"enumValues": "g1:分段放送 A|g2:分段放送 B"}, SPLIT_ID, "分段放送") is None
    assert choice({"enumValues": "tmdbAiring:分段放送"}, SPLIT_ID, "分段放送") is None
    assert choice({"enumValues": "tmdbAiring:TMDB|aired:TVDB"}, SPLIT_ID, "分段放送") is None
    assert choice(None, SPLIT_ID, "分段放送") is None


@pytest.fixture
def plex_world(tmp_path, monkeypatch):
    """A demo app with one published group-order collection, and a Plex that records writes."""
    client = TestClient(create_app(tmp_path / "state", "demo", start_worker=False))
    anime = tmp_path / "Anime"
    body = {
        "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "order": SPLIT,
        "keys": keys(2, 1, 6),
    }
    cid = client.post("/api/collections", json=body).json()["id"]
    state = Path(client.app.state.library.folder)
    show = anime / "星轨档案"
    report = {"rows": [
        {"key": "S02E01", "published": True, "destination": str(show / "Season 02" / "e1.mkv")},
        {"key": "S02E02", "published": False, "destination": str(show / "Season 02" / "e2.mkv")},
    ]}
    with closing(sqlite3.connect(library_path(state))) as con, con:
        con.execute(
            "UPDATE collections SET report=?, library_root=? WHERE id=?",
            (json.dumps(report), str(anime), cid),
        )
    config = {"mode": "demo", "plex_url": "http://plex:32400", "plex_token": "t", "tv_root": str(anime)}

    def plex_show(key, section, folder, ordering=""):
        return {
            "kind": "tv", "ids": ["tmdb:900001", "tvdb:810001"], "rating_key": key,
            "section_key": section, "titles": ["星轨档案"], "show_ordering": ordering,
            "season_ep_parts": {"2": {"1": [[str(folder / "Season 02" / "e1.mkv")]]}},
        }

    sections = [
        {"key": "2", "type": "show", "title": "Anime", "locations": [str(anime)]},
        {"key": "3", "type": "show", "title": "追番", "locations": [str(tmp_path / "Airing")]},
    ]
    sent, offered = [], {"enumValues": OPTIONS}

    def read(session, base, path, params=None):
        sent.append(("GET", path, None))
        return {"Setting": [{"id": "showOrdering", "value": "", **offered}]}

    def put(session, base, path, params=None):
        sent.append(("PUT", path, params))

    monkeypatch.setattr(plex, "_read", read)
    monkeypatch.setattr(plex_orders, "_put", put)
    logged = []
    world = dict(
        root=state, config=config, sections=sections, sent=sent, offered=offered, client=client,
        logged=logged, activity=lambda kind, note, **kwargs: logged.append((kind, note)),
        ours=plex_show("55", "2", show),
        # 同一部剧在另一个媒体库里也有一份（比如追番目录），那份不归这张片单。
        other=plex_show("77", "3", tmp_path / "Airing" / "星轨档案"),
    )
    return world


def test_plex_show_holding_the_collection_switches_to_its_group(plex_world):
    w = plex_world
    works = [w["ours"], w["other"]]
    changed = plex_orders.apply(w["root"], w["config"], works, w["sections"], w["activity"], now=1000)
    assert changed == ["55"]
    assert w["sent"] == [
        ("GET", "/library/metadata/55/prefs", None),
        ("PUT", "/library/metadata/55/prefs", {"showOrdering": "tmdb_" + SPLIT_ID}),
        ("PUT", "/library/metadata/55/refresh", None),
    ]
    assert w["logged"] == [("plex_order", "已把 Plex 里「星轨档案」的集序改成 TMDB 剧集组「分段放送」，并请 Plex 刷新这部剧")]
    # Plex 还在刷新、同步读到的仍是旧集序：不再改第二遍。
    w["sent"].clear()
    assert plex_orders.apply(w["root"], w["config"], works, w["sections"], now=1300) == []
    assert w["sent"] == []
    # 改好以后，同步读到的就是这个剧集组，什么也不做。
    done = {**w["ours"], "show_ordering": "tmdb_" + SPLIT_ID}
    assert plex_orders.apply(w["root"], w["config"], [done], w["sections"], now=10**9) == []
    assert w["sent"] == []


def test_plex_without_the_group_is_refreshed_once_then_reported(plex_world):
    w = plex_world
    w["offered"]["enumValues"] = "tmdbAiring:The Movie Database (Aired)|aired:TheTVDB (Aired)"
    run = lambda now: plex_orders.apply(  # noqa: E731
        w["root"], w["config"], [w["ours"]], w["sections"], w["activity"], now=now
    )
    assert run(1000) == []
    # 新建的剧集组可能要刷新后才列出：先只刷新，不记日志。
    assert w["sent"][-1] == ("PUT", "/library/metadata/55/refresh", None)
    assert w["logged"] == []
    w["sent"].clear()
    assert run(1000 + plex_orders._SETTLE + 1) == []
    assert [s for s in w["sent"] if s[0] == "PUT"] == []
    kind, note = w["logged"][-1]
    assert kind == "plex_order_error"
    assert "没有为「星轨档案」列出 TMDB 剧集组「分段放送」" in note and "The Movie Database (Aired)" in note
    # 之后隔几个小时才再试。
    w["sent"].clear()
    assert run(1000 + plex_orders._SETTLE + 60) == [] and w["sent"] == []


def test_plex_order_recovery_is_scoped_to_server_and_show(plex_world, monkeypatch):
    w = plex_world
    client = w["client"]
    lib = client.app.state.library

    def apply(key, now, url="http://plex:32400"):
        return plex_orders.apply(
            w["root"], {**w["config"], "plex_url": url}, [{**w["ours"], "rating_key": key}],
            w["sections"], lib.record_activity, now=now,
        )

    def fail(*args):
        raise plex.PlexError("无法连接")

    with monkeypatch.context() as patch:
        patch.setattr(plex_orders, "_ordering_setting", fail)
        assert not apply("55", 1000)
        assert not apply("77", 1000)
    assert client.get("/api/activity").json()["attention_count"] == 2
    assert apply("55", 10**9) == ["55"]
    assert apply("77", 10**9, "http://other:32400") == ["77"]
    assert client.get("/api/activity").json()["attention_count"] == 1
    assert apply("77", 10**9) == ["77"]
    assert client.get("/api/activity").json()["attention_count"] == 0


def test_plex_sync_recognizes_manually_corrected_order_once(plex_world, monkeypatch):
    w = plex_world
    client = w["client"]
    log = client.app.state.library.record_activity

    def fail(*args):
        raise plex.PlexError("无法连接")

    monkeypatch.setattr(plex_orders, "_ordering_setting", fail)
    plex_orders.apply(w["root"], w["config"], [w["ours"]], w["sections"], log)
    assert client.get("/api/activity").json()["attention_count"] == 1
    corrected = {**w["ours"], "show_ordering": "tmdb_" + SPLIT_ID}
    for _ in range(2):
        assert plex_orders.apply(w["root"], w["config"], [corrected], w["sections"], log) == []
    history = client.get("/api/activity").json()
    assert history["attention_count"] == 0
    assert sum(r["label"] == "调整 Plex 集序" for r in history["items"]) == 1
    assert not w["sent"]


def test_plex_order_is_left_alone_without_published_files_or_a_clear_show(plex_world, tmp_path):
    w = plex_world
    with closing(sqlite3.connect(library_path(w["root"]))) as con, con:
        con.execute("UPDATE collections SET report='{}'")
    assert plex_orders.wanted(w["root"], w["config"]) == []
    with closing(sqlite3.connect(library_path(w["root"]))) as con, con:
        report = {"rows": [{"published": True, "destination": str(tmp_path / "Anime" / "星轨档案" / "S" / "a.mkv")}]}
        con.execute("UPDATE collections SET report=?", (json.dumps(report),))
    # 这部剧的目录对不上 Plex 的任何媒体库路径，而 Plex 里同一 TMDB 编号的剧有两部：哪部都不动。
    elsewhere = [{**w["ours"], "section_key": "9"}, {**w["other"], "section_key": "8"}]
    assert plex_orders.apply(w["root"], w["config"], elsewhere, w["sections"], now=1) == []
    assert w["sent"] == []


def test_a_failing_order_change_never_fails_the_plex_sync(monkeypatch, tmp_path):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(plex_orders, "apply", broken)
    plex._apply_group_orders(tmp_path, {"plex_url": "http://plex"}, [], [], None)


# ---- 剧集组片单和播出集序片单对齐 ----------------------------------------------------

WORK = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "title": "星轨档案", "year": 2023}


def grouped(*pairs, order=SPLIT):
    """剧集组片单：``(剧集组集号, 播出集号)``。"""
    return {
        "order": order,
        "work": WORK,
        "policy": {"season_pack": True},
        "targets": [
            {"key": k, "season": int(k[1:3]), "episode": int(k[4:6]), "aired_key": a}
            for k, a in pairs
        ],
    }


def test_only_groups_keeping_broadcast_order_read_episode_numbers():
    assert follows_broadcast({"order": "aired", "targets": []})
    assert not follows_broadcast({"order": "dvd", "targets": []})
    # 把播出集序的一段单独成季，先后不变：和播出集序一样按集号对应。
    cour = grouped(("S02E01", "S01E07"), ("S02E02", "S01E08"), ("S02E03", "S01E09"))
    assert follows_broadcast(cour)
    assert follows_broadcast(
        grouped(("S01E01", "S01E01"), ("S01E02", "S01E02"), ("S02E01", "S01E07"), ("S02E02", "S01E08"))
    )
    for odd in (
        grouped(("S01E01", "S01E02"), ("S01E02", "S01E01")),  # 调换了先后
        grouped(("S01E01", "S01E12"), ("S01E02", "S02E01")),  # 跨了播出集序的两季
        grouped(("S01E01", "S01E01"), ("S01E02", "S01E03")),  # 中间缺一集
        grouped(("S01E01", None)),  # 不知道播出集号
    ):
        assert not follows_broadcast(odd), odd["targets"]

    tv = {"work": {"kind": "tv"}}
    assert subtitle_autofill.unsupported({**cour, **tv}) is None
    swapped = grouped(("S01E01", "S01E02"), ("S01E02", "S01E01"))
    assert subtitle_autofill.unsupported({**swapped, **tv}) == "不是按播出顺序整理的片单，不自动找整季字幕包"


def test_file_numbers_need_review_when_the_group_reorders_episodes():
    ordered = grouped(("S01E01", "S01E01"), ("S01E02", "S01E02"))
    swapped = grouped(("S01E01", "S01E02"), ("S01E02", "S01E01"))
    for name in ("星轨档案 - S01E02.mkv", "[Group] 星轨档案 - 02 [1080p].mkv"):
        assert _inferred_keys({"release": ""}, name, ordered, (), False)[0] == ["S01E02"]
        # 调换了先后的剧集组：和 DVD 集序一样，文件名里的集号要核对后才算。
        assert _inferred_keys({"release": ""}, name, swapped, (), False) == ([], "MAPPING_REQUIRED")


def test_poster_cards_count_group_episodes_by_their_aired_numbers():
    targets = grouped(("S02E01", "S01E07"), ("S02E02", "S01E08"))["targets"]
    row = {
        "id": "c1", "kind": "archive", "lifecycle": "archived", "state": "active",
        "cancelled": 0, "ordering": SPLIT, "targets": json.dumps(targets), "library_root": "/lib",
    }
    meta = discovery._collection_meta(row, WORK)
    assert meta["target_slots"] == {(1, 7), (1, 8)} and meta["target_seasons"] == {1}
    # 海报条目核实的是播出集序的 S01E07：剧集组的 S02E01 就是这一集，S02E02 不在范围里。
    scope = {"restricted": True, "slots": {(1, 7)}, "seasons": None,
             "works": {("tmdb", "tv", "900001", "aired")}}
    summary = {"episode_tiers": {"S02E01": "bd", "S02E02": "bd"}, "episode_dests": {}, "published_count": 2}
    view = discovery._scoped_collection_view(meta, True, scope, summary)
    assert view.episode_tiers == {"S01E07": "bd"} and view.published == 1


def test_work_page_follows_the_order_the_work_already_uses(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    path = "/api/works/tmdb/tv/900001/episode-groups"
    assert client.get(path).json()["preferred_order"] == "aired"
    ref = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
    created = client.post("/api/collections", json={"work_ref": ref, "order": SPLIT, "keys": keys(2, 1, 6)})
    assert created.status_code == 200, created.text
    assert client.get(path).json()["preferred_order"] == SPLIT
    # 从搜索进来（没有海报条目）也认得出对应的条目：范围换成剧集组的集号。
    linked = client.get(EPISODES, params={"order": SPLIT}).json()["linked_subjects"]
    found = {item["subject_id"]: item["keys"] for item in linked}
    assert (found[3303], found[3304]) == (keys(1, 1, 6), keys(2, 1, 6))


def test_specials_under_group_without_s00_adopt_and_verify_without_switching_order(tmp_path, monkeypatch):
    """Plex 所选剧集组不含 S00 特别篇时，S00 仍按默认集序识别、可共存且不切换整剧排序。"""
    import time as time_mod

    from backend.media.publish import order_allowed

    monkeypatch.setattr(plex.sync, "_start_locked", lambda *a, **kw: False)
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    tv = Path(lib.config()["tv_root"])

    # 正篇 14 集采用不含 S00 的剧集组 WHOLE（连续编排）。
    work = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "title": "星轨档案", "year": 2023}
    reg_targets = [{"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"第{n}集"} for n in range(1, 15)]
    sp_targets = [
        {"key": "S00E01", "season": 0, "episode": 1, "title": "特别篇一", "provider_episode_id": "580243"},
        {"key": "S00E02", "season": 0, "episode": 2, "title": "特别篇二", "provider_episode_id": "580303"},
    ]
    reg = lib.create(work, WHOLE, reg_targets, {"preview": False})

    # 在同一媒体库里先登记正篇的剧集组顺序，再检查 S00（aired）不触发 ORDER_CONFLICT，也不覆盖正篇顺序。
    order_allowed(lib.folder, tv, reg, claim=True)
    # Plex 快照中该剧按 WHOLE 分组，且 S00 有两个本地文件（片名缺失为 Episode 1/2）：认领预览与配对保留默认集号并给出提示。
    s0_dir = tv / "星轨档案" / "S00"
    s0_dir.mkdir(parents=True)
    f1 = s0_dir / "星轨档案 - S00E01.mkv"
    f2 = s0_dir / "星轨档案 - S00E02.mkv"
    f1.write_bytes(b"v1")
    f2.write_bytes(b"v2")
    client = TestClient(app)
    client.put("/api/settings", json={"plex_url": "http://127.0.0.1:1", "plex_token": "tok"})
    cfg = lib.config()
    server = plex._server_id(cfg)
    cfg_hash = plex.sync._config_hash(cfg)
    works = [
        {
            "kind": "tv",
            "section_key": "1",
            "section_title": "Anime",
            "section_locations": [str(tv)],
            "ids": ["tmdb:900001"],
            "titles": ["星轨档案"],
            "year": "2023",
            "show_ordering": "tmdb_" + WHOLE.removeprefix("group:"),
            "seasons": {"0": [1, 2]},
            "season_ep_meta": {"0": {"1": {"title": "Episode 1"}, "2": {"title": "Episode 2"}}},
            "episode_ids": {},
            "rating_key": "700",
            "season_tiers": {"0": {"1": "bd", "2": "bd"}},
            "season_reasons": {"0": {"bd": "filename_bd"}},
            "season_ep_parts": {"0": {"1": [[str(f1), "bd", "filename_bd"]], "2": [[str(f2), "bd", "filename_bd"]]}},
        }
    ]
    now = time_mod.time()
    with closing(plex._db(lib.folder)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO library(server,updated,attempted,error,counts,works,sections,schema_version,config_hash) VALUES(?,?,?,'',?,?,?,?,?)",
            (
                server, now, now,
                json.dumps({"sections": 1, "works": 1, "episodes": 2}),
                json.dumps(works, ensure_ascii=False),
                json.dumps([{"key": "1", "type": "show", "title": "Anime", "locations": [str(tv)]}]),
                plex.sync.PLEX_SCHEMA_VERSION,
                cfg_hash,
            ),
        )
    overview = client.get("/api/plex/import", params={"refresh": True}).json()
    s0_unit = next(u for u in overview["units"] if u["season"] == 0)
    assert s0_unit["default_order"] == "aired" and s0_unit["plex_order"] == WHOLE
    assert "不包含特别篇" in s0_unit["specials_group_note"]
    pairing = client.get("/api/plex/import/pairing", params={"unit_id": s0_unit["id"]}).json()
    assert pairing["group_has_specials"] is False and pairing["default_order"] == "aired"
    assert len(pairing["available_keys"]) >= 2 and any(k["title"] for k in pairing["available_keys"])

    # 认领或创建 S00（aired）片单后，不触发 ORDER_CONFLICT，也不要求切换整剧排序。
    sp = lib.create(work, "aired", sp_targets, {"preview": False})
    order_allowed(lib.folder, tv, sp, claim=True)
    assert not lib._order_conflict(sp) and not lib._order_conflict(reg)
    assert _plex_ordering_compatible({"show_ordering": "tmdb_" + WHOLE.removeprefix("group:")}, "tmdb", "aired", season=0)
    assert not _plex_ordering_compatible({"show_ordering": "tmdb_" + WHOLE.removeprefix("group:")}, "tmdb", "aired", season=1)


def test_preferred_order_resolves_in_single_episodes_call_with_server_timing(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    # 尚未创建片单时，order=preferred 解析为 aired，并随集表返回剧集组与 Server-Timing。
    initial = client.get(EPISODES, params={"order": "preferred"})
    assert initial.status_code == 200
    assert "episodes;dur=" in initial.headers.get("server-timing", "")
    body = initial.json()
    assert body["order"] == "aired" and body["preferred_order"] == "aired"
    assert [g["id"] for g in body["episode_groups"]] == [SPLIT_ID, WHOLE.removeprefix("group:")]

    # 创建按剧集组排的片单后，order=preferred 单次请求直接返回该剧集组的集表。
    ref = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
    created = client.post("/api/collections", json={"work_ref": ref, "order": SPLIT, "keys": keys(2, 1, 6)})
    assert created.status_code == 200

    # 剧集组服务故障时仍能按播出顺序打开作品，恢复后继续沿用这张片单的集序。
    def unavailable(*args):
        raise CatalogError("剧集组暂不可用", 502)

    with monkeypatch.context() as patch:
        patch.setattr("backend.catalog.routes.episode_groups", unavailable)
        assert client.get("/api/works/tmdb/tv/900001/episode-groups").status_code == 502
        response = client.get(EPISODES, params={"order": "preferred"})
        assert response.status_code == 200
        fallback = response.json()
        assert fallback["order"] == fallback["preferred_order"] == "aired"
        assert fallback["items"] == body["items"] and fallback["episode_groups"] == []

    resolved = client.get(EPISODES, params={"order": "preferred"}).json()
    assert resolved["order"] == SPLIT and resolved["preferred_order"] == SPLIT
    assert resolved["episode_group"]["name"] == "分段放送"
    assert [g["id"] for g in resolved["episode_groups"]] == [SPLIT_ID, WHOLE.removeprefix("group:")]

    # 非 TMDB 剧集使用 order=preferred 回退为 aired 且不报错。
    movie = client.get("/api/works/tmdb/movie/900002/episodes", params={"order": "preferred"})
    assert movie.status_code == 200
    assert movie.json()["order"] == "aired" and movie.json()["episode_groups"] == []

    # 关键浏览与 Plex 导入接口均输出 Server-Timing 头以便定位慢查询。
    for path, token in (
        ("/api/spotlight", "build;dur="),
        ("/api/discovery", "wall;dur="),
        ("/api/discovery/airing", "airing;dur="),
        ("/api/plex/import", "overview;dur="),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert token in resp.headers.get("server-timing", ""), (path, resp.headers.get("server-timing"))
