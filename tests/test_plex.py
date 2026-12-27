import json
import threading
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from api_shapes import documented_get
from fastapi.testclient import TestClient

from backend import plex
from backend.app import create_app
from backend.catalog.common import db_at
from backend.catalog.plex_matches import annotate
from backend.schemas import responses as rs
from tests.http_fixtures import serve_http
from tests.plex_fixtures import PlexHandler, settled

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

    class Handler(PlexHandler):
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
                return self.send_page(rows, query)
            self.send_container(response)

    with serve_http(Handler) as base:
        yield base, state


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
        assert documented_get(client, "/api/plex/status", rs.PlexStatus)["state"] == "unconfigured"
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
            plex, "snapshot", lambda *a, **kw: ({"state": "ready", "message": ""}, works)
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


def test_standalone_short_series_shares_coverage_without_deduping_same_day_sibling(
    tmp_path, monkeypatch
):
    """同名独立短剧与主系列特别篇映射并列展示并共享覆盖，缺 1 集只报 1 集待核，同日其他短片不自动去重。"""
    from backend.catalog import matching, metadata
    from backend.catalog.common import compact, db_at

    root = tmp_path / "state"
    cfg = {"mode": "live", "data_dir": root, "plex_url": "http://plex.local", "plex_token": "tok"}
    short_card = {
        "subject_id": 926644,
        "title": "勇者短剧 迷你篇",
        "original_title": "Hero Mini Shorts",
        "date": "2021-04-09",
        "type": "TV",
        "episode_count": 12,
        "aliases": [],
    }
    sibling_short = {
        "subject_id": 926645,
        "title": "勇者短剧 另一支特典",
        "original_title": "Hero Another Omake",
        "date": "2021-04-09",
        "type": "TV",
        "episode_count": 1,
        "aliases": [],
    }
    with db_at(root) as con:
        con.execute(
            "INSERT OR REPLACE INTO community VALUES(?,?)",
            (
                short_card["subject_id"],
                compact({"targets": [{"type": "tv", "id": 71493, "season": 0, "episode": 8, "episodeEnd": 19}]}),
            ),
        )
        con.execute(
            "INSERT OR REPLACE INTO community VALUES(?,?)",
            (
                sibling_short["subject_id"],
                compact({"targets": [{"type": "tv", "id": 71493, "season": 0, "episode": 20, "episodeEnd": 20}]}),
            ),
        )

    def make_standalone(eps):
        return {
            "kind": "tv",
            "section_key": "1",
            "section_title": "Anime",
            "section_locations": ["/media/tv"],
            "ids": ["tmdb:117786"],
            "titles": ["勇者短剧 迷你篇", "Hero Mini Shorts"],
            "year": "2021",
            "seasons": {"1": eps},
            "episode_ids": {},
            "rating_key": "900",
            "season_ep_parts": {
                "1": {str(e): [[f"/media/tv/Hero Mini/S01/Mini - S01E{e:02d}.mkv", "bd", "filename_bd"]] for e in eps}
            },
            "season_ep_meta": {
                "1": {str(e): {"title": f"小剧场第{e}话", "date": f"2021-04-{e:02d}"} for e in eps}
            },
        }

    all_12 = [make_standalone(list(range(1, 13)))]
    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 10.0}, all_12))
    _, marked = annotate(root, cfg, [short_card, sibling_short])
    by_sid = {c["subject_id"]: c for c in marked}
    assert by_sid[926644]["plex_downloaded"] is True
    assert by_sid[926644]["plex_count"] == 12
    assert by_sid[926644]["_cross_entry"]["missing_count"] == 0
    # 同日同系列的其他短片绝不自动去重。
    assert by_sid[926645]["plex_downloaded"] is False
    assert by_sid[926645]["plex_count"] == 0

    # 匹配页并列列出主系列特别篇与独立短剧（保留原归类，展示文件与标题日期相符集数）。
    monkeypatch.setattr(matching.discovery, "subject", lambda *a, **kw: short_card)
    monkeypatch.setattr(
        metadata,
        "get_work",
        lambda _cfg, prov, kind, sid: {
            "provider": prov,
            "kind": kind,
            "source_id": str(sid),
            "title": "勇者主系列" if str(sid) == "71493" else "勇者短剧 迷你篇",
            "original_title": "Hero Main" if str(sid) == "71493" else "Hero Mini Shorts",
            "year": "2014" if str(sid) == "71493" else "2021",
            "date": "2014-10-16" if str(sid) == "71493" else "2021-04-09",
            "orders": ["aired"],
        },
    )
    monkeypatch.setattr(
        metadata,
        "get_episodes",
        lambda _cfg, prov, kind, sid, order: (
            [
                {"key": f"S00E{7 + i:02d}", "season": 0, "episode": 7 + i, "title": f"小剧场第{i}话", "date": f"2021-04-{i:02d}", "provider_episode_id": f"m-{i}"}
                for i in range(1, 13)
            ]
            if str(sid) == "71493"
            else [
                {"key": f"S01E{i:02d}", "season": 1, "episode": i, "title": f"小剧场第{i}话", "date": f"2021-04-{i:02d}", "provider_episode_id": f"s-{i}"}
                for i in range(1, 13)
            ]
        ),
    )
    listed = matching.choices(root, cfg, short_card["subject_id"], "tmdb", "aired")
    work_ids = [item["work"]["source_id"] for item in listed["items"]]
    assert "71493" in work_ids and "117786" in work_ids
    standalone_item = next(i for i in listed["items"] if i["work"]["source_id"] == "117786")
    assert standalone_item["cross_entry"]["existing_count"] == 12
    assert standalone_item["cross_entry"]["title_date_matched"] == 12

    # 移去其中 1 个测试文件后只报 1 集待核。
    only_11 = [make_standalone([e for e in range(1, 13) if e != 5])]
    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 20.0}, only_11))
    _, marked_11 = annotate(root, cfg, [short_card])
    assert marked_11[0]["plex_count"] == 11
    assert marked_11[0]["_cross_entry"]["missing_count"] == 1
    assert marked_11[0]["_cross_entry"]["missing_episodes"] == ["S01E05"]


def test_renumbered_episode_id_prevents_old_slot_overwrite_and_silent_rename(
    tmp_path, monkeypatch
):
    """单集由 E02 改为 E04 且 E02 分配给新内容时，原有文件只计一次于 E04、现行 E02 单独核查且禁止按旧号覆盖或静默改名。"""
    from backend.catalog import matching, metadata
    from backend.catalog.common import compact, db_at
    from backend.catalog.plex_matches import _credential_hash
    from backend.media.workflow import build_plan

    root = tmp_path / "state"
    cfg = {"mode": "live", "data_dir": root, "plex_url": "http://plex.local", "plex_token": "tok"}
    episodes = [
        {"key": "S00E02", "season": 0, "episode": 2, "title": "新特别篇", "date": "2023-10-01", "provider_episode_id": "8157020"},
        {"key": "S00E04", "season": 0, "episode": 4, "title": "旧番外篇", "date": "2021-10-01", "provider_episode_id": "3406894"},
    ]
    old_file = tmp_path / "lib" / "机甲战记" / "S00" / "Mecha - S00E02.mkv"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = b"original-ep-3406894-bytes"
    old_file.write_bytes(old_bytes)

    plex_work = {
        "kind": "tv",
        "section_key": "1",
        "section_title": "Anime",
        "section_locations": [str(tmp_path / "lib")],
        "ids": ["tmdb:77777"],
        "titles": ["机甲战记"],
        "year": "2021",
        "seasons": {"0": [2]},
        "episode_ids": {"tmdb:3406894": [0, 2]},
        "rating_key": "501",
        "season_ep_parts": {"0": {"2": [[str(old_file), "bd", "filename_bd"]]}},
    }
    card_e04 = {"subject_id": 919448, "title": "旧番外篇", "original_title": "Old Batt", "date": "2021-10-01", "type": "OVA", "episode_count": 1}
    card_e02_new = {"subject_id": 919449, "title": "新特别篇", "original_title": "New Spec", "date": "2023-10-01", "type": "OVA", "episode_count": 1}
    with db_at(root) as con:
        con.execute(
            "INSERT OR REPLACE INTO metadata_cache VALUES(?,?,?,?)",
            (_credential_hash(cfg), compact(["episodes", "tmdb", "tv", "77777", "aired"]), compact(episodes), 9e9),
        )
        con.execute(
            "INSERT OR REPLACE INTO community VALUES(?,?)",
            (919448, compact({"targets": [{"type": "tv", "id": 77777, "season": 0, "episode": 4, "episodeEnd": 4}]})),
        )
        con.execute(
            "INSERT OR REPLACE INTO community VALUES(?,?)",
            (919449, compact({"targets": [{"type": "tv", "id": 77777, "season": 0, "episode": 2, "episodeEnd": 2}]})),
        )

    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 30.0}, [plex_work]))
    _, marked = annotate(root, cfg, [card_e04, card_e02_new])
    by_sid = {c["subject_id"]: c for c in marked}
    # 原有 3406894 文件只计一次于 E04；现行 E02（8157020）不误判已入库，留待单独核查。
    assert by_sid[919448]["plex_downloaded"] is True and by_sid[919448]["plex_count"] == 1
    assert by_sid[919449]["plex_downloaded"] is False and by_sid[919449]["plex_count"] == 0
    renum = by_sid[919448]["_episode_renumbering"][0]
    assert (renum["plex_key"], renum["provider_key"], renum["provider_episode_id"]) == ("S00E02", "S00E04", "3406894")
    assert renum["occupying_episode_id"] == "8157020" and renum["occupied_by_new_content"] is True

    # 匹配页同时展示 Plex 现用集号、提供方当前集号及单集 ID，且旧号被占用时进入待核对（不自动预选）。
    monkeypatch.setattr(matching.discovery, "subject", lambda *a, **kw: card_e02_new)
    monkeypatch.setattr(
        metadata,
        "get_work",
        lambda _cfg, prov, kind, sid: {"provider": prov, "kind": kind, "source_id": str(sid), "title": "机甲战记", "original_title": "Mecha", "year": "2021", "date": "2021-10-01", "orders": ["aired"]},
    )
    monkeypatch.setattr(metadata, "get_episodes", lambda *a, **kw: episodes)
    res = matching.choices(root, cfg, 919449, "tmdb", "aired")
    item = res["items"][0]
    assert item["status"] == "review" and item["preselected_keys"] == []
    assert item["episode_renumbering"][0]["plex_key"] == "S00E02"
    assert item["episode_renumbering"][0]["provider_key"] == "S00E04"
    assert item["episode_renumbering"][0]["provider_episode_id"] == "3406894"

    # 入库规划保护：针对现行 S00E02（8157020）的新下载文件，禁止按旧集号覆盖或静默改名。
    dl_file = tmp_path / "dl" / "New Special - S00E02.mkv"
    dl_file.parent.mkdir(parents=True, exist_ok=True)
    dl_file.write_bytes(b"new-ep-8157020-bytes")
    collection = {
        "id": "col-h58",
        "work": {"provider": "tmdb", "kind": "tv", "source_id": "77777", "title": "机甲战记", "year": 2021},
        "order": "aired",
        "targets": [episodes[0]],
        "policy": {"preview": False, "text_only": True},
        "library_root": str(tmp_path / "lib"),
        "decisions": {},
    }
    plan = build_plan(
        root,
        {**cfg, "tv_root": str(tmp_path / "lib"), "download_root": str(tmp_path / "dl")},
        collection,
        [{"path": str(dl_file), "relative": dl_file.name, "transfer_id": "t1", "tier": "bdrip"}],
        {"mappings": {f"t1:{dl_file.name}": ["S00E02"]}},
    )
    assert any(i["code"] == "EPISODE_ID_CONFLICT" for i in plan["issues"])
    assert not any(f.get("kind") == "video" for f in plan["files"])
    assert old_file.is_file() and old_file.read_bytes() == old_bytes
