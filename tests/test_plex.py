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
            "/api/settings", json={"plex_url": one, "plex_token": original["auth"]}
        ).is_success
        assert settled(client)["state"] == "ready"
        assert not client.post(
            "/api/settings/test", json={"service": "plex", "draft": {"plex_url": two}}
        ).json()["ok"]
        assert all(token is None for _, _, token in other["queries"])
        response = client.put("/api/settings", json={"plex_url": two})
        assert not response.json()["configured"]["plex_token"]
        assert settled(client)["state"] == "error"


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
