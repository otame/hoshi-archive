"""After publishing, Plex is asked to scan just the folders that changed."""

import json
import os
import threading
import time
import unicodedata
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import plex
from backend.app import create_app
from tests.test_plex import settled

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


def test_plex_on_another_machine_scans_the_folder_under_its_own_path():
    # Plex 在 Mac 上经 SMB 读 NAS：本机 /volume1/video/...，Plex 看到 /Volumes/video/...
    nas = {
        "tv_root": "/volume1/video/Anime",
        "movie_root": "/volume1/video/AnimeMovie",
        "tracking_root": "/volume1/video/Bangumi",
    }
    sections = [
        {**TV, "locations": ["/Volumes/video/Anime"]},
        {**TRACKING, "locations": ["/Volumes/video/Bangumi"]},
        {**MOVIES, "locations": ["/Volumes/video/AnimeMovie"]},
    ]
    folders = [
        "/volume1/video/Anime/星轨档案",
        "/volume1/video/Bangumi/海岬电台",
        "/volume1/video/AnimeMovie/剧场版",
    ]
    mounts = [("/Volumes/video", "/volume1/video")]
    assert plex.scan_targets(config(**nas), folders, sections, mounts) == [
        ("1", "/Volumes/video/Anime/星轨档案"),
        ("3", "/Volumes/video/Bangumi/海岬电台"),
        ("2", "/Volumes/video/AnimeMovie/剧场版"),
    ]
    # 对不出路径时照旧扫这一类的整个媒体库。
    assert plex.scan_targets(config(**nas), folders[:1], sections) == [("1", None), ("3", None)]


def test_mounts_come_from_files_both_sides_can_see(tmp_path):
    share = tmp_path / "video"
    anime, bangumi = share / "Anime", share / "Bangumi"
    episode = anime / "星轨档案 (2023)" / "S01" / "Hoshi - S01E01.mkv"
    # 追番目录里也有一个同名的文件：结尾更长的那条（带着 Anime）才算数。
    for path in (episode, bangumi / "星轨档案 (2023)" / "S01" / "Hoshi - S01E01.mkv"):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
    kana = share / "AnimeMovie" / "ほしぎろく (2025)" / "ほしぎろく げきじょうばん.mkv"
    kana.parent.mkdir(parents=True)
    kana.write_bytes(b"x")
    settings = config(
        tv_root=str(anime), tracking_root=str(bangumi), movie_root=str(share / "AnimeMovie")
    )

    def show(section, plex_file):
        return {"section_key": section, "season_ep_parts": {"1": {"1": [[plex_file, "bd", ""]]}}}

    works = [
        show("31", "/Volumes/video/Anime/星轨档案 (2023)/S01/Hoshi - S01E01.mkv"),
        show("31", "/Volumes/video/Anime/已经删掉 (2020)/S01/Gone - S01E01.mkv"),
        {
            "section_key": "28",
            "movie_parts": [
                [
                    unicodedata.normalize(
                        "NFD", "/Volumes/video/AnimeMovie/ほしぎろく (2025)/ほしぎろく げきじょうばん.mkv"
                    ),
                    "bd",
                    "",
                ]
            ],
        },
    ]
    assert plex.library_mounts(settings, works) == [("/Volumes/video", str(share))]
    # Plex 和本应用看到的路径一样时不需要对照。
    assert plex.library_mounts(settings, [show("31", str(episode))]) == []


def test_many_folders_in_one_section_become_one_full_scan(monkeypatch):
    monkeypatch.setattr(plex.scan, "_scan_max_paths", 2)
    folders = [f"/data/TV Shows/作品{n}" for n in range(3)]
    assert plex.scan_targets(config(), folders, [TV]) == [("1", None)]
    assert len(plex.scan_targets(config(), folders[:2], [TV])) == 2


def test_a_lookalike_prefix_is_not_the_library():
    targets = plex.scan_targets(config(), ["/data/TV Shows 2/星轨档案"], [TV])
    assert targets == [("1", None)]


@contextmanager
def plex_server(locations, listed=None):
    """``listed``：``{(媒体库, Plex 条目类型): [条目]}``，其余的列表都是空的。"""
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
                size = int(query.get("X-Plex-Container-Size", ["100"])[0])
                section = url.path.removeprefix("/library/sections/").split("/")[0]
                rows = (listed or {}).get((section, query.get("type", [""])[0]), [])
                page = rows[start : start + size]
                response = {
                    "size": len(page),
                    "offset": start,
                    "totalSize": len(rows),
                    "Metadata": page,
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
    monkeypatch.setattr(plex.scan, "_scan_debounce", 0)
    monkeypatch.setattr(plex.scan, "_scan_followups", (0,))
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


def test_plex_on_another_machine_is_asked_to_scan_only_the_work_folder(
    tmp_path, monkeypatch
):
    """Plex 报告 /Volumes/video/...：按它已有的文件对出路径，只扫刚入库的作品目录。"""
    monkeypatch.setattr(plex.scan, "_scan_debounce", 0)
    monkeypatch.setattr(plex.scan, "_scan_followups", ())
    data = tmp_path / "demo"  # 演示模式的媒体库目录都在这里
    old = data / "TV Shows" / "旧作品 (2020) {tmdb-900099}" / "S01" / "Old - S01E01.mkv"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    remote = "/Volumes/video/" + old.relative_to(data).as_posix()
    listed = {
        ("1", "2"): [
            {"ratingKey": "7", "title": "旧作品", "year": 2020, "Guid": [{"id": "tmdb://900099"}]}
        ],
        ("1", "4"): [
            {
                "ratingKey": "70101",
                "grandparentRatingKey": "7",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"Part": [{"exists": 1, "file": remote}]}],
            }
        ],
    }
    locations = {"tv": "/Volumes/video/TV Shows", "movie": "/Volumes/video/Movies"}
    with (
        plex_server(locations, listed) as (base, state),
        TestClient(create_app(tmp_path, "demo")) as client,
    ):
        tv_root = Path(client.get("/api/settings").json()["tv_root"]).resolve()
        assert tv_root == old.parents[2].resolve()
        assert client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).is_success
        assert settled(client)["counts"]["works"] == 1
        _, destination = publish_one_episode(client)
        work = destination.relative_to(tv_root).parts[0]
        wait(lambda: state["refreshes"])
        assert state["refreshes"] == [
            ("/library/sections/1/refresh", f"/Volumes/video/TV Shows/{work}")
        ]
        log = client.get("/api/activity").json()["items"]
        note = next(e for e in log if e["label"] == "通知 Plex 扫描")["detail"]
        assert "整个媒体库" not in note and work in note


def test_turning_the_setting_off_leaves_plex_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(plex.scan, "_scan_debounce", 0)
    monkeypatch.setattr(plex.scan, "_scan_followups", ())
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
    monkeypatch.setattr(plex.scan, "_scan_debounce", 0)
    monkeypatch.setattr(plex.scan, "_scan_followups", ())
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
