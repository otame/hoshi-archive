import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.transfers.store import db

pytestmark = pytest.mark.integration


def test_existing_transfer_store_gets_work_scopes_without_losing_searches(tmp_path):
    with closing(sqlite3.connect(tmp_path / "transfer.sqlite3")) as conn, conn:
        conn.executescript("""
            CREATE TABLE searches(id TEXT PRIMARY KEY,collection TEXT,queries TEXT,created REAL);
            INSERT INTO searches VALUES('before','existing','[]',0);
            PRAGMA user_version=1;
        """)
    with db(tmp_path, "live") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        assert (
            conn.execute(
                "SELECT collection FROM searches WHERE id='before'"
            ).fetchone()[0]
            == "existing"
        )
        assert (
            conn.execute("SELECT count(*) FROM work_search_scopes").fetchone()[0] == 0
        )


def test_search_draft_commits_only_on_confirm_and_reuses_collection(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    body = {
        "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "sources": ["nyaa"],
        "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        "policy": {"preview": True},
    }
    result = client.post("/api/work-searches", json=body)
    assert result.status_code == 200, result.text
    sid = result.json()["id"]
    assert client.get("/api/collections").json()["items"] == []
    hits = client.get("/api/searches/" + sid).json()
    assert [s["source"] for s in hits["sources"]] == ["nyaa"]
    url = "/api/work-searches/" + sid + "/download"
    assert (
        client.post(url, json={"release_id": "other", "origin_id": "fake"}).status_code
        == 404
    )
    assert not client.get("/api/collections").json()["items"]
    chosen = hits["items"][0]
    payload = {"release_id": chosen["id"], "origin_id": chosen["origins"][0]["id"]}
    accepted = client.post(url, json=payload)
    assert accepted.status_code == 202, accepted.text
    assert client.post(url, json=payload).json() == accepted.json()
    collections = client.get("/api/collections").json()["items"]
    assert (
        len(collections) == 1
        and collections[0]["id"] == accepted.json()["collection_id"]
    )
    assert [t["key"] for t in collections[0]["targets"]] == body["keys"]
    assert collections[0]["policy"]["preview"] is True


def test_movie_draft_rejects_tv_episode_and_finds_movie_without_tracking(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    body = {
        "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
        "sources": ["dmhy"],
    }
    assert (
        client.post("/api/work-searches", json={**body, "keys": ["S01E01"]}).status_code
        == 422
    )
    result = client.post("/api/work-searches", json={**body, "keys": ["movie"]}).json()
    # 默认的 BD 搜索也可直接选中同一轮搜到的公开 WEB 电影。
    assert result["target"] == "bd" and result["items"][0]["type"] == "bdrip"
    web = next(item for item in result["items"] if item["type"] == "web")
    assert web["web_role"] == "pack"
    assert not client.get("/api/collections").json()["items"]


def test_simulated_releases_answer_to_any_name_in_a_merged_query():
    from backend.catalog import fixtures
    from backend.transfers import demo

    work = next(row for row in fixtures.works("tmdb") if row["source_id"] == "900001")
    season = [row for row in fixtures.targets(work) if row["season"] == 1]
    order = {"work": work, "targets": season, "policy": {"season_pack": True}}
    # The fictional records are built around a dozen episodes; a later page holds the
    # archive volume and, for a season pack, the complete box.
    first, more = demo.search(order, "nyaa", "星轨档案", 0)
    assert more and all("[01-12]" in row["title"] for row in first)
    later, _ = demo.search(order, "nyaa", "hoshi kiroku", 1)
    assert ["[12-13]" in row["title"] for row in later] == [True, False]
    assert demo.search(order, "nyaa", "潮汐电台", 0) == ([], False)
    # 合并的搜索词（"A"|"B"、A|B BDRip）按其中任一个名字匹配。
    assert demo.search(order, "nyaa", '("潮汐电台"|"hoshi kiroku") BDRip', 0)[0] == first
    assert demo.search(order, "dmhy", "潮汐电台|星轨档案 BDRip", 0)[0]
    assert demo.search(order, "nyaa", '"潮汐电台"|"无名"', 0) == ([], False)


def test_cross_type_movie_and_special_search_surfaces_omissions_and_shared_coverage(
    tmp_path, monkeypatch
):
    """同一故事在电影与 S00 特别篇下检索时保留原始集号或省略原因，并互查两库已有收录。"""
    from backend import plex as plex_mod
    from backend.catalog import plex_matches
    from backend.transfers import demo, search, sources

    movie_scope = {
        "id": "m-ova",
        "work": {
            "kind": "movie",
            "provider": "tmdb",
            "source_id": "70001",
            "title": "黄金秘境 OVA 支遁动物记",
            "original_title": "Golden Tale OVA",
            "year": 2020,
        },
        "policy": {"season_pack": False},
        "targets": [{"key": "movie", "title": "黄金秘境 OVA 支遁动物记", "date": "2020-09-18"}],
    }
    special_scope = {
        "id": "s-ova",
        "work": {
            "kind": "tv",
            "provider": "tmdb",
            "source_id": "70002",
            "title": "黄金秘境",
            "original_title": "Golden Tale",
            "year": 2018,
        },
        "policy": {"season_pack": True},
        "list_partial": True,
        "targets": [
            {
                "key": "S00E58",
                "season": 0,
                "episode": 58,
                "title": "黄金秘境 OVA 支遁动物记",
                "date": "2020-09-18",
            }
        ],
    }
    raw_items = [
        sources.make_item("dmhy", "[幻樱字幕组][Golden Tale OVA][05][BDRip 1080p]", "/v/1", "/d/1.torrent"),
        sources.make_item("dmhy", "[Group] Golden Tale S02 [01-12][BDRip 1080p]", "/v/2", "/d/2.torrent"),
    ]
    monkeypatch.setattr(demo, "search", lambda *args: (raw_items if args[3] == 0 else [], False))

    plex_works = [
        {
            "kind": "tv",
            "ids": ["tmdb:70002"],
            "rating_key": "501",
            "section_key": "1",
            "section_title": "Anime",
            "titles": ["黄金秘境"],
            "year": "2018",
            "seasons": {"0": [58]},
            "season_ep_meta": {"0": {"58": {"title": "黄金秘境 OVA 支遁动物记", "date": "2020-09-18"}}},
            "season_ep_parts": {"0": {"58": [["/tv/Golden/S00/S00E58.mkv", "bd", "filename_bd"]]}},
            "season_tiers": {"0": {"58": "bd"}},
            "season_reasons": {"0": {"bd": "filename_bd"}},
            "episode_ids": {},
        }
    ]
    monkeypatch.setattr(
        plex_mod, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 100.0}, plex_works)
    )

    sp_res = search.start(tmp_path, {"mode": "demo"}, special_scope, {"sources": ["dmhy"]})
    # 特别篇检索保留原始集号 05 的 OVA 候选（可供指定偏移/映射），同时把 S02 记入 omitted 并写明原因。
    assert any(i.get("raw_episodes") == [5] for i in sp_res["items"])
    assert any("第2季" in o["reason"] for o in sp_res.get("omitted") or [])

    mv_res = search.start(tmp_path, {"mode": "demo"}, movie_scope, {"sources": ["dmhy"]})
    assert mv_res["cross_type"]["other_kind"] == "tv"
    assert mv_res["cross_type"]["already_collected"] is True
    assert mv_res["cross_type"]["episode_keys"] == ["S00E58"]
    assert "/tv/Golden/S00/S00E58.mkv" in mv_res["cross_type"]["existing_files"]

    # 电影海报条目检查 Plex 覆盖时也能识别到已在 TV S00E58 收录的同一故事。
    _, marked = plex_matches.annotate(
        tmp_path,
        {"mode": "demo"},
        [
            {
                "subject_id": 99001,
                "type": "Movie",
                "title": "黄金秘境 OVA 支遁动物记",
                "original_title": "Golden Tale OVA",
                "date": "2020-09-18",
            }
        ],
    )
    assert marked[0]["plex_downloaded"] is True
    assert marked[0]["_cross_entry"]["episode_keys"] == ["S00E58"]
