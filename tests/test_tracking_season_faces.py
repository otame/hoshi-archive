"""订阅页卡片用所订那一季的片名、评分和海报，和首页「今日更新」一样。"""

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import discovery, posters, spotlight
from backend.clock import ManualClock

NOW = 1_791_000_000.0
REF = ("tmdb", "tv", "900022")


def _card(sid, title, date, score=7.3):
    return {
        "subject_id": sid, "title": title, "original_title": "", "date": date,
        "score": score, "poster": f"https://lain.bgm.tv/{sid}.jpg",
    }


@pytest.fixture
def calendar(monkeypatch):
    """放送表和 Bangumi → TMDB 映射都由用例给出；海报语言不换。"""
    state = {"cards": [], "works": {}, "seasons": {}}
    monkeypatch.setattr(discovery, "airing_now", lambda root, config, library=None: state["cards"])
    monkeypatch.setattr(
        spotlight, "subject_works", lambda root, config, cards: (state["works"], state["seasons"])
    )
    monkeypatch.setattr(posters, "apply_cards", lambda root, config, items: False)
    spotlight._faces_memo.clear()
    return state


def test_the_latest_subject_of_the_subscribed_season_names_the_card(calendar, tmp_path):
    old, new, other = _card(1, "药屋少女的呢喃", "2023-10-21"), _card(2, "药屋少女的呢喃 第三季", "2026-10-03", 7.3), _card(3, "别的番", "2026-10-02")
    calendar["cards"] = [old, new, other]
    calendar["works"] = {1: REF, 2: REF, 3: ("tmdb", "tv", "1")}
    calendar["seasons"] = {1: 1, 2: 1, 3: 1}
    faces = spotlight.season_faces(tmp_path, {}, {"c": (*REF, frozenset({1}))})
    assert faces["c"] == {
        "title": "药屋少女的呢喃 第三季", "score": 7.3,
        "poster": "https://lain.bgm.tv/2.jpg", "poster_fallback": None,
    }


def test_a_subject_mapped_to_another_season_does_not_count(calendar, tmp_path):
    calendar["cards"] = [_card(1, "第二季", "2026-10-03")]
    calendar["works"] = {1: REF}
    calendar["seasons"] = {1: 2}
    faces = spotlight.season_faces(tmp_path, {}, {"c": (*REF, frozenset({1}))})
    assert faces["c"]["title"] == "" and faces["c"]["score"] is None


def test_a_subject_without_a_season_counts_only_when_it_is_the_only_one(calendar, tmp_path):
    calendar["cards"] = [_card(1, "甲", "2026-10-03"), _card(2, "乙", "2026-10-04")]
    calendar["works"] = {1: REF, 2: REF}
    assert spotlight.season_faces(tmp_path, {}, {"c": (*REF, frozenset({1}))})["c"]["title"] == ""
    spotlight._faces_memo.clear()
    calendar["cards"] = calendar["cards"][:1]
    assert spotlight.season_faces(tmp_path, {}, {"c": (*REF, frozenset({1}))})["c"]["title"] == "甲"


def _subscribed(tmp_path):
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=ManualClock(NOW))
    client = TestClient(app)
    feed = {
        "type": "mikan", "bangumi_id": "9004", "subgroup_id": "370", "subgroup_name": "LoliHouse",
        "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=370",
    }
    res = client.post(
        "/api/subscriptions",
        json={"work_ref": dict(zip(("provider", "kind", "source_id"), REF)), "order": "aired",
              "keys": [f"S01E0{n}" for n in range(1, 7)], "feeds": [feed]},
    )
    assert res.status_code == 200, res.text
    return client, res.json()["collection"]["id"]


def _card_of(client, cid):
    dashboard = client.get("/api/tracking/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    body = dashboard.json()
    cards = [c for day in body["schedule"] for c in day["items"]] + body["unscheduled"]
    return next(c for c in cards if c["collection_id"] == cid)


@pytest.mark.integration
def test_the_dashboard_card_carries_the_season_face(calendar, tmp_path):
    client, cid = _subscribed(tmp_path)
    calendar["cards"] = [_card(7, "潮汐电台 第二季", "2026-10-03", 8.1)]
    calendar["works"] = {7: REF}
    calendar["seasons"] = {7: 1}

    card = _card_of(client, cid)
    assert card["season_title"] == "潮汐电台 第二季"
    assert card["score"] == 8.1
    assert card["poster"] == "https://lain.bgm.tv/7.jpg"
    assert card["poster_fallback"]  # 作品海报留着退回用
    assert card["title"] == "潮汐电台"


@pytest.mark.integration
def test_the_dashboard_still_answers_when_the_season_lookup_fails(calendar, tmp_path, monkeypatch):
    client, cid = _subscribed(tmp_path)

    def broken(*args, **kwargs):
        raise discovery.CatalogError("Bangumi 读不到")

    monkeypatch.setattr(spotlight, "season_faces", broken)
    card = _card_of(client, cid)
    assert card["season_title"] == "" and card["score"] is None and card["title"] == "潮汐电台"


@pytest.mark.integration
def test_a_calendar_not_read_yet_is_fetched_in_the_background(tmp_path, monkeypatch):
    """订阅页每几秒刷新一次，不能为放送表等 Bangumi：没读过就后台去读，这次先不给。"""
    started = []
    monkeypatch.setattr(discovery, "_refresh_airing", lambda *args: started.append(args))
    monkeypatch.setattr(discovery, "_airing_cache", {})
    monkeypatch.setattr(discovery, "_airing_refreshing", set())
    monkeypatch.setattr(
        discovery, "_read_airing", lambda *args: pytest.fail("不该在请求里读 Bangumi")
    )
    assert discovery.airing_now(tmp_path, {"mode": "live"}) == []
    assert discovery.airing_now(tmp_path, {"mode": "live"}) == []
    assert len(started) <= 1
