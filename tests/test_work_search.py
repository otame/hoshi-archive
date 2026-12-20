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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10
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
