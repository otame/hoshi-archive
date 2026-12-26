import gzip
import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from urllib.request import Request

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from http_fixtures import FakeConnection, FakeResponse

from backend.catalog import common, discovery, matching, metadata, router, spotlight
from backend.catalog.common import CatalogError, db_at
from backend.catalog.scopes import locate_season
from backend.library import Library
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.settings import PROXY_HOSTS
from scripts import build_bangumi_index


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    app.state.data_dir = tmp_path
    app.state.config = lambda: {"mode": "demo"}
    app.include_router(router, prefix="/api")
    return TestClient(app)


@pytest.mark.integration
def test_dual_metadata_and_same_name(client):
    for provider, expected in (("tmdb", "900001"), ("tvdb", "810001")):
        response = client.get(
            "/api/works", params={"provider": provider, "q": "星轨档案"}
        )
        assert response.status_code == 200
        assert {(w["kind"], w["year"]) for w in response.json()["items"]} == {
            ("tv", 2023),
            ("tv", 2001),
            ("movie", 2025),
        }
        items = client.get(
            "/api/works",
            params={"q": "Hoshi Kiroku", "year": 2023, "provider": provider},
        ).json()["items"]
        assert [w["source_id"] for w in items] == [expected]
        assert (
            client.get(
                "/api/works", params={"q": expected, "provider": provider}
            ).json()["items"][0]["source_id"]
            == expected
        )
    aired = client.get("/api/works/tvdb/tv/810001/episodes").json()
    dvd = client.get(
        "/api/works/tvdb/tv/810001/episodes", params={"order": "dvd"}
    ).json()
    assert aired["orders"] == ["aired", "dvd"]
    e3 = next(r for r in aired["items"] if r["key"] == "S01E03")
    assert (
        next(
            r
            for r in dvd["items"]
            if r["provider_episode_id"] == e3["provider_episode_id"]
        )["key"]
        == "S01E04"
    )
    assert client.get("/api/works/tmdb/tv/900001/episodes?order=dvd").status_code == 422


@pytest.mark.integration
def test_download_season_suggestion_is_separate_from_verified_scope(client):
    path = "/api/works/tmdb/tv/900001/episodes"
    assert client.get(path).json()["suggested_season"] is None
    suggested = client.get(path, params={"subject_id": 3301}).json()
    assert suggested["mapped_season_keys"] == []
    assert suggested["suggested_season"] == {"season": 1, "reason": "date"}
    split = client.get(path, params={"subject_id": 3304}).json()
    assert split["mapped_season_keys"] == [f"S01E{i:02}" for i in range(7, 13)]
    assert split["suggested_season"] is None


def test_download_season_ignores_specials_and_future_fallback():
    today = date(2025, 4, 1)
    rows = [
        {"season": 0, "date": "2025-04-01"},
        {"season": 1, "date": "2022-01-08"},
        {"season": 1, "date": "2022-01-01"},
        {"season": 2, "date": "2025-04-01"},
        {"season": 3, "date": "2025-04-02"},
    ]
    suggest = matching.suggest_download_season
    assert suggest({}, rows[:1], today) is None
    assert suggest({}, rows[:3], today) == {"season": 1, "reason": "single"}
    assert suggest({}, rows, today) == {"season": 2, "reason": "latest"}
    assert suggest({"date": "2021-12-31"}, rows, today)["season"] == 1
    for title in ("第一季", "第１期", "S01", "1st Season"):
        assert suggest({"original_title": title}, rows, today) == {
            "season": 1, "reason": "title"
        }
    assert suggest({"title": "Part 1"}, rows, today)["season"] == 2


def test_download_season_ties_and_missing_dates():
    today = date(2025, 4, 1)
    rows = [{"season": s, "date": "2024-04-01"} for s in (1, 1, 2)]
    card = {"date": "2024-04-01", "episode_count": 2}
    assert matching.suggest_download_season(card, rows, today)["season"] == 1
    assert matching.suggest_download_season({}, rows, date(2023, 1, 1)) is None
    rows = [{"season": 1, "date": ""}, {"season": 2, "date": "invalid"}]
    assert matching.suggest_download_season({}, rows, today) == {
        "season": 1, "reason": "undated"
    }


def test_tvdb_auth_paging_real_schema(monkeypatch):
    metadata._tokens.clear()
    seen = []

    def fake(url, params=None, **kwargs):
        seen.append((url, params, kwargs))
        if url.endswith("/login"):
            return {"data": {"token": "issued-" + str(len(seen))}}
        if len(seen) == 2:
            raise CatalogError("expired", 401)
        if url.endswith("/extended"):
            return {
                "data": {
                    "id": 123,
                    "name": "冬航",
                    "firstAired": "2012-01-02",
                    "seasons": [{"type": {"type": "dvd"}}],
                }
            }
        assert url.endswith("/series/123/episodes/dvd")
        page = params["page"]
        return {
            "data": {
                "episodes": [
                    {
                        "id": 888 + page,
                        "number": 4 + page,
                        "seasonNumber": 1,
                        "name": "起行",
                    }
                ]
            },
            "links": {"next": "next-url" if page == 0 else None},
        }

    monkeypatch.setattr(metadata, "http_json", fake)
    conf = {"mode": "live", "tvdb_key": "local-test", "tvdb_pin": "demo"}
    result = metadata.get_episodes(conf, "tvdb", "tv", "123", "dvd")
    assert [r["key"] for r in result] == ["S01E04", "S01E05"]
    assert [entry[2]["data"] for entry in seen if entry[0].endswith("/login")] == [
        {"apikey": "local-test", "pin": "demo"}
    ] * 2
    assert [entry[1]["page"] for entry in seen if "/episodes/dvd" in entry[0]] == [0, 1]
    with pytest.raises(CatalogError) as err:
        metadata.get_work({"mode": "live"}, "tmdb", "tv", "123")
    assert err.value.status == 409

    # 空的一页就是结尾，即使 links.next 还有值。
    monkeypatch.setattr(
        metadata,
        "get_work",
        lambda *a, **k: {"orders": ["aired"], "source_id": "10", "title": "X", "date": ""},
    )
    monkeypatch.setattr(
        metadata,
        "tvdb",
        lambda *a, **k: {"data": {"episodes": []}, "links": {"next": "http://loop"}},
    )
    assert metadata.get_episodes({"mode": "live"}, "tvdb", "tv", "10", "aired") == []


@pytest.mark.integration
def test_wall_filters_sort_and_cursor(client):
    p = {
        "year": 2026,
        "months": "10",
        "types": "TV,WEB",
        "sort": "score_desc",
        "limit": 2,
    }
    pages = []
    while True:
        r = client.get("/api/discovery", params=p)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "ready"
        assert body["page"] == len(pages) // p["limit"] + 1
        assert body["total"] == 6 and body["total_pages"] == 3
        if body["page"] == 2:
            by_page = client.get("/api/discovery", params={**p, "cursor": "", "page": 2}).json()
            assert by_page["items"] == body["items"]
            assert by_page["next_cursor"] == body["next_cursor"]
        pages.extend(x["subject_id"] for x in body["items"])
        if not body["next_cursor"]:
            break
        p["cursor"] = body["next_cursor"]
    assert pages == [3103, 3102, 3104, 3101, 3106, 3105]
    p.pop("cursor")
    last = client.get("/api/discovery", params={**p, "page": 99}).json()
    assert last["page"] == 3 and last["next_cursor"] is None
    assert [row["subject_id"] for row in last["items"]] == pages[-2:]
    p.update(limit=20, score_min=8.4, score_max=9.1, votes_min=100)
    assert [
        r["subject_id"] for r in client.get("/api/discovery", params=p).json()["items"]
    ] == [3102, 3104, 3101]
    p["votes_min"] = 80
    assert [
        r["subject_id"] for r in client.get("/api/discovery", params=p).json()["items"]
    ][0] == 3103
    for sort, first, last in (("score_asc", 3106, 3105), ("votes_desc", 3106, 3105)):
        rows = client.get(
            "/api/discovery",
            params=dict(year=2026, months="10", types="TV,WEB", sort=sort),
        ).json()["items"]
        assert (rows[0]["subject_id"], rows[-1]["subject_id"]) == (first, last)
    assert client.get("/api/discovery?year=2026&types=OVA").json()["total"] == 1
    assert (
        client.get("/api/discovery?year=2026&types=OVA&months=1").json()["total"] == 0
    )
    assert (
        client.get("/api/discovery?year=2025&months=12").json()["items"][0]["date"]
        == "2025-12-31"
    )
    token = client.get("/api/discovery?year=2026&months=10&limit=1").json()[
        "next_cursor"
    ]
    assert (
        client.get(
            "/api/discovery", params={"year": 2026, "months": "9", "cursor": token}
        ).status_code
        == 409
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    "params, message",
    [
        ({"source_tier": "bad", "months": "x"}, "入库片源筛选无效"),
        ({"cursor": "abc", "page": 2}, "页码必须为正数，且不能与游标同时指定"),
    ],
)
def test_wall_rejects_invalid_filters_before_reading_catalog(client, params, message):
    response = client.get("/api/discovery", params={"year": 2026, **params})
    assert response.status_code == 422
    assert response.json() == {"detail": message}
    assert not list(client.app.state.data_dir.iterdir())


@pytest.mark.integration
def test_snapshot_keeps_last_complete_and_resumes(tmp_path, monkeypatch):
    cfg = {"mode": "demo"}
    original = discovery.year_page
    discovery.sync_year(tmp_path, cfg, 2026)
    with db_at(tmp_path) as db:
        before = dict(db.execute("SELECT * FROM years").fetchone())

    def broken(config, year, offset):
        if offset:
            raise CatalogError("上游不可用", 503)
        return original(config, year, 0)[0][:1], 2, 1

    monkeypatch.setattr(discovery, "year_page", broken)
    discovery.sync_year(tmp_path, cfg, 2026)
    with db_at(tmp_path) as db:
        assert before == dict(db.execute("SELECT * FROM years").fetchone())
        stage = db.execute("SELECT * FROM imports").fetchone()
        assert stage["offset"] == 1 and stage["error"]
    offsets = []

    def recovered(config, year, offset):
        offsets.append(offset)
        return original(config, year, 0)[0][1:2], 2, 1

    monkeypatch.setattr(discovery, "year_page", recovered)
    discovery.sync_year(tmp_path, cfg, 2026)
    assert offsets == [1]
    with db_at(tmp_path) as db:
        assert len(json.loads(db.execute("SELECT cards FROM years").fetchone()[0])) == 2
        assert not db.execute("SELECT * FROM imports").fetchall()


@pytest.mark.integration
def test_scoped_decisions_and_rejections(client):
    def get(s, **kwargs):
        r = client.get(f"/api/discovery/{s}/matches", params=kwargs)
        assert r.status_code == 200, r.text
        return r.json()

    first, second = get(3303), get(3304)
    assert first["subject"]["score"] != second["subject"]["score"]
    assert first["subject"]["votes"] != second["subject"]["votes"]
    for response, start in [(first, 1), (second, 7)]:
        item = response["items"][0]
        assert item["status"] == "verified" and item["work"]["source_id"] == "900001"
        assert item["keys"] == [f"S01E{i:02}" for i in range(start, start + 6)]
    tvdb = get(3101, provider="tvdb", order="dvd")["items"][0]
    assert tvdb["work"]["source_id"] == "810001" and tvdb["order"] == "dvd"
    body = dict(
        provider="tmdb",
        kind="tv",
        source_id="900001",
        order="aired",
        action="confirm",
        keys=["S01E01"],
    )
    assert client.put("/api/discovery/3101/matches", json=body).status_code == 200
    assert get(3101)["items"][0]["status"] == "locked"
    assert get(3101, provider="tvdb")["items"][0]["status"] == "verified"
    assert (
        client.put(
            "/api/discovery/3101/matches", json={**body, "keys": ["S01E99"]}
        ).status_code
        == 409
    )
    ambiguous = get(3103, q="星轨档案")["items"]
    assert len(ambiguous) == 3 and all(
        item["status"] == "suggested" for item in ambiguous
    )
    assert (
        client.put(
            "/api/discovery/3103/matches", json={**body, "keys": [], "action": "reject"}
        ).status_code
        == 200
    )
    assert all(
        item["work"]["source_id"] != "900001"
        for item in get(3103, q="星轨档案")["items"]
    )

    # 按页面提交电影的唯一范围。既不能换成同名搜索候选回来，也不能从作品页反查回来。
    film = {**body, "kind": "movie", "source_id": "900002", "keys": ["movie"]}
    film_path = "/api/works/tmdb/movie/900002/episodes"
    assert get(3202)["items"][0]["keys"] == ["movie"]
    assert client.put("/api/discovery/3202/matches", json={**film, "action": "reject"}).is_success
    (manual,) = get(3202, kind="movie", source_id="900002")["items"]
    assert manual["work"]["source_id"] == "900002" and manual["status"] == "suggested"
    assert not manual["identity_match"] and not manual["preselected_keys"]
    assert not get(3202, q=manual["work"]["title"], kind="movie")["items"]
    assert not get(3202)["items"]
    assert not client.get(film_path).json()["linked_subjects"]
    assert client.put("/api/discovery/3202/matches", json=film).is_success
    assert client.get(film_path).json()["linked_subjects"][0]["subject_id"] == 3202

    # 同一部剧的上下半季独立。拒绝整部仅对当前条目、来源与集序生效。
    path = "/api/works/tmdb/tv/900001/episodes"

    def reject(sid, keys):
        rejection = {**body, "action": "reject", "keys": keys}
        assert client.put(f"/api/discovery/{sid}/matches", json=rejection).is_success
        return {r["subject_id"]: r["keys"] for r in client.get(path).json()["linked_subjects"]}

    assert reject(3303, second["items"][0]["keys"])[3303] == first["items"][0]["keys"]
    linked = reject(3303, first["items"][0]["keys"])
    assert 3303 not in linked and linked[3304] == second["items"][0]["keys"]
    assert client.get(path, params={"subject_id": 3303}).json()["mapped_season_keys"] == []
    assert 3304 not in reject(3304, [])
    assert get(3303, provider="tvdb")["items"][0]["work"]["source_id"] == "810001"

    # 首页和 Plex 共用的本地对照只有季号，排除整季后仍要认得该季的排除记录。
    season = get(3301)
    assert 3301 not in reject(3301, season["items"][0]["keys"])
    works, _ = spotlight.subject_works(
        client.app.state.data_dir, client.app.state.config(), [season["subject"]]
    )
    assert 3301 not in works


def _wall_card(client, year, sid):
    response = client.get("/api/discovery", params={"year": year, "types": "TV,Movie"})
    assert response.status_code == 200, response.text
    return next(card for card in response.json()["items"] if card["subject_id"] == sid)


@pytest.mark.integration
def test_excluded_range_stays_out_when_community_adds_more_episodes(client, monkeypatch):
    from backend.catalog import fixtures

    path = "/api/discovery/3303/matches"
    targets = [dict(type="tv", id=900001, season=1, episode=1, episodeEnd=3)]
    original = fixtures.fixture_map
    monkeypatch.setattr(fixtures, "fixture_map", lambda c: targets if c["subject_id"] == 3303 else original(c))
    keys = client.get(path).json()["items"][0]["keys"]
    body = dict(provider="tmdb", kind="tv", source_id="900001", order="aired", keys=keys, action="reject")
    assert client.put(path, json=body).is_success
    targets.append(dict(type="tv", id=900001, season=1, episode=4, episodeEnd=6))
    remaining = ["S01E04", "S01E05", "S01E06"]
    (candidate,) = client.get(path).json()["items"]
    assert candidate["keys"] == remaining
    assert candidate["status"] == "suggested" and not candidate["preselected_keys"]
    assert not candidate["identity_match"]
    episodes = "/api/works/tmdb/tv/900001/episodes"
    links = client.get(episodes).json()["linked_subjects"]
    assert next(r for r in links if r["subject_id"] == 3303)["keys"] == remaining
    assert client.get(episodes, params={"subject_id": 3303}).json()["mapped_season_keys"] == []


@pytest.mark.integration
def test_wall_title_fallback_respects_work_and_order_of_rejection(client, tmp_path, monkeypatch):
    from backend import plex

    lib = Library(tmp_path, "demo")
    client.app.state.library = lib
    card = _wall_card(client, 2025, 3201)
    work = dict(provider="tmdb", kind="tv", source_id="900003", title=card["title"], year=2025)
    item = lib.create(work, "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {})
    plex_work = dict(kind="tv", titles=[card["title"]], year="2025", ids=["tmdb:900003"], seasons={"1": [1]})
    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "message": ""}, [plex_work]))
    path = "/api/discovery/3201/matches"
    rejection = dict(provider="tvdb", kind="tv", source_id="810013", order="dvd", keys=[], action="reject")
    assert client.put(path, json=rejection).is_success
    visible = _wall_card(client, 2025, 3201)
    assert visible["archive_badge"]["collection_id"] == item["id"] and visible["plex_downloaded"]
    assert client.put(path, json={**rejection, "provider": "tmdb", "source_id": "900003", "order": "aired"}).is_success
    hidden = _wall_card(client, 2025, 3201)
    assert "archive_badge" not in hidden and not hidden["plex_downloaded"]


@pytest.mark.integration
def test_unbound_movie_badge_requires_unique_alias_and_year(client, tmp_path):
    lib = Library(tmp_path, "demo")
    client.app.state.library = lib
    movie = _wall_card(client, 2025, 3202)
    work = {
        "provider": "tmdb", "kind": "movie", "source_id": "123", "title": "Other",
        "aliases": [movie["title"]], "year": 2025,
    }
    target = [{"key": "movie", "season": None, "episode": None}]
    item = lib.create(work, "aired", target, {})
    lib.create({**work, "source_id": "124", "year": 2024}, "aired", target, {})
    assert _wall_card(client, 2025, 3202)["archive_badge"]["collection_id"] == item["id"]
    lib.create({**work, "source_id": "125"}, "aired", target, {})
    assert "archive_badge" not in _wall_card(client, 2025, 3202)


@pytest.mark.integration
def test_rejected_cour_blocks_title_fallback_but_keeps_explicit_binding(client, tmp_path):
    lib = Library(tmp_path, "demo")
    client.app.state.library = lib
    path = "/api/discovery/3303"
    match = client.get(f"{path}/matches").json()["items"][0]
    work = {**match["work"], "title": client.get(path).json()["title"], "year": 2023}
    targets = [{"key": f"S01E{i:02d}", "season": 1, "episode": i} for i in range(1, 13)]
    unbound = lib.create(work, "aired", targets[:6], {})
    assert _wall_card(client, 2023, 3303)["archive_badge"]["collection_id"] == unbound["id"]

    rejection = {
        "provider": "tmdb", "kind": "tv", "source_id": "900001",
        "order": "aired", "keys": match["keys"], "action": "reject",
    }
    assert client.put(f"{path}/matches", json=rejection).is_success
    assert "archive_badge" not in _wall_card(client, 2023, 3303)

    bound = lib.create(work, "aired", targets, {}, link_source=3303)
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(db, bound["id"], "S01E01", source="/dl/1.mkv", dest="/tv/1.mkv", tier="bdrip")
        ledger.record_installed_version(db, bound["id"], "S01E07", source="/dl/7.mkv", dest="/tv/7.mkv", tier="web")
    rows = [
        {"key": key, "downloaded": True, "published": True, "subtitle_satisfied": True}
        for key in ("S01E01", "S01E07")
    ]
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps({"rows": rows}), bound["id"]))
    badge = _wall_card(client, 2023, 3303)["archive_badge"]
    assert badge["collection_id"] == bound["id"]
    assert (badge["published"], badge["ready"], badge["total"], badge["source_tier"]) == (1, 1, 6, "bd")


@pytest.mark.integration
def test_expanded_mapping_preserves_existing_bound_cour(client, tmp_path, monkeypatch):
    from backend.catalog import fixtures

    lib = Library(tmp_path, "demo")
    client.app.state.library = lib
    path = "/api/discovery/3303/matches"
    match = client.get(path).json()["items"][0]
    targets = [dict(key=key, season=1, episode=i) for i, key in enumerate(match["keys"], 1)]
    bound = lib.create(match["work"], "aired", targets, {}, link_source=3303)
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(db, bound["id"], "S01E01", source="/dl/1.mkv", dest="/tv/1.mkv", tier="bdrip")
    rejection = dict(provider="tmdb", kind="tv", source_id="900001", order="aired", keys=match["keys"], action="reject")
    assert client.put(path, json=rejection).is_success
    original = fixtures.fixture_map
    expanded = [*original({"subject_id": 3303}), dict(type="tv", id=900001, season=1, episode=7, episodeEnd=12)]
    monkeypatch.setattr(fixtures, "fixture_map", lambda c: expanded if c["subject_id"] == 3303 else original(c))
    updated = _wall_card(client, 2023, 3303)["archive_badge"]
    assert updated["collection_id"] == bound["id"]
    assert (updated["published"], updated["total"], updated["source_tier"]) == (1, 6, "bd")


def _merged_rows():
    """TMDB 把隔了一个季度的第二季接着编成 S01E05–E07，第 3 季另列。"""
    dates = {
        1: ["2026-04-02", "2026-04-09", "2026-04-16", "2026-04-23", "2026-10-01", "2026-10-08", "2026-10-15"],
        3: ["2027-04-01", "2027-04-08"],
    }
    return [
        {"key": f"S{season:02}E{n:02}", "season": season, "episode": n, "date": day, "provider_episode_id": f"{season}{n}"}
        for season, days in dates.items()
        for n, day in enumerate(days, 1)
    ]


def _season_card(sid, date, count):
    return {"subject_id": sid, "title": f"潮汐电台 {sid}", "original_title": "", "type": "TV",
            "date": date, "episode_count": count}


@pytest.mark.parametrize(
    "season, date, count, expected",
    [
        (2, "2026-10-01", 3, (1, 5, 7)),
        (2, "2026-10-01", 4, None),  # 集数不够
        (2, "2026-04-02", 3, None),  # 日期写成了第一季的
        (1, "2026-04-02", 4, (1, 1, 4)),
        (1, "2026-04-02", 3, None),  # 后面一周就接着播，不是另一季
    ],
)
def test_a_season_only_mapping_moves_only_on_date_and_count(season, date, count, expected):
    target = {"type": "tv", "id": 77, "season": season}
    found = locate_season(_season_card(1, date, count), target, _merged_rows())
    if expected is None:
        assert found == target
    else:
        assert (found["season"], found["episode"], found["episodeEnd"]) == expected


@pytest.mark.integration
def test_one_collection_marks_every_season_tmdb_merged_into_it(tmp_path, monkeypatch):
    monkeypatch.setattr(matching, "_update_background", lambda *a, **kw: None)
    cfg = {"mode": "live", "tmdb_token": "tok", "data_dir": tmp_path}
    rows = _merged_rows()
    first, second = _season_card(1, "2026-04-02", 4), _season_card(2, "2026-10-01", 3)
    third = _season_card(3, "2027-04-01", 2)
    lib = Library(tmp_path, "live")
    work = {"provider": "tmdb", "kind": "tv", "source_id": "77", "title": "潮汐电台", "year": 2026}
    merged = lib.create(work, "aired", [r for r in rows if r["season"] == 1], {}, link_source=1,
                        kind="tracking", lifecycle="tracking")
    # 没绑条目的片单收了整整两季：各季也只算自己的。
    both = lib.create({**work, "source_id": "78"}, "aired", rows, {}, kind="tracking", lifecycle="tracking")
    with operations_db(lib.folder) as db:
        for n in range(1, 7):
            ledger.record_installed_version(
                db, merged["id"], f"S01E{n:02}", source=f"/dl/{n}.mkv", dest=f"/tv/{n}.mkv", tier="web"
            )
    with db_at(tmp_path) as con:
        for sid, tmdb_id, season in ((1, 77, 1), (2, 77, 2), (3, 78, 3)):
            con.execute("INSERT INTO community VALUES(?,?)",
                        (sid, json.dumps({"targets": [{"type": "tv", "id": tmdb_id, "season": season}]})))
    metadata.memo_put(cfg, ["episodes", "tmdb", "tv", "77", "aired"], rows)

    cards = discovery._attach_library_state(tmp_path, [first, second, third], cfg, lib)
    badges = [card["archive_badge"] for card in cards]
    assert [b["collection_id"] for b in badges] == [merged["id"], merged["id"], both["id"]]
    assert [(b["published"], b["total"]) for b in badges] == [(4, 4), (2, 3), (0, 2)]
    assert [(c["library_source"], c["library_source_count"]) for c in cards] == [("web", 4), ("web", 2), (None, None)]

    # 作品页的对照同样落到这一段，第二季可以单独选。
    monkeypatch.setattr(discovery, "subject", lambda root, config, sid: second)
    monkeypatch.setattr(metadata, "get_work", lambda *a: {**work, "orders": ["aired"], "date": "2026-04-02"})
    monkeypatch.setattr(metadata, "get_episodes", lambda *a: rows)
    assert matching.season_mapping(tmp_path, cfg, 2, "tmdb", "tv", "77", "aired") == ["S01E05", "S01E06", "S01E07"]


@pytest.mark.integration
def test_cards_read_without_a_setup_get_the_real_catalogue(tmp_path):
    # The offline tests' catalogue is opt-in: a caller that names no mode reads real data.
    card = {"subject_id": 88001, "title": "潮汐电台", "original_title": "潮汐電台",
            "date": "2023-04-01", "type": "TV"}
    with db_at(tmp_path) as con:
        con.execute("INSERT INTO source_overrides VALUES('live', 88001, 'web', 0)")
        con.execute("INSERT INTO source_overrides VALUES('demo', 88001, 'bd', 0)")
    [bare] = discovery._attach_library_state(tmp_path, [dict(card)])
    [real] = discovery._attach_library_state(tmp_path, [dict(card)], {"mode": "live"})
    [offline] = discovery._attach_library_state(tmp_path, [dict(card)], {"mode": "demo"})
    assert bare["library_source_override"] == real["library_source_override"] == "web"
    assert offline["library_source_override"] == "bd"


@pytest.mark.integration
def test_crosswalk_checksums_are_atomic(tmp_path):
    # 直连不了 TMDB 的网络通常也直连不了 GitHub；对照表下不来，海报墙就对不上 TMDB 作品。
    from urllib.parse import urlsplit

    assert PROXY_HOSTS[urlsplit(matching._release).hostname] == "tmdb"

    documents = {
        "subjects.json": {
            "schemaVersion": 1,
            "subjects": [{"bangumiId": 123, "targets": [{"type": "movie", "id": 99}]}],
        },
        "episodes.json": {"schemaVersion": 1, "episodes": []},
    }
    assets = {name: json.dumps(value).encode() for name, value in documents.items()}
    manifest = {
        "schemaVersion": 1,
        "sourceCommit": "a" * 40,
        "files": {
            name: {"sha256": hashlib.sha256(data).hexdigest()}
            for name, data in assets.items()
        },
    }
    matching.import_release(tmp_path, manifest, lambda _, name: assets[name])
    with pytest.raises(CatalogError):
        matching.import_release(
            tmp_path,
            {**manifest, "sourceCommit": "b" * 40},
            lambda _, name: assets[name] + b"!",
        )
    with db_at(tmp_path) as con:
        assert (
            con.execute("SELECT version FROM mapping_version").fetchone()[0] == "a" * 40
        )
        assert (
            json.loads(
                con.execute(
                    "SELECT payload FROM community WHERE subject=123"
                ).fetchone()[0]
            )["targets"][0]["id"]
            == 99
        )
        assert [
            r[0]
            for r in con.execute(
                "SELECT subject FROM community_targets WHERE kind='movie' AND target_id='99'"
            ).fetchall()
        ] == [123]


@pytest.mark.integration
def test_catalog_v6_subjects_index_sync_and_reverse_lookup(tmp_path, monkeypatch):
    card = {
        "subject_id": 778899,
        "title": "星轨索引测试",
        "original_title": "Hoshi Index",
        "date": "2026-04-01",
        "type": "TV",
        "regions": ["JP"],
        "poster": None,
        "score": 8.5,
        "votes": 200,
        "url": "https://bgm.tv/subject/778899",
        "aliases": [],
        "summary": "",
        "episode_count": 12,
    }
    monkeypatch.setattr(discovery, "year_page", lambda config, year, offset: ([card], 1, 1))
    cfg = {"mode": "live"}
    discovery.sync_year(tmp_path, cfg, 2026)
    with db_at(tmp_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 6
        assert con.execute(
            "SELECT year FROM subjects WHERE namespace='live' AND subject_id=778899"
        ).fetchone()[0] == 2026
    assert discovery.subject(tmp_path, cfg, 778899)["title"] == "星轨索引测试"

    subjects_raw = json.dumps(
        {
            "schemaVersion": 1,
            "subjects": [
                {"bangumiId": 778899, "targets": [{"type": "tv", "id": 556677, "season": 1, "episode": 1, "episodeEnd": 12}]}
            ],
        }
    ).encode()
    manifest = {
        "schemaVersion": 1,
        "sourceCommit": "c" * 40,
        "files": {"subjects.json": {"sha256": hashlib.sha256(subjects_raw).hexdigest()}},
    }
    matching.import_release(tmp_path, manifest, lambda _, name: subjects_raw)
    linked = discovery.linked_subjects_for_work(tmp_path, cfg, "tmdb", "tv", "556677")
    assert len(linked) == 1 and linked[0]["subject_id"] == 778899


@pytest.mark.integration
def test_suggested_ranges_and_changed_locks_are_never_preselected(client, monkeypatch):
    from backend.catalog import fixtures

    def get():
        return client.get("/api/discovery/3303/matches").json()["items"][0]

    assert get()["preselected_keys"] == [f"S01E{i:02}" for i in range(1, 7)]
    body = dict(
        provider="tmdb",
        kind="tv",
        source_id="900001",
        order="aired",
        action="confirm",
        keys=["S01E01"],
    )
    assert client.put("/api/discovery/3303/matches", json=body).status_code == 200
    monkeypatch.setattr(
        fixtures,
        "fixture_map",
        lambda subject: [
            {"type": "tv", "id": 900001, "season": 1, "episode": 7, "episodeEnd": 12}
        ],
    )
    changed = get()
    assert (
        changed["status"] == "review"
        and changed["keys"] == ["S01E01"]
        and changed["preselected_keys"] == []
    )
    fresh = client.get("/api/discovery/3301/matches").json()["items"][0]
    assert (
        fresh["status"] == "suggested"
        and fresh["keys"]
        and not fresh["preselected_keys"]
    )


@pytest.mark.integration
def test_active_search_returns_usable_pagination(monkeypatch):
    called = []

    def fake(config, path, **args):
        called.append(path)
        return {
            "results": [
                {
                    "id": 123,
                    "title": "月影",
                    "original_title": "月の影",
                    "release_date": "1990-02-01",
                }
            ],
            "total_pages": 2,
        }

    monkeypatch.setattr(metadata, "tmdb", fake)
    cfg = {"mode": "live", "tmdb_token": "test"}
    first = metadata.search_page(cfg, "tmdb", "月影", "movie", page=1)
    assert first["has_more"] and first["items"][0]["year"] == 1990
    assert not metadata.search_page(cfg, "tmdb", "月影", "movie", page=2)["has_more"]
    # 「00」是片名，不当成编号 0。
    assert metadata.search_page(cfg, "tmdb", "00", kind="tv")["items"]
    assert called[-1] == "/search/tv"


def test_configured_proxy_only_routes_the_bangumi_api(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.parse import urlsplit
    from urllib.request import ProxyHandler

    from backend.catalog import common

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

    monkeypatch.delenv("ANIMEBD_BANGUMI_PROXY", raising=False)
    monkeypatch.setattr(common, "build_opener", opener)
    monkeypatch.setattr(common, "_new_connection", connection)
    monkeypatch.setattr(common, "_pool", {})
    common.read_url("https://api.bgm.tv/v0/subjects")
    monkeypatch.setenv("ANIMEBD_BANGUMI_PROXY", "http://proxy.invalid:8080")
    common.read_url("https://api.bgm.tv/v0/subjects/10404")
    common.read_url("https://api.themoviedb.org/3/search/tv")
    common.read_url("https://api.bgm.tv.example.org/")
    assert routes == [
        ("api.bgm.tv", "inherit"),
        ("api.bgm.tv", "proxy.invalid:8080"),
        ("api.themoviedb.org", "inherit"),
        ("api.bgm.tv.example.org", "inherit"),
    ]


def test_tvdb_rows_use_thumbnails_translations_and_release_dates():
    raw = {
        "id": "series-432847",
        "name": "Demon Lord 2099",
        "first_air_time": "2024-10-13",
        "overviews": {"zho": "未来都市的故事。"},
        "overview": "Future city.",
        "image_url": "https://artworks.thetvdb.com/banners/v4/series/432847/posters/show.jpg",
        "thumbnail": "/banners/v4/series/432847/posters/show_t.jpg",
        "translations": {"zho": "魔王2099"},
    }
    result = metadata.metadata_row("tvdb", "tv", raw)
    assert result["poster"] == raw["image_url"]
    assert (
        result["poster_fallback"] == "https://artworks.thetvdb.com" + raw["thumbnail"]
    )
    assert (
        result["source_id"] == "432847"
        and result["overview"] == raw["overviews"]["zho"]
    )
    assert (
        metadata.metadata_row("tvdb", "tv", {**raw, "image_url": ""})["poster"]
        == result["poster_fallback"]
    )
    assert (
        metadata.metadata_row(
            "tvdb", "tv", {**raw, "image_url": None, "thumbnail": None}
        )["poster"]
        is None
    )
    # 电影取上映日期，TVDB 用 null 表示没有的字段。
    row = metadata.metadata_row(
        "tvdb",
        "movie",
        {
            "id": "movie-77",
            "name": "Movie",
            "year": "2024",
            "releaseDate": "2024-07-19",
            "remoteIds": None,
            "seasons": None,
            "aliases": None,
        },
    )
    assert row["date"] == "2024-07-19" and row["year"] == 2024


def test_catalog_safe_redirect_strips_cross_host_auth():
    handler = common._SafeAuthRedirectHandler()
    req = Request("https://api.themoviedb.org/3/tv/1", headers={"Authorization": "Bearer secret"})
    cross = handler.redirect_request(req, None, 302, "Found", {}, "https://evil.invalid/x")
    assert "Authorization" not in cross.headers and "Authorization" not in cross.unredirected_hdrs
    same = handler.redirect_request(req, None, 302, "Found", {}, "https://api.themoviedb.org/3/tv/2")
    assert same.get_header("Authorization") == "Bearer secret"


def test_subject_rejects_oversized_id():
    with pytest.raises(common.CatalogError) as exc:
        discovery.subject(".", {"mode": "demo"}, 10**25)
    assert exc.value.status == 422


@pytest.mark.integration
def test_bangumi_wiki_fields_and_bundled_index_clean():
    fields = build_bangumi_index._wiki_fields("|中文名=演示\n|别名={\n}\n|话数=12\n")
    alias = next(f for f in fields if f["key"] == "别名")
    assert alias["value"] == []

    db_path = Path(__file__).resolve().parents[1] / "backend" / "catalog" / "data" / "bangumi.sqlite3"
    con = sqlite3.connect(db_path)
    try:
        for (blob,) in con.execute("SELECT cards FROM years"):
            for card in json.loads(gzip.decompress(blob).decode("utf-8")):
                assert "{" not in (card.get("aliases") or [])
    finally:
        con.close()
