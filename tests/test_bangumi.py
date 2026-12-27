"""A linked Bangumi account: the wall marks its collection, Plex progress is sent back."""

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_plex_watch import plex_server

from backend import bangumi
from backend.app import create_app
from tests.http_fixtures import serve_http
from tests.plex_fixtures import settled

pytestmark = pytest.mark.integration

TOKEN = "bgm-test-token"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in os.environ:
        if key.startswith("ANIMEBD_"):
            monkeypatch.delenv(key)


def ep(eid, number, kind=0, seen=0, sort=None):
    return {
        "episode": {"id": eid, "ep": number, "sort": sort or number, "type": kind},
        "type": seen,
    }


@contextmanager
def bangumi_server():
    state = {
        "collections": [
            {"subject_id": 3304, "type": 3, "updated_at": "2026-12-01T00:00:00+08:00",
             "subject": {"name": "軌道からの手紙", "name_cn": "轨道来信", "eps": 6}},
            {"subject_id": 3303, "type": 1, "updated_at": "2026-11-01T00:00:00+08:00",
             "subject": {"name": "軌道の観測者", "name_cn": "星路观察局", "eps": 6}},
            {"subject_id": 3301, "type": 2, "updated_at": "2026-10-01T00:00:00+08:00",
             "subject": {"name": "星軌の記録", "name_cn": "星轨档案", "eps": 12}},
        ],
        # 3304 is the second half of a season Plex files as S01E07–E12.
        "episodes": {3304: [ep(900 + n, n, seen=2 if n == 2 else 0) for n in range(1, 7)]},
        "calls": [],
        "agents": set(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body=None):
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def handle_any(self, method):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            state["agents"].add(self.headers.get("User-Agent"))
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            state["calls"].append((method, url.path, body))
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                return self.reply(401, {"title": "Unauthorized"})
            parts = url.path.strip("/").split("/")
            if url.path == "/v0/me":
                return self.reply(200, {"id": 42, "username": "hoshi", "nickname": "星轨"})
            if url.path == "/v0/users/hoshi/collections" and method == "GET":
                rows = state["collections"]
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
                assert query["subject_type"] == ["2"] and limit <= 50
                return self.reply(200, {"data": rows[offset : offset + limit], "total": len(rows),
                                        "limit": limit, "offset": offset})
            if parts[:3] == ["v0", "users", "-"] and parts[3] == "collections":
                subject = int(parts[4])
                if len(parts) == 6 and method == "GET":
                    rows = state["episodes"].get(subject, [])
                    return self.reply(200, {"data": rows, "total": len(rows), "limit": 1000, "offset": 0})
                if len(parts) == 6 and method == "PATCH":
                    for row in state["episodes"][subject]:
                        if row["episode"]["id"] in body["episode_id"]:
                            row["type"] = body["type"]
                    return self.reply(204)
                if len(parts) == 5 and method == "POST":
                    for row in state["collections"]:
                        if row["subject_id"] == subject:
                            row["type"] = body["type"]
                    return self.reply(204)
            return self.reply(404, {"title": "Not Found"})

        def do_GET(self):
            self.handle_any("GET")

        def do_POST(self):
            self.handle_any("POST")

        def do_PATCH(self):
            self.handle_any("PATCH")

    with serve_http(Handler) as base:
        yield base, state


@pytest.fixture
def linked(tmp_path, monkeypatch):
    with (
        bangumi_server() as (api, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        monkeypatch.setattr(bangumi, "API", api)
        yield client, state


def test_a_token_is_checked_kept_secret_and_names_the_account(linked):
    client, state = linked
    bad = client.post("/api/settings/test", json={"service": "bangumi", "draft": {"bangumi_token": "nope"}})
    assert not bad.json()["ok"] and "令牌无效" in bad.json()["message"]
    good = client.post("/api/settings/test", json={"service": "bangumi", "draft": {"bangumi_token": TOKEN}})
    assert good.json() == {"ok": True, "message": "已连接 Bangumi 账号 星轨（@hoshi）"}
    saved = client.put("/api/settings", json={"bangumi_token": TOKEN})
    assert saved.json()["configured"]["bangumi_token"] and TOKEN not in saved.text
    # With no background worker running, nothing claims to be syncing.
    assert not client.get("/api/bangumi/status").json()["syncing"]
    assert client.put("/api/settings", json={"bangumi_token": "has space"}).status_code == 422
    # Bangumi asks clients to say who they are.
    assert state["agents"] == {bangumi.USER_AGENT}


def test_the_collection_marks_and_filters_the_wall(linked, monkeypatch):
    client, _ = linked
    def wall(**params):
        return client.get("/api/discovery", params={"year": 2023, "sort": "date_asc", **params}).json()

    assert all("bangumi" not in c for c in wall()["items"])
    client.put("/api/settings", json={"bangumi_token": TOKEN})
    monkeypatch.setattr(bangumi, "_PAGE", 2)
    with patch.object(bangumi, "read_url", wraps=bangumi.read_url) as read:
        status = client.post("/api/bangumi/sync").json()
    assert [(urlsplit(c.args[0]).path, c.kwargs["timeout"]) for c in read.call_args_list] == [
        ("/v0/me", 15),
        ("/v0/users/hoshi/collections", 45),
        ("/v0/users/hoshi/collections", 45),
    ]
    assert status["account"] == {"username": "hoshi", "nickname": "星轨"}
    assert (status["counts"]["watching"], status["counts"]["wish"], status["counts"]["done"]) == (1, 1, 1)
    marks = {c["subject_id"]: c.get("bangumi") for c in wall()["items"]}
    assert marks == {3301: "done", 3303: "wish", 3304: "watching"}
    assert [c["subject_id"] for c in wall(bangumi="watching")["items"]] == [3304]
    assert [c["subject_id"] for c in wall(bangumi="any")["items"]] == [3301, 3303, 3304]
    assert wall(bangumi="none")["items"] == []
    assert client.get("/api/discovery", params={"year": 2023, "bangumi": "bogus"}).status_code == 422
    client.put("/api/discovery/3303/favorite", json={"favorite": True})
    assert [c["subject_id"] for c in wall(bangumi="wish", favorite="yes")["items"]] == [3303]
    assert wall(bangumi="watching", favorite="yes")["items"] == []
    # Removing the token hides the collection at once.
    client.put("/api/settings", json={"bangumi_token": ""})
    assert all("bangumi" not in c for c in wall()["items"])


def test_the_home_page_lists_what_is_being_watched(linked):
    client, _ = linked
    client.put("/api/settings", json={"bangumi_token": TOKEN})
    client.post("/api/bangumi/sync")
    shelves = {s["key"]: s for s in client.get("/api/spotlight").json()["shelves"]}
    shelf = shelves["bangumi"]
    assert shelf["title"] == "Bangumi 在看"
    assert [i["subject_id"] for i in shelf["items"]] == [3304]
    assert shelf["items"][0]["status"]["state"] == "new"


def card(watched, starts):
    return {"subject_id": 1, "_plex_watched_slots": watched, "_plex_starts": starts}


def test_episode_one_is_where_the_entry_begins_in_plex():
    episodes = [ep(900 + n, n) for n in range(1, 7)]
    mark, settled_slots = bangumi.plan_marks(card([(1, 7), (1, 9)], {1: 7}), episodes, set())
    assert mark == [901, 903]
    assert settled_slots == [((1, 7), 901), ((1, 9), 903)]
    # Already 看过 there: remembered, not sent again.
    episodes[0]["type"] = 2
    assert bangumi.plan_marks(card([(1, 7)], {1: 7}), episodes, set()) == ([], [((1, 7), 901)])
    # Done before, or before the entry starts, or past its end.
    assert bangumi.plan_marks(card([(1, 7)], {1: 7}), episodes, {"S1E7"}) == ([], [])
    assert bangumi.plan_marks(card([(1, 3), (1, 20)], {1: 7}), episodes, set()) == (
        [], [((1, 3), 0), ((1, 20), 0)]
    )


def test_an_entry_over_several_plex_seasons_is_not_guessed():
    episodes = [ep(900 + n, n) for n in range(1, 13)]
    assert bangumi.plan_marks(card([(1, 1), (2, 1)], {1: 1, 2: 1}), episodes, set()) == ([], [])


def test_excluded_first_range_does_not_renumber_watched_episodes(tmp_path, monkeypatch):
    from backend import plex
    from backend.catalog import fixtures, matching

    targets = [dict(type="tv", id=900001, season=1, episode=1, episodeEnd=3)]
    monkeypatch.setattr(fixtures, "fixture_map", lambda card: targets)
    work = dict(kind="tv", year="2023", ids=["tmdb:900001"], titles=["Test Show"],
                seasons={"1": list(range(1, 7))}, rating_key="77")
    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "message": ""}, [work]))
    watch = {"77": {(1, 1): {"watched": True}, (1, 4): {"watched": True}}}
    monkeypatch.setattr(plex, "watch_index", lambda *a: watch)
    cfg = dict(mode="demo", bangumi_sync_watched=True, plex_url="https://plex.invalid", bangumi_token=TOKEN)
    with bangumi_server() as (api, bgm):
        monkeypatch.setattr(bangumi, "API", api)
        bgm["collections"] = [{"subject_id": 3303, "type": 3, "subject": {"eps": 6}}]
        bgm["episodes"][3303] = [ep(900 + n, n) for n in range(1, 7)]
        bangumi.sync(tmp_path, cfg)
        args = (tmp_path, cfg, 3303, "tmdb")
        rejected = matching.choices(*args, "aired")["items"][0]["keys"]
        matching.decide(*args, "tv", "900001", "aired", rejected, "reject")
        # 原始范围不完整时不能推断起点，也不能把第 4 集登记为已处理。
        targets.append(dict(type="tv", id=900001, season=1, episode=4, episodeEnd=5))
        assert bangumi.push(tmp_path, cfg) == {"marked": 0}
        # 社区补齐后半段。第 4 集仍是第 4 集，不能按剩余范围从 1 重新编号。
        targets[-1]["episodeEnd"] = 6
        assert bangumi.push(tmp_path, cfg) == {"marked": 1}
        assert [body for method, _, body in bgm["calls"] if method == "PATCH"] == [
            {"episode_id": [904], "type": 2}
        ]
        assert bangumi.push(tmp_path, cfg) == {"marked": 0}


def test_specials_and_numbering_gaps_follow_bangumi_order():
    episodes = [ep(10, None, sort=1), ep(11, 2.5, sort=2), ep(12, None, sort=3)]
    mark, _ = bangumi.plan_marks(card([(1, 1), (1, 3)], {1: 1}), episodes, set())
    assert mark == [10, 12]
    assert bangumi.plan_marks(card(["movie"], {}), [ep(77, 1)], set())[0] == [77]


def test_finished_plex_episodes_are_marked_once_and_only_when_asked(tmp_path, monkeypatch):
    with (
        bangumi_server() as (api, bgm),
        plex_server() as (base, plex_state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        monkeypatch.setattr(bangumi, "API", api)
        client.put("/api/settings", json={"plex_url": base, "plex_token": plex_state["token"],
                                          "bangumi_token": TOKEN})
        assert settled(client)["state"] == "ready"
        client.post("/api/bangumi/sync")
        library = client.app.state.library

        def push():
            return bangumi.push(library.folder, library.config(), library.record_activity)

        def writes():
            return [c for c in bgm["calls"] if c[0] != "GET"]

        # Off by default: nothing is written to the account.
        assert push() == {"marked": 0} and writes() == []
        client.put("/api/settings", json={"bangumi_sync_watched": True})
        # Plex has S01E07 watched: that is episode 1 of the second-half entry 3304.
        assert push() == {"marked": 1}
        assert writes() == [("PATCH", "/v0/users/-/collections/3304/episodes", {"episode_id": [901], "type": 2})]
        status = client.get("/api/bangumi/status").json()
        assert status["matched"] == 1 and not status["error"]
        log = client.get("/api/activity").json()["items"]
        assert log[0]["label"] == "Bangumi 标记看过" and "第 1 集" in log[0]["detail"]

        # Nothing new in Plex: Bangumi is not asked again.
        calls = len(bgm["calls"])
        assert push() == {"marked": 0} and len(bgm["calls"]) == calls

        # The rest of the entry watched: the entry itself becomes 看过.
        for e in plex_state["episodes"]:
            e["viewCount"] = 1
        plex_state["episodes"] += [
            {**plex_state["episodes"][0], "ratingKey": str(100 + n), "index": n, "viewCount": 1,
             "Media": [{"Part": [{"id": n, "file": f"/tv/Show/S01E{n:02}.mkv"}]}]}
            for n in (10, 11, 12)
        ]
        client.post("/api/plex/sync")
        settled(client)
        assert push() == {"marked": 4}
        assert writes()[-2:] == [
            ("PATCH", "/v0/users/-/collections/3304/episodes",
             {"episode_id": [903, 904, 905, 906], "type": 2}),
            ("POST", "/v0/users/-/collections/3304", {"type": 2}),
        ]
        # Entries already 看过 on Bangumi are never written to.
        assert not any(path.endswith("/3301") or "/3301/" in path for _, path, _ in writes())


def test_a_wish_entry_becomes_watching_before_episodes_are_marked(tmp_path, monkeypatch):
    with (
        bangumi_server() as (api, bgm),
        plex_server() as (base, plex_state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        monkeypatch.setattr(bangumi, "API", api)
        bgm["collections"][0]["type"] = 1
        client.put("/api/settings", json={"plex_url": base, "plex_token": plex_state["token"],
                                          "bangumi_token": TOKEN, "bangumi_sync_watched": True})
        assert settled(client)["state"] == "ready"
        client.post("/api/bangumi/sync")
        library = client.app.state.library
        assert bangumi.push(library.folder, library.config())["marked"] == 1
        writes = [c for c in bgm["calls"] if c[0] != "GET"]
        assert writes[0] == ("POST", "/v0/users/-/collections/3304", {"type": 3})
        assert writes[1][0] == "PATCH"


def test_failed_reads_are_reported_and_retried_without_hammering(linked, monkeypatch):
    client, state = linked
    client.put("/api/settings", json={"bangumi_token": "revoked"})
    worker = client.app.state.bangumi
    worker.run_once()
    status = client.get("/api/bangumi/status").json()
    assert "令牌无效" in status["error"]
    assert worker.diagnostics()["errors"] == {"AUTH_REQUIRED": 1}
    log = client.get("/api/activity").json()["items"]
    assert log[0]["label"] == "Bangumi 同步失败" and log[0]["attention"]
    calls = len(state["calls"])
    worker.run_once()
    # The failed read waits before trying again.
    assert len(state["calls"]) == calls
    # 刚成功读过，几小时内不会自动再读。手动同步遇到意外异常时不能当作已经读过，下一轮要接着读。
    client.put("/api/settings", json={"bangumi_token": TOKEN})
    worker.run_once()
    worker.request()
    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(bangumi, "sync", lambda *args: (_ for _ in ()).throw(RuntimeError()))
        worker.run_once()
    calls = len(state["calls"])
    worker.run_once()
    assert len(state["calls"]) > calls


def test_a_failing_write_is_logged_once_and_waits_before_retrying(tmp_path, monkeypatch):
    with (
        bangumi_server() as (api, bgm),
        plex_server() as (base, plex_state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        monkeypatch.setattr(bangumi, "API", api)
        client.put("/api/settings", json={"plex_url": base, "plex_token": plex_state["token"],
                                          "bangumi_token": TOKEN, "bangumi_sync_watched": True})
        assert settled(client)["state"] == "ready"
        # The collection reads fine, but episode progress is down (not an auth problem).
        asked = []

        def down(config, subject):
            asked.append(subject)
            raise bangumi.BangumiError("Bangumi 暂时无法访问")

        monkeypatch.setattr(bangumi, "_episodes", down)
        worker = client.app.state.bangumi
        worker.run_once()
        worker.run_once()
        errors = [i for i in client.get("/api/activity").json()["items"] if i["label"] == "Bangumi 同步失败"]
        assert len(errors) == 1 and "标记看过" in errors[0]["detail"]
        assert "标记看过" in client.get("/api/bangumi/status").json()["error"]
        # The second pass came inside the wait, so Bangumi was asked only once.
        assert asked == [3304]
        # Once the wait is over it tries again, still without a second log entry.
        worker._plex_seen, worker._push_retry_at = None, 0.0
        worker.run_once()
        assert asked == [3304, 3304]
        errors = [i for i in client.get("/api/activity").json()["items"] if i["label"] == "Bangumi 同步失败"]
        assert len(errors) == 1


def test_account_change_requires_a_successful_collection_read_before_pushing(linked, monkeypatch):
    from backend.catalog import plex_matches

    client, _ = linked
    worker = client.app.state.bangumi
    library = client.app.state.library
    client.put("/api/settings", json={"bangumi_token": TOKEN}).raise_for_status()
    worker.run_once()
    assert bangumi.collection_map(library.folder, library.config())[3304] == "watching"

    writes = []
    unavailable = True

    def remote(config, method, path, **kwargs):
        assert config["bangumi_token"] == "new-account"
        if path == "/v0/me":
            return {"id": 43, "username": "second"}
        if path == "/v0/users/second/collections":
            if unavailable:
                raise bangumi.BangumiError("暂时无法读取收藏")
            return {"data": [{"subject_id": 3303, "type": 3}], "total": 1}
        if method == "GET":
            return {"data": [ep(901, 1), ep(902, 2)], "total": 2}
        writes.append((method, path))
        return {}

    def annotate(root, config, cards):
        return {"state": "ready", "message": ""}, [
            {**c, "_plex_watched_slots": [(1, 1)], "_plex_starts": {1: 1}} for c in cards
        ]

    monkeypatch.setattr(bangumi, "_call", remote)
    monkeypatch.setattr(plex_matches, "annotate", annotate)
    config = {**library.config(), "bangumi_token": "new-account", "bangumi_sync_watched": True,
              "plex_url": "https://plex.invalid"}
    monkeypatch.setattr(library, "config", lambda: config)
    worker.request()
    worker.run_once()
    worker.run_once()
    assert not writes
    status = client.get("/api/bangumi/status").json()
    assert status["account"] is None and status["error"] == "暂时无法读取收藏"
    assert bangumi.collection_map(library.folder, config) == {}
    assert bangumi.collected_cards(library.folder, config) == []

    unavailable = False
    worker.request()
    worker.run_once()
    assert writes == [("PATCH", "/v0/users/-/collections/3303/episodes")]
    assert client.get("/api/bangumi/status").json()["account"]["username"] == "second"


def test_final_collection_mark_retries_without_replaying_episode_updates(linked, monkeypatch):
    from backend.catalog import plex_matches

    client, state = linked
    library = client.app.state.library
    for row in state["episodes"][3304][1:]:
        row["type"] = 2
    config = {**library.config(), "bangumi_token": TOKEN, "bangumi_sync_watched": True,
              "plex_url": "https://plex.invalid"}
    monkeypatch.setattr(library, "config", lambda: config)
    monkeypatch.setattr(plex_matches, "annotate", lambda root, config, cards: (
        {"state": "ready", "message": ""}, [{**card([(1, 7)], {1: 7}), "subject_id": 3304}],
    ))
    real = bangumi._call
    attempts = []

    def flaky(config, method, path, **kwargs):
        if method == "POST" and path.endswith("/3304"):
            attempts.append(kwargs["data"]["type"])
            if len(attempts) == 1:
                raise bangumi.BangumiError("暂时写入失败")
        return real(config, method, path, **kwargs)

    monkeypatch.setattr(bangumi, "_call", flaky)
    client.app.state.bangumi.run_once()
    assert client.get("/api/bangumi/status").json()["error"]
    # 重启后仍能完成最后一步，之后再次读取不重复发送。
    worker = bangumi.BangumiWorker(library)
    worker.run_once()
    worker.request()
    worker.run_once()
    assert attempts == [2, 2]
    assert state["collections"][0]["type"] == 2
    assert sum(method == "PATCH" for method, *_ in state["calls"]) == 1
    assert not client.get("/api/bangumi/status").json()["error"]
