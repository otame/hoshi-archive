import json
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import media
from backend.app import create_app
from backend.catalog.common import db_at
from backend.clock import ManualClock
from backend.media.subtitles import database as media_database
from backend.transfers.store import db as transfer_database

pytestmark = pytest.mark.integration


def test_simultaneous_first_connections_initialize_all_databases(tmp_path):
    stores = [
        (db_at, "years", 5),
        (media_database, "episode_mux", 5),
        (transfer_database, "searches", 12),
    ]
    for index in range(3):
        root = tmp_path / str(index)
        for open_store, table, version in stores:
            barrier = threading.Barrier(12)

            def first_connection(writer):
                barrier.wait(timeout=8)  # noqa: B023 — 线程池在本轮的 with 块内跑完
                with open_store(root) as conn:  # noqa: B023 — 同上
                    if writer:
                        conn.execute("BEGIN IMMEDIATE")
                    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    assert conn.execute("PRAGMA user_version").fetchone()[0] == version  # noqa: B023 — 同上
                    assert (
                        conn.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0  # noqa: B023 — 同上
                    )

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(first_connection, [True, False] * 6))


def create(client, source_id="900001", provider="tmdb", keys=None, **kwargs):
    data = {
        "work_ref": {"provider": provider, "kind": "tv", "source_id": source_id},
        "order": "aired",
        "keys": keys or ["S01E01"],
        **kwargs,
    }
    return seed_order(client.app.state.library,data)


def acquire(client, cid):
    prefix = f"/api/collections/{cid}"
    search = client.post(prefix + "/searches", json={"sources": ["nyaa"]}).json()
    item = next(item for item in search["items"] if item["type"] == "bdrip")
    r = client.post(prefix + "/transfers", json={"release_id": item["id"]})
    assert r.status_code == 202, r.text


def wait_for(client, cid, predicate):
    until = time.monotonic() + 30
    while time.monotonic() < until:
        state = client.get("/api/collections/" + cid).json()
        if predicate(state):
            return state
        time.sleep(0.15)
    raise AssertionError(state)


def test_favorite_is_idempotent_and_leaves_media_and_audit_untouched(tmp_path):
    clock = ManualClock()
    with TestClient(create_app(tmp_path, "demo", start_worker=False, clock=clock)) as client:
        library = client.app.state.library
        collection = create(client)
        cid = collection["id"]
        assert collection["favorited_at"] is None
        with library.store.tx() as run:
            run("UPDATE collections SET next_run=12345 WHERE id=?", (cid,))
        before = dict(library.store.one("SELECT * FROM collections WHERE id=?", (cid,)))
        audit = library.store.all("SELECT * FROM audit")
        clock.advance(5)
        first = library.set_favorite(cid, True)
        assert first == {"id": cid, "favorited_at": clock.utcnow()}
        clock.advance(60)
        assert library.set_favorite(cid, True) == first
        assert library.collection(cid)["favorited_at"] == first["favorited_at"]
        assert library.set_favorite(cid, False) == {"id": cid, "favorited_at": None}
        assert library.store.one("SELECT * FROM collections WHERE id=?", (cid,)) == before
        assert library.set_favorite(cid, True)["favorited_at"] == clock.utcnow()
        assert library.store.one("SELECT * FROM collections WHERE id=?", (cid,)) == {
            **before, "favorited_at": clock.utcnow(),
        }
        assert library.store.all("SELECT * FROM audit") == audit


def test_favorite_is_locked_while_deleting(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        cid = create(client)["id"]
        stamp = library.set_favorite(cid, True)["favorited_at"]
        with library.store.tx() as run:
            run("UPDATE collections SET state='deleting' WHERE id=?", (cid,))
        response = client.put(f"/api/collections/{cid}/favorite", json={"favorite": False})
        assert response.status_code == 409 and response.json()["detail"] == "片单正在删除"
        assert library.collection(cid)["favorited_at"] == stamp


def test_deletion_clears_favorite_and_blocks_new_marks(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        assert client.put("/api/collections/missing/favorite", json={"favorite": True}).status_code == 404
        library = client.app.state.library
        cid = create(client)["id"]
        library.control_download(cid, "pause")
        assert library.set_favorite(cid, True)["favorited_at"]
        assert library.control_download(cid, "delete")["state"] == "deleted"
        assert client.put(f"/api/collections/{cid}/favorite", json={"favorite": True}).status_code == 404
        assert library.store.one("SELECT favorited_at FROM collections WHERE id=?", (cid,))["favorited_at"] is None


def test_progress_and_review_do_not_wait_for_the_next_media_report(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        lib = client.app.state.library
        cid = create(client)["id"]
        acquire(client, cid)
        url = f"/api/collections/{cid}"
        tid = client.get(url + "/transfers").json()["items"][0]["id"]
        old = {"transfers": [{"id": tid, "status": "submitting", "verified_keys": ["S01E01"]}]}
        with lib.store.tx() as run:
            run("UPDATE collections SET report=? WHERE id=?", (json.dumps(old), cid))
        with transfer_database(lib.folder) as conn:
            conn.execute("UPDATE transfers SET status='downloading',progress=0.5 WHERE id=?", (tid,))
        task, = client.get(url).json()["report"]["transfers"]
        assert (task["status"], task["progress"], task["verified_keys"]) == ("downloading", 0.5, ["S01E01"])
        issue = {"code": "CHECK_SEASON_PACK", "message": "请核对"}
        with transfer_database(lib.folder) as conn:
            conn.execute(
                "INSERT INTO transfer_reviews(collection,transfer_id,fingerprint,issue,specials) VALUES(?,?,?,?,0)",
                (cid, tid, "fake", json.dumps(issue)),
            )
        assert client.get(url).json()["report"]["transfers"][0]["status"] == "pack_review"
        assert client.get(url + "/transfers").json()["items"][0]["status"] == "pack_review"
        assert client.get("/api/collections").json()["items"][0]["download_progress"]["statuses"] == ["pack_review"]
        with transfer_database(lib.folder) as conn:
            conn.execute("DELETE FROM links WHERE collection=?", (cid,))
        assert client.get(url).json()["report"]["transfers"] == []
        assert lib.collection(cid)["report"] == old


def test_order_diff_and_frozen_snapshots(tmp_path):
    with TestClient(create_app(tmp_path, start_worker=False)) as c:
        col = create(c, "810001", "tvdb", keys=["S01E03"])
        p = "/api/collections/" + col["id"]
        before = c.get(p).json()["targets"]
        diff = c.post(
            p + "/compare-order",
            json={"source_id": "810001", "provider": "tvdb", "order": "dvd"},
        ).json()
        assert diff["changes"][0]["from"] == "S01E03"
        assert diff["changes"][0]["to"] == "S01E04"
        assert diff["verified_keys"] == ["S01E04"]
        assert c.get(p).json()["targets"] == before
        stamp = c.app.state.library.set_favorite(col["id"], True)["favorited_at"]
        reused = create(c, "810001", "tvdb", keys=["S01E03"])
        assert reused["id"] == col["id"]
        assert reused["favorited_at"] == stamp


def test_overlap_is_scoped_to_work_order_and_library(tmp_path):
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        original = create(client, keys=["S01E01", "S01E02"])
        create(client, "810001", "tvdb", keys=["S01E03"])
        url = (
            "/api/collections/scopes?provider=tmdb&kind=tv&source_id=900001&order=aired"
        )
        assert client.get(url).json()["items"] == [
            {"id": original["id"], "keys": ["S01E01", "S01E02"]}
        ]
        assert client.get(url.replace("aired", "dvd")).json()["items"] == []


def test_playable_episode_is_published_while_online_lookup_waits(tmp_path, monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    original = media.network.search_episode

    def wait_for_provider(*args, **kwargs):
        entered.set()
        assert resume.wait(40)
        return original(*args, **kwargs)

    monkeypatch.setattr(media.network, "search_episode", wait_for_provider)
    with TestClient(create_app(tmp_path)) as client:
        c = create(client, keys=["S01E01", "S01E11"])
        acquire(client, c["id"])
        try:
            assert entered.wait(10)
            interim = client.get("/api/collections/" + c["id"]).json()
            assert interim["progress"]["published"] == 2
            assert interim["report"]["subtitles_pending"] == ["S01E11"]
            assert all(Path(r["destination"]).is_file() for r in interim["report"]["rows"])
            other = create(client, keys=["S02E01"])
            acquire(client, other["id"])
            ready = wait_for(client, other["id"], lambda c: c["progress"]["published"] == 1)
            assert Path(ready["report"]["rows"][0]["destination"]).is_file()
        finally:
            resume.set()
        final = wait_for(client, c["id"], lambda c: c["progress"]["subtitled"] == 2)
        assert final["report"]["complete"] and not final["report"]["subtitles_pending"]


@pytest.mark.slow
def test_worker_automatically_muxes_downloaded_audio(tmp_path, monkeypatch):
    from backend.media.core import probe
    from backend.transfers import demo

    original = demo.materialize

    def download_with_audio(*args):
        assets = original(*args)
        episode = next(
            a
            for a in assets
            if "S01E01" in a["relative"] and a["relative"].endswith(".mkv")
        )
        wav = Path(episode["path"]).with_suffix(".wav")
        if not wav.exists():
            with wave.open(str(wav), "wb") as output:
                output.setparams((6, 2, 8000, 0, "NONE", "not compressed"))
                output.writeframes(bytes(4 * 8000 * 6 * 2))
        return [
            *assets,
            {
                **episode,
                "path": str(wav),
                "relative": wav.name,
                "size": wav.stat().st_size,
            },
        ]

    monkeypatch.setattr(demo, "materialize", download_with_audio)
    with TestClient(create_app(tmp_path)) as client:
        collection = create(client)
        acquire(client, collection["id"])
        done = wait_for(client, collection["id"], lambda c: c["report"].get("complete"))
        [row] = done["report"]["rows"]
        assert row["audio_mux"] == {"added": 1, "track": 1, "channels": 6}
        assert row["published"] and row["subtitle_published"]
        assert not Path(row["source"]).samefile(row["destination"])
        assert [
            (s["channels"], s["disposition"]["default"])
            for s in probe(row["destination"], {})["streams"]
            if s["codec_type"] == "audio"
        ] == [(6, 1)]


def test_restart_preview_apply_and_cancel(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        c = create(client, policy={"preview": True})
        cid = c["id"]
        acquire(client, cid)
        state = wait_for(client, cid, lambda c: c["progress"]["subtitled"] == 1)
        assert state["progress"]["published"] == 0
        p = client.post(f"/api/collections/{cid}/plans").json()
        assert p["files"] and not Path(p["files"][-1]["destination"]).exists()
    with TestClient(create_app(tmp_path)) as client:
        stale = client.post(
            f"/api/plans/{p['id']}/apply", json={"plan_version": "wrong"}
        )
        assert stale.status_code == 409
        result = client.post(
            f"/api/plans/{p['id']}/apply", json={"plan_version": p["plan_version"]}
        )
        assert result.status_code == 200, result.text
        final = wait_for(client, cid, lambda c: c["progress"]["published"] == 1)
        row = final["report"]["rows"][0]
        assert Path(row["source"]).samefile(row["destination"])
        client.post(f"/api/collections/{cid}/cancel")
        assert client.get(f"/api/collections/{cid}").json()["cancelled"]
        assert client.app.state.library.set_favorite(cid, True)["favorited_at"]
        assert Path(row["source"]).is_file() and Path(row["destination"]).is_file()


def test_isolated_settings_and_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "test-owner-password")
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        assert client.get("/api/settings").status_code == 401
        client.auth = ("admin", "test-owner-password")
        saved = client.put(
            "/api/settings",
            json={"tmdb_token": "test-secret", "default_provider": "tvdb"},
        )
        assert (
            saved.status_code == 200
            and saved.json()["configured"]["tmdb_token"]
            and "test-secret" not in saved.text
        )
        assert client.put("/api/settings", json={"default_provider": "tmdb"}).json()[
            "configured"
        ]["tmdb_token"]
        assert (
            client.put("/api/settings", json={"publish_mode": "invalid"}).status_code
            == 422
        )
        assert (
            client.put(
                "/api/settings", headers={"Origin": "https://outside.example"}, json={}
            ).status_code
            == 403
        )
    with TestClient(create_app(tmp_path, mode="live", start_worker=False)) as client:
        client.auth = ("admin", "test-owner-password")
        assert not client.get("/api/settings").json()["configured"]["tmdb_token"]
