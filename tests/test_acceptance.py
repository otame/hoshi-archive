"""Independent checks through application entry points and isolated real files."""

import hashlib
import io
import multiprocessing
import os
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order
from media_fixtures import StagingQueue

from backend.app import create_app
from backend.catalog import discovery, matching, metadata
from backend.catalog.common import CatalogError
from backend.media import apply_plan, build_plan, network, publish, staging
from backend.media.core import infer_keys
from backend.media.subtitles import database as operations_db
from backend.transfers import search as release_search
from backend.transfers import sources
from backend.transfers.torrents import TransferError

pytestmark = pytest.mark.integration

SAMPLE = Path(__file__).resolve().parents[1] / "backend/media/fixtures/sample.mkv"
SRT = "1\n00:00:00,100 --> 00:00:01,010\n我们准备出发。\n".encode()


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in os.environ:
        if key.startswith("ANIMEBD_"):
            monkeypatch.delenv(key)


def request(client, method, path, **kwargs):
    response = client.request(method, "/api" + path, **kwargs)
    assert response.is_success, (response.status_code, response.text)
    return response.json()


def create(client, ref, keys, **options):
    # The file recovery and supplement scenarios deliberately use historic partial scopes.
    return seed_order(
        client.app.state.library,
        {
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": ref},
            "keys": keys,
            **options,
        },
    )


def submit(client, cid, release):
    return request(
        client,
        "POST",
        f"/collections/{cid}/transfers",
        json={
            "release_id": release["id"],
            "idempotency_key": "test-" + release["id"],
        },
    )


def search(client, cid):
    return request(client, "POST", f"/collections/{cid}/searches", json={})


def wait_progress(client, cid, counts, timeout=25):
    deadline = time.monotonic() + timeout
    while True:
        item = request(client, "GET", "/collections/" + cid)
        p = item["progress"]
        if tuple(p[k] for k in ("downloaded", "subtitled", "published")) == counts:
            return item
        assert time.monotonic() < deadline, (
            p,
            item["failure"],
            [i["code"] for i in item["report"].get("issues", [])],
        )
        time.sleep(0.2)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.slow
def test_resume_after_restart_and_cancelled_tracking(tmp_path):
    # Submit just before shutdown; publish and verify after restarting the entire app.
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        first = create(client, "900001", ["S01E01"])
        cid = first["id"]
        hit = next(i for i in search(client, cid)["items"] if i["type"] == "bdrip")
        job = submit(client, cid, hit)
        assert (
            request(client, "GET", "/collections/" + cid)["progress"]["published"] == 0
        )
    with TestClient(create_app(tmp_path, "demo")) as client:
        complete = wait_progress(client, cid, (1, 1, 1))
        row = complete["report"]["rows"][0]
        src, dst = Path(row["source"]), Path(row["destination"])
        assert src.samefile(dst) and sha(src) == sha(SAMPLE)
        assert submit(client, cid, hit)["id"] == job["id"]
        request(client, "POST", f"/collections/{cid}/cancel")
    with TestClient(create_app(tmp_path, "demo")) as client:
        state = request(client, "GET", "/collections/" + cid)
        assert state["cancelled"]
        assert client.post(f"/api/collections/{cid}/retry").status_code == 409
        assert (
            client.post(
                f"/api/collections/{cid}/transfers", json={"release_id": hit["id"]}
            ).status_code
            == 409
        )
        assert [
            t["id"]
            for t in request(client, "GET", f"/collections/{cid}/transfers")["items"]
        ] == [job["id"]]
        assert {x.suffix for x in dst.parent.iterdir() if x.is_file()} == {".ass", ".mkv"}
        assert (dst.parent / "Other").is_dir()
        assert sha(src) == sha(dst) == sha(SAMPLE)


@pytest.mark.slow
def test_thirteen_episode_main_and_supplement_keep_selected_version(tmp_path):
    with TestClient(create_app(tmp_path, "demo")) as client:
        keys = [f"S01E{n:02d}" for n in range(1, 14)]
        cid = create(client, "900013", keys)["id"]
        initial = search(client, cid)
        primary = next(i for i in initial["items"] if i["type"] == "bdrip")
        submit(client, cid, primary)
        partial = wait_progress(client, cid, (12, 12, 12))
        rows = {r["key"]: r for r in partial["report"]["rows"]}
        assert (
            rows["S01E13"]["status"] == "missing" and partial["progress"]["total"] == 13
        )
        prior = rows["S01E12"]
        stamp = Path(prior["destination"]).stat()
        more = request(
            client, "POST", f"/searches/{initial['id']}/more", json={"source": "nyaa"}
        )
        supplement = next(i for i in more["items"] if i["type"] == "remux")
        assert supplement["seeders"] is None
        submit(client, cid, supplement)
        done = wait_progress(client, cid, (13, 13, 13))
        kept = next(r for r in done["report"]["rows"] if r["key"] == "S01E12")
        assert kept["source"] == prior["source"]
        dst = Path(kept["destination"])
        assert (
            dst.samefile(prior["source"])
            and dst.stat().st_mtime_ns == stamp.st_mtime_ns
        )
        assert len(list(dst.parent.glob("*.mkv"))) == 13
        assert (
            len(request(client, "GET", f"/collections/{cid}/transfers")["items"]) == 2
        )
        assert any(
            r["type"] == "extra" and "NCOP" in r["relative"]
            for r in done["report"]["extras"]
        )
        spans = {tuple(t["verified_keys"]) for t in done["report"]["transfers"]}
        assert spans == {tuple(keys[:12]), tuple(keys[11:13])}


def test_independent_lock_rejection_and_dual_entry_after_restart(tmp_path, monkeypatch):
    body = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "order": "aired"}
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        request(client, "GET", "/discovery", params={"year": 2023})
        manual = "/discovery/3103/matches"
        assert (
            request(client, "GET", manual, params={"q": "无此虚构片名"})["items"] == []
        )
        ambiguous = request(client, "GET", manual, params={"q": "星轨"})["items"]
        assert len(ambiguous) >= 2
        assert all(
            i["status"] == "suggested" and not i["preselected_keys"] for i in ambiguous
        )
        explicit = request(
            client, "GET", manual, params={"kind": "tv", "source_id": "900001"}
        )["items"]
        assert len(explicit) == 1 and explicit[0]["work"]["source_id"] == "900001"
        assert explicit[0]["preselected_keys"] == []
        request(
            client,
            "PUT",
            "/discovery/3301/matches",
            json={**body, "action": "reject", "source_id": "900003", "keys": []},
        )
        request(
            client,
            "PUT",
            "/discovery/3301/matches",
            json={**body, "action": "confirm", "keys": ["S01E02"]},
        )
        by_poster = create(client, "900001", ["S01E02"], subject_id=3301)
    original = discovery.year_page

    def updated(config, year, offset):
        rows, total, count = original(config, year, offset)
        for row in rows:
            if row["subject_id"] == 3301:
                row.update(title="新条目名", score=8.5, votes=965)
        return rows, total, count

    monkeypatch.setattr(discovery, "year_page", updated)
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        wall = request(
            client, "GET", "/discovery", params={"year": 2023, "refresh": True}
        )
        assert any(
            r["subject_id"] == 3301 and (r["score"], r["votes"]) == (8.5, 965)
            for r in wall["items"]
        )
        options = request(
            client, "GET", "/discovery/3301/matches", params={"q": "星轨档案"}
        )["items"]
        assert options[0]["status"] == "locked" and options[0]["keys"] == ["S01E02"]
        assert all(r["work"]["source_id"] != "900003" for r in options)
        again = create(client, "900001", ["S01E02"])
        assert (again["id"], again["library_root"], again["targets"]) == (
            by_poster["id"],
            by_poster["library_root"],
            by_poster["targets"],
        )
        assert (
            request(client, "GET", f"/collections/{again['id']}/transfers")["items"]
            == []
        )


def test_colliding_provider_numbers_and_independent_auth_failures(
    tmp_path, monkeypatch
):
    failed = set()

    def http(url, params=None, **kw):
        provider = "tvdb" if "thetvdb.com" in url else "tmdb"
        if url.endswith("/login"):
            return {"data": {"token": "temporary-test-token"}}
        if provider in failed:
            raise CatalogError("授权失效，请检查连接设置", 401)
        if provider == "tmdb":
            return {
                "id": 17,
                "title": "长桥",
                "original_title": "Bridge",
                "release_date": "2001-04-01",
            }
        return {"data": {"id": 17, "name": "归航", "first_release": "2015-04-01"}}

    monkeypatch.setattr(metadata, "http_json", http)
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        request(
            client,
            "PUT",
            "/settings",
            json={"tmdb_token": "local-fake", "tvdb_key": "local-fake"},
        )
        cids = []
        for provider in ("tmdb", "tvdb"):
            cids.append(
                request(
                    client,
                    "POST",
                    "/collections",
                    json={
                        "work_ref": {
                            "provider": provider,
                            "kind": "movie",
                            "source_id": "17",
                        },
                        "keys": ["movie"],
                    },
                )["id"]
            )
        assert len(set(cids)) == 2
        for provider in ("tmdb", "tvdb"):
            failed.add(provider)
            bad = client.get(
                "/api/works",
                params={"provider": provider, "kind": "movie", "q": "新查询"},
            )
            assert bad.status_code == 401
        persisted = request(client, "GET", "/collections")["items"]
        assert {c["work"]["title"] for c in persisted} == {"长桥", "归航"}
        assert {c["work"]["source_id"] for c in persisted} == {"17"}


def test_three_page_archive_and_no_adapter_side_effects(tmp_path, monkeypatch):
    from backend import transfers

    six = discovery.fixtures.cards(2026)[:6]
    distractor = {**six[0], "subject_id": 8808, "date": "2026-01-28", "score": 10.0}
    pages = {
        0: [six[0], six[1], six[4]],
        3: [six[3], six[0], distractor],
        6: [six[2], six[5]],
    }
    fetched = []

    def fetch(config, year, offset):
        fetched.append(offset)
        return pages[offset], 8, len(pages[offset])

    def forbidden(*args, **kwargs):
        raise AssertionError("browsing invoked an unrelated upstream adapter")

    monkeypatch.setattr(discovery, "year_page", fetch)
    monkeypatch.setattr(matching, "choices", forbidden)
    monkeypatch.setattr(metadata, "get_work", forbidden)
    monkeypatch.setattr(transfers.search, "start", forbidden)
    monkeypatch.setattr(transfers.service, "submit", forbidden)
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        for sort, expected in [
            ("score_desc", [3103, 3102, 3104, 3101, 3106, 3105]),
            ("votes_desc", [3106, 3102, 3104, 3101, 3103, 3105]),
            ("score_asc", [3106, 3102, 3104, 3101, 3103, 3105]),
        ]:
            params = {
                "year": 2026,
                "months": "10",
                "types": "TV,WEB",
                "sort": sort,
                "limit": 2,
            }
            first = request(client, "GET", "/discovery", params=params)
            assert first["total"] == 6
            result = first
            ids = []
            while True:
                ids.extend(r["subject_id"] for r in result["items"])
                if not result["next_cursor"]:
                    break
                result = request(
                    client,
                    "GET",
                    "/discovery",
                    params={**params, "cursor": result["next_cursor"]},
                )
            assert ids == expected
            repeated = request(client, "GET", "/discovery", params=params)
            assert first == repeated
            request(client, "GET", "/discovery/3101")
        assert fetched == [0, 3, 6]


def test_tvdb_episode_correspondence_and_failed_source_do_not_change_tmdb(
    tmp_path, monkeypatch
):
    def community(root, config, subject):
        return {
            "targets": [{"id": 900001, "type": "tv", "season": 1, "episode": 3}],
            "episodes": [],
        }, "independent"

    monkeypatch.setattr(matching, "_community", community)
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        for provider, order, key in (
            ("tmdb", "aired", "S01E03"),
            ("tvdb", "aired", "S01E03"),
            ("tvdb", "dvd", "S01E04"),
        ):
            found = request(
                client,
                "GET",
                "/discovery/3101/matches",
                params={"provider": provider, "order": order},
            )
            hit = found["items"][0]
            assert (hit["status"], hit["keys"]) == ("verified", [key])
            work = hit["work"]
            request(
                client,
                "PUT",
                "/discovery/3101/matches",
                json={
                    "provider": provider,
                    "order": order,
                    "kind": "tv",
                    "source_id": work["source_id"],
                    "keys": [key],
                    "action": "confirm",
                },
            )
        original = metadata.get_episodes

        def expired(cfg, provider, *args, **kwargs):
            if provider == "tvdb":
                raise CatalogError("授权失效", 401)
            return original(cfg, provider, *args, **kwargs)

        monkeypatch.setattr(metadata, "get_episodes", expired)
        prior = request(
            client,
            "GET",
            "/discovery/3101/matches",
            params={"provider": "tvdb", "order": "dvd"},
        )["items"][0]
        assert (prior["status"], prior["keys"]) == ("review", ["S01E04"])
        tmdb = request(client, "GET", "/discovery/3101/matches")["items"][0]
        assert (tmdb["status"], tmdb["keys"]) == ("locked", ["S01E03"])


def test_empty_year_never_shows_partial_ranking_and_recovers(tmp_path, monkeypatch):
    original = discovery.year_page
    rows = original({"mode": "demo"}, 2026, 0)[0][:3]
    offsets = []

    def pages(config, year, offset):
        offsets.append(offset)
        if offset and offsets.count(offset) == 1:
            raise CatalogError("模拟第二页断开", 503)
        return rows[offset : offset + 1], len(rows), 1

    monkeypatch.setattr(discovery, "year_page", pages)
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        failed = request(client, "GET", "/discovery", params={"year": 2026})
        assert (
            failed["status"] == "error"
            and failed["total"] == 0
            and failed["progress"]["read"] == 1
        )
        # Resume from the checkpoint, with a successful final page.
        monkeypatch.setattr(
            discovery,
            "year_page",
            lambda config, year, offset: (rows[offset:], len(rows), len(rows) - offset),
        )
        restored = request(
            client, "GET", "/discovery", params={"year": 2026, "refresh": True}
        )
        assert restored["status"] == "ready" and restored["total"] == 2
        assert (
            request(
                client, "GET", "/discovery", params={"year": 2026, "types": "TV,WEB"}
            )["total"]
            == 3
        )


def test_refreshed_scope_difference_and_frozen_file_mapping(tmp_path, monkeypatch):
    body = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "900001",
        "order": "aired",
        "action": "confirm",
        "keys": ["S01E03"],
    }
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        request(client, "PUT", "/discovery/3303/matches", json=body)
        first = create(client, "900001", ["S01E03"], subject_id=3303)
        request(
            client,
            "POST",
            f"/issues/{first['id']}.manual/resolve",
            json={
                "action": "map",
                "relative": "extras/OVA.mkv",
                "keys": [],
            },
        )
        request(client, "PUT", "/settings", json={"default_provider": "tvdb"})
    monkeypatch.setattr(
        discovery.fixtures,
        "fixture_map",
        lambda card: [
            {"type": "tv", "id": 900001, "season": 1, "episode": 7, "episodeEnd": 12}
        ],
    )
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        item = request(client, "GET", "/discovery/3303/matches")["items"][0]
        diff = item["scope_difference"]
        assert item["status"] == "review" and item["preselected_keys"] == []
        assert diff["before"] == ["S01E03"]
        assert diff["proposals"][0]["keys"] == [f"S01E{i:02}" for i in range(7, 13)]
        frozen = request(client, "GET", "/collections/" + first["id"])
        assert (
            frozen["work"]["provider"] == "tmdb"
            and frozen["library_root"] == first["library_root"]
        )
        assert frozen["decisions"]["mappings"] == {"extras/OVA.mkv": []}


def test_forum_alias_and_multiepisode_package_downloaded_once(tmp_path, monkeypatch):
    from backend.media import subtitles

    c = {"id": "test", "work": {"title": "写生", "original_title": "彩色スケッチ"}}
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as package:
        for label in ("S01E03.chs.srt", "S01E03.cht.srt", "S01E04.chs.srt"):
            package.writestr(label, SRT)
    url = "https://bbs.acgrip.com/thread-4-1-1.html"
    calls = []

    def fetch(address, *args):
        calls.append(address)
        if "forum-37-" in address:
            return '<a class="xst" href="/thread-4-1-1.html">彩色スケッチ 全季字幕</a>'.encode()
        if address == url:
            return '<title>写生 官方字幕</title><a href="/attachment.php?id=7">字幕.zip</a>'.encode()
        if "attachment.php" in address:
            return blob.getvalue()
        if address.endswith("private"):
            return b"<title>Login</title><form></form>"
        raise network.MediaError("SUBTITLE_SOURCE_UNAVAILABLE", "已移除")

    monkeypatch.setattr(network, "_read", fetch)
    assert network.search_forum(tmp_path, c)["items"] == [
        {"label": "彩色スケッチ 全季字幕", "url": url}
    ]
    for _ in range(2):
        downloads = network.import_forum(tmp_path, c, url)
        assert {x["label"] for x in downloads["items"]} == {
            "S01E03.chs.srt",
            "S01E03.cht.srt",
            "S01E04.chs.srt",
        }
        assert all(i["post"] == url for i in downloads["items"])
    assert len([address for address in calls if "attachment.php" in address]) == 1
    assert (
        network.import_forum(tmp_path, c, url + "/private")["issues"][0]["code"]
        == "FORUM_MANUAL"
    )
    assert (
        network.import_forum(tmp_path, c, url + "/dead")["issues"][0]["code"]
        == "SUBTITLE_SOURCE_UNAVAILABLE"
    )
    monkeypatch.setattr(subtitles, "LIMIT_FILE", 4)
    assert (
        subtitles.import_subtitles(tmp_path, c, "tiny-limit.zip", blob.getvalue())[
            "issues"
        ][0]["code"]
        == "ARCHIVE_LIMIT"
    )


def test_slow_source_never_holds_up_healthy_source_or_history(tmp_path, monkeypatch):
    gate = Event()
    config = {"mode": "live"}
    c = {
        "id": "parallel",
        "work": {"title": "小站"},
        "targets": [{"season": 1, "episode": 3}],
    }

    def upstream(site, term, cfg, page):
        if site == "u2":
            raise TransferError("CONFIG_REQUIRED", "请配置 U2")
        if site == "dmhy":
            gate.wait(timeout=5)
            raise TransferError("SOURCE_UNAVAILABLE", "服务超时")
        if page < 2:
            return [], True
        entries = []
        for h in ("a" * 40, "b" * 40):
            entries.append(
                sources.make_item(
                    "nyaa",
                    "[Orbit] 小站 S01 [01-12] BDRip",
                    "/view/123",
                    "magnet:?xt=urn:btih:" + h,
                    h,
                )
            )
        return entries, False

    monkeypatch.setattr(release_search, "query_source", upstream)
    out = release_search.start(tmp_path, config, c, {"query": "小站"})

    def await_state(ready):
        deadline = time.monotonic() + 5
        while True:
            row = release_search.get(tmp_path, config, out["id"], c)
            if ready(row):
                return row
            assert time.monotonic() < deadline
            time.sleep(0.02)

    try:
        ready = await_state(
            lambda row: any(
                s["source"] == "nyaa" and s["status"] == "empty" for s in row["sources"]
            )
        )
        assert ready["items"] == [] and ready["status"] == "searching"
        release_search.more(tmp_path, config, out["id"], "nyaa", c)
        await_state(
            lambda row: any(
                s["source"] == "nyaa" and s["status"] == "empty" for s in row["sources"]
            )
        )
        release_search.more(tmp_path, config, out["id"], "nyaa", c)
        located = await_state(lambda row: bool(row["items"]))
        assert len(located["items"]) == 2 and all(
            i["seeders"] is None for i in located["items"]
        )
    finally:
        gate.set()
    finished = await_state(lambda row: row["status"] == "done")
    final = {s["source"]: s["status"] for s in finished["sources"]}
    assert final == {
        "nyaa": "ok",
        "dmhy": "source_unavailable",
        "u2": "config_required",
    }


def one_video(tmp_path, name="primary", number=3):
    downloads = tmp_path / "downloads"
    source = downloads / name / f"S01E{number:02}.mkv"
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SAMPLE, source)
    return source


def publishing_case(tmp_path, src, cid):
    config = {"mode": "demo", "tv_root": str(tmp_path / "TV"), "publish_mode": "copy"}
    c = {
        "id": cid,
        "order": "aired",
        "policy": {},
        "work": {
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "17",
            "year": 2001,
            "title": "星轨",
        },
        "targets": [{"key": "S01E03", "season": 1, "episode": 3}],
    }
    asset = {"path": str(src), "relative": src.name, "transfer_id": cid}
    return config, c, build_plan(tmp_path, config, c, [asset])


def interrupted_publish(tmp_path, source, stage):
    """End only the child publishing a private synthetic file, with no cleanup."""
    real_copy = shutil.copyfileobj
    real_write = publish._write
    real_stage = staging.write
    real_rename = publish._rename_new

    def copy(input_file, output_file, length=0):
        if stage.endswith("mid-copy") and Path(input_file.name).suffix == ".mkv":
            output_file.write(input_file.read(20))
            output_file.flush()
            os._exit(56)
        return real_copy(input_file, output_file, length)

    def write(root, cfg, library, src, dst, signature, mode):
        result = real_write(root, cfg, library, src, dst, signature, mode)
        if (stage == "after-subtitle" and src.suffix == ".srt") or (
            stage == "after-video" and src.suffix == ".mkv"
        ):
            os._exit(56)
        return result

    def prepare(*args):
        real_stage(*args)
        if stage in {"staged-ready", "staged-lost"}:
            os._exit(56)

    def rename(tmp, dst):
        real_rename(tmp, dst)
        if stage == "staged-renamed" and dst.suffix == ".mkv":
            os._exit(56)

    shutil.copyfileobj = copy
    publish._copy_file_range_all = lambda *_: None  # 走缓冲复制，才能停在半路。
    publish._write = write
    staging.write = prepare
    publish._rename_new = rename
    config, collection, plan = publishing_case(tmp_path, source, "first")
    apply_plan(tmp_path, config, collection, plan, stager=stager_for(tmp_path, config, collection, stage))


def stager_for(tmp_path, config, collection, stage):
    if stage.startswith("staged-"):
        return StagingQueue(tmp_path, config).stager(collection)
    return None


@pytest.mark.slow
@pytest.mark.parametrize(
    "stage",
    ["mid-copy", "after-subtitle", "after-video",
     "staged-mid-copy", "staged-ready", "staged-lost", "staged-renamed"],
)
def test_restart_reconciles_actual_interrupted_process(tmp_path, stage, monkeypatch):
    src = one_video(tmp_path)
    src.with_suffix(".chs.full.srt").write_bytes(SRT)
    config, collection, initial = publishing_case(tmp_path, src, "first")
    dst = Path(initial["rows"][0]["destination"])
    proc = multiprocessing.get_context("spawn").Process(
        target=interrupted_publish, args=(tmp_path, src, stage)
    )
    proc.start()
    proc.join(timeout=20)
    if proc.is_alive():
        proc.terminate()
        proc.join()
    assert proc.exitcode == 56
    assert dst.exists() == (stage in {"after-video", "staged-renamed"})
    folder = tmp_path / "TV" / ".anime-bd-staging"
    assert all(p.parent == folder for p in (tmp_path / "TV").rglob("*.part"))
    # Only names this app gives and no job refers to are removed.
    folder.mkdir(exist_ok=True)
    # So are leftovers of the remuxes and swaps that earlier versions wrote in place.
    orphans = [folder / f"stage-{'0' * 32}.part", folder / f"{'0' * 64}.mux.part",
               folder / f"swap-{'0' * 32}/Show.mkv"]
    foreign = [folder / "stage-notes.part", folder / f"stage-{'0' * 32}.mkv",
               folder / f"swap-{'1' * 32}/Show.mkv", folder / f"swap-{'2' * 32}/notes.txt"]
    for path in (*orphans, *foreign):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"file")
    with operations_db(tmp_path) as db:  # Still in the log: left for the swap recovery.
        db.execute(
            """INSERT INTO swaps(id,collection,target,from_version,to_version,phase)
               VALUES(?,'first','S01E03','a','b','staged')""",
            ("1" * 32,),
        )
    staged = set(folder.glob("stage-*.part")) - {*orphans, *foreign}
    if stage == "staged-lost":  # A restored backup knows a file that is gone.
        staged.pop().unlink()
    staging.sweep(tmp_path, folder)
    assert not any(p.exists() for p in orphans) and not orphans[2].parent.exists()
    assert all(p.exists() for p in (*staged, *foreign))
    copies, copy = [], publish.copy_to_staging
    monkeypatch.setattr(publish, "copy_to_staging", lambda a, b: copies.append(a) or copy(a, b))
    _, _, recovered = publishing_case(tmp_path, src, "first")
    stager = stager_for(tmp_path, config, collection, stage)
    assert not apply_plan(tmp_path, config, collection, recovered, stager=stager)["issues"]
    assert set((tmp_path / "TV").rglob("*.part")) == {foreign[0]}
    assert len(list(dst.parent.iterdir())) == 2 and sha(dst) == sha(src) == sha(SAMPLE)
    assert dst.with_suffix(".zh.srt").read_bytes() == SRT
    # A complete staged file is used as it is; only an interrupted one is written again.
    again = {"mid-copy", "after-subtitle", "staged-mid-copy", "staged-lost"}
    assert (src in copies) == (stage in again)
    if stager:
        stager.settle()
    with operations_db(tmp_path) as db:
        assert not db.execute("SELECT * FROM staging_jobs").fetchall()

    # The next start knows from the ledger that both files are the same, until one changes.
    read, digest = [], publish.digest
    monkeypatch.setattr(publish, "digest", lambda path: read.append(Path(path)) or digest(path))
    for cache in (publish._digests, publish._clones, publish._verified):
        cache.clear()
    publish.load_verified(tmp_path)
    assert publishing_case(tmp_path, src, "first")[2]["rows"][0]["published"] and not read
    os.utime(dst)
    assert publishing_case(tmp_path, src, "first")[2]["rows"][0]["published"]
    assert set(read) == {src, dst}


@pytest.mark.parametrize("different", [True, False])
def test_competing_collections_never_overwrite(tmp_path, different, monkeypatch):
    a = one_video(tmp_path, "A")
    b = one_video(tmp_path, "B")
    for src in (a, b):
        src.with_suffix(".chs.full.srt").write_bytes(SRT)
    if different:
        with b.open("ab") as f:
            f.write(b"alternate edition")
    left = publishing_case(tmp_path, a, "left")
    right = publishing_case(tmp_path, b, "right")
    barrier = Barrier(2)
    dst = Path(left[2]["rows"][0]["destination"])
    if different and os.name == "nt":
        # Windows can briefly report the extended absolute path while the competing
        # writer creates the subtitle. A fresh lookup must still verify containment.
        original = Path.resolve
        once = Event()

        def resolve(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == dst.with_suffix(".zh.srt") and not once.is_set():
                once.set()
                return Path("\\\\?\\" + str(result))
            return result

        monkeypatch.setattr(Path, "resolve", resolve)
    if not different:
        # 两边都确认目标尚不存在后再竞争复制锁，后到的一方必须复用刚写好的文件。
        copy = publish._publish_copy

        def copy_together(data_dir, config, root, src, dst, expected):
            if src.suffix == ".mkv":
                barrier.wait(timeout=10)
            copy(data_dir, config, root, src, dst, expected)

        monkeypatch.setattr(publish, "_publish_copy", copy_together)

    def save(case):
        barrier.wait(timeout=10)
        return apply_plan(tmp_path, *case)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, [left, right]))
    assert sorted(len(r["published"]) for r in results) == ([0, 1] if different else [1, 1])
    assert [i["code"] for r in results for i in r["issues"]] == (
        ["TARGET_CONFLICT"] if different else []
    )
    assert sha(dst) in {sha(a), sha(b)} and len(list(dst.parent.iterdir())) == 2


def test_copy_space_retry_and_late_sidecar_leave_video_unchanged(tmp_path, monkeypatch):
    src = one_video(tmp_path)
    cfg, c, plan = publishing_case(tmp_path, src, "test")
    asset = {"path": str(src), "relative": src.name}
    allow = {"waivers": ["S01E03"]}
    waived = build_plan(tmp_path, cfg, c, [asset], allow)
    assert waived["required_bytes"] == src.stat().st_size and waived["files"][0]["mode"] == "copy"
    dst = Path(plan["rows"][0]["destination"])
    usage = shutil.disk_usage(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda _: usage._replace(free=0))
        assert apply_plan(tmp_path, cfg, c, waived)["issues"][0]["code"] == "NO_SPACE"
        assert not dst.exists()
    assert apply_plan(tmp_path, cfg, c, waived)["published"] == ["S01E03"]
    video = (sha(dst), dst.stat().st_ino, dst.stat().st_mtime_ns)
    src.with_suffix(".chs.full.srt").write_bytes(SRT)
    src.with_suffix(".cht.full.srt").write_bytes(
        SRT.replace("我们".encode(), "我們".encode())
    )
    late = build_plan(tmp_path, cfg, c, [asset], allow)
    assert apply_plan(tmp_path, cfg, c, late)["published"] == ["S01E03"]
    assert (sha(dst), dst.stat().st_ino, dst.stat().st_mtime_ns) == video
    assert dst.with_suffix(".zh.srt").read_bytes() == SRT
    assert dst.with_suffix(".chi.srt").read_bytes() == src.with_suffix(".cht.full.srt").read_bytes()
    assert len(list(dst.parent.glob("*.srt"))) == 2 and sha(SAMPLE) == sha(src)


def test_online_hash_identity_and_dvd_query_boundaries(tmp_path, monkeypatch):
    src = tmp_path / "clip.mkv"
    src.write_bytes(bytes(131072))
    record = {"key": "S01E04", "source": str(src)}
    target = {"season": 1, "episode": 4}
    ref = {"kind": "tv", "provider": "tmdb", "source_id": "17", "title": "星轨"}
    queries = []

    def candidates(method, path, config, params):
        queries.append(params)
        return {
            "data": [
                {
                    "attributes": {
                        "feature_details": {
                            "feature_type": "Episode",
                            "season_number": 1,
                            "episode_number": episode,
                            "parent_tmdb_id": "17",
                        },
                        "foreign_parts_only": False,
                        "release": edition,
                        "moviehash_match": match,
                        "language": "zh-cn",
                        "files": [{"file_id": ident, "file_name": edition + ".srt"}],
                    }
                }
                for episode, edition, match, ident in [
                    (4, "BD", True, 1),
                    (3, "BD", True, 2),
                    (4, "TV", False, 3),
                ]
            ]
        }

    monkeypatch.setattr(network, "_os_json", candidates)
    rows = network._os_candidates({}, {"work": ref}, record, target)
    assert queries[-1]["parent_tmdb_id"] == "17"
    assert [(r["file_id"], r["trusted"]) for r in rows] == [(1, True), (3, False)]
    result = network._os_candidates(
        {}, {"work": {**ref, "provider": "tvdb"}, "order": "dvd"}, record, target
    )
    assert not any(r["trusted"] for r in result)
    assert (
        "query" in queries[-1]
        and not {"season_number", "episode_number", "tmdb_id", "parent_tmdb_id"}
        & queries[-1].keys()
    )


def test_quota_retry_then_choose_tied_hashes_and_charge_once(tmp_path, monkeypatch):
    src = one_video(tmp_path)
    cfg, c, _ = publishing_case(tmp_path, src, "quota")
    cfg.update(
        mode="live",
        download_root=str(src.parent),
        opensubtitles_key="example",
        opensubtitles_username="test",
        opensubtitles_password="unused",
        vcb_enabled=False,
    )
    asset = {"path": str(src), "relative": src.name}
    requests_seen = []

    def service(method, path, config, **kwargs):
        requests_seen.append(path)
        if path == "subtitles":
            if requests_seen.count(path) == 1:
                limited = network.MediaError("SUBTITLE_QUOTA", "0 秒后可重试")
                limited.delay = 0
                raise limited
            return {
                "data": [
                    {
                        "attributes": {
                            "foreign_parts_only": False,
                            "moviehash_match": True,
                            "feature_details": {
                                "feature_type": "Episode",
                                "parent_tmdb_id": 17,
                                "season_number": 1,
                                "episode_number": 3,
                            },
                            "language": "zh-cn",
                            "files": [
                                {"file_id": i, "file_name": f"S01E03.{i}.chs.full.srt"}
                            ],
                        }
                    }
                    for i in (1, 2)
                ]
            }
        if path == "login":
            return {"token": "test-only"}
        if path == "download":
            return {
                "link": "https://dl.opensubtitles.com/example",
                "file_name": "S01E03.chs.full.srt",
            }
        raise AssertionError(path)

    monkeypatch.setattr(network, "moviehash", lambda _: "0000000000002020")
    monkeypatch.setattr(network, "_os_json", service)
    monkeypatch.setattr(network, "_read", lambda *args: SRT)
    assert (
        network.search_online(tmp_path, cfg, c, [asset])["issues"][0]["code"]
        == "SUBTITLE_QUOTA"
    )
    assert len(network.search_online(tmp_path, cfg, c, [asset])["items"]) == 2
    assert "download" not in requests_seen
    choice = {"subtitles": {"S01E03": "os:1"}}
    for _ in range(2):
        assert not network.search_online(tmp_path, cfg, c, [asset], choice)["issues"]
    assert requests_seen.count("download") == 1
    assert build_plan(tmp_path, cfg, c, [asset], choice)["progress"]["subtitled"] == 1


def test_episode_mapping_out_of_sequence_with_numbered_and_unassigned_specials(
    tmp_path,
):
    src = one_video(tmp_path)
    cfg, c, _ = publishing_case(tmp_path, src, "specials")
    targets = [(2, 3), (0, 2), (1, 1)]
    c["targets"] = [
        {"key": f"S{s:02}E{e:02}", "season": s, "episode": e} for s, e in targets
    ]
    files = [
        "Season 02/星轨 [03].mkv",
        "NCED01.mkv",
        "disc/BDMV/STREAM/003.m2ts",
        "星轨 S00E02 OVA.mkv",
        "OVA.mkv",
        "Vol.02/video.mkv",
        "Season 01/星轨 [01].mkv",
    ]
    assert infer_keys(files[0])[0] == ["S02E03"]
    assert infer_keys("Season 02/星轨 S01E03.mkv")[1] == "MAPPING_CONFLICT"
    assert infer_keys("Vol.02/raw [01].mkv")[0] == []
    assets = []
    for rel in files:
        f = tmp_path / "downloads" / "Inputs" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SAMPLE, f)
        assets.append({"path": str(f), "relative": rel})
    decision = {"waivers": [t["key"] for t in c["targets"]]}
    plan = build_plan(tmp_path, cfg, c, assets, decision)
    assert {r["key"]: r["mapping"] for r in plan["rows"]} == {
        "S02E03": "season_directory",
        "S01E01": "season_directory",
        "S00E02": "explicit",
    }
    unresolved = {
        i.get("relative") for i in plan["issues"] if i["code"] == "MAPPING_REQUIRED"
    }
    assert {"OVA.mkv", "Vol.02/video.mkv"} <= unresolved
    assert len([f for f in plan["files"] if f["kind"] == "video"]) == 3
    assert any(f["kind"] == "extra" and Path(f["destination"]).parent.name == "Other" for f in plan["files"])
    assert not any(
        f["destination"].endswith(".m2ts") for f in plan["files"]
    )
    assert {f["type"] for f in plan["extras"]} == {"disc", "extra"}


def test_physical_volume_fallback(tmp_path):
    other = os.environ.get("ACCEPTANCE_SECOND_VOLUME")
    if not other:
        pytest.skip("set ACCEPTANCE_SECOND_VOLUME to verify actual cross-volume copies")
    parent = Path(other).resolve(strict=True)
    assert parent.stat().st_dev != tmp_path.stat().st_dev
    with TemporaryDirectory(dir=parent, prefix="animebd-acceptance-") as name:
        run = Path(name).resolve(strict=True)
        assert run.parent == parent and run.name.startswith("animebd-acceptance-")
        src = one_video(tmp_path)
        src.with_suffix(".chs.full.srt").write_bytes(SRT)
        cfg, c, _ = publishing_case(tmp_path, src, "volumes")
        cfg.update(tv_root=str(run / "TV"), publish_mode="auto")
        item = {"path": str(src), "relative": src.name}
        plan = build_plan(tmp_path, cfg, c, [item])
        dst = Path(plan["rows"][0]["destination"])
        assert dst.resolve().is_relative_to(run)
        assert apply_plan(tmp_path, cfg, c, plan)["published"] == ["S01E03"]
        assert not dst.samefile(src)
        assert src.stat().st_dev != dst.stat().st_dev and sha(src) == sha(dst) == sha(
            SAMPLE
        )
