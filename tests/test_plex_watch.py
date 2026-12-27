"""Plex watch state, the webhook that keeps it fresh, and the single "ready" answer."""

import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from backend import plex, readiness
from backend.app import create_app
from backend.library import Library
from backend.transfers import controls, service
from backend.transfers.store import db as transfer_db
from tests.http_fixtures import serve_http
from tests.plex_fixtures import PlexHandler, settled

MACHINE = "0f3c9a7e5b1d4c2e8a6f0b1c2d3e4f5a6b7c8d9e"


def episode(number, **seen):
    return {
        "ratingKey": str(100 + number),
        "grandparentRatingKey": "1",
        "parentIndex": 1,
        "index": number,
        "duration": 1_440_000,
        "Media": [{"Part": [{"id": number, "file": f"/tv/Show/S01E{number:02}.mkv"}]}],
        **seen,
    }


@contextmanager
def plex_server():
    """A Plex server holding one show (TMDB 900001) whose episodes can change."""
    state = {
        "token": "watch-test-token",
        "episodes": [
            episode(7, viewCount=2, lastViewedAt=1_700_000_000),
            episode(8, viewOffset=360_000, lastViewedAt=1_700_000_500),
            episode(9),
        ],
        "reads": [],
    }

    class Handler(PlexHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if self.headers.get("X-Plex-Token") != state["token"]:
                self.send_error(401)
                return
            state["reads"].append(url.path)
            if url.path == "/identity":
                body = {"machineIdentifier": MACHINE}
            elif url.path == "/library/sections":
                body = {"size": 1, "Directory": [{"key": "1", "type": "show"}]}
            elif url.path.startswith("/library/metadata/"):
                wanted = url.path.rsplit("/", 1)[-1].split(",")
                rows = [e for e in state["episodes"] if e["ratingKey"] in wanted]
                body = {"size": len(rows), "Metadata": rows}
            elif url.path == "/library/sections/1/all":
                rows = (
                    [{"ratingKey": "1", "title": "Show", "year": 1980, "Guid": [{"id": "tmdb://900001"}]}]
                    if query["type"] == ["2"]
                    else state["episodes"]
                )
                return self.send_page(rows, query)
            else:
                self.send_error(404)
                return
            self.send_container(body)

    with serve_http(Handler) as base:
        yield base, state


@pytest.fixture
def connected(tmp_path, monkeypatch):
    # Webhooks are handled inline and without the settling pause, so a test can assert at once.
    monkeypatch.setattr(plex.routes, "_spawn", lambda target, *args: target(*args))
    monkeypatch.setattr(plex.routes, "_webhook_settle", 0)
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        client.put("/api/settings", json={"plex_url": base, "plex_token": state["token"]})
        assert settled(client)["state"] == "ready"
        yield client, state, client.app.state.library


def seen(library):
    return plex.watch_index(library.folder, library.config()).get("1", {})


def hook(client, event, rating_key=None, **metadata):
    path = client.get("/api/plex/webhook").json()["path"]
    body = {"event": event, "Account": {"title": "someone"}}
    if rating_key is not None:
        body["Metadata"] = {"ratingKey": str(rating_key), "type": "episode", **metadata}
    # Plex posts a form with the JSON in one field, sometimes with a thumbnail beside it.
    return client.post(
        path,
        data={"payload": json.dumps(body)},
        files={"thumb": ("thumb.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )


@pytest.mark.integration
def test_a_sync_keeps_what_was_watched_and_where_it_stopped(connected):
    client, state, library = connected
    watch = seen(library)
    assert watch[(1, 7)] == {"key": "107", "watched": True, "progress": 0, "viewed": 1_700_000_000}
    assert watch[(1, 8)]["watched"] is False and watch[(1, 8)]["progress"] == 0.25
    assert watch[(1, 9)] == {"key": "109", "watched": False, "progress": 0, "viewed": 0}
    assert plex.machine(library.folder, library.config()) == MACHINE

    # The wall card for this season's second half (episodes 7 to 12) knows one was watched.
    cards = client.get("/api/discovery", params={"year": 2023, "sort": "date_asc"}).json()["items"]
    card = next(c for c in cards if c["subject_id"] == 3304)
    assert (card["plex_count"], card["plex_watched"]) == (3, 1)
    assert card["plex_open"] == (
        f"https://app.plex.tv/desktop/#!/server/{MACHINE}/details?key=%2Flibrary%2Fmetadata%2F1"
    )


@pytest.mark.integration
def test_a_webhook_only_prompts_a_fresh_read_from_plex(connected):
    client, state, library = connected
    state["episodes"][1] = episode(8, viewCount=1, lastViewedAt=1_700_009_000)
    before = len(state["reads"])
    # What the notice claims is ignored; the item is read again with our own token.
    assert hook(client, "media.scrobble", 108, viewCount=0, viewOffset=5).json() == {"ok": True}
    assert state["reads"][before:] == ["/library/metadata/108"]
    assert seen(library)[(1, 8)] == {
        "key": "108",
        "watched": True,
        "progress": 0,
        "viewed": 1_700_009_000,
    }
    last = client.get("/api/plex/webhook").json()["last"]
    assert last["event"] == "media.scrobble" and last["at"] > 0

    # Stopping part-way through is reflected the same way.
    state["episodes"][2] = episode(9, viewOffset=720_000)
    hook(client, "media.stop", 109)
    assert seen(library)[(1, 9)]["progress"] == 0.5


@pytest.mark.integration
def test_new_items_and_unknown_keys_read_the_library_again(connected):
    client, state, library = connected
    state["episodes"].append(episode(10))
    hook(client, "library.new", 110)
    assert settled(client)["counts"]["episodes"] == 4 and (1, 10) in seen(library)
    # An item played before any sync has seen it cannot be updated in place.
    state["episodes"].append(episode(11, viewCount=1))
    hook(client, "media.scrobble", 111)
    assert settled(client)["counts"]["episodes"] == 5 and seen(library)[(1, 11)]["watched"]


@pytest.mark.integration
def test_webhook_progress_survives_an_older_library_read(connected, monkeypatch):
    client, state, library = connected
    read = plex.sync._read_library_full

    def during_sync(*args, **kwargs):
        result = read(*args, **kwargs)
        state["episodes"][0] = episode(7)  # 用户主动取消已看
        state["episodes"][2] = episode(9, viewCount=1)
        for key in ("107", "109"):
            plex.routes.handle_event(library.folder, library.config(), "media.scrobble", key)
        return result

    state["episodes"][1] = episode(8, viewOffset=720_000)
    with monkeypatch.context() as patch:
        patch.setattr(plex.sync, "_read_library_full", during_sync)
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"
    current = seen(library)
    assert not current[(1, 7)]["watched"] and current[(1, 9)]["watched"]
    assert current[(1, 8)]["progress"] == 0.5

    state["episodes"][0] = episode(7, viewCount=1)
    state["episodes"].pop()
    client.post("/api/plex/sync").raise_for_status()
    assert settled(client)["state"] == "ready"
    assert seen(library)[(1, 7)]["watched"] and (1, 9) not in seen(library)


@pytest.mark.integration
def test_the_webhook_address_is_its_only_credential(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "webhook-regression-secret")
    monkeypatch.setattr(plex.routes, "_spawn", lambda target, *args: target(*args))
    payload = {"payload": json.dumps({"event": "media.play", "Metadata": {"ratingKey": "5"}})}
    with TestClient(create_app(tmp_path, start_worker=False)) as client:
        library = client.app.state.library
        # Nobody has logged in: only the right address is let through.
        assert client.get("/api/plex/webhook").status_code == 401
        assert client.post("/api/plex/webhook/rotate").status_code == 401
        assert client.post("/api/plex/webhook/" + "x" * 32, data=payload).status_code == 401
        secret = plex.webhook_secret(library.folder)
        assert len(secret) >= 32
        assert client.post("/api/plex/webhook/" + secret, data=payload).json() == {"ok": True}
        assert client.post("/api/plex/webhook/" + secret, json={"event": "media.play"}).json() == {"ok": True}
        # A browser on another site cannot use it either.
        cross = client.post(
            "/api/plex/webhook/" + secret, data=payload, headers={"Origin": "https://elsewhere.example"}
        )
        assert cross.status_code == 403
        for bad in ({"payload": "not json"}, {"payload": json.dumps({"event": "DROP TABLE"})}, {}):
            assert client.post("/api/plex/webhook/" + secret, data=bad).status_code == 400
        huge = client.post(
            "/api/plex/webhook/" + secret,
            content=b"x",
            headers={"Content-Length": str(64 * 1024 * 1024), "Content-Type": "application/json"},
        )
        assert huge.status_code in (400, 413)

        login = client.post(
            "/api/auth/login", json={"username": "admin", "password": "webhook-regression-secret"}
        )
        assert login.status_code == 200
        shown = client.get("/api/plex/webhook").json()
        assert shown == {"path": "/api/plex/webhook/" + secret, "connected": False, "last": shown["last"]}
        assert shown["last"]["event"] == "media.play"
        fresh = client.post(
            "/api/plex/webhook/rotate", headers={"Origin": "http://localhost"}
        ).json()["path"]
        assert fresh != shown["path"]
        client.post("/api/auth/logout", headers={"Origin": "http://localhost"})
        assert client.post("/api/plex/webhook/" + secret, data=payload).status_code == 401
        assert client.post(fresh, data=payload).status_code == 200


# ---- readiness ---------------------------------------------------------------------


def collection(rows, **extra):
    """`rows` maps an episode number to the flags its report row carries."""
    targets = [{"key": f"S01E{n:02}", "season": 1, "episode": n} for n in rows]
    return {
        "id": "c1",
        "work": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "targets": targets,
        "state": "active",
        "lifecycle": "collecting",
        "cancelled": False,
        "report": {"rows": [{"key": t["key"], **rows[t["episode"]]} for t in targets]},
        "download_progress": {"count": 1, "finished": 1},
        **extra,
    }


DONE = {"downloaded": True, "published": True, "subtitle_satisfied": True}
PLEX = {("tv", "tmdb:900001"): [{"kind": "tv", "rating_key": "1", "seasons": {"1": [1, 2]}}]}


def test_each_episode_names_the_one_thing_it_waits_for():
    rows = {
        1: DONE,
        2: {"downloaded": True, "published": True, "waived": True},
        3: {"downloaded": True, "published": True},
        4: {"downloaded": True},
        5: {},
    }
    state = readiness.describe(collection(rows))
    assert [e["stage"] for e in state["episodes"]] == [
        "ready",
        "ready",
        "subtitle",
        "organizing",
        "waiting",
    ]
    assert (state["ready"], state["total"], state["done"], state["plex"]) == (2, 5, False, "off")
    assert state["watch"] is None and state["open_url"] == ""
    # Matched but not written to the library yet, or held back by a file already there.
    unwritten = {**DONE, "subtitle_published": False}
    blocked = {**unwritten, "issues": [{"code": "TARGET_CONFLICT"}]}
    state = readiness.describe(collection({1: unwritten, 2: blocked, 3: {**blocked, "waived": True}}))
    assert [e["stage"] for e in state["episodes"]] == ["organizing", "subtitle", "ready"]
    # A transfer still running turns "nothing yet" into "on its way".
    busy = readiness.describe(collection(rows, download_progress={"count": 2, "finished": 1}))
    assert busy["episodes"][4]["stage"] == "downloading"
    # A followed show's missing episodes mostly have not aired; its transfers are not theirs.
    following = readiness.describe(
        collection(rows, lifecycle="tracking", download_progress={"count": 2, "finished": 1})
    )
    assert following["episodes"][4]["stage"] == "waiting"


def test_filling_in_one_episode_leaves_the_rest_of_the_season_alone(tmp_path):
    library = Library(tmp_path, "live")
    library.configure({"qb_url": "http://localhost:18912"})
    work = {"kind": "tv", "title": "Show", "provider": "tmdb", "source_id": "900001", "year": 2026}
    targets = [{"key": f"S01E{n:02}", "season": 1, "episode": n} for n in range(1, 5)]
    c = library.create(work, "aired", targets, {})

    def submit(letter, **body):
        magnet = f"magnet:?xt=urn:btih:{letter * 40}&dn=Show"
        return service.submit(library.folder, library.config(), c, {"magnet": magnet, **body})["id"]

    def state(status, today=None, **rows):
        with transfer_db(library.folder, "live") as conn:
            conn.execute("UPDATE transfers SET status=?", (status,))
        found = {}
        sizes = controls.summaries(library.folder, "live", c["id"], activity=found)
        report = {"rows": [{"key": k, **v} for k, v in rows.items()]}
        return readiness.describe(
            {**c, "report": report, "download_progress": sizes[c["id"]]},
            activity=found[c["id"]], by_id=PLEX, today=today,
        )

    submit("a", role="episode", target_keys=["S01E03"])
    # Plex 已有 1、2 两集；只有第 3 集在下，第 4 集谁也没下。
    running = state("downloading")
    assert [e["stage"] for e in running["episodes"]] == ["library", "library", "downloading", "waiting"]
    assert (running["ready"], running["total"], running["done"]) == (2, 4, False)
    assert running["requested"] == {"done": 0, "total": 1, "keys": ["S01E03"]}
    # 入库并清理以后只剩一条记录，不能让其余的集又变成下载中。
    finished = state("retired", S01E03=DONE)
    assert [e["stage"] for e in finished["episodes"]] == ["library", "library", "plex", "waiting"]
    assert (finished["requested"]["done"], finished["settled"]) == (1, 3)
    # 剩下那集还没播出时单独计数；到了播出日就和其他等下载的一样。
    c["targets"][3]["date"] = "2026-03-01"
    assert state("retired", today=date(2026, 2, 28), S01E03=DONE)["unaired"] == 1
    assert "unaired" not in state("retired", today=date(2026, 3, 1), S01E03=DONE)
    # 整季的包在下时，每一集都可能由它带来。
    submit("b")
    season = state("downloading")
    assert season["stages"] == {"downloading": 4} and "requested" not in season
    assert state("retired")["stages"] == {"library": 2, "waiting": 2}


def test_a_followed_show_counts_what_plex_has_and_what_is_not_out_yet():
    # 元数据站并成一季、只订了后半季：Plex 里的前半季不缺，刚播出的在等字幕组发布。
    c = collection({1: {}, 2: {}, 3: DONE, 4: {}, 5: {}, 6: {}}, lifecycle="tracking")
    aired = ["2024-10-03", "2024-10-10", "2026-10-04", "2026-10-11", "2026-10-25", "2026-11-01"]
    for target, day in zip(c["targets"], aired, strict=True):
        target["date"] = day
    by_id = {("tv", "tmdb:900001"): [{"kind": "tv", "rating_key": "1", "seasons": {"1": [1, 2, 3]}}]}

    def state(day, **extra):
        return readiness.describe({**c, **extra}, by_id=by_id, today=day)

    airing = state(date(2026, 10, 25))
    assert airing["stages"] == {"waiting": 3, "library": 2, "ready": 1}
    assert (airing["ready"], airing["done"]) == (3, False)
    # 播出当天到第 14 天都算在等发布；再往后多半是漏了，和其他缺的一样要人看。
    assert (airing["unaired"], airing["unreleased"]) == (1, 2)
    assert state(date(2026, 10, 26))["unreleased"] == 1
    # 不在追更的片单不会自己等来发布。
    assert "unreleased" not in state(date(2026, 10, 25), lifecycle="collecting")
    # 分两段播的季，后半段还没定档：集表里排在最后、没有日期的集也是没播出，隔多久都一样。
    c["targets"][5]["date"] = ""
    assert state(date(2026, 10, 26))["unaired"] == 1
    assert state(date(2027, 3, 1))["unaired"] == 1
    assert "unaired" not in state(date(2026, 10, 26), lifecycle="collecting")
    # 后面有已定档的集，说明只是漏填了日期，不能当成没播出。
    c["targets"][4]["date"], c["targets"][5]["date"] = "", "2026-10-25"
    assert "unaired" not in state(date(2026, 10, 26))


def test_done_means_everything_expected_is_in_the_library():
    assert readiness.describe(collection({1: DONE, 2: DONE}))["done"] is True
    # A show still being followed is never "done", however far it has got.
    assert readiness.describe(collection({1: DONE}, lifecycle="tracking"))["done"] is False
    stopped = readiness.describe(collection({1: DONE, 2: {}}, cancelled=True))
    assert stopped["done"] is True and stopped["stages"] == {"waiting": 1, "ready": 1}
    assert readiness.describe(collection({1: {}}, cancelled=True))["done"] is False
    # Episodes Plex had all along are settled, but this collection has brought nothing.
    had = readiness.describe(collection({1: {}, 2: {}}), by_id=PLEX)
    assert (had["stages"], had["settled"], had["done"]) == ({"library": 2}, 2, False)


def test_plex_can_play_every_episode_before_pack_review_is_done():
    c = collection({1: DONE, 2: DONE})
    c["report"]["scope_candidates"] = [{"asset_id": "pack:extra.mkv"}]
    state = readiness.describe(c, by_id=PLEX)
    assert state["stages"] == {"ready": 2} and not state["done"]
    c["report"]["scope_candidates"] = []
    assert readiness.describe(c, by_id=PLEX)["done"]


def test_a_connected_plex_must_list_an_episode_before_it_counts_as_ready():
    rows = {1: DONE, 2: DONE, 3: DONE}
    watch = {
        "1": {
            (1, 1): {"key": "101", "watched": True, "progress": 0, "viewed": 50},
            (1, 2): {"key": "102", "watched": False, "progress": 0.4, "viewed": 60},
        }
    }
    state = readiness.describe(collection(rows), by_id=PLEX, watch=watch, machine=MACHINE)
    assert [e["stage"] for e in state["episodes"]] == ["ready", "ready", "plex"]
    # Waiting for Plex to scan is Plex's work, not ours: the collection is done.
    assert (state["ready"], state["settled"], state["done"], state["plex"]) == (2, 3, True, "listed")
    assert state["watch"] == {
        "state": "watching",
        "watched": 1,
        "available": 2,
        "next": {"key": "S01E02", "stage": "ready", "progress": 0.4},
        "last_viewed": 60,
    }
    # The link opens the show; Plex's own page knows where to resume.
    assert state["open_url"] == (
        f"https://app.plex.tv/desktop/#!/server/{MACHINE}/details?key=%2Flibrary%2Fmetadata%2F1"
    )
    assert "viewed" not in state["episodes"][0]

    unseen = readiness.describe(collection(rows), by_id={}, watch={})
    assert unseen["plex"] == "unseen" and unseen["ready"] == 0 and unseen["done"] is True


def test_watch_state_tells_caught_up_from_finished():
    plex_index = {("tv", "tmdb:900001"): [{"kind": "tv", "rating_key": "1", "seasons": {"1": [1, 2]}}]}
    both = {
        "1": {
            (1, n): {"key": str(100 + n), "watched": True, "progress": 0, "viewed": n} for n in (1, 2)
        }
    }
    finished = readiness.describe(collection({1: DONE, 2: DONE}), by_id=plex_index, watch=both)
    assert finished["watch"]["state"] == "watched" and finished["watch"]["next"] is None
    # Two of three watched, the third not downloaded yet: caught up, and waiting on us.
    following = readiness.describe(
        collection({1: DONE, 2: DONE, 3: {}}, lifecycle="tracking"), by_id=plex_index, watch=both
    )
    assert following["watch"]["state"] == "watching"
    assert following["watch"]["next"]["key"] == "S01E03"
    assert following["watch"]["next"]["stage"] == "waiting"
    fresh = readiness.describe(collection({1: DONE, 2: DONE}), by_id=plex_index, watch={})
    assert fresh["watch"]["state"] == "unwatched" and fresh["watch"]["next"] is None


@pytest.mark.integration
def test_collections_carry_their_readiness(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        made = client.post(
            "/api/collections",
            json={
                "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
                "keys": ["movie"],
            },
        )
        assert made.status_code == 200, made.text
        cid = made.json()["id"]
        listed = client.get("/api/collections").json()["items"][0]["readiness"]
        assert (listed["total"], listed["ready"], listed["done"]) == (1, 0, False)
        assert listed["stages"] == {"waiting": 1} and listed["plex"] == "off"
        assert listed["episodes"] == [
            {"key": "movie", "stage": "waiting", "watched": False, "progress": 0}
        ]
        assert client.get(f"/api/collections/{cid}").json()["readiness"] == listed


def test_the_link_opens_the_library_copy_that_holds_these_episodes():
    # The same show sits in two Plex libraries; only the second has this season's files.
    twice = {
        ("tv", "tmdb:900001"): [
            {"kind": "tv", "rating_key": "40", "seasons": {"2": [1, 2, 3]}},
            {"kind": "tv", "rating_key": "41", "seasons": {"1": [1, 2]}},
        ]
    }
    state = readiness.describe(
        collection({1: DONE, 2: DONE}), by_id=twice, watch={}, machine=MACHINE
    )
    assert state["ready"] == 2
    assert state["open_url"].endswith("%2Flibrary%2Fmetadata%2F41")


@pytest.mark.integration
def test_links_can_point_at_the_servers_own_web_app(tmp_path):
    # app.plex.tv only reaches a server through the account it is claimed by.
    assert plex.open_url(MACHINE, "7") == (
        f"https://app.plex.tv/desktop/#!/server/{MACHINE}/details?key=%2Flibrary%2Fmetadata%2F7"
    )
    own = plex.web_base({"plex_web_url": "http://nas.lan:32400/"})
    assert plex.open_url(MACHINE, "7", own) == (
        f"http://nas.lan:32400/web/index.html#!/server/{MACHINE}/details?key=%2Flibrary%2Fmetadata%2F7"
    )
    assert plex.open_url("", "7", own) == "" and plex.open_url(MACHINE, "x/../7", own) == ""
    state = readiness.describe(
        collection({1: DONE}), by_id=PLEX, watch={}, machine=MACHINE, web=own
    )
    assert state["open_url"].startswith("http://nas.lan:32400/web/index.html#!/server/")

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        assert client.get("/api/settings").json()["plex_web_url"] == ""
        for bad in ("nas:32400", "http://user:pw@nas:32400", "http://nas:32400/?x=1"):
            assert client.put("/api/settings", json={"plex_web_url": bad}).status_code == 422
        saved = client.put("/api/settings", json={"plex_web_url": " http://nas.lan:32400 "})
        assert saved.status_code == 200 and saved.json()["plex_web_url"] == "http://nas.lan:32400"


@pytest.mark.integration
def test_audio_language_claims_are_compared_and_a_note_never_touches_the_file(connected):
    import subprocess

    from backend.media import adoption
    from backend.media.core import media_executable

    client, state, library = connected
    keys = ("S01E07", "S01E08", "S01E09")
    c = client.post("/api/collections", json={
        "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "keys": [f"S01E{n:02d}" for n in range(1, 13)],
    })
    assert c.is_success, c.text
    c = c.json()
    c = library.collection(c["id"])
    folder = Path(c["library_root"]) / "Show" / "S01"
    folder.mkdir(parents=True)
    videos = {}
    for key, tag, channels in zip(keys, (None, "jpn", "eng"), (2, 2, 1), strict=True):
        videos[key] = folder / f"Show - {key}.mkv"
        subprocess.run(
            [
                media_executable("ffmpeg", library.config()), "-v", "error",
                "-f", "lavfi", "-i", "color=s=64x36:r=5:d=2", "-f", "lavfi", "-i", "sine=d=2",
                *(["-metadata:s:a:0", f"language={tag}"] if tag else []),
                "-ac", str(channels), "-shortest", str(videos[key]),
            ],
            check=True,
        )
    entries = [{"key": k, "path": p, "tier": "bdrip"} for k, p in videos.items()]
    adoption.adopt(library.folder, library._config_for(c), c, entries)
    row = {"published": True, "downloaded": True, "subtitle_satisfied": True}
    rows = [{**row, "key": k, "source": str(p), "destination": str(p)} for k, p in videos.items()]
    with library.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps({"rows": rows}), c["id"]))
    for item, key in zip(state["episodes"], keys, strict=True):
        item["Media"] = [{"Part": [{
            "file": f"/srv/tv/{videos[key].name}",
            "Stream": [{"streamType": 2, "languageCode": "eng", "displayTitle": "English", "selected": True}],
        }]}]
    before = {p: p.read_bytes() for p in videos.values()}
    base = f"/api/collections/{c['id']}/audio-tracks"

    def track(key):
        found = client.get(base, params={"key": key}).json()
        [only] = found["tracks"]
        return only

    seen_as = {key: (t["language"], t["plex"]["language"], t["channels"], t["state"])
               for key in keys for t in [track(key)]}
    assert seen_as == {
        "S01E07": (None, "en", "2.0", "unmarked"),
        "S01E08": ("ja", "en", "2.0", "conflict"),
        "S01E09": ("en", "en", "1.0", "marked"),
    }
    index = track("S01E07")["index"]
    sound = client.get(base + "/clip", params={"key": "S01E07", "index": index, "at": 0.5})
    assert sound.headers["content-type"] == "audio/wav" and sound.content[:4] == b"RIFF"
    assert client.get(base + "/clip", params={"key": "S01E07", "index": 9}).status_code == 422
    note = {"key": "S01E07", "index": index, "language": "ja", "text": "开头的对白是日语"}
    assert client.post(base + "/note", json={**note, "language": "xx"}).status_code == 422
    assert client.post(base + "/note", json=note).status_code == 200
    kept = track("S01E07")
    assert kept["note"] == {"language": "ja", "text": "开头的对白是日语", "stale": False}
    assert kept["language"] is None and kept["state"] == "unmarked"
    assert {p: p.read_bytes() for p in videos.values()} == before
