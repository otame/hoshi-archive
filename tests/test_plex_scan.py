"""After publishing, Plex is asked to scan just the folders that changed."""

import os
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend import plex
from backend.app import create_app
from tests.http_fixtures import serve_http
from tests.plex_fixtures import PlexHandler, settled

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
        # A lookalike prefix is outside the library and forces a full scan.
        ["/data/TV Shows 2/星轨档案", "/data/TV Shows/另一部"],
        [TV, other_tv, MOVIES],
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
    # 挂载点以下，目录和文件都要用磁盘上的实际写法。
    assert plex.local_file(unicodedata.normalize("NFD", str(kana))) == kana
    assert plex.library_mounts(settings, works) == [("/Volumes/video", str(share))]
    # Plex 和本应用看到的路径一样时不需要对照。
    assert plex.library_mounts(settings, [show("31", str(episode))]) == []


def test_many_folders_in_one_section_become_one_full_scan(monkeypatch):
    monkeypatch.setattr(plex.scan, "_scan_max_paths", 2)
    folders = [f"/data/TV Shows/作品{n}" for n in range(3)]
    assert plex.scan_targets(config(), folders, [TV]) == [("1", None)]
    assert len(plex.scan_targets(config(), folders[:2], [TV])) == 2


@contextmanager
def plex_server(locations, listed=None):
    """``listed``：``{(媒体库, Plex 条目类型): [条目]}``，其余的列表都是空的。"""
    state = {"auth": "scan-token", "refresh_status": 200, "refreshes": [], "order": [], "paths": []}

    class Handler(PlexHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if self.headers.get("X-Plex-Token") != state["auth"]:
                self.send_error(401)
                return
            state["paths"].append(url.path)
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
                section = url.path.removeprefix("/library/sections/").split("/")[0]
                rows = (listed or {}).get((section, query.get("type", [""])[0]), [])
                return self.send_page(rows, query, default_size=100)
            self.send_container(response)

    with serve_http(Handler) as base:
        yield base, state


@pytest.mark.integration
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
    while not (result := predicate()):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return result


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

    return cid, Path(wait(published)["report"]["rows"][0]["destination"])


@pytest.mark.integration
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
        cid, destination = publish_one_episode(client)
        work_folder = tv_root / destination.relative_to(tv_root).parts[0]
        wait(lambda: state["refreshes"])
        assert state["refreshes"] == [("/library/sections/1/refresh", str(work_folder))]
        # The library is read again after the scan, so the episode can turn ready.
        wait(lambda: "read" in state["order"][state["order"].index("refresh") :])
        log = client.get("/api/activity").json()["items"]
        scans = [e for e in log if e["label"] == "通知 Plex 扫描"]
        assert scans and scans[0]["category"] == "library" and not scans[0]["attention"]

        # Applying the same plan again publishes no new files and needs no second scan.
        library = client.app.state.library
        passes, requested, asked = [], [], threading.Event()
        ask, request_scan = library._ask_plex_to_scan, plex.request_scan

        def spy(c, config, plan, result):
            passes.append(result)
            try:
                return ask(c, config, plan, result)
            finally:
                asked.set()

        def requesting(*args, **kwargs):
            requested.append(args)
            return request_scan(*args, **kwargs)

        monkeypatch.setattr(library, "_ask_plex_to_scan", spy)
        monkeypatch.setattr(plex, "request_scan", requesting)
        library.wake(cid)
        # 等这一轮把「要不要请 Plex 扫描」走完再看：它没有提出请求，之后也就不会有扫描。
        assert asked.wait(25)
        assert passes[0]["published"] and not passes[0]["written"]
        assert requested == []
        assert len(state["refreshes"]) == 1


@pytest.mark.integration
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


@pytest.mark.integration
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
        library, asked = client.app.state.library, threading.Event()
        ask = library._ask_plex_to_scan

        def spy(*args):
            try:
                return ask(*args)
            finally:
                asked.set()

        monkeypatch.setattr(library, "_ask_plex_to_scan", spy)
        publish_one_episode(client)
        # 入库那一轮已经走到「请 Plex 扫描」这一步并且放弃了：没有排着的扫描，之后也不会有。
        assert asked.wait(25)
        assert not [key for key in plex.scan._scan_coordinators if key[0] == str(library.folder)]
        assert state["refreshes"] == []


def test_burst_scan_requests_coalesce_followup_syncs(tmp_path, monkeypatch):
    """连续入库多次触发 request_scan 时合并为唯一一组跟进同步，不叠开多线程风暴。"""
    from backend.clock import ManualClock

    # 防抖和跟进同步按假时钟走：拨到哪一刻、该发生什么都由用例决定，机器再忙结果也一样。
    # 从整数秒起步、按整数秒拨，到期时刻不会差在浮点尾数上。
    clock = ManualClock(monotonic_start=float(int(time.monotonic())))
    monkeypatch.setattr(plex.scan, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(plex.scan, "_scan_debounce", 5.0)
    monkeypatch.setattr(plex.scan, "_scan_followups", (30.0, 150.0))
    scans, syncs = [], []
    cfg = {**config(), "plex_url": "http://burst.test:32400", "plex_token": "tok"}
    # 前面的用例入库后，后台线程可能到这时才扫描；只记这条用例自己发起的。
    monkeypatch.setattr(plex.scan, "known_mounts", lambda root, cfg: [])

    def scan(used, folders, mounts=()):
        if used["plex_url"] == cfg["plex_url"]:
            scans.append(tuple(folders))
        return True, "ok", {key for key, _ in plex.scan_targets(used, folders, [TV, MOVIES])}

    def sync(root, used, act=None, *, sections=None):
        if root == tmp_path:
            syncs.append(sections)

    monkeypatch.setattr(plex.scan, "_scan_folders_detail", scan)
    monkeypatch.setattr(plex.scan, "request_sync", sync)

    def later(seconds):
        """拨快时钟并叫醒协调线程，等它把到期的事做完、重新睡下或收工。"""
        # 线程在这把锁里算还要等多久、清掉信号；拨钟和叫醒也在锁里，它不会按旧时刻睡过去。
        with plex.scan._scan_lock:
            clock.advance(seconds)
            coordinator.event.set()
        wait(lambda: not coordinator.event.is_set() or not coordinator.running)

    first, second = ("/data/TV Shows/ShowA",), ("/data/Movies/FilmB",)
    plex.request_scan(tmp_path, cfg, list(first))
    coordinator = next(
        c for key, c in plex.scan._scan_coordinators.items() if key[0] == str(tmp_path)
    )
    later(4)
    assert scans == []  # 防抖 5 秒还没到。
    later(1)
    assert scans == [first]
    # 第一次扫描完成后，在跟进同步尚未到期前再次入库，两次扫描共用一组跟进。
    later(10)
    assert syncs == []
    plex.request_scan(tmp_path, cfg, list(second))
    later(4)
    assert scans == [first]  # 第二次入库也要等满防抖。
    later(1)
    assert scans == [first, second] and syncs == []
    # 第一次跟进仍按第一次扫描的时刻算（扫描后第 30 秒），一次读回两个媒体库。
    later(14)
    assert syncs == []
    later(1)
    assert syncs == [{"1", "2"}]
    # 第二次跟进按最近一次扫描的时刻算：第一次跟进本该到期的时刻再过 150 秒。
    later(164)
    assert len(syncs) == 1
    later(1)
    assert len(syncs) == 2
    # 两次跟进都做完，协调线程收工；再过多久也不会多出一次。
    later(3600)
    assert not coordinator.running
    assert scans == [first, second]
    assert syncs == [{"1", "2"}, {"1", "2"}]


@pytest.mark.integration
def test_section_scoped_sync_reads_only_scanned_section_and_preserves_others(tmp_path, monkeypatch):
    """扫描跟进同步仅拉取被扫描的媒体库并保留其余媒体库的作品和计数。"""
    listed = {
        ("1", "2"): [
            {"ratingKey": "10", "title": "旧剧", "year": 2024, "Guid": [{"id": "tmdb://101"}]}
        ],
        ("1", "4"): [
            {
                "ratingKey": "1001",
                "grandparentRatingKey": "10",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"Part": [{"exists": 1, "file": "/data/TV/Show/S01E01.mkv"}]}],
            }
        ],
        ("2", "1"): [
            {
                "ratingKey": "20",
                "title": "旧电影",
                "year": 2023,
                "Guid": [{"id": "tmdb://202"}],
                "Media": [{"Part": [{"exists": 1, "file": "/data/Movies/Film.mkv"}]}],
            }
        ],
    }
    with plex_server({"tv": "/data/TV", "movie": "/data/Movies"}, listed) as (base, state):
        now = time.time()
        monkeypatch.setattr(plex.sync, "time", SimpleNamespace(time=lambda: now))
        cfg = {**config(), "plex_url": base, "plex_token": state["auth"]}
        plex.sync.snapshot(tmp_path, cfg, force=True)
        wait(
            lambda: (s := plex.sync.snapshot(tmp_path, cfg, cached_only=True)[0])["state"] == "ready"
            and not s["syncing"]
        )
        status, works = plex.sync.snapshot(tmp_path, cfg, with_works=True, cached_only=True)
        assert status["counts"] == {"sections": 2, "works": 2, "episodes": 1}
        before_updated = status["updated"]
        before_paths = len(state["paths"])

        # 给电影库新增一部片，仅同步 section "2"；剧集库（section "1"）不应被重读且原作品保留。
        listed[("2", "1")].append(
            {
                "ratingKey": "21",
                "title": "新电影",
                "year": 2025,
                "Guid": [{"id": "tmdb://203"}],
                "Media": [{"Part": [{"exists": 1, "file": "/data/Movies/NewFilm.mkv"}]}],
            }
        )
        now += 600
        plex.sync.request_sync(tmp_path, cfg, sections={"2"})
        wait(
            lambda: (s := plex.sync.snapshot(tmp_path, cfg, cached_only=True)[0])["updated"]
            > before_updated
            and not s["syncing"]
        )
        after_status, after_works = plex.sync.snapshot(
            tmp_path, cfg, with_works=True, cached_only=True
        )
        assert after_status["counts"] == {"sections": 2, "works": 3, "episodes": 1}
        assert {w["ids"][0] for w in after_works} == {"tmdb:101", "tmdb:202", "tmdb:203"}
        # 局部同步仅读电影库（section "2"），绝不重读剧集库（section "1"）。
        new_paths = state["paths"][before_paths:]
        assert any(p.startswith("/library/sections/2/") for p in new_paths)
        assert not any(p.startswith("/library/sections/1/") for p in new_paths)

        # 局部读取不延后全库的 15 分钟刷新期限。
        listed[("1", "4")].clear()
        now += 301
        assert plex.snapshot(tmp_path, cfg)[0]["syncing"]
        wait(lambda: not plex.snapshot(tmp_path, cfg, cached_only=True)[0]["syncing"])
        assert plex.snapshot(tmp_path, cfg, cached_only=True)[0]["counts"]["episodes"] == 0
