import json
import threading
import time
from collections import Counter
from datetime import UTC, date, datetime
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import discovery
from backend.catalog.common import CatalogError, db_at
from backend.clock import ManualClock
from backend.settings import defaults
from scripts.build_bangumi_index import build


@pytest.fixture(autouse=True)
def isolated_index(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery.bundled, "PATH", tmp_path / "bundled.sqlite3")


def browse(root, **filters):
    params = dict(
        year=2020,
        months="",
        types="TV,WEB",
        score_min=None,
        score_max=None,
        votes_min=0,
        sort="score_desc",
        limit=24,
        cursor=None,
        force=False,
    )
    return discovery.listed(root, {"mode": "live"}, **{**params, **filters})


def wait_for(root, check, **filters):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        result = browse(root, **filters)
        if check(result):
            return result
        time.sleep(0.015)
    raise AssertionError(result)


def test_regions_require_explicit_evidence_and_support_coproduction():
    regions = discovery.production_regions
    assert regions({"meta_tags": ["TV", "日本", "日本"]}) == ["JP"]
    assert regions({"meta_tags": ["美国", "欧美"]}) == ["US"]
    assert regions({"name": "日本の旅", "meta_tags": ["日本语配音", "日本风"]}) == []
    assert regions(
        {
            "meta_tags": ["法国"],
            "infobox": [{"key": "制片国家/地区", "value": [{"v": "日本 / 中国"}]}],
        }
    ) == ["CN", "JP"]
    assert regions({"meta_tags": ["欧美"]}) == ["OTHER"]
    assert regions({"meta_tags": ["中国香港"]}) == ["HK"]
    assert regions(
        {"infobox": [{"key": "Country of origin", "value": "Spain / Japan"}]}
    ) == ["JP", "OTHER"]


@pytest.mark.integration
def test_live_first_page_preview_until_complete_deduplicates_and_caches(
    tmp_path, monkeypatch
):
    template = discovery.fixtures.cards(2026)[0]
    calls = Counter()
    page_barrier = threading.Barrier(3)
    allow_finish = threading.Event()

    def fetch(config, year, offset):
        calls[offset] += 1
        if offset:
            page_barrier.wait(timeout=5)
            assert allow_finish.wait(timeout=5)
        rows = [
            {
                **template,
                "subject_id": i,
                "date": "2020-04-01",
                "score": i / 100,
                "regions": ["JP"] if i % 2 == 0 else (["US"] if i % 3 == 0 else []),
            }
            for i in range(offset, min(400, offset + 100))
        ]
        return rows, 400, len(rows)

    monkeypatch.setattr(discovery, "year_page", fetch)
    try:
        preview = wait_for(tmp_path, lambda r: bool(r["preview_items"]))
        # 预览期间直接复用正在刷新的任务，无需先读一个可能马上过期的快照。
        with monkeypatch.context() as blocked:
            blocked.setattr(discovery, "db_at", lambda _: pytest.fail("重复检查缓存"))
            config = {"mode": "live"}
            pending = discovery.refresh(tmp_path, config, 2020, False)
            assert pending is not None and not pending.is_set()
            assert discovery.refresh(tmp_path, config, 2020, True) is pending
        assert (
            preview["items"] == []
            and not preview["next_cursor"]
            and not preview["complete"]
        )
        assert all(r["regions"] == ["JP"] for r in preview["preview_items"])
        preview_id = preview["preview_items"][0]["subject_id"]
        assert (
            discovery.subject(tmp_path, config, preview_id)["subject_id"]
            == preview_id
        )
        assert browse(tmp_path)["snapshot"] is None
    finally:
        allow_finish.set()
    ready = wait_for(tmp_path, lambda r: r["status"] == "ready")
    assert ready["items"][0]["subject_id"] == 398 and ready["total"] == 200
    assert browse(tmp_path, region="ALL")["total"] == 400
    assert browse(tmp_path, region="UNKNOWN")["total"] == 133
    assert browse(tmp_path, region="US")["total"] == 67
    assert calls == {0: 1, 100: 1, 200: 1, 300: 1}


@pytest.mark.integration
def test_legacy_cache_refreshes_even_when_fresh(tmp_path, monkeypatch):
    card = {**discovery.fixtures.cards(2026)[0], "date": "2020-01-13"}
    legacy = dict(card)
    legacy.pop("regions")
    with db_at(tmp_path) as con:
        con.execute(
            "INSERT INTO years VALUES (?,?,?,?,?)",
            ("live", 2020, "old-format", time.time(), json.dumps([legacy])),
        )
    release = threading.Event()

    def fetch(config, year, offset):
        assert release.wait(timeout=5)
        return [card], 1, 1

    monkeypatch.setattr(discovery, "year_page", fetch)
    try:
        assert browse(tmp_path)["items"] == []
        assert (
            browse(tmp_path, region="ALL")["items"][0]["subject_id"]
            == card["subject_id"]
        )
    finally:
        release.set()
    result = wait_for(tmp_path, lambda r: r["status"] == "ready")
    assert result["snapshot"] != "old-format" and result["items"][0]["regions"] == [
        "JP"
    ]


@pytest.mark.integration
def test_bundled_archive_filters_and_pages_on_first_request_without_network(
    tmp_path, monkeypatch
):
    archive = tmp_path / "archive.zip"
    updated = datetime.now(UTC)
    # Include a separate film, production region, WEB, excluded adult and non-anime.
    records = [
        {
            "id": i,
            "name": f"作品{i}",
            "type": 2,
            "platform": 1,
            "date": "2020-04-02",
            "meta_tags": ["日本"],
            "infobox": "|别名=Star\n|话数=12",
            "score": 8.5,
            "score_details": {"8": 1, "9": 1},
        }
        for i in range(1, 10)
    ]
    records += [
        {**records[0], "id": n, **change}
        for n, change in enumerate(
            [
                {"platform": 3},
                {"infobox": "|制片国家/地区=英国"},
                {"platform": 5},
                {"nsfw": True},
                {"type": 4},
                {"date": ""},
                {"date": "2020-10-02"},
            ],
            start=10,
        )
    ]
    with ZipFile(archive, "w") as z:
        z.writestr("subject.jsonlines", "\n".join(json.dumps(r) for r in records))
    build(archive, discovery.bundled.PATH, updated)
    monkeypatch.setattr(
        discovery, "year_page", lambda *a: pytest.fail("cold request went to upstream")
    )
    first = browse(tmp_path, types="TV", months="4", limit=3)
    assert first["complete"] and first["total"] == 9 and first["total_pages"] == 3
    assert [r["subject_id"] for r in first["items"]] == [1, 2, 3]
    last = browse(tmp_path, types="TV", months="4", limit=3, page=3)
    assert [r["subject_id"] for r in last["items"]] == [7, 8, 9]
    assert last["page"] == 3 and last["next_cursor"] is None
    assert browse(tmp_path, types="TV", months="4", limit=3, page=99) == last
    empty = browse(tmp_path, year=1990)
    assert empty["complete"] and empty["total_pages"] == 0
    card = discovery.subject(tmp_path, {"mode": "live"}, 1)
    assert card["aliases"] == ["Star"] and card["score"] == 8.5 and card["votes"] == 2
    assert card["episode_count"] == 12 and "/1/image" in card["poster"]
    with db_at(tmp_path) as con:
        con.execute(
            "INSERT INTO years VALUES (?,?,?,?,?)",
            ("live", 2020, "regions1-new", updated.timestamp() + 1, json.dumps([card])),
        )
    assert browse(tmp_path, types="TV")["total"] == 1


@pytest.mark.integration
def test_wall_favorite_is_idempotent_without_a_collection(tmp_path):
    clock = ManualClock()
    with TestClient(create_app(tmp_path, "demo", start_worker=False, clock=clock)) as client:
        endpoint = "/api/discovery/3303/favorite"
        library = client.app.state.library
        audit = library.store.all("SELECT * FROM audit")
        first = client.put(endpoint, json={"favorite": True}).json()
        assert first == {"subject_id": 3303, "favorited_at": clock.utcnow()}
        clock.advance(60)
        assert client.put(endpoint, json={"favorite": True}).json() == first
        assert client.put(endpoint, json={"favorite": False}).json() == {"subject_id": 3303, "favorited_at": None}
        assert client.get("/api/discovery?year=2023&favorite=yes").json()["total"] == 0
        assert client.put(endpoint, json={"favorite": True}).json()["favorited_at"] == clock.utcnow()
        assert library.listed() == []
        assert library.store.all("SELECT * FROM audit") == audit


@pytest.mark.integration
def test_favorite_rejects_unknown_subject_without_contacting_bangumi(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "http_json", lambda *a, **kw: pytest.fail("unexpected network request"))
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        response = client.put("/api/discovery/999999999/favorite", json={"favorite": True})
        assert response.status_code == 404
        assert not client.app.state.library.store.all("SELECT * FROM subject_favorites")


@pytest.mark.integration
def test_favorite_filters_before_paging_and_expires_cursors_on_membership_change(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        def wall(**params):
            return client.get("/api/discovery", params={"year": 2023, "sort": "date_asc", "limit": 1, **params})

        client.put("/api/discovery/3303/favorite", json={"favorite": True})
        stamp = client.put("/api/discovery/3304/favorite", json={"favorite": True}).json()["favorited_at"]
        first = wall(favorite="yes").json()
        assert (first["total"], first["total_pages"], first["items"][0]["subject_id"]) == (2, 2, 3303)
        cursor = first["next_cursor"]
        second = wall(favorite="yes", cursor=cursor).json()["items"][0]
        assert (second["subject_id"], second["favorited_at"]) == (3304, stamp)
        remaining = wall(favorite="no").json()
        assert remaining["total"] == 1 and remaining["items"][0]["subject_id"] == 3301
        assert wall(favorite="yes", months="5").json()["total"] == 1
        assert wall(cursor=cursor).status_code == 409
        client.put("/api/discovery/3304/favorite", json={"favorite": False})
        assert wall(favorite="yes", cursor=cursor).status_code == 409


@pytest.mark.integration
def test_airing_wall_lists_recent_calendar_shows_and_filters_by_weekday(tmp_path):
    discovery._airing_cache.clear()
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False)
    client = TestClient(app)

    today = date.today()
    oldest = date.fromordinal(today.toordinal() - discovery._AIRING_WINDOW_DAYS).isoformat()
    newest = date.fromordinal(today.toordinal() + 14).isoformat()

    full = client.get("/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100")
    assert full.status_code == 200
    body = full.json()
    assert body["today_weekday"] == today.isoweekday()
    assert body["total"] == len(body["items"])
    for card in body["items"]:
        assert oldest <= card["date"] <= newest
        assert card["weekday"] == date.fromisoformat(card["date"]).isoweekday()

    for day in range(1, 8):
        picked = client.get(f"/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100&weekday={day}").json()
        assert all(card["weekday"] == day for card in picked["items"])
        assert picked["total"] == sum(card["weekday"] == day for card in body["items"])

    assert client.get("/api/discovery/airing?weekday=8").status_code == 422
    assert client.get("/api/discovery/airing?region=XX").status_code == 422


@pytest.mark.integration
def test_airing_and_season_share_favorites(tmp_path):
    clock = ManualClock(datetime(2026, 10, 20, tzinfo=UTC).timestamp())
    with TestClient(create_app(tmp_path, "demo", start_worker=False, clock=clock)) as client:
        client.put("/api/discovery/3101/favorite", json={"favorite": True})
        airing = client.get("/api/discovery/airing?favorite=yes").json()
        assert [(c["subject_id"], c["favorited_at"]) for c in airing["items"]] == [(3101, clock.utcnow())]
        season = client.get("/api/discovery?year=2026&favorite=yes").json()
        assert [c["subject_id"] for c in season["items"]] == [3101]


@pytest.mark.integration
def test_airing_drops_long_running_shows_and_enriches_from_snapshot(monkeypatch, tmp_path):
    discovery._airing_cache.clear()
    today = date.today()
    recent = date.fromordinal(today.toordinal() - 30).isoformat()
    calendar = [
        {"subject_id": 1, "title": "新番", "original_title": "", "date": recent, "weekday": 3,
         "type": "TV", "regions": [], "poster": None, "score": 7.5, "votes": 100, "aliases": [], "enriched": False},
        {"subject_id": 2, "title": "长寿番", "original_title": "", "date": "1999-10-20", "weekday": 3,
         "type": "TV", "regions": [], "poster": None, "score": 8.0, "votes": 5000, "aliases": [], "enriched": False},
    ]
    monkeypatch.setattr(discovery, "_calendar_cards", lambda config: [dict(c) for c in calendar])
    monkeypatch.setattr(
        discovery,
        "_snapshot_cards",
        lambda root, ns, year: [{"subject_id": 1, "type": "WEB", "regions": ["JP"], "poster": "/art/p.jpg", "aliases": ["别名"]}],
    )
    config = {**defaults(tmp_path, "demo"), "mode": "live"}
    out = discovery.airing(
        tmp_path, config, types="TV,WEB", region="JP", score_min=None, score_max=None,
        votes_min=0, sort="date_desc", limit=24,
    )
    assert [card["subject_id"] for card in out["items"]] == [1]
    assert out["items"][0]["type"] == "WEB"
    with pytest.raises(CatalogError):
        discovery.airing(
            tmp_path, config, types="TV", region="JP", score_min=None, score_max=None,
            votes_min=0, sort="date_desc", limit=24, weekday=9,
        )
    discovery._airing_cache.clear()


@pytest.mark.integration
def test_an_outdated_calendar_is_served_while_a_fresh_one_is_fetched(monkeypatch, tmp_path):
    # The home page and 当季在播 read the calendar; neither should wait on Bangumi
    # each time the half-hour cache runs out.
    discovery._airing_cache.clear()
    today = date.today()
    fetches = []
    release = threading.Event()

    def calendar(config):
        fetches.append(1)
        if len(fetches) > 1:
            release.wait(10)
        return [{"subject_id": 1, "title": f"第 {len(fetches)} 版", "original_title": "",
                 "date": today.isoformat(), "weekday": today.isoweekday(), "type": "TV",
                 "regions": [], "poster": None, "score": None, "votes": 0, "aliases": [],
                 "enriched": False}]

    monkeypatch.setattr(discovery, "_calendar_cards", calendar)
    monkeypatch.setattr(discovery, "_snapshot_cards", lambda root, ns, year: [])
    config = {**defaults(tmp_path, "demo"), "mode": "live"}
    cards, _ = discovery._airing_source(tmp_path, config, "live", False, today=today)
    assert cards[0]["title"] == "第 1 版"
    key = (str(tmp_path), "live")
    fetched, merged, day = discovery._airing_cache[key]
    discovery._airing_cache[key] = (fetched - discovery._AIRING_TTL - 1, merged, day)

    started = time.monotonic()
    cards, _ = discovery._airing_source(tmp_path, config, "live", False, today=today)
    assert cards[0]["title"] == "第 1 版"
    assert time.monotonic() - started < 2
    # Asking again while the fetch runs does not start another one.
    discovery._airing_source(tmp_path, config, "live", False, today=today)
    release.set()
    deadline = time.monotonic() + 10
    while discovery._airing_cache[key][1][0]["title"] != "第 2 版":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert len(fetches) == 2
    # 刷新 still waits for Bangumi.
    cards, _ = discovery._airing_source(tmp_path, config, "live", True, today=today)
    assert cards[0]["title"] == "第 3 版"
    discovery._airing_cache.clear()


def test_calendar_images_are_upgraded_to_https():
    assert discovery._https_image("http://lain.bgm.tv/pic/cover/c/1.jpg") == "https://lain.bgm.tv/pic/cover/c/1.jpg"
    assert discovery._https_image("http://evil.example/x.jpg") is None
    assert discovery._https_image("https://lain.bgm.tv/x.jpg") == "https://lain.bgm.tv/x.jpg"
