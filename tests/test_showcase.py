"""The demo catalogue people see: Studio TRIGGER's works, scraped from TMDB."""

import json
import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import plex
from backend.app import create_app
from backend.catalog import fixtures, showcase, spotlight

SNAPSHOT = Path(showcase.__file__).with_name("showcase.json")
KLK = "60728"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(fixtures, "PACK", "showcase")
    return TestClient(create_app(tmp_path, mode="demo", start_worker=False))


def get(client, path, **params):
    response = client.get("/api" + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_snapshot_holds_scraped_records_and_image_addresses_only():
    text = SNAPSHOT.read_text("utf-8")
    data = json.loads(text)
    assert data["source"] == "TMDB" and data["studio"] == "TRIGGER"
    works = [row["work"] for row in data["works"]]
    assert len(works) >= 25
    assert len({(w["kind"], w["source_id"]) for w in works}) == len(works)
    assert {"斩服少女", "小魔女学园", "普罗米亚", "赛博朋克：边缘行者", "迷宫饭"} <= {
        w["title"] for w in works
    }
    for row in data["works"]:
        work = row["work"]
        assert work["provider"] == "tmdb" and work["poster"] and work["date"]
        assert row["episodes"], work["title"]
        for image in (*row["logos"], *row["backdrops"]):
            assert image["url"].startswith("https://image.tmdb.org/t/p/")
    # No credential travels with the snapshot.
    assert "api_key" not in text and not re.search(r"\b[a-f0-9]{32}\b", text)


@pytest.mark.integration
def test_the_fictional_records_stay_out_of_the_showcase(client, tmp_path):
    assert fixtures.pack() == "showcase"
    assert get(client, "/works", provider="tmdb", q="星轨档案")["items"] == []
    assert client.get("/api/works/tmdb/tv/900001/episodes").status_code == 404
    # ... and the two keep separate libraries on disk.
    assert (tmp_path / "showcase").is_dir() and not (tmp_path / "demo").exists()


@pytest.mark.integration
def test_wall_search_and_episodes_come_from_the_scrape(client):
    wall = get(client, "/discovery", year=2013, types="TV,Movie,OVA,WEB")["items"]
    klk = next(card for card in wall if card["title"] == "斩服少女")
    assert klk["date"] == "2013-10-04" and klk["type"] == "TV" and klk["score"]
    assert klk["poster"].startswith("https://image.tmdb.org/t/p/")
    assert get(client, f"/discovery/{klk['subject_id']}")["title"] == "斩服少女"
    matches = get(client, f"/discovery/{klk['subject_id']}/matches")["items"]
    assert any(str(match["work"]["source_id"]) == KLK for match in matches)

    found = get(client, "/works", provider="tmdb", q="kill la kill")["items"]
    assert [work["source_id"] for work in found] == [KLK]
    assert found[0]["original_title"] == "キルラキル"
    assert get(client, "/works", provider="tvdb", q="キルラキル")["items"][0]["source_id"] == "272074"
    movie = get(client, "/works", provider="tmdb", q="promare", kind="movie")["items"][0]
    assert movie["title"] == "普罗米亚" and movie["year"] == 2019
    card = next(card for card in showcase.cards(2019) if card["title"] == movie["title"])
    assert showcase.targets_of(card["subject_id"]) == [{"type": "movie", "id": 553600}]

    episodes = get(client, f"/works/tmdb/tv/{KLK}/episodes")["items"]
    regular = [row for row in episodes if row["season"] == 1]
    assert len(regular) == 24 and regular[0]["date"] == "2013-10-04"
    assert all(row["title"] for row in regular)


@pytest.mark.parametrize("today", [date(2026, 12, 9), date(2027, 1, 1)])
def test_the_best_known_series_fill_this_seasons_calendar(today):
    lineup = showcase.lineup(today)
    assert 8 <= len(lineup) <= 12
    assert len({card["subject_id"] for card in lineup}) == len(lineup)
    start = date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
    for card in lineup:
        aired = date.fromisoformat(card["date"])
        assert (aired - today).days < 7, "at most a premiere later this week"
        work = showcase.targets_of(card["subject_id"])[0]
        original = showcase.subject(card["subject_id"] % 100_000_000, today)
        if card["subject_id"] >= 100_000_000:
            # A rerun keeps the weekday of the first broadcast and starts this season.
            assert 0 <= (aired - start).days < 7
            assert aired.isoweekday() == date.fromisoformat(original["date"]).isoweekday()
        assert showcase.artwork("tmdb", work["type"], str(work["id"]))["logos"]
    # The wall lists the reruns in the current year, next to anything really new.
    listed = {card["subject_id"] for card in showcase.cards(today.year, today)}
    assert {card["subject_id"] for card in lineup if card["subject_id"] >= 100_000_000} <= listed


@pytest.mark.integration
def test_airing_view_and_home_page_use_the_calendar(client):
    airing = get(client, "/discovery/airing", types="TV,WEB", region="ALL", limit=100)["items"]
    assert {"斩服少女", "DARLING in the FRANXX", "小魔女学园"} <= {c["title"] for c in airing}
    assert all(1 <= card["weekday"] <= 7 for card in airing)
    hero = get(client, "/spotlight")["hero"]
    assert hero and all(item["logo"] and item["backdrop"] for item in hero)


def test_simulated_release_packs_cover_the_chosen_season(monkeypatch):
    from backend.transfers import demo

    monkeypatch.setattr(fixtures, "PACK", "showcase")
    work = next(row for row in showcase.works("tmdb") if row["source_id"] == KLK)
    season = [row for row in showcase.targets(work) if row["season"] == 1]
    order = {"work": work, "targets": season, "policy": {"season_pack": True}}
    first, more = demo.search(order, "nyaa", "斩服少女", 0)
    assert more and all("[01-24]" in row["title"] for row in first)
    later, _ = demo.search(order, "nyaa", "kill la kill", 1)
    assert ["[23-24]" in row["title"] for row in later] == [True, False]
    assert demo.search(order, "nyaa", "星轨档案", 0) == ([], False)
    # 合并的搜索词（"A"|"B"、A|B BDRip）按其中任一个名字匹配。
    assert demo.search(order, "nyaa", '("星轨档案"|"kill la kill") BDRip', 0)[0] == first
    assert demo.search(order, "dmhy", "星轨档案|斩服少女 BDRip", 0)[0]
    assert demo.search(order, "nyaa", '"星轨档案"|"无名"', 0) == ([], False)
    # The fictional records keep the dozen their scenarios are written around.
    monkeypatch.setattr(fixtures, "PACK", "fixtures")
    assert "[01-12]" in demo.search(order, "nyaa", "斩服少女", 0)[0][0]["title"]


def _wait(check, seconds=20):
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.2)
    return False


@pytest.mark.integration
def test_home_page_says_where_each_show_stands(tmp_path, monkeypatch):
    monkeypatch.setattr(fixtures, "PACK", "showcase")
    with TestClient(create_app(tmp_path, mode="demo", start_worker=True)) as client:
        klk = {"provider": "tmdb", "kind": "tv", "source_id": KLK}
        keys = [f"S01E{n:02d}" for n in range(1, 25)]
        made = client.post("/api/collections", json={"work_ref": klk, "keys": keys})
        assert made.status_code < 300, made.text
        cid = made.json()["id"]

        page = get(client, "/spotlight")
        hero = page["hero"]
        # With enough shows still to pick up, one already under way gives up its slide.
        assert len(hero) == 6 and {item["status"]["state"] for item in hero} == {"new"}
        assert "斩服少女" not in {item["title"] for item in hero}
        shelves = {shelf["key"]: shelf for shelf in page["shelves"]}
        mine = next(item for item in shelves["top"]["items"] if item["title"] == "斩服少女")
        # The rerun card carries no badge of its own; the season still finds its collection.
        assert mine["status"]["state"] == "progress"
        assert mine["status"]["collection_id"] == cid
        assert (mine["status"]["ready"], mine["status"]["total"]) == (0, 24)
        assert mine["status"]["picked"] is False, "no release chosen yet"
        assert "episodes" not in mine["status"], "the home page takes the summary only"
        assert "ready" not in shelves

        # A film downloaded and filed is ready: it gets the shelf that points at Plex.
        film = get(client, "/works", provider="tmdb", q="promare")["items"][0]
        ref = {"provider": "tmdb", "kind": "movie", "source_id": str(film["source_id"])}
        made = client.post("/api/collections", json={"work_ref": ref, "keys": ["movie"]})
        path = "/api/collections/" + made.json()["id"]
        found = client.post(path + "/searches", json={"sources": ["nyaa"]}).json()["items"]
        assert client.post(path + "/transfers", json={"release_id": found[0]["id"]}).status_code < 300
        assert _wait(lambda: client.get(path).json()["readiness"]["done"])

        shelves = {shelf["key"]: shelf for shelf in get(client, "/spotlight")["shelves"]}
        shelf = shelves["ready"]
        assert shelf["href"] == "#/collections" and shelf["style"] == "lockup"
        (item,) = shelf["items"]
        assert item["title"] == "普罗米亚" and item["status"]["state"] == "ready"
        assert (item["status"]["ready"], item["status"]["total"]) == (1, 1)
        assert item["status"]["plex"] == "off" and item["status"]["watch"] is None

        # With Plex connected but yet to pick the file up, it is not ready to watch there.
        monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready"}, []))
        page = get(client, "/spotlight")
        assert "ready" not in {shelf["key"] for shelf in page["shelves"]}
        waiting = next(c for c in spotlight._collections(client.app.state.library) if c["id"] == item["status"]["collection_id"])
        status = spotlight._collection_status(waiting)
        assert (status["state"], status["stages"], status["picked"]) == ("progress", {"plex": 1}, True)


def test_card_status_without_a_collection():
    assert spotlight._card_status({}, None) == {"state": "new", "collection_id": None}
    # Put into Plex by hand: nothing to acquire, and Plex already knows what was watched.
    by_hand = spotlight._card_status(
        {
            "in_library": True,
            "plex_downloaded": True,
            "plex_count": 12,
            "plex_watched": 5,
            "plex_open": "https://app.plex.tv/desktop/#!/server/abc/details?key=x",
        },
        None,
    )
    assert by_hand["state"] == "ready" and by_hand["plex"] == "listed"
    assert by_hand["watch"]["state"] == "watching" and by_hand["watch"]["watched"] == 5
    assert by_hand["open_url"].startswith("https://app.plex.tv/")
    assert not spotlight._watched_out(by_hand)
    assert spotlight._watched_out({"watch": {"state": "watched"}})


def test_owner_needs_the_season_to_tell_collections_of_one_work_apart():
    ref = ("tmdb", "tv", "1")

    def collection(cid, season):
        return {
            "id": cid,
            "work": {"provider": "tmdb", "kind": "tv", "source_id": 1},
            "targets": [{"season": season, "episode": 1}],
        }

    first, second = collection("a", 1), collection("b", 2)
    assert spotlight._owner({}, ref, 2, [first, second]) is second
    assert spotlight._owner({}, ref, 3, [first, second]) is None
    assert spotlight._owner({}, ref, None, [first, second]) is None
    assert spotlight._owner({}, ref, None, [first]) is first
    assert spotlight._owner({"archive_badge": {"collection_id": "a"}}, None, None, [first, second]) is first
    assert spotlight._owner({}, None, 1, [first]) is None
