import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from backend import plex
from backend.app import create_app
from backend.catalog.common import db_at
from backend.catalog.plex_matches import annotate

pytestmark = pytest.mark.integration


def episode(n, season=1, present=True):
    return {
        "ratingKey": f"{season}{n}",
        "grandparentRatingKey": "1",
        "parentIndex": season,
        "index": n,
        "Media": [{"Part": [{"exists": int(present)}]}],
    }


@contextmanager
def plex_server():
    state = {
        "auth": "test-plex-token",
        "status": 200,
        "queries": [],
        "episodes": [episode(7), episode(8), episode(1, 2), episode(3, present=False)],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            state["queries"].append((url.path, query, self.headers.get("X-Plex-Token")))
            if self.headers.get("X-Plex-Token") != state["auth"]:
                self.send_error(401)
                return
            if state["status"] != 200:
                self.send_error(state["status"])
                return
            if url.path == "/library/sections":
                response = {
                    "size": 3,
                    "Directory": [
                        {"key": "1", "type": "show"},
                        {"key": "2", "type": "movie"},
                        {"key": "3", "type": "artist"},
                    ],
                }
            else:
                kind = query.get("type", [""])[0]
                library = {
                    ("/library/sections/1/all", "2"): [
                        {
                            "ratingKey": "1",
                            "title": "Plex 中的别名",
                            "year": 1980,
                            "Guid": [{"id": "tmdb://900001"}],
                        }
                    ],
                    ("/library/sections/1/all", "4"): state["episodes"],
                    ("/library/sections/2/all", "1"): [
                        {
                            "ratingKey": "11",
                            "title": "电影别名",
                            "guid": "com.plexapp.agents.themoviedb://900002?lang=en",
                            "Media": [{"Part": [{"id": 1}]}],
                        }
                    ],
                }
                if (url.path, kind) not in library:
                    self.send_error(404)
                    return
                rows = library[(url.path, kind)]
                start = int(query["X-Plex-Container-Start"][0])
                size = int(query["X-Plex-Container-Size"][0])
                selected = rows[start : start + size]
                response = {
                    "size": len(selected),
                    "offset": start,
                    "totalSize": len(rows),
                    "Metadata": selected,
                }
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


def settled(client):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = client.get("/api/plex/status").json()
        if not status.get("syncing"):
            return status
        time.sleep(0.01)
    pytest.fail("Plex sync did not finish")


@pytest.mark.parametrize("old_fails", [False, True])
@pytest.mark.parametrize("scan_pending", [False, True])
def test_superseded_sync_reads_the_latest_config_without_another_poll(
    tmp_path, monkeypatch, old_fails, scan_pending
):
    old = {"plex_url": "http://plex.invalid", "tv_root": "/old"}
    latest = {**old, "tv_root": "/latest"}
    started = threading.Event()
    resume = threading.Event()
    finished = threading.Event()
    reads = []
    events = []

    def read(config, **kwargs):
        reads.append(config["tv_root"])
        if len(reads) == 1:
            started.set()
            assert resume.wait(5)
            if old_fails:
                raise plex.PlexError("old configuration")
        return [{"root": config["tv_root"]}], {"works": 1, "episodes": 0, "sections": 1}, [], {}

    def activity(kind, note):
        events.append(kind)
        finished.set()

    monkeypatch.setattr(plex.sync, "_read_library_full", read)
    monkeypatch.setattr(plex.sync, "_machine", lambda config: "")
    monkeypatch.setattr(plex.sync, "_apply_group_orders", lambda *args: None)
    plex.snapshot(tmp_path, old, activity=activity)
    try:
        assert started.wait(5)
        if scan_pending:
            plex.sync.request_sync(tmp_path, old)
        plex.snapshot(tmp_path, {**old, "tv_root": "/intermediate"}, force=True)
        plex.snapshot(tmp_path, latest, force=True, activity=activity)
        plex.snapshot(tmp_path, latest)
        if scan_pending:
            # A delayed scan can still carry the settings from before the change.
            plex.scan.known_mounts(tmp_path, old)
            plex.sync.request_sync(tmp_path, old)
    finally:
        resume.set()

    # Polling snapshot() here would itself trigger the missing read.
    assert finished.wait(5)
    assert events == ["plex_sync"]
    assert reads == ["/old", "/latest"]
    status, works = plex.snapshot(tmp_path, latest, with_works=True)
    assert status["state"] == "ready" and not status["syncing"]
    assert works == [{"root": "/latest"}]


@pytest.mark.parametrize("fails", [False, True])
def test_scan_requests_coalesce_and_respect_sync_error_backoff(tmp_path, monkeypatch, fails):
    config = {"plex_url": "http://plex.invalid"}
    finished = threading.Event()
    reads = []
    events = []

    def read(current, **kwargs):
        reads.append(current)
        if len(reads) == 1:
            for _ in range(3):
                plex.sync.request_sync(tmp_path, config)
        if fails:
            raise plex.PlexError("unavailable")
        return [], {"works": 0, "episodes": 0, "sections": 0}, [], {}

    def activity(kind, note):
        events.append(kind)
        if fails or len(events) == 2:
            finished.set()

    monkeypatch.setattr(plex.sync, "_read_library_full", read)
    monkeypatch.setattr(plex.sync, "_machine", lambda config: "")
    monkeypatch.setattr(plex.sync, "_apply_group_orders", lambda *args: None)
    plex.sync.request_sync(tmp_path, config, activity)
    assert finished.wait(5)
    assert events == (["plex_error"] if fails else ["plex_sync", "plex_sync"])
    assert len(reads) == len(events)
    status, _ = plex.snapshot(tmp_path, config)
    assert not status["syncing"]
    assert status["state"] == ("error" if fails else "ready")


def test_server_index_matches_series_ids_season_ranges_movies_and_filters_before_paging(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(plex.client, "_batch", 1)
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        patch = {"plex_url": base, "plex_token": state["auth"]}
        assert client.post(
            "/api/settings/test", json={"service": "plex", "draft": patch}
        ).json()["ok"]
        assert client.get("/api/plex/status").json()["state"] == "unconfigured"
        saved = client.put("/api/settings", json=patch)
        assert (
            saved.json()["configured"]["plex_token"] and state["auth"] not in saved.text
        )
        status = settled(client)
        assert status["counts"] == {"sections": 2, "works": 2, "episodes": 3}
        assert all(
            token == state["auth"] and "X-Plex-Token" not in query
            for _, query, token in state["queries"]
        )
        assert any(
            query.get("X-Plex-Container-Start") == ["3"]
            for _, query, _ in state["queries"]
        )

        def wall(**params):
            return client.get(
                "/api/discovery", params={"year": 2023, "sort": "date_asc", **params}
            ).json()

        checked = wall(downloaded="yes", limit=1)
        assert checked["total"] == 2 and checked["total_pages"] == 2
        assert checked["items"][0]["subject_id"] == 3301
        second = wall(downloaded="yes", limit=1, page=2)
        assert [(c["subject_id"], c["plex_count"]) for c in second["items"]] == [
            (3304, 2)
        ]
        assert [c["subject_id"] for c in wall(downloaded="no")["items"]] == [3303]
        movies = wall(year=2025, types="Movie", downloaded="yes")
        assert [c["subject_id"] for c in movies["items"]] == [3202]
        # An incremental removal is reflected on the next completed read.
        state["episodes"] = [episode(1, 2)]
        client.post("/api/plex/sync")
        assert settled(client)["state"] == "ready"
        assert wall(downloaded="yes")["total"] == 0
        state["status"] = 403
        client.post("/api/plex/sync")
        assert settled(client)["state"] == "error"
        assert wall(downloaded="no")["items"] == []
        assert all("plex_downloaded" not in c for c in wall()["items"])


def test_plex_only_inherits_the_source_from_the_matching_season_folder():
    def from_folder(n, season, folder):
        row = episode(n, season)
        row["Media"] = [{"Part": [{"file": f"/tv/{folder} [BDRip]/{n}.mp4"}], "audioCodec": "aac"}]
        return row

    with plex_server() as (base, state):
        state["episodes"] = [
            from_folder(1, 2, "Show 第二季"),
            from_folder(2, 2, "Show S12"),
            from_folder(1, 0, "Show Specials"),
        ]
        works, _ = plex.read_library({"plex_url": base, "plex_token": state["auth"], "tv_root": "/tv"})
    show = next(work for work in works if work["kind"] == "tv")
    assert show["season_tiers"] == {"2": {"1": "bd", "2": "web"}, "0": {"1": "bd"}}


def test_unconfigured_bad_url_and_changed_server_do_not_reuse_the_secret(tmp_path):
    with (
        plex_server() as (one, original),
        plex_server() as (two, other),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        wall = client.get("/api/discovery?year=2023&downloaded=no").json()
        assert not wall["items"] and wall["plex"]["state"] == "unconfigured"
        assert (
            client.put(
                "/api/settings", json={"plex_url": one + "?X-Plex-Token=bad"}
            ).status_code
            == 422
        )
        assert client.put(
            "/api/settings",
            json={"plex_url": one, "plex_token": original["auth"], "plex_section_tiers": {"1": "bd"},
                  "plex_tracking_root": "/plex/tv"},
        ).is_success
        assert client.app.state.config()["plex_section_tiers"] == {"1": "bd"}
        assert settled(client)["state"] == "ready"
        assert not client.post(
            "/api/settings/test", json={"service": "plex", "draft": {"plex_url": two}}
        ).json()["ok"]
        assert all(token is None for _, _, token in other["queries"])
        response = client.put("/api/settings", json={"plex_url": two, "plex_section_tiers": {"2": "web"}})
        assert not response.json()["configured"]["plex_token"]
        assert client.app.state.config()["plex_section_tiers"] == {}
        assert client.app.state.config()["plex_tracking_root"] == ""
        assert settled(client)["state"] == "error"
        # 显式指定的新凭据和路径跟随新地址保存。
        original["auth"] = "tok2"
        assert client.put(
            "/api/settings", json={"plex_url": one, "plex_token": " tok2 ", "plex_tracking_root": "/p/t"},
        ).is_success
        assert client.app.state.config()["plex_token"] == "tok2"
        assert client.app.state.config()["plex_tracking_root"] == "/p/t"
        assert settled(client)["state"] == "ready"


def test_locked_dvd_scope_uses_episode_guid_even_if_plex_uses_aired_numbers(tmp_path):
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        state["episodes"] = [{**episode(7), "Guid": [{"id": "tvdb://155"}]}]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"
        with db_at(tmp_path / "demo") as db:
            for sid, epid in ((3303, "155"), (3304, "156")):
                db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "demo",
                        sid,
                        "tvdb",
                        "dvd",
                        "tv",
                        "810001",
                        '["S01E01"]',
                        "confirm",
                        '{"external_ids":{"tmdb":"900001"}}',
                        json.dumps([["S01E01", epid, "2023-04-01"]]),
                    ),
                )
        page = client.get("/api/discovery?year=2023&downloaded=yes").json()
        assert {c["subject_id"] for c in page["items"]} == {3301, 3303}


def test_title_fallback_requires_unique_work_type_year_and_local_first_season(
    tmp_path, monkeypatch
):
    card = {
        "subject_id": 99881,
        "title": "同名片",
        "original_title": "原名",
        "date": "2024-04-01",
        "type": "TV",
    }
    work = {
        "ids": [],
        "kind": "tv",
        "titles": ["原名"],
        "year": "2024",
        "seasons": {"1": [1, 2]},
    }

    def matched(works):
        monkeypatch.setattr(
            plex, "snapshot", lambda *a, **kw: ({"state": "ready"}, works)
        )
        return annotate(tmp_path, {"mode": "demo"}, [card])[1][0]["plex_count"]

    assert matched([work]) == 2
    assert matched([work, dict(work)]) == 0
    assert (
        matched(
            [
                {**work, "year": "2000"},
                {**work, "kind": "movie"},
                {**work, "seasons": {"2": [1]}},
            ]
        )
        == 0
    )
