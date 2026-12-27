"""追番的季度完结处理：什么时候处理，以及从追番目录移到剧集库目录。"""

import errno
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest
from api_shapes import documented_get
from fastapi.testclient import TestClient
from tracking_fixtures import (
    FEED,
    KEYS,
    SAMPLE_MKV,
    SEASON,
    _ensure_probe_when_ffprobe_missing,  # noqa: F401
    _make_demo_app,
)

from backend import selection
from backend.clock import ManualClock
from backend.library import Library
from backend.media import relocation, retirement
from backend.media.publish import _path_key
from backend.media.subtitles import database
from backend.schemas import responses as rs
from backend.tracking import season_end, service

# The demo clock starts on 2026-10-03, the day 潮汐电台 premieres: an autumn show.
START = 1_791_000_000.0


def _local(*parts):
    return datetime(*parts).timestamp()


def _show(first_air, episodes=6, **extra):
    targets = [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "date": first_air if n == 1 else ""}
        for n in range(1, episodes + 1)
    ]
    return {
        "id": "c1",
        "work": {"title": "潮汐电台", "kind": "tv"},
        "targets": targets,
        "report": {"rows": []},
        "library_root": "",
        **extra,
    }


def _installed(keys, when):
    return {key: {"created": when} for key in keys}


def _assess(collection, installed, now, **sub):
    return season_end.assess({}, collection, {"expected_total": None, **sub}, installed, now)


def test_finished_after_the_new_season_started_waits_seven_days():
    show = _show("2026-10-03")
    last = _local(2027, 1, 9, 20)
    done = _installed(KEYS, _local(2026, 12, 1)) | {"S01E06": {"created": last}}
    item = _assess(show, done, last + 86400)
    assert item["state"] == "waiting"
    assert item["due"] == last + 7 * 86400
    assert _assess(show, done, last + 7 * 86400)["state"] == "due"


def test_a_show_that_premieres_early_counts_for_the_next_season():
    # Starts on 25 September, two weeks before the autumn season: an autumn show.
    late_september = _assess(_show("2026-09-25"), _installed(KEYS, _local(2026, 12, 20)), 0)
    assert late_september["due"] == _local(2027, 1, 1)
    # A winter show that finishes in March is not moved until April.
    winter = _assess(_show("2026-12-22"), _installed(KEYS, _local(2027, 3, 20)), 0)
    assert winter["due"] == _local(2027, 4, 1)


def test_without_air_dates_the_first_download_stands_in_for_the_premiere():
    show = _show("")
    item = _assess(show, _installed(KEYS, _local(2026, 10, 5)), 0, created="2026-10-04T00:00:00+00:00")
    assert item["due"] == _local(2027, 1, 1)


def _app(tmp_path, *, tracking=True, enabled=True):
    clock = ManualClock(START)
    app, _ = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library
    settings = {"tracking_season_end": enabled}
    if tracking:
        settings["tracking_root"] = str(tmp_path / "Bangumi")
    saved = client.put("/api/settings", json=settings)
    assert saved.status_code == 200, saved.text
    return client, library, clock


def _drain(library):
    for _ in range(60):
        if not library._work_once():
            return
    raise AssertionError("后台任务没有处理完")


def _finished_show(client, library):
    """A subscription whose six episodes are all in the library."""
    res = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]})
    assert res.status_code == 200, res.text
    cid = res.json()["collection"]["id"]
    advanced = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "fin", "episode": 6, "poll": True, "run_worker": True},
    )
    assert advanced.status_code == 200, advanced.text
    _drain(library)
    assert library.collection(cid)["progress"]["published"] == 6
    return cid


def _videos(root):
    return sorted(p for p in Path(root).rglob("*.mkv") if ".anime-bd-staging" not in p.parts)


def _folders(root):
    """Work folders left in a library folder (its marker file and staging folder aside)."""
    return [p.name for p in Path(root).iterdir() if p.is_dir() and p.name != ".anime-bd-staging"]


def _new_season(library, clock):
    clock.set(_local(2027, 1, 1, 0, 1))
    library.season_checked = 0.0


def _audit(library, cid, action):
    return [
        r["detail"]
        for r in library.store.all(
            "SELECT detail FROM audit WHERE collection_id=? AND action=? ORDER BY rowid", (cid, action)
        )
    ]


@pytest.mark.integration
@pytest.mark.slow
def test_a_finished_show_moves_to_the_tv_library_when_the_new_season_starts(tmp_path):
    client, library, clock = _app(tmp_path)
    # 季末最后三天才入库，跨季就到期，无须再等七天。
    clock.set(_local(2026, 12, 28, 23))
    cid = _finished_show(client, library)
    bangumi, tv = tmp_path / "Bangumi", Path(library.config()["tv_root"])
    assert len(_videos(bangumi)) == 6 and not _videos(tv)
    # 手工放入的字幕随正片搬迁，NAS 缩略图和 netatalk 的资源分支不计入迁移清单。
    season = _videos(bangumi)[0].parent
    subtitle = season / "S01E01.extra.zh.ass"
    subtitle.write_bytes(b"[Script Info]\n")
    eadir = season / "@eaDir"
    eadir.mkdir()
    (eadir / "SYNOVIDEO_VIDEO_SCREENSHOT.jpg").write_bytes(b"thumb")
    forks = season / ".AppleDouble"
    forks.mkdir()
    (forks / "S01E01.mkv").write_bytes(b"resource fork")

    clock.set(_local(2026, 12, 31, 23))
    assert library._season_end() is False
    overview = documented_get(client, "/api/tracking/season-end", rs.SeasonEndOverview)
    assert overview["enabled"] is True and overview["moves"] is True
    assert overview["items"][0]["state"] == "waiting"
    assert overview["items"][0]["due"] == _local(2027, 1, 1)

    clock.set(_local(2027, 1, 1, 0, 0, 1))
    assert client.get("/api/tracking/season-end").json()["items"][0]["state"] == "due"
    assert library._season_end() is True
    assert client.get("/api/tracking/season-end").json()["items"] == []

    # Unsubscribed, now an ordinary collection in the TV library.
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"] is None
    collection = library.collection(cid)
    assert collection["library_root"] == library.config()["tv_root"]
    assert collection["lifecycle"] == "aired"
    moved = _videos(tv)
    assert len(moved) == 6 and not _videos(bangumi)
    assert all(p.read_bytes() == SAMPLE_MKV.read_bytes() for p in moved)
    assert {p.parent.name for p in moved} == {"S01"}
    assert list(tv.rglob("*.ass")) == [moved[0].parent / subtitle.name]
    assert (moved[0].parent / subtitle.name).read_bytes() == b"[Script Info]\n"
    assert _folders(bangumi) == [], "the old work folder is removed"
    [detail] = _audit(library, cid, "tracking_season_end")
    assert "7 个文件已移到剧集库目录" in detail and "取消订阅" in detail

    # Every ledger row names the new place, and the worker finds every episode there.
    with database(library.folder) as db:
        dests = [r["dest"] for r in db.execute("SELECT dest FROM published WHERE collection=?", (cid,))]
        versions = [
            r["dest"]
            for r in db.execute(
                "SELECT dest FROM episode_versions WHERE collection=? AND state='installed'", (cid,)
            )
        ]
        keys = {r["dest"] for r in db.execute("SELECT dest FROM writes")}
        assert not db.execute("SELECT 1 FROM library_moves").fetchone()
    assert len(dests) == len(versions) == 6
    assert all(Path(d).is_relative_to(tv) for d in dests + versions)
    assert {_path_key(p) for p in moved} <= keys
    library.wake(cid)
    _drain(library)
    report = library.collection(cid)["report"]
    assert all(r["published"] for r in report["rows"])
    assert all(Path(r["destination"]).is_relative_to(tv) for r in report["rows"])
    assert not report.get("issues")


@pytest.mark.integration
def test_invalid_setting_leaves_season_end_disabled_until_enabled(tmp_path):
    client, library, clock = _app(tmp_path, enabled=False)
    bad = client.put("/api/settings", json={"tracking_season_end": "yes"})
    assert bad.status_code == 422
    assert client.get("/api/settings").json()["tracking_season_end"] is False
    cid = _finished_show(client, library)
    _new_season(library, clock)
    assert library._season_end() is False
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(_videos(tmp_path / "Bangumi")) == 6
    assert client.get("/api/tracking/season-end").json()["enabled"] is False
    assert client.put("/api/settings", json={"tracking_season_end": True}).json()["tracking_season_end"] is True


@pytest.mark.integration
def test_a_show_still_missing_episodes_keeps_its_subscription(tmp_path):
    client, library, clock = _app(tmp_path)
    res = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]})
    assert res.status_code == 200, res.text
    collection = res.json()["collection"]
    cid = collection["id"]
    bangumi = tmp_path / "Bangumi"
    assert Path(collection["library_root"]) == bangumi
    assert client.post(f"/api/collections/{cid}/subscription/poll").json()["submitted"] == 2
    _drain(library)
    col = client.get(f"/api/collections/{cid}").json()
    assert col["progress"]["published"] == 2
    published = [Path(r["destination"]) for r in col["report"]["rows"] if r["published"]]
    assert len(published) == 2
    for dest in published:
        assert dest.is_relative_to(bangumi)
        assert dest.read_bytes() == SAMPLE_MKV.read_bytes()
    tv = Path(library.config()["tv_root"])
    assert not _videos(tv)
    _new_season(library, clock)
    assert library._season_end() is False
    assert _videos(bangumi) == sorted(published) and not _videos(tv)
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    [item] = client.get("/api/tracking/season-end").json()["items"]
    assert item["state"] == "unfinished" and item["missing"] == 4 and item["due"] is None


@pytest.mark.integration
def test_new_episode_while_waiting_for_the_library_keeps_the_show_in_tracking(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    _new_season(library, clock)
    checked = threading.Event()
    adopt = service.adopt_appended_targets

    def check_catalog(*args):
        added = adopt(*args)
        checked.set()
        return added

    monkeypatch.setattr(service, "adopt_appended_targets", check_catalog)
    with ThreadPoolExecutor(1) as pool:
        with library.work:
            task = pool.submit(library._season_end)
            assert checked.wait(10)
            episode = {"key": "S01E07", "season": 1, "episode": 7}
            assert adopt(library, library.collection(cid), available=[episode]) == ["S01E07"]
        assert not task.result(timeout=10)
    [item] = season_end.overview(library)["items"]
    assert item["missing"] == 1 and item["state"] == "unfinished"
    assert item["due"] is None
    assert len(_videos(tmp_path / "Bangumi")) == 6 and not _videos(library.config()["tv_root"])


@pytest.mark.integration
def test_subscription_edited_during_relocation_survives_the_move(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    _new_season(library, clock)
    relocate = library.relocate
    url = f"/api/collections/{cid}/subscription"

    def edit_and_move(*args):
        assert client.put(url, json={"expected_total": 12}).status_code == 200
        return relocate(*args)

    monkeypatch.setattr(library, "relocate", edit_and_move)
    assert not library._season_end()
    assert len(_videos(library.config()["tv_root"])) == 6
    assert client.get(url).json()["subscription"]["expected_total"] == 12
    [item] = season_end.overview(library)["items"]
    assert item["state"] == "unfinished" and item["missing"] == 6 and item["due"] is None
    assert not _audit(library, cid, "tracking_season_end")


@pytest.mark.integration
def test_without_a_separate_tracking_folder_only_the_subscription_goes(tmp_path):
    client, library, clock = _app(tmp_path, tracking=False)
    cid = _finished_show(client, library)
    tv = Path(library.config()["tv_root"])
    before = _videos(tv)
    assert len(before) == 6
    assert client.get("/api/tracking/season-end").json()["moves"] is False
    _new_season(library, clock)
    assert library._season_end() is True
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"] is None
    assert _videos(tv) == before
    assert _audit(library, cid, "tracking_season_end") == ["季度完结处理：已取消订阅，文件本来就在剧集库目录"]


@pytest.mark.integration
@pytest.mark.slow
def test_moving_to_another_disk_copies_and_verifies(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)

    def other_disk(old, new, **_):
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(new))

    monkeypatch.setattr(relocation, "rename_new", other_disk)
    _new_season(library, clock)
    assert library._season_end() is True
    tv = Path(library.config()["tv_root"])
    moved = _videos(tv)
    assert len(moved) == 6 and not _videos(tmp_path / "Bangumi")
    assert all(p.read_bytes() == SAMPLE_MKV.read_bytes() for p in moved)
    assert "跨盘复制" in _audit(library, cid, "tracking_season_end")[0]
    # The copies are new files: the ledger knows them by their own identity now.
    library.wake(cid)
    _drain(library)
    report = library.collection(cid)["report"]
    assert all(r["published"] for r in report["rows"]) and not report.get("issues")


@pytest.mark.integration
@pytest.mark.slow
def test_an_interrupted_move_is_finished_before_the_collection_is_processed(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    videos = _videos(tmp_path / "Bangumi")
    proof = {
        "outputs": {str(p): relocation.stamp(p) for p in videos},
        "destinations": {"source": [str(p) for p in videos]},
    }
    retirement._receipt(library.folder, cid, "source-proof:t", proof, "done")
    settle = relocation._settle
    calls = []

    def power_cut(*args):
        calls.append(args)
        if len(calls) == 3:
            raise OSError(errno.EIO, "power cut")
        return settle(*args)

    monkeypatch.setattr(relocation, "_settle", power_cut)
    _new_season(library, clock)
    assert library._season_end() is False
    assert relocation.pending(library.folder, cid)
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(_videos(tmp_path / "Bangumi")) == 4

    monkeypatch.setattr(relocation, "_settle", settle)
    library.wake(cid)
    _drain(library)
    tv = Path(library.config()["tv_root"])
    assert len(_videos(tv)) == 6 and not _videos(tmp_path / "Bangumi")
    assert relocation.pending(library.folder, cid) is None
    moved = retirement._stored(library.folder, cid, "source-proof:t")
    assert set(moved["outputs"]) == {str(p) for p in _videos(tv)}
    assert moved["destinations"]["source"] == [str(p) for p in _videos(tv)]
    assert library.collection(cid)["library_root"] == library.config()["tv_root"]
    report = library.collection(cid)["report"]
    assert all(r["published"] for r in report["rows"]) and not report.get("issues")

    # The next check only has the subscription left to remove.
    library.season_checked = 0.0
    assert library._season_end() is True
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"] is None


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["permission", "omitted"])
def test_incomplete_scan_keeps_the_subscription_and_old_root(tmp_path, monkeypatch, failure):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    old, tv = tmp_path / "Bangumi", Path(library.config()["tv_root"])
    season = _videos(old)[0].parent
    _new_season(library, clock)
    scandir, walk = os.scandir, os.walk

    def deny(folder):
        if str(folder) == str(season):
            raise PermissionError(errno.EACCES, "mock NAS permission error", folder)
        return scandir(folder)

    def omit(*args, **kwargs):
        for folder, dirs, names in walk(*args, **kwargs):
            yield folder, dirs, names[1:] if Path(folder) == season else names

    with monkeypatch.context() as patch:
        if failure == "permission":
            patch.setattr(os, "scandir", deny)
        else:
            patch.setattr(os, "walk", omit)
        assert library._season_end() is False
    assert library.collection(cid)["library_root"] == str(old)
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(_videos(old)) == 6 and not _videos(tv)
    assert not _audit(library, cid, "tracking_season_end")
    clock.advance(601)
    assert library._season_end() is True
    assert len(_videos(tv)) == 6 and not _videos(old)


@pytest.mark.integration
def test_a_busy_collection_waits_for_the_next_check(tmp_path):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    with database(library.folder) as db:
        db.execute(
            "INSERT INTO swaps(id,collection,target,to_version,phase) VALUES('s1',?,'S01E06','v2','staged')",
            (cid,),
        )
    _new_season(library, clock)
    assert library._season_end() is False
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(_videos(tmp_path / "Bangumi")) == 6

    with database(library.folder) as db:
        db.execute("UPDATE swaps SET phase='committed'")
    clock.advance(601)
    assert library._season_end() is True
    assert len(_videos(Path(library.config()["tv_root"]))) == 6


@pytest.mark.integration
def test_a_season_already_in_the_tv_library_stays_put(tmp_path):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    other = library.create(**selection.resolve(library, SEASON), root=library.config()["tv_root"])
    assert other["id"] != cid
    _new_season(library, clock)
    assert library._season_end() is True
    # The subscription goes; the files stay in 追番目录 and the activity says why.
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"] is None
    assert len(_videos(tmp_path / "Bangumi")) == 6
    [detail] = _audit(library, cid, "tracking_season_end")
    assert "文件没有移动" in detail and "已有这一季的片单" in detail
