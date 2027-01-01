"""追番订阅生命周期、工作线程和发布目录。"""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from api_shapes import documented_get
from fastapi.testclient import TestClient
from tracking_fixtures import (
    FEED,
    SAMPLE_MKV,
    SEASON,
    SUBSCRIPTION,
    _ensure_probe_when_ffprobe_missing,  # noqa: F401
    _make_demo_app,
)

from backend import catalog, plex, selection
from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger, retirement
from backend.media.publish import library_root
from backend.media.subtitles import database as operations_db
from backend.schemas import responses as rs
from backend.settings import library_root_for
from backend.tracking import feeds, poller
from backend.tracking import service as tracking_service
from backend.transfers import service as transfer_service

pytestmark = pytest.mark.integration


def test_preview_feed_is_strictly_zero_side_effect(tmp_path):
    app, data_dir = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)

    res = client.post(
        "/api/subscriptions/preview",
        json={
            **SEASON,
            "feed": FEED,
            "rules": {"skip_batches": True},
            "episode_offset": 0,
            "start_episode": 1,
            "skip_specials": True,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["summary"]["would_submit"] == 2
    assert body["summary"]["skipped"] >= 3
    verdicts = {it["verdict"] for it in body["items"]}
    assert "submit" in verdicts
    assert "skipped_special" in verdicts
    assert "skipped_regex" in verdicts

    # Zero side effects: no collections, no subscriptions, no feed_items, no transfers created.
    assert client.get("/api/collections").json()["items"] == []
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        assert conn.execute("SELECT count(*) FROM collections").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM feed_items").fetchone()[0] == 0


@pytest.mark.slow
def test_full_tracking_loop_demo_ingest_retirement_append_and_completion(tmp_path, monkeypatch):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # Create tracking subscription for full season S01E01..S01E06 of 900022
    sub_payload = {
        **SUBSCRIPTION,
        "rules": {"skip_batches": True},
        "episode_offset": 0,
        "start_episode": 1,
        "skip_specials": True,
    }
    res = client.post("/api/subscriptions", json=sub_payload)
    assert res.status_code == 200, res.text
    created = res.json()
    cid = created["collection"]["id"]
    owner_key = created["collection"]["owner_key"]
    assert created["collection"]["kind"] == "tracking"
    assert created["collection"]["lifecycle"] == "tracking"
    assert created["subscription"]["subtitle_assumption"] == "hardsub_zh_hans"
    assert created["subscription"]["expected_total"] == 6
    assert created["subscription"]["air_weekday"] == 5

    # Re-submitting for the same season MUST reuse the exact same collection via owner_key!
    res2 = client.post("/api/subscriptions", json=SEASON)
    assert res2.status_code == 200
    assert res2.json()["collection"]["id"] == cid
    assert res2.json()["collection"]["owner_key"] == owner_key
    assert res2.json()["subscription"]["id"] == created["subscription"]["id"]
    assert res2.json()["subscription"]["feeds"] == created["subscription"]["feeds"]

    # Poll RSS -> submits E01 and E02; skips decimal/recap, 720p, and batch.
    poll = client.post(f"/api/collections/{cid}/subscription/poll").json()
    assert poll["submitted"] == 2
    assert poll["skipped"] >= 3

    # Worker ingests real sample.mkv bytes with hardsub_zh_hans (no subtitle fetch, no manual confirm).
    library._work_once()
    col = client.get(f"/api/collections/{cid}").json()
    assert col["progress"]["published"] == 2
    assert col["progress"]["subtitled"] == 2
    rows_by_key = {r["key"]: r for r in col["report"]["rows"]}
    assert rows_by_key["S01E01"]["published"] is True
    assert rows_by_key["S01E01"]["subtitle_assumed"] == "hardsub_zh_hans"
    assert rows_by_key["S01E01"]["tier"] == "web"
    assert rows_by_key["S01E01"]["revision"] == 1
    assert Path(rows_by_key["S01E01"]["destination"]).read_bytes() == SAMPLE_MKV.read_bytes()

    # Per-episode retirement: E01 & E02 single-episode transfers are individually ready to
    #    retire on publish even while S01E03..S01E06 have not aired yet!
    vers = ledger.active_versions(data_dir, cid)
    assert set(vers.keys()) == {"S01E01", "S01E02"}
    assert vers["S01E01"]["tier"] == "web"
    assert vers["S01E01"]["release_group"] == "喵萌奶茶屋"
    assert col["report"]["complete"] is False
    t_rows = transfer_service.list_transfers(data_dir, library.config(), cid)
    assert len(t_rows) == 2
    for trow in t_rows:
        assert trow["link_role"] == "episode"
        assert retirement._transfer_ready(library.collection(cid), trow, col["report"], data_dir) is True

    # Dynamic append: adopt S01E07 & S01E08 (cour extension) without changing owner_key.
    appended = [
        {"key": "S01E07", "season": 1, "episode": 7, "title": "航海日志 07", "date": "2026-11-14"},
        {"key": "S01E08", "season": 1, "episode": 8, "title": "航海日志 08", "date": "2026-11-21"},
    ]
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "get_episodes", lambda *args: appended)
        assert app.state.rss_poller.poll_subscription(cid)["polled"]
    assert tracking_service.get_subscription(library, cid)["expected_total"] == 8
    after_append = library.collection(cid)
    assert after_append["owner_key"] == owner_key
    assert [t["key"] for t in after_append["targets"]] == [
        "S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06", "S01E07", "S01E08"
    ]

    # 前半段在第 6 集标 FIN，但这一季已经扩到了 8 集。
    adv = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "fin", "episode": 6, "poll": True, "run_worker": True},
    )
    assert adv.status_code == 200, adv.text
    assert adv.json()["poll"]["submitted"] == 4
    assert adv.json()["collection"]["progress"]["published"] == 6
    events = library.store.all("SELECT detail FROM audit WHERE action='published' ORDER BY seq")
    assert [e["detail"] for e in events] == [
        "新入库 S01E01–S01E02（2 集），片单 2/6", "新入库 S01E03–S01E06（4 集），片单 6/8",
    ]

    # 即使前半段的宽限期已过，片单也要继续追更。
    after_cour = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "advance_clock", "days": 8},
    ).json()
    assert after_cour["completion"]["completed"] is False
    assert library.collection(cid)["lifecycle"] == "tracking"
    assert tracking_service.get_subscription(library, cid)["enabled"] is True

    # 留着第 7 集的缺口，确保仅由真正的末集 FIN 触发停订，宽限期从第 8 集算起。
    finale = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "next_episode", "episode": 8, "fin": True, "run_worker": True},
    ).json()
    assert finale["collection"]["progress"]["published"] == 7
    clock.advance(7 * 86400 - 1)
    assert app.state.rss_poller.poll_subscription(cid)["completed"] is False
    clock.advance(1)
    assert app.state.rss_poller.poll_subscription(cid)["completed"] is True
    final_col = client.get(f"/api/collections/{cid}").json()
    assert final_col["lifecycle"] == "aired"
    assert final_col["target_mode"] == "frozen"
    final_sub = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert final_sub["status"] == "completed"
    assert final_sub["enabled"] is False
    assert not tracking_service.adopt_appended_targets(
        library, final_col, available=[{"key": "S01E09", "season": 1, "episode": 9}]
    )


def test_end_marker_waits_for_expected_season_length(tmp_path):
    """已知全季有 8 集，元数据只列到第 6 集时，不能凭第 6 集的 END 停订。"""
    clock = ManualClock(1_791_000_000.0)
    app, _ = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    created = client.post("/api/subscriptions", json={**SUBSCRIPTION, "expected_total": 8}).json()
    cid = created["collection"]["id"]
    result = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [{"title": "[喵萌奶茶屋] 潮汐电台 - 06 [1080p][END]", "recipe": "rss_ep:1:6:1"}],
            "run_worker": True,
        },
    ).json()
    assert result["collection"]["progress"]["published"] == 1
    clock.advance(8 * 86400)
    assert app.state.rss_poller.poll_subscription(cid)["completed"] is False


def test_rss_poller_never_acquires_library_work_lock(tmp_path):
    # Verify interval & backoff helpers first.
    # 2026-10-05 12:00:00 UTC is Monday (weekday=0).
    mon_noon = 1791201600.0
    assert poller.next_poll_interval(0, mon_noon) == poller.AIR_DAY_INTERVAL
    assert poller.next_poll_interval(3, mon_noon) == poller.OFF_DAY_INTERVAL
    assert poller.backoff_seconds(1) == 120.0
    assert poller.backoff_seconds(2) == 240.0
    assert poller.backoff_seconds(10) == 3600.0

    app, _ = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    library: Library = app.state.library

    cid = client.post(
        "/api/subscriptions",
        json=SUBSCRIPTION,
    ).json()["collection"]["id"]

    # Hold library.work continuously on a separate thread while RssPoller polls!
    # If RssPoller ever touched library.work, this would deadlock.
    locked = threading.Event()
    release = threading.Event()

    def _hold_work_lock():
        with library.work:
            locked.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_work_lock, daemon=True)
    holder.start()
    assert locked.wait(timeout=2.0)
    try:
        started = time.monotonic()
        res = app.state.rss_poller.poll_now(cid)
        elapsed = time.monotonic() - started
        assert res["submitted"] == 2
        assert elapsed < 3.0
    finally:
        release.set()
        holder.join(timeout=2.0)


def test_tracking_dashboard_exclusive_badges_and_discovery_badge(tmp_path, monkeypatch):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library



    # Create one tracking subscription (3103 / 900022 潮汐电台) and one regular collection with failure.
    sub_res = client.post(
        "/api/subscriptions",
        json={
            **SEASON,
            "subject_id": "3103",
            "feeds": [FEED],
        },
    )
    sub_cid = sub_res.json()["collection"]["id"]
    client.post(f"/api/collections/{sub_cid}/subscription/poll")
    library._work_once()

    # Dashboard includes our tracked work & recent arrivals.
    dash = documented_get(client, "/api/tracking/dashboard", rs.TrackingDashboard)
    assert len(dash["schedule"]) == 7
    assert any(a["collection_id"] == sub_cid for a in dash["recent_arrivals"])
    assert "bd_radar" not in dash
    assert dash["tracking_summary"]["tracking_count"] >= 1

    # Discovery wall attaches archive_badge alongside existing plex status metadata.
    def wall_card():
        disc = client.get(
            "/api/discovery?year=2026&months=10,11,12&region=JP&types=TV,WEB&limit=24&page=1"
        ).json()
        assert "plex" in disc
        return next(it for it in disc["items"] if str(it.get("subject_id")) == "3103")

    card = wall_card()
    assert card["archive_badge"] is not None
    assert card["archive_badge"]["collection_id"] == sub_cid
    assert card["archive_badge"]["lifecycle"] == "tracking"
    assert card["archive_badge"]["published"] == 2
    assert card["archive_badge"]["total"] == 6
    assert card["archive_badge"]["source_tier"] == "web"
    assert card["in_library"] is True
    assert card["library_source"] == "web"

    # 就绪数和片库同一口径：没连 Plex 时文件和字幕都入库就算，连着 Plex 时要 Plex 扫到。
    # 暂停追更后，海报墙和首页都不再说「追更中」。
    assert (card["archive_badge"]["ready"], card["archive_badge"]["paused"]) == (2, False)
    seen = dict(kind="tv", rating_key="1", titles=["潮汐电台"], year="2026", ids=["tmdb:900022"], seasons={"1": [1]})
    with monkeypatch.context() as patch:
        patch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready", "message": ""}, [seen]))
        badge = wall_card()["archive_badge"]
        assert (badge["ready"], badge["published"], badge["total"]) == (1, 2, 6)

    def on_home():
        shelves = client.get("/api/spotlight").json()["shelves"]
        items = [item for shelf in shelves for item in shelf["items"]]
        return next(i["status"] for i in items if i["status"]["collection_id"] == sub_cid)

    assert (on_home()["airing"], on_home()["paused"], on_home()["picked"]) == (True, False, True)
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE subscriptions SET enabled=0, status='paused' WHERE collection_id=?", (sub_cid,))
    assert wall_card()["archive_badge"]["paused"] is True and on_home()["paused"] is True
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE subscriptions SET enabled=1, status='active' WHERE collection_id=?", (sub_cid,))

    # 待处理清单：订阅出错和片单卡住各算一条，不互相重复。
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE subscriptions SET last_error='RSS 503' WHERE collection_id=?", (sub_cid,))
    todo = documented_get(client, "/api/pending", rs.PendingList)["items"]
    assert [(i["kind"], i["collection_id"], i["action"]) for i in todo] == [("subscription", sub_cid, "poll")]
    assert "RSS 503" in todo[0]["message"]

    reg_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
        },
    ).json()["id"]
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE collections SET failure='磁盘空间不足' WHERE id=?", (reg_cid,))
    todo = client.get("/api/pending").json()["items"]
    assert {(i["kind"], i["collection_id"], i["action"]) for i in todo} == {
        ("subscription", sub_cid, "poll"), ("collection", reg_cid, "retry"),
    }


@pytest.mark.slow
def test_completion_survives_worker_updates_and_hiatus_guard(tmp_path):
    """Rule 1 (7d grace) & Rule 3 (21d inactivity) fire even after worker refreshes collection.updated;
    hiatus guard prevents Rule 3 from stopping a show with upcoming air_dates."""
    # Base epoch: 2026-12-01 UTC (after 900022's Oct-Nov 2026 air dates so Rule 3 isn't blocked by future dates)
    clock = ManualClock(1_796_083_200.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # --- Case A: Rule 1 (full 6/6 published + 7d grace) survives library._work_once() ---
    cid_a = client.post(
        "/api/subscriptions",
        json=SUBSCRIPTION,
    ).json()["collection"]["id"]

    # Deliver all 6 episodes WITHOUT [FIN] marker so Rule 1 (not Rule 2) is exercised.
    client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid_a,
            "action": "set",
            "entries": [
                {
                    "title": f"[喵萌奶茶屋] 潮汐电台 - {ep:02d} [1080p][WEB-DL][简中内嵌]",
                    "recipe": f"rss_ep:1:{ep}:1",
                }
                for ep in range(1, 7)
            ],
            "poll": True,
            "run_worker": True,
        },
    )
    assert client.get(f"/api/collections/{cid_a}").json()["progress"]["published"] == 6

    # Advance 8 days, then EXPLICITLY run archive-worker (which updates collections.updated = now!).
    clock.advance(8 * 86400)
    library.wake(cid_a)
    library._work_once()
    sub_a = tracking_service.get_subscription(library, cid_a, include_items=False)
    res_a = tracking_service.evaluate_completion(library, sub_a, library.collection(cid_a))
    assert res_a["completed"] is True
    assert "7 天宽限期" in res_a["reason"]
    assert "蓝光" not in res_a["reason"]
    dashboard = client.get("/api/tracking/dashboard").json()
    assert "bd_radar" not in dashboard
    summary = dashboard["tracking_summary"]
    assert summary["aired_count"] == 1
    aired, = summary["aired_items"]
    assert aired["collection_id"] == cid_a and aired["lifecycle"] == "aired"
    assert client.get("/api/pending").json()["total"] == 0

    # --- Case B: Rule 3 (21d inactivity) survives library._work_once() ---
    # Delete first collection and re-create a 2-episode partial run on 900022 (whose air dates are all in Oct-Nov 2026).
    client.delete(f"/api/collections/{cid_a}")
    cid_b = client.post(
        "/api/subscriptions",
        json=SUBSCRIPTION,
    ).json()["collection"]["id"]
    client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid_b, "action": "reset", "poll": True, "run_worker": True},
    )
    assert client.get(f"/api/collections/{cid_b}").json()["progress"]["published"] == 2

    # Advance 22 days AND run library._work_once() before evaluating Rule 3!
    clock.advance(22 * 86400)
    library.wake(cid_b)
    library._work_once()
    sub_b = tracking_service.get_subscription(library, cid_b, include_items=False)
    res_b = tracking_service.evaluate_completion(library, sub_b, library.collection(cid_b))
    assert res_b["completed"] is True
    assert "21 天无新集" in res_b["reason"]

    # --- Case C: Hiatus guard prevents Rule 3 when unpublished targets have upcoming air_dates ---
    clock_c = ManualClock(1_791_000_000.0)  # 2026-10-03
    app_c, _ = _make_demo_app(tmp_path / "hiatus", clock=clock_c)
    client_c = TestClient(app_c)
    lib_c: Library = app_c.state.library
    cid_c = client_c.post(
        "/api/subscriptions",
        json=SUBSCRIPTION,
    ).json()["collection"]["id"]
    client_c.post(f"/api/collections/{cid_c}/subscription/poll")
    lib_c._work_once()
    # Push S01E06's air_date far into the future (mid-cour hiatus) and advance 22 days.
    col_c = lib_c.collection(cid_c)
    hiatus_targets = [
        {**t, "date": "2026-12-20"} if t["key"] == "S01E06" else t for t in col_c["targets"]
    ]
    with lib_c.store.tx() as run:
        run("UPDATE collections SET targets=? WHERE id=?", (json.dumps(hiatus_targets), cid_c))
    clock_c.advance(22 * 86400)
    sub_c = tracking_service.get_subscription(lib_c, cid_c, include_items=False)
    res_c = tracking_service.evaluate_completion(lib_c, sub_c, lib_c.collection(cid_c))
    assert res_c["completed"] is False


def test_same_round_dedup_and_in_flight_v2_gating(tmp_path):
    """Same round picks only 1 optimal candidate per target_key; in-flight v1 blocks v2."""
    clock = ManualClock(1_791_000_000.0)
    app, _ = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)

    cid = client.post(
        "/api/subscriptions",
        json={
            **SEASON,
            "feeds": [{**FEED, "subgroup_name": "GroupA"}],
            "allow_v2_replace": False,
        },
    ).json()["collection"]["id"]

    # 1) Feed simultaneously contains [GroupA][02], [GroupA][02v2], [GroupB][02] with installed={}
    #    and both v2 toggles OFF -> MUST submit strictly 1 item (best candidate) and skip the rest!
    adv = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 02 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:1"},
                {"title": "[GroupA] 潮汐电台 - 02v2 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:2"},
                {"title": "[GroupB] 潮汐电台 - 02 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:1"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv["poll"]["submitted"] == 1
    assert adv["poll"]["skipped"] == 2

    # 2) Now test in-flight v1 blocking v2: submit ONLY [GroupA][01] without running worker (so it stays in-flight),
    #    then push [GroupA][01v2] -> MUST be skipped as 'skipped_in_flight' (never bypassing v2开关 or causing MAPPING_CONFLICT).
    adv_v1 = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 01 [1080p][WEB-DL]", "recipe": "rss_ep:1:1:1"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv_v1["poll"]["submitted"] == 1

    adv_v2_inflight = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 01v2 [1080p][WEB-DL]", "recipe": "rss_ep:1:1:2"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv_v2_inflight["poll"]["submitted"] == 0
    assert adv_v2_inflight["poll"]["submitted_v2"] == 0
    sub_detail = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    v2_item = next(it for it in sub_detail["items"] if "01v2" in it["title"])
    assert v2_item["verdict"] == "skipped_in_flight"


def test_fixed_season_subscription_ingests_releases_labelled_s2(tmp_path):
    app, data_dir = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    # 只能指定所订的那一季，预览和保存都拦下，也不留下片单。
    wrong = {**SUBSCRIPTION, "rules": {"season": 2}}
    for path in ("/api/subscriptions/preview", "/api/subscriptions"):
        res = client.post(path, json=wrong)
        assert (res.status_code, res.json()["detail"]) == (422, "季号须是所订的第 1 季，不能填第 2 季")
    assert client.get("/api/collections").json()["items"] == []

    created = client.post("/api/subscriptions", json={**SUBSCRIPTION, "rules": {"season": 1}}).json()
    assert created["subscription"]["rules"]["season"] == 1
    cid = created["collection"]["id"]
    title = "[喵萌奶茶屋] 潮汐电台 第二季 / Tide Radio S2 - 02 [1080p][WEB-DL]"
    pushed = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid, "action": "set", "run_worker": True,
            "entries": [{"title": title, "recipe": "rss_ep:2:2:1"}],
        },
    ).json()
    assert pushed["poll"]["submitted"] == 1
    # 下载完核对文件时还认得这条指定。
    library = app.state.library
    (row,) = transfer_service.list_transfers(data_dir, library.config(), cid)
    assert transfer_service._link_meta(row)["season_fixed"] is True
    assert set(ledger.active_versions(data_dir, cid)) == {"S01E02"}


def test_subscription_token_never_leaked_and_preserved_on_put(tmp_path):
    """API responses never return plaintext RSS tokens, and PUT edits preserve stored tokens."""
    app, _ = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    library: Library = app.state.library

    secret = "TOPSECRETTOKEN987654"
    secret_url = f"https://mikanani.me/RSS/Bangumi?bangumiId=9004&token={secret}&subgroupid=382"

    res = client.post(
        "/api/subscriptions",
        json={
            **SEASON,
            "feeds": [{**FEED, "url": secret_url}],
            "episode_offset": 12,
            "skip_specials": False,
            "auto_complete_days": 30,
        },
    )
    assert res.status_code == 200
    assert secret not in res.text
    cid = res.json()["collection"]["id"]
    assert res.json()["subscription"]["has_secret"] is True
    masked_url = res.json()["subscription"]["feeds"][0]["url"]
    assert "token=***" in masked_url

    # Check every read endpoint leaks ZERO plaintext secret.
    for path in (
        f"/api/collections/{cid}/subscription",
        f"/api/collections/{cid}",
        "/api/collections",
        "/api/tracking/dashboard",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert secret not in resp.text, f"Secret leaked in {path}"

    # PUT editing exclude_regex while sending back the masked URL MUST keep the stored real token!
    put_res = client.put(
        f"/api/collections/{cid}/subscription",
        json={
            "feeds": [{**FEED, "url": masked_url}],
            "rules": {"exclude_regex": "CHT", "skip_batches": True},
        },
    )
    assert put_res.status_code == 200
    assert secret not in put_res.text
    internal = tracking_service.get_subscription(
        library, cid, include_items=False, include_secrets=True
    )
    assert internal["feeds"][0]["url"] == secret_url
    assert internal["episode_offset"] == 12
    assert not internal["skip_specials"]
    assert internal["auto_complete_days"] == 30
    assert secret not in str(library.store.all("SELECT detail FROM audit WHERE collection_id=?", (cid,)))

    # Sending an empty URL on edit also preserves the stored secret URL.
    put_blank = client.put(
        f"/api/collections/{cid}/subscription",
        json={
            "feeds": [{**FEED, "url": ""}],
            "rules": {"exclude_regex": "BIG5", "skip_batches": True},
        },
    )
    assert put_blank.status_code == 200
    internal2 = tracking_service.get_subscription(
        library, cid, include_items=False, include_secrets=True
    )
    assert internal2["feeds"][0]["url"] == secret_url


def test_poller_isolation_paused_force_archive_conflict_and_dual_badges(tmp_path, monkeypatch):
    """Single-sub exception isolation, paused force-poll status preservation,
    archive BD 409 guard, delete lifecycle preservation, dual decision+fault badges,
    and Season 2 discovery badge isolation."""
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # 1) Create tracking subscription
    sub_cid = client.post(
        "/api/subscriptions",
        json=SUBSCRIPTION,
    ).json()["collection"]["id"]

    # 2) Unexpected exception inside fetch_feed is caught & backed off without crashing poller.
    orig_fetch = feeds.fetch_feed
    monkeypatch.setattr(feeds, "fetch_feed", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    err_res = app.state.rss_poller.poll_subscription(sub_cid, force=True)
    assert err_res["status"] == "error"
    assert "boom" in err_res["error"]
    sub_after_err = tracking_service.get_subscription(library, sub_cid, include_items=False)
    assert sub_after_err["next_poll_at"] > clock.now()
    monkeypatch.setattr(feeds, "fetch_feed", orig_fetch)

    # 3) Pause subscription (enabled=False), then force-poll -> status stays 'paused' (NOT 'active'!).
    client.put(
        f"/api/collections/{sub_cid}/subscription",
        json={
            "feeds": [FEED],
            "enabled": False,
        },
    )
    paused_poll = app.state.rss_poller.poll_subscription(sub_cid, force=True)
    assert paused_poll["status"] == "paused"
    assert tracking_service.get_subscription(library, sub_cid, include_items=False)["status"] == "paused"

    # 4) Same collection with BOTH a subscription error AND a media fault:
    #    each is listed on its own; transient SUBTITLE_RATE_LIMIT ignored.
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute(
            "UPDATE subscriptions SET enabled=1, status='error', last_error='503' WHERE collection_id=?",
            (sub_cid,),
        )
        conn.execute(
            "UPDATE collections SET report=? WHERE id=?",
            (json.dumps({"issues": [{"code": "SUBTITLE_RATE_LIMIT", "message": "限流"}]}), sub_cid),
        )
    todo = client.get("/api/pending").json()["items"]
    assert [i["kind"] for i in todo] == ["subscription"]

    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE collections SET failure='磁盘已满' WHERE id=?", (sub_cid,))
    todo = client.get("/api/pending").json()["items"]
    assert [i["kind"] for i in todo] == ["subscription", "collection"]

    # 5) Delete subscription when lifecycle is 'aired' -> preserves 'aired' and logs 'tracking_deleted'.
    with closing(sqlite3.connect(data_dir / "library.sqlite3")) as conn, conn:
        conn.execute("UPDATE collections SET lifecycle='aired', failure=NULL WHERE id=?", (sub_cid,))
    del_res = client.delete(f"/api/collections/{sub_cid}/subscription")
    assert del_res.status_code == 200
    assert library.collection(sub_cid)["lifecycle"] == "aired"
    audit_actions = [
        r["action"]
        for r in library.store.all("SELECT action FROM audit WHERE collection_id=?", (sub_cid,))
    ]
    assert "tracking_deleted" in audit_actions

    # 6) Archive BD collection conflict: POST /api/subscriptions returns 409 when archive has installed BDRip.
    bd_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
        },
    ).json()["id"]
    with operations_db(data_dir) as opdb:
        ledger.record_installed_version(
            opdb, bd_cid, "S01E01", source="/dl/bd.mkv", dest="/tv/bd.mkv", tier="bdrip"
        )
        opdb.commit()
    conflict_res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9001",
                    "subgroup_id": "382",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9001&subgroupid=382",
                }
            ],
        },
    )
    assert conflict_res.status_code == 409

    # 7) Discovery Season 2 guard: a Season 2 collection without link_source MUST NOT badge a Season 1 card.
    from backend.catalog import discovery

    s2_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": ["S02E01", "S02E02"],
        },
    ).json()["id"]
    assert s2_cid != bd_cid
    # Remove the S1 collection row and verify S2 alone does NOT match by title+year!
    client.delete(f"/api/collections/{bd_cid}")
    enriched = discovery._attach_library_state(
        data_dir,
        [{"subject_id": 99999, "title": "星轨档案", "original_title": "星軌の記録", "date": "2023-04-01", "type": "TV"}],
        {"mode": "demo"},
        library=None,
    )
    assert "archive_badge" not in enriched[0]
    assert enriched[0]["in_library"] is False


def test_a_subscription_with_nothing_in_motion_waits_for_rss_instead_of_a_timer(tmp_path):
    # Mid-season, the aired episodes are in the library and their downloads cleaned up;
    # the rest have not aired. Nothing changes until RSS finds the next one, so the order
    # is not checked on a timer (it used to be every 5 seconds until the season ended).
    from backend.library import UNTIL_WOKEN
    from backend.transfers.store import db as transfer_db

    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library
    created = client.post(
        "/api/subscriptions",
        json={
            **SUBSCRIPTION,
            "rules": {"skip_batches": True},
            "episode_offset": 0,
            "start_episode": 1,
            "skip_specials": True,
        },
    ).json()
    cid = created["collection"]["id"]

    def next_run():
        return library.store.one("SELECT next_run FROM collections WHERE id=?", (cid,))[
            "next_run"
        ]

    assert client.post(f"/api/collections/{cid}/subscription/poll").json()["submitted"] == 2
    assert library._work_once()
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] == 2
    # Still downloading or cleaning up: checked again soon, as before.
    assert next_run() < UNTIL_WOKEN

    # The source cleanup retires both downloads (in live mode it does so right after
    # publishing; the demo downloader keeps them).
    with transfer_db(data_dir, "demo") as conn:
        conn.execute("UPDATE transfers SET status='retired'")
    library.wake(cid)
    assert library._work_once()
    report = client.get(f"/api/collections/{cid}").json()["report"]
    assert report["progress"]["published"] == 2
    assert next_run() == UNTIL_WOKEN
    clock.advance(7 * 86400)
    assert not library._work_once()

    # RSS finds the next episode and wakes the order; it runs at once.
    advanced = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "fin", "episode": 3, "poll": True},
    )
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["poll"]["submitted"] >= 1
    assert next_run() == 0
    assert library._work_once()
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] >= 3
    assert next_run() < UNTIL_WOKEN


def test_subtitle_setting_changed_during_refresh_replans_retired_downloads(tmp_path, monkeypatch):
    from backend.transfers.store import db as transfer_db

    app, data_dir = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    library = app.state.library
    client = TestClient(app)
    cid = client.post("/api/subscriptions", json=SUBSCRIPTION).json()["collection"]["id"]
    url = f"/api/collections/{cid}/subscription"
    assert client.post(url + "/poll").json()["submitted"] == 2
    assert library._work_once()
    assert library.collection(cid)["report"]["rows"][0]["subtitle_assumed"] == "hardsub_zh_hans"
    with transfer_db(data_dir, "demo") as conn:
        conn.execute("UPDATE transfers SET status='retired'")
    library.wake(cid)
    save = library._save_refresh
    ready, resume = threading.Event(), threading.Event()

    def before_save(*args):
        ready.set()
        assert resume.wait(10)
        save(*args)

    monkeypatch.setattr(library, "_save_refresh", before_save)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(library._work_once)
        try:
            assert ready.wait(10)
            assert client.put(url, json={"subtitle_assumption": "detect"}).status_code == 200
        finally:
            resume.set()
        assert task.result(timeout=10)
    assert library._work_once()
    assert not library.collection(cid)["report"]["rows"][0].get("subtitle_assumed")


def test_subscribing_to_a_later_part_reopens_the_archived_season(tmp_path):
    app, _ = _make_demo_app(tmp_path)
    client = TestClient(app)
    library = app.state.library
    archive = library.create(**selection.resolve(library, SEASON), lifecycle="archived")
    cid = archive["id"]
    # 前半已收齐，收藏片单把尚未开始收的后半段排除在就绪进度外。
    report = {
        "complete": True,
        "rows": [
            {"key": key, "published": True, "subtitle_satisfied": True}
            for key in SEASON["keys"][:3]
        ],
        "later": SEASON["keys"][3:],
    }
    with library.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), cid))

    res = client.post("/api/subscriptions", json={**SUBSCRIPTION, "start_episode": 4})
    assert res.status_code == 200, res.text
    assert res.json()["collection"]["id"] == cid
    detail = client.get(f"/api/collections/{cid}").json()
    assert detail["subscription"]["enabled"] and detail["subscription"]["start_episode"] == 4
    assert (detail["lifecycle"], detail["target_mode"]) == ("tracking", "dynamic")
    assert not detail["report"]["complete"] and not detail["report"].get("later")
    assert detail["readiness"]["stages"] == {"ready": 3, "waiting": 3}
    dashboard = client.get("/api/tracking/dashboard").json()
    assert dashboard["tracking_summary"]["tracking_count"] == 1
    (card,) = [item for day in dashboard["schedule"] for item in day["items"]]
    assert (card["collection_id"], card["published"], card["total"]) == (cid, 3, 6)


def test_tracking_progress_only_counts_episodes_being_downloaded(tmp_path):
    from backend.transfers.store import db as transfer_db

    app, data_dir = _make_demo_app(tmp_path)
    client = TestClient(app)
    res = client.post("/api/subscriptions", json={**SUBSCRIPTION, "start_episode": 4, "episode_offset": 3})
    cid = res.json()["collection"]["id"]
    url = f"/api/collections/{cid}"
    assert client.post(url + "/subscription/poll").json()["submitted"] == 2
    # 下载器已更新，片单还没重新入库核对。仅第 5 集在下，第 6 集尚无任务。
    with transfer_db(data_dir, "demo") as conn:
        conn.execute("UPDATE transfers SET status='retired'")
        conn.execute("""UPDATE transfers SET status='downloading' WHERE id IN (
                        SELECT transfer_id FROM links WHERE json_extract(target_keys, '$[0]')='S01E05')""")

    detail = client.get(url).json()["readiness"]
    assert detail["stages"] == {"downloading": 1, "waiting": 5}
    assert [e["key"] for e in detail["episodes"] if e["stage"] == "downloading"] == ["S01E05"]
    (card,) = client.get("/api/tracking/dashboard").json()["collections"]
    assert card["readiness"] == detail


def test_existing_season_collection_keeps_its_folder(tmp_path):
    app, _ = _make_demo_app(tmp_path)
    client = TestClient(app)
    library: Library = app.state.library
    archive = library.create(**selection.resolve(library, SEASON))
    tv_root = library.config()["tv_root"]
    assert library.config()["tracking_root"] == ""
    assert library_root_for(library.config(), "tv", tracking=True) == tv_root
    assert archive["library_root"] == tv_root

    bangumi = tmp_path / "Bangumi"
    saved = client.put("/api/settings", json={"tracking_root": str(bangumi)})
    assert saved.status_code == 200, saved.text
    config = library.config()
    assert Path(library_root_for(config, "tv", tracking=True)) == bangumi
    assert library_root_for(config, "movie", tracking=True) == config["movie_root"]
    assert library_root_for(config, "tv") == tv_root
    assert library_root(config, {"work": archive["work"]}) == Path(tv_root).resolve()
    probe = client.post("/api/settings/test", json={"service": "tracking_root", "draft": {}})
    assert probe.status_code == 200 and probe.json()["ok"] is True
    res = client.post("/api/subscriptions", json=SUBSCRIPTION)
    assert res.status_code == 200, res.text
    assert res.json()["collection"]["id"] == archive["id"]
    assert res.json()["collection"]["kind"] == "tracking"
    assert res.json()["collection"]["target_mode"] == "dynamic"
    assert res.json()["collection"]["library_root"] == tv_root
    assert library_root(config, res.json()["collection"]) == Path(tv_root).resolve()

    # Without a separate folder the directory test explains where tracked shows go.
    client.put("/api/settings", json={"tracking_root": ""})
    probe = client.post("/api/settings/test", json={"service": "tracking_root", "draft": {}})
    assert probe.json() == {
        "ok": True,
        "message": "未单独设置追番目录，将使用「设置 → 目录与入库」中的剧集库目录",
    }
