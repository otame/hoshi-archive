"""片单按季建，片库把同一部作品的几季合成一张海报：片单页要知道这部作品还有哪几张片单，
才能在几季之间切换。"""

from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import listing
from backend.app import create_app

S01 = [f"S01E{n:02}" for n in range(1, 13)]


def order(library, keys, source_id="900001", kind="tv"):
    return seed_order(
        library,
        {"work_ref": {"provider": "tmdb", "kind": kind, "source_id": source_id}, "keys": keys},
    )["id"]


def test_a_collection_lists_every_collection_of_its_work_in_season_order(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        # 建片单的先后故意和季的先后反着来。
        specials = order(library, ["S00E01", "S00E02"])
        second = order(library, ["S02E01", "S02E02"])
        late = order(library, S01[6:])
        early = order(library, S01[:6])
        alone = order(library, [f"S01E{n:02}" for n in range(1, 7)], "900003")

        detail = client.get("/api/collections/" + second).json()
        assert [s["id"] for s in detail["siblings"]] == [early, late, second, specials]
        assert detail["siblings"][1] == {
            "id": late,
            "kind": "archive",
            "order": "aired",
            "seasons": [1],
            "first_episode": 7,
            "last_episode": 12,
        }
        assert detail["siblings"][3]["seasons"] == [0]
        # 从哪一张片单看，都是同一份。
        assert client.get("/api/collections/" + early).json()["siblings"] == detail["siblings"]
        # 这部作品只有一张片单：没有可切换的。
        assert client.get("/api/collections/" + alone).json()["siblings"] == []


def test_scope_names_seasons_and_gives_episodes_only_for_a_single_season():
    def targets(*keys):
        return [{"key": k, "season": int(k[1:3]), "episode": int(k[4:6])} for k in keys]

    assert listing.scope(targets("S02E03", "S02E01")) == {
        "seasons": [2],
        "first_episode": 1,
        "last_episode": 3,
    }
    # 多季合集说不出一个集数范围。
    assert listing.scope(targets("S02E01", "S01E12", "S00E01")) == {
        "seasons": [0, 1, 2],
        "first_episode": None,
        "last_episode": None,
    }
    # 电影没有季。
    assert listing.scope([{"key": "movie"}]) == {
        "seasons": [],
        "first_episode": None,
        "last_episode": None,
    }
