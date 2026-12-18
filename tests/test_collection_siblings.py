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
            "episodes": 6,
            "merged_into": None,
            "replaced": None,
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


# ---- 追更片单并进 BD 收藏片单 ----
#
# 番播完以后收 BD，会在追更片单旁边另建一张收藏片单。界面把这两张当成一页：
# 收藏片单把追更片单的每一集都列为目标集、订阅也停了，追更片单就并进那张收藏片单（不必等 BD 下完）。


def _col(cid, kind, keys, *, order="aired", created="2026-01-01", source_id="1", **extra):
    return {
        "id": cid,
        "kind": kind,
        "order": order,
        "created": created,
        "work": {"provider": "tmdb", "kind": "tv", "source_id": source_id},
        "targets": [{"key": k} for k in keys],
        "cancelled": False,
        "state": "active",
        **extra,
    }


def test_a_stopped_tracking_collection_merges_into_the_bd_collection_that_covers_it():
    web = _col("web", "tracking", S01)
    bd = _col("bd", "archive", S01 + ["S00E01"], created="2026-03-01")
    assert listing.merged_into([web, bd], set()) == {"web": "bd"}
    # 还在追更：订阅页和追更规则都还要用它，不并。
    assert listing.merged_into([web, bd], {"web"}) == {}
    # BD 只收了前半季：后半季只在追更片单里，不并。
    assert listing.merged_into([web, _col("bd", "archive", S01[:6])], set()) == {}
    # 集序不同，集号对不上，不并。
    assert listing.merged_into([web, _col("bd", "archive", S01, order="dvd")], set()) == {}
    # BD 片单停止了或正在删，不并。
    assert listing.merged_into([web, {**bd, "cancelled": True}], set()) == {}
    assert listing.merged_into([web, {**bd, "state": "deleting"}], set()) == {}
    # 别的作品的 BD 不算。
    assert listing.merged_into([web, {**bd, "work": {**bd["work"], "source_id": "2"}}], set()) == {}
    # 几张 BD 都包含这一季：并进最新建的那张。
    older = _col("older", "archive", S01, created="2026-02-01")
    assert listing.merged_into([web, older, bd], set()) == {"web": "bd"}
    # 两张收藏片单之间不并。
    assert listing.merged_into([older, bd], set()) == {}


def test_following_counts_only_enabled_subscriptions_that_still_run():
    rows = [
        {"collection_id": "a", "enabled": 1, "status": "active"},
        {"collection_id": "b", "enabled": 1, "status": "error"},
        {"collection_id": "c", "enabled": 0, "status": "active"},
        {"collection_id": "d", "enabled": 1, "status": "completed"},
    ]
    assert listing.following(rows) == {"a", "b"}
    assert listing.following({r["collection_id"]: r for r in rows}) == {"a", "b"}


def _make(library, keys, kind, root=None):
    from backend import catalog

    config = {**library.config(), "data_dir": library.folder}
    work = catalog.get_work(config, "tmdb", "tv", "900001")
    targets = [
        t for t in catalog.get_episodes(config, "tmdb", "tv", "900001", "aired") if t["key"] in keys
    ]
    return library.create(work, "aired", targets, {"preview": False}, kind=kind, root=root)["id"]


def _subscribe(library, cid, status="active"):
    stamp = "2026-01-01T00:00:00+00:00"
    with library.store.tx() as run:
        run(
            "INSERT INTO subscriptions(id, collection_id, enabled, status, feeds, rules, created, updated)"
            " VALUES(?, ?, 1, ?, '[]', '{}', ?, ?)",
            ("s_" + cid, cid, status, stamp, stamp),
        )


def test_collection_pages_and_the_library_list_say_which_bd_collection_took_a_tracking_one(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        # 追更片单在单独的追番目录里，BD 收进剧集库：两张片单各是各的。
        web = _make(library, S01, "tracking", root=str(tmp_path / "anime-tracking"))
        _subscribe(library, web)
        bd = _make(library, S01, "archive")
        second = _make(library, ["S02E01", "S02E02"], "archive")

        def merged(cid):
            return {s["id"]: s["merged_into"] for s in client.get("/api/collections/" + cid).json()["siblings"]}

        def listed():
            items = client.get("/api/collections").json()["items"]
            return {c["id"]: c["merged_into"] for c in items}

        # 还在追更：三张各是各的。
        assert merged(bd) == {web: None, bd: None, second: None}
        assert listed() == {web: None, bd: None, second: None}

        with library.store.tx() as run:
            run("DELETE FROM subscriptions WHERE collection_id=?", (web,))
        assert merged(bd) == merged(web) == {web: bd, bd: None, second: None}
        assert listed() == {web: bd, bd: None, second: None}
        siblings = {s["id"]: s for s in client.get("/api/collections/" + bd).json()["siblings"]}
        assert siblings[web]["episodes"] == 12
        assert siblings[web]["replaced"] == 0
        assert siblings[bd]["replaced"] is None


def test_a_merged_tracking_collection_no_longer_raises_the_library_badge(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        web = _make(library, S01, "tracking", root=str(tmp_path / "anime-tracking"))
        with library.store.tx() as run:
            run("UPDATE collections SET failure='等待下载附属文件就绪' WHERE id=?", (web,))
        assert client.get("/api/tracking/badges").json()["collections_issues"] == 1
        # BD 片单包含这一季：追更片单只剩记录，片库不再单列它，红点也不算它。
        _make(library, S01, "archive")
        assert client.get("/api/tracking/badges").json()["collections_issues"] == 0
