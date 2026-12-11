import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import media
from backend.app import create_app
from backend.catalog.common import db_at
from backend.media.subtitles import database as media_database
from backend.transfers.store import db as transfer_database


def test_simultaneous_first_connections_initialize_all_databases(tmp_path):
    stores = [
        (db_at, "years", 4),
        (media_database, "episode_mux", 5),
        (transfer_database, "searches", 8),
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


def acquire(client, cid, more=False):
    prefix = f"/api/collections/{cid}"
    search = client.post(prefix + "/searches", json={"sources": ["nyaa"]}).json()
    if more:
        search = client.post(
            "/api/searches/" + search["id"] + "/more", json={"source": "nyaa"}
        ).json()
    item = next(
        item
        for item in search["items"]
        if item["type"] == ("remux" if more else "bdrip")
    )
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
        assert create(c, "810001", "tvdb", keys=["S01E03"])["id"] == col["id"]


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


def test_supplement_only_adds_missing_episode(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        col = create(client, "900013", keys=[f"S01E{n:02}" for n in range(1, 14)])
        cid = col["id"]
        acquire(client, cid)
        first = wait_for(client, cid, lambda c: c["progress"]["published"] == 12)
        assert first["report"]["rows"][-1]["key"] == "S01E13"
        e12 = next(r for r in first["report"]["rows"] if r["key"] == "S01E12")
        identity = Path(e12["destination"]).stat().st_ino
        acquire(client, cid, more=True)
        last = wait_for(client, cid, lambda c: c["progress"]["published"] == 13)
        assert last["report"]["complete"]
        assert set(last["report"]["transfers"][0]["verified_keys"]) == {
            f"S01E{n:02}" for n in range(1, 13)
        }
        assert "S01E13" in last["report"]["transfers"][1]["verified_keys"]
        assert Path(e12["destination"]).stat().st_ino == identity
        assert len(list(Path(col["library_root"]).glob("*/S01/S01E* - *.mkv"))) == 13


def test_playable_episode_is_published_while_online_lookup_waits(tmp_path, monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    original = media.search_online

    def wait_for_provider(*args):
        entered.set()
        assert resume.wait(10)
        return original(*args)

    monkeypatch.setattr(media, "search_online", wait_for_provider)
    with TestClient(create_app(tmp_path)) as client:
        c = create(client, keys=["S01E01", "S01E11"])
        acquire(client, c["id"])
        try:
            assert entered.wait(10)
            interim = client.get("/api/collections/" + c["id"]).json()
            assert interim["progress"]["published"] == 2
            assert interim["report"]["subtitles_pending"] == ["S01E11"]
            assert all(Path(r["destination"]).is_file() for r in interim["report"]["rows"])
        finally:
            resume.set()
        wait_for(client, c["id"], lambda c: c["report"].get("complete"))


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
