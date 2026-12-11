"""After publishing, Plex is asked to scan just the folders that changed."""

import json
import os
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import plex
from backend.app import create_app

TV = {"key": "1", "type": "show", "title": "番剧", "locations": ["/data/TV Shows"]}
MOVIES = {"key": "2", "type": "movie", "title": "电影", "locations": ["/data/Movies"]}
TRACKING = {"key": "3", "type": "show", "title": "追番", "locations": ["D:\\Anime\\追番"]}


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in os.environ:
        if key.startswith("ANIMEBD_"):
            monkeypatch.delenv(key)


def config(**extra):
    return {
        "tv_root": "/data/TV Shows",
        "movie_root": "/data/Movies",
        "tracking_root": "",
        "plex_tracking_root": "",
        **extra,
    }


def test_a_folder_plex_sees_under_the_same_path_is_scanned_alone():
    targets = plex.scan_targets(
        config(),
        ["/data/TV Shows/星轨档案", "/data/TV Shows/星轨档案", "/data/Movies/剧场版"],
        [TV, MOVIES],
    )
    assert targets == [("1", "/data/TV Shows/星轨档案"), ("2", "/data/Movies/剧场版")]


def test_the_tracking_folder_is_translated_to_the_path_plex_sees():
    targets = plex.scan_targets(
        config(tracking_root="/data/追番", plex_tracking_root="D:\\Anime\\追番"),
        ["/data/追番/星轨档案"],
        [TV, TRACKING],
    )
    assert targets == [("3", "D:\\Anime\\追番\\星轨档案")]


def test_tracked_shows_in_the_tv_library_use_the_plex_tracking_folder_too():
    targets = plex.scan_targets(
        config(plex_tracking_root="/media/tv"),
        ["/data/TV Shows/星轨档案"],
        [{**TV, "locations": ["/media/tv"]}],
    )
    assert targets == [("1", "/media/tv/星轨档案")]


def test_a_path_plex_cannot_see_scans_every_section_of_that_kind():
    other_tv = {**TV, "key": "4", "locations": ["/elsewhere"]}
    targets = plex.scan_targets(
        config(),
        ["/srv/media/TV Shows/星轨档案", "/data/TV Shows/另一部"],
        [{**TV, "locations": ["/mnt/tv"]}, other_tv, MOVIES],
    )
    # Never a movie section for an episode; no partial scan beside a full one.
    assert targets == [("1", None), ("4", None)]


def test_many_folders_in_one_section_become_one_full_scan(monkeypatch):
    monkeypatch.setattr(plex, "_scan_max_paths", 2)
    folders = [f"/data/TV Shows/作品{n}" for n in range(3)]
    assert plex.scan_targets(config(), folders, [TV]) == [("1", None)]
    assert len(plex.scan_targets(config(), folders[:2], [TV])) == 2


def test_a_lookalike_prefix_is_not_the_library():
    targets = plex.scan_targets(config(), ["/data/TV Shows 2/星轨档案"], [TV])
    assert targets == [("1", None)]


@contextmanager
def plex_server(locations):
    state = {"auth": "scan-token", "refresh_status": 200, "refreshes": [], "order": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if self.headers.get("X-Plex-Token") != state["auth"]:
                self.send_error(401)
                return
            if url.path.endswith("/refresh"):
                state["refreshes"].append((url.path, query.get("path", [None])[0]))
                state["order"].append("refresh")
                self.send_response(state["refresh_status"])
                self.end_headers()
                return
            if url.path == "/library/sections":
                response = {
                    "size": 2,
                    "Directory": [
                        {
                            "key": "1",
                            "type": "show",
                            "title": "番剧",
                            "Location": [{"path": locations["tv"]}],
                        },
                        {
                            "key": "2",
                            "type": "movie",
                            "title": "电影",
                            "Location": [{"path": locations["movie"]}],
                        },
                    ],
                }
            else:
                state["order"].append("read")
                start = int(query.get("X-Plex-Container-Start", ["0"])[0])
                response = {"size": 0, "offset": start, "totalSize": 0, "Metadata": []}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"MediaContainer": response}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_scan_reports_a_token_without_rights_instead_of_failing_quietly():
    with plex_server({"tv": "/data/TV Shows", "movie": "/data/Movies"}) as (base, state):
        settings = {**config(), "plex_url": base, "plex_token": state["auth"]}
        ok, note = plex.scan_folders(settings, ["/data/TV Shows/星轨档案"])
        assert ok and "星轨档案" in note
        assert state["refreshes"] == [("/library/sections/1/refresh", "/data/TV Shows/星轨档案")]
        state["refresh_status"] = 403
        ok, note = plex.scan_folders(settings, ["/data/TV Shows/星轨档案"])
        assert not ok and "管理员" in note


def wait(predicate, timeout=25):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.1)


def publish_one_episode(client):
    order = seed_order(
        client.app.state.library,
        {
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": ["S01E01"],
        },
    )
    cid = order["id"]
    found = client.post(f"/api/collections/{cid}/searches", json={}).json()
    hit = next(i for i in found["items"] if i["type"] == "bdrip")
    assert client.post(
        f"/api/collections/{cid}/transfers",
        json={"release_id": hit["id"], "idempotency_key": "scan-" + hit["id"]},
    ).is_success

    def published():
        item = client.get(f"/api/collections/{cid}").json()
        return item["progress"]["published"] == 1 and item

    wait(published)
    return cid, Path(published()["report"]["rows"][0]["destination"])


def test_publishing_asks_plex_to_scan_the_work_folder_then_reads_it_again(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(plex, "_scan_debounce", 0)
    monkeypatch.setattr(plex, "_scan_followups", (0,))
    locations = {}
    with (
        plex_server(locations) as (base, state),
        TestClient(create_app(tmp_path, "demo")) as client,
    ):
        saved = client.get("/api/settings").json()
        tv_root = Path(saved["tv_root"]).resolve()
        locations.update(tv=str(tv_root), movie=str(Path(saved["movie_root"]).resolve()))
        assert client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).is_success
        _, destination = publish_one_episode(client)
        work_folder = tv_root / destination.relative_to(tv_root).parts[0]
        wait(lambda: state["refreshes"])
        assert state["refreshes"] == [("/library/sections/1/refresh", str(work_folder))]
        # The library is read again after the scan, so the episode can turn ready.
        wait(lambda: "read" in state["order"][state["order"].index("refresh") :])
        log = client.get("/api/activity").json()["items"]
        scans = [e for e in log if e["label"] == "通知 Plex 扫描"]
        assert scans and scans[0]["category"] == "library" and not scans[0]["attention"]


def test_turning_the_setting_off_leaves_plex_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(plex, "_scan_debounce", 0)
    monkeypatch.setattr(plex, "_scan_followups", ())
    locations = {}
    with (
        plex_server(locations) as (base, state),
        TestClient(create_app(tmp_path, "demo")) as client,
    ):
        locations.update(tv=client.get("/api/settings").json()["tv_root"], movie="/m")
        assert client.put(
            "/api/settings",
            json={"plex_url": base, "plex_token": state["auth"], "plex_scan": False},
        ).is_success
        publish_one_episode(client)
        time.sleep(0.5)
        assert state["refreshes"] == []


def test_a_pass_that_finds_every_file_in_place_leaves_plex_alone(tmp_path, monkeypatch):
    # Each pass applies the plan again. Files already in place are no reason to scan:
    # a downloading season is checked every few seconds, and each scan is followed by
    # a full read of the Plex library.
    monkeypatch.setattr(plex, "_scan_debounce", 0)
    monkeypatch.setattr(plex, "_scan_followups", ())
    locations = {}
    with (
        plex_server(locations) as (base, state),
        TestClient(create_app(tmp_path, "demo")) as client,
    ):
        saved = client.get("/api/settings").json()
        locations.update(
            tv=str(Path(saved["tv_root"]).resolve()),
            movie=str(Path(saved["movie_root"]).resolve()),
        )
        assert client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).is_success
        cid, _ = publish_one_episode(client)
        wait(lambda: state["refreshes"])
        library = client.app.state.library
        passes = []
        ask = library._ask_plex_to_scan

        def spy(c, config, plan, result):
            passes.append(result)
            return ask(c, config, plan, result)

        monkeypatch.setattr(library, "_ask_plex_to_scan", spy)
        library.wake(cid)
        wait(lambda: passes)
        time.sleep(0.5)
        assert passes[0]["published"] and not passes[0]["written"]
        assert len(state["refreshes"]) == 1
