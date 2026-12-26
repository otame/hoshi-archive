"""The home page's opening: where each show stands, on the slides and on the shelves."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend import plex
from backend.app import create_app
from backend.catalog import spotlight
from backend.clock import AdjustableClock


def get(client, path, **params):
    response = client.get("/api" + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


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
    # The fictional season premieres in October 2026: look at the home page that autumn.
    autumn = AdjustableClock(datetime(2026, 11, 7, 12).timestamp() - datetime.now().timestamp())
    with TestClient(create_app(tmp_path, mode="demo", start_worker=True, clock=autumn)) as client:
        observatory = {"provider": "tmdb", "kind": "tv", "source_id": "900025"}
        keys = [f"S01E{n:02d}" for n in range(1, 7)]
        made = client.post("/api/collections", json={"work_ref": observatory, "keys": keys})
        assert made.status_code < 300, made.text
        cid = made.json()["id"]

        page = get(client, "/spotlight")
        hero = page["hero"]
        # With enough shows still to pick up, one already under way gives up its slide.
        assert len(hero) == 6 and {item["status"]["state"] for item in hero} == {"new"}
        assert "零号天文台" not in {item["title"] for item in hero}
        shelves = {shelf["key"]: shelf for shelf in page["shelves"]}
        mine = next(item for item in shelves["top"]["items"] if item["title"] == "零号天文台")
        # The wall card carries no badge of its own; the season still finds its collection.
        assert mine["status"]["state"] == "progress"
        assert mine["status"]["collection_id"] == cid
        assert (mine["status"]["ready"], mine["status"]["total"]) == (0, 6)
        assert mine["status"]["picked"] is False, "no release chosen yet"
        assert "episodes" not in mine["status"], "the home page takes the summary only"
        assert "ready" not in shelves

        # A film downloaded and filed is ready: it gets the shelf that points at Plex.
        film = get(client, "/works", provider="tmdb", q="星轨档案 剧场版")["items"][0]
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
        assert item["title"] == "星轨档案 剧场版" and item["status"]["state"] == "ready"
        assert (item["status"]["ready"], item["status"]["total"]) == (1, 1)
        assert item["status"]["plex"] == "off" and item["status"]["watch"] is None

        # With Plex connected but yet to pick the file up, it is not ready to watch there.
        monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "message": ""}, []))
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
