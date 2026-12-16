"""追番的季度完结处理：什么时候处理，以及从追番目录移到剧集库目录。"""

import errno
import os
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import selection
from backend.clock import ManualClock
from backend.library import Library
from backend.media import relocation
from backend.media.publish import _path_key
from backend.media.subtitles import database
from backend.tracking import season_end
from tests.test_phase1_tracking import (  # noqa: F401  (autouse fixture)
    SAMPLE_MKV,
    _ensure_probe_when_ffprobe_missing,
    _make_demo_app,
)

KEYS = ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"]
SEASON = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
    "order": "aired",
    "keys": KEYS,
}
FEED = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
}
# The demo clock starts on 2026-10-03, the day 潮汐电台 premieres: an autumn show.
START = 1_791_000_000.0


def _local(*parts):
    return datetime(*parts).timestamp()


# --- 什么时候处理 --------------------------------------------------------------------


@pytest.mark.parametrize(
    "day,start,following",
    [
        (date(2026, 1, 1), date(2026, 1, 1), date(2026, 4, 1)),
        (date(2026, 5, 31), date(2026, 4, 1), date(2026, 7, 1)),
        (date(2026, 9, 30), date(2026, 7, 1), date(2026, 10, 1)),
        (date(2026, 12, 31), date(2026, 10, 1), date(2027, 1, 1)),
    ],
)
def test_quarters(day, start, following):
    assert season_end.quarter_start(day) == start
    assert season_end.next_quarter(day) == following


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


def test_finished_before_the_season_ends_waits_for_the_next_season():
    show = _show("2026-10-03")
    done = _installed(KEYS, _local(2026, 12, 28, 23))
    waiting = _assess(show, done, _local(2026, 12, 31, 23))
    assert waiting["state"] == "waiting"
    assert waiting["due"] == _local(2027, 1, 1)
    # Moved on the first day of the new season, not seven days after the last episode.
    assert _assess(show, done, _local(2027, 1, 1, 0, 0, 1))["state"] == "due"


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


def test_a_show_with_episodes_missing_is_left_alone():
    show = _show("2026-10-03")
    item = _assess(show, _installed(KEYS[:5], _local(2026, 11, 1)), _local(2027, 3, 1))
    assert item["state"] == "unfinished" and item["due"] is None and item["missing"] == 1
    # Fewer target episodes than the subscription expects: still airing.
    split_cour = _assess(show, _installed(KEYS, _local(2026, 12, 1)), _local(2027, 3, 1), expected_total=12)
    assert split_cour["state"] == "unfinished" and split_cour["missing"] == 6


def test_without_air_dates_the_first_download_stands_in_for_the_premiere():
    show = _show("")
    item = _assess(show, _installed(KEYS, _local(2026, 10, 5)), 0, created="2026-10-04T00:00:00+00:00")
    assert item["due"] == _local(2027, 1, 1)


# --- 演示数据上完整走一遍 ---------------------------------------------------------------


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


def test_a_finished_show_moves_to_the_tv_library_when_the_new_season_starts(tmp_path):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
    bangumi, tv = tmp_path / "Bangumi", Path(library.config()["tv_root"])
    assert len(_videos(bangumi)) == 6 and not _videos(tv)

    # Still autumn: the last episode stays where it was downloaded to.
    assert library._season_end() is False
    overview = client.get("/api/tracking/season-end").json()
    assert overview["enabled"] is True and overview["moves"] is True
    assert overview["items"][0]["state"] == "waiting"
    assert overview["items"][0]["due"] == _local(2027, 1, 1)

    _new_season(library, clock)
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
    assert _folders(bangumi) == [], "the old work folder is removed"
    [detail] = _audit(library, cid, "tracking_season_end")
    assert "6 个文件已移到剧集库目录" in detail and "取消订阅" in detail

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


def test_switched_off_nothing_happens(tmp_path):
    client, library, clock = _app(tmp_path, enabled=False)
    cid = _finished_show(client, library)
    _new_season(library, clock)
    assert library._season_end() is False
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(_videos(tmp_path / "Bangumi")) == 6
    assert client.get("/api/tracking/season-end").json()["enabled"] is False


def test_a_show_still_missing_episodes_keeps_its_subscription(tmp_path):
    client, library, clock = _app(tmp_path)
    res = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]})
    cid = res.json()["collection"]["id"]
    client.post(f"/api/collections/{cid}/subscription/poll")
    _drain(library)
    assert library.collection(cid)["progress"]["published"] == 2
    _new_season(library, clock)
    assert library._season_end() is False
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    [item] = client.get("/api/tracking/season-end").json()["items"]
    assert item["state"] == "unfinished" and item["missing"] == 4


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


def test_moving_to_another_disk_copies_and_verifies(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)

    def other_disk(old, new):
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(new))

    monkeypatch.setattr(relocation, "_new_name", other_disk)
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


def test_an_interrupted_move_is_finished_before_the_collection_is_processed(tmp_path, monkeypatch):
    client, library, clock = _app(tmp_path)
    cid = _finished_show(client, library)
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
    assert library.collection(cid)["library_root"] == library.config()["tv_root"]
    report = library.collection(cid)["report"]
    assert all(r["published"] for r in report["rows"]) and not report.get("issues")

    # The next check only has the subscription left to remove.
    library.season_checked = 0.0
    assert library._season_end() is True
    assert client.get(f"/api/collections/{cid}/subscription").json()["subscription"] is None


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


def test_a_file_added_by_hand_moves_with_the_season(tmp_path):
    client, library, clock = _app(tmp_path)
    _finished_show(client, library)
    season = _videos(tmp_path / "Bangumi")[0].parent
    (season / "S01E01.extra.zh.ass").write_text("[Script Info]\n", encoding="utf-8")
    eadir = season / "@eaDir"
    eadir.mkdir()
    (eadir / "SYNOVIDEO_VIDEO_SCREENSHOT.jpg").write_bytes(b"thumb")
    _new_season(library, clock)
    assert library._season_end() is True
    tv = Path(library.config()["tv_root"])
    assert [p.name for p in tv.rglob("*.ass")] == ["S01E01.extra.zh.ass"]
    assert _folders(tmp_path / "Bangumi") == []


def test_the_setting_is_a_switch(tmp_path):
    client, library, _ = _app(tmp_path, enabled=False)
    bad = client.put("/api/settings", json={"tracking_season_end": "yes"})
    assert bad.status_code == 422
    assert client.get("/api/settings").json()["tracking_season_end"] is False
    assert client.put("/api/settings", json={"tracking_season_end": True}).json()["tracking_season_end"] is True

