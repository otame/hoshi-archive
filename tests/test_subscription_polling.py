"""订阅轮询的停止条件、并发保护、失败恢复与敏感信息处理。"""

import json
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from tracking_fixtures import FEED as FEED_A
from tracking_fixtures import SEASON

from backend.app import create_app
from backend.clock import ManualClock
from backend.settings import mask_feed_url
from backend.tracking import demo
from backend.tracking import feeds as feed_mod
from backend.tracking import poller as poller_mod
from backend.tracking import service as tracking_service
from backend.transfers import service as transfer_service
from backend.transfers.torrents import TransferError

pytestmark = pytest.mark.integration

NOW = 1_791_000_000.0
FEED_B = {
    "type": "mikan",
    "bangumi_id": "9005",
    "subgroup_id": "583",
    "subgroup_name": "北宇治字幕组",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9005&subgroupid=583",
}
STORED_A = {**FEED_A, "etag": "", "last_modified": ""}
STORED_B = {**FEED_B, "etag": "", "last_modified": ""}


@pytest.fixture
def env(tmp_path):
    clock = ManualClock(NOW)
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock)
    return app, TestClient(app), app.state.library


def _subscribe(client, feeds=(FEED_A,), **extra) -> dict:
    res = client.post(
        "/api/subscriptions",
        json={**SEASON, "feeds": list(feeds), **extra},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _sub_row(library, cid) -> dict:
    row = dict(library.store.one("SELECT * FROM subscriptions WHERE collection_id=?", (cid,)))
    row["feeds"] = json.loads(row["feeds"])
    return row


def _audit(library, cid, action=None) -> list[tuple[str, str]]:
    rows = library.store.all(
        "SELECT action, detail FROM audit WHERE collection_id=? ORDER BY seq", (cid,)
    )
    return [(r["action"], r["detail"]) for r in rows if action is None or r["action"] == action]


def _feed_items(library) -> list[dict]:
    rows = library.store.all(
        "SELECT title, verdict, reason, transfer_id, seen_at FROM feed_items ORDER BY rowid"
    )
    return [dict(r) for r in rows]


def _held_by_another_thread(lock) -> bool:
    result = []

    def probe():
        if lock.acquire(blocking=False):
            lock.release()
            result.append(False)
        else:
            result.append(True)

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return result[0]


class FeedScript:
    """按源模拟响应或异常，记录轮询复用的 HTTP 验证器。"""

    def __init__(self, behaviours: dict):
        self.behaviours = behaviours
        self.calls: list[dict] = []

    def __call__(self, feed_spec, config, **kwargs):
        self.calls.append({"feed": dict(feed_spec), **kwargs})
        behaviour = self.behaviours[feed_spec["bangumi_id"]]
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE collections SET state='paused'",
        "UPDATE collections SET cancelled=1",
    ],
)
def test_unforced_poll_skips_stopped_collection(env, monkeypatch, sql):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run(sql)
    before = _sub_row(library, cid)
    script = FeedScript({})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)

    assert not app.state.rss_poller.poll_subscription(cid)["polled"]
    assert script.calls == []
    assert _sub_row(library, cid) == before
    assert _feed_items(library) == []


def test_poll_all_feeds_failing_records_error_with_backoff(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client, feeds=(FEED_A, FEED_B))
    cid = created["collection"]["id"]
    secret_msg = "Mikan 请求失败：https://mikanani.me/RSS/MyBangumi?token=SECRET123"
    script = FeedScript(
        {"9004": TransferError("FEED_HTTP", secret_msg, 502), "9005": OSError("连接被重置")}
    )
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    poller = app.state.rss_poller

    out = poller.poll_subscription(cid, force=True)

    err = mask_feed_url(secret_msg)
    assert "SECRET123" not in err
    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "not_modified": 0,
        "status": "error",
        "error": err,
    }
    row = _sub_row(library, cid)
    assert row["status"] == "error"
    assert row["last_error"] == err
    assert row["last_polled_at"] == NOW
    assert row["next_poll_at"] == NOW + 120
    assert row["last_item_at"] == 0
    assert row["feeds"] == [STORED_A, STORED_B]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]
    # Both feeds were attempted, each with its stored validators.
    assert [c["feed"]["bangumi_id"] for c in script.calls] == ["9004", "9005"]
    assert [(c["etag"], c["last_modified"]) for c in script.calls] == [("", ""), ("", "")]

    # A second identical failure doubles the backoff but does not re-log the same error.
    out2 = poller.poll_subscription(cid, force=True)
    assert out2["status"] == "error"
    assert _sub_row(library, cid)["next_poll_at"] == NOW + 240
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]

    # Recovery clears the backoff and the stored error.
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        FeedScript(
            {
                "9004": {"status": 304, "items": [], "etag": "", "last_modified": ""},
                "9005": {"status": 304, "items": [], "etag": "", "last_modified": ""},
            }
        ),
    )
    # Ordinary polling must retry a failed subscription without a forced refresh.
    out3 = poller.poll_subscription(cid)
    assert out3 == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "not_modified": 2,
        "completed": False,
        "status": "active",
    }
    assert _sub_row(library, cid)["last_error"] == ""

    # A new outage starts from the first backoff interval again.
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    assert poller.poll_subscription(cid)["status"] == "error"
    assert _sub_row(library, cid)["next_poll_at"] == NOW + 120


@pytest.mark.parametrize("stored_status, expected", [("active", "paused"), ("completed", "completed")])
def test_forced_poll_keeps_disabled_subscription_inactive_through_recovery(
    env, monkeypatch, stored_status, expected
):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run("UPDATE subscriptions SET enabled=0, status=?", (stored_status,))
    poll = app.state.rss_poller.poll_subscription
    script = FeedScript({"9004": ValueError("坏的 XML")})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    before = _sub_row(library, cid)
    assert not poll(cid)["polled"]
    assert script.calls == [] and _sub_row(library, cid) == before
    assert _feed_items(library) == []
    failed = poll(cid, force=True)
    assert failed["status"] == _sub_row(library, cid)["status"] == expected
    assert failed["error"] == "坏的 XML"

    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}}),
    )
    recovered = poll(cid, force=True)
    row = _sub_row(library, cid)
    assert recovered["status"] == row["status"] == expected
    assert "error" not in recovered and not row["last_error"] and not row["enabled"]


def test_poll_partial_failure_preserves_validators_through_recovery(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client, feeds=(FEED_A, FEED_B))
    cid = created["collection"]["id"]
    air_weekday = created["subscription"]["air_weekday"]
    previous = {**STORED_A, "etag": "oldA", "last_modified": "oldLMA"}
    with library.store.tx() as run:
        run("UPDATE subscriptions SET feeds=? WHERE collection_id=?", (json.dumps([previous, STORED_B]), cid))
    script = FeedScript(
        {
            "9004": ValueError("坏的 XML"),
            "9005": {"status": 304, "items": [], "etag": "E2", "last_modified": "LM2"},
        }
    )
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    poller = app.state.rss_poller

    out = poller.poll_subscription(cid, force=True)

    partial = "部分源异常：坏的 XML"
    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "not_modified": 1,
        "completed": False,
        "status": "active",
        "error": partial,
    }
    row = _sub_row(library, cid)
    assert row["status"] == "active"
    assert row["last_error"] == partial
    assert row["last_polled_at"] == NOW
    assert row["next_poll_at"] == NOW + poller_mod.next_poll_interval(air_weekday, NOW)
    assert row["feeds"] == [previous, {**STORED_B, "etag": "E2", "last_modified": "LM2"}]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", partial)]

    # Stored validators are sent back on the next poll; the same partial error is not re-logged.
    out2 = poller.poll_subscription(cid, force=True)
    assert out2["error"] == partial
    assert [(c["etag"], c["last_modified"]) for c in script.calls[2:]] == [
        ("oldA", "oldLMA"), ("E2", "LM2")
    ]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", partial)]

    # The recovered feed sends only Last-Modified, the unchanged one only ETag.
    script.behaviours = {
        "9004": {"status": 200, "items": [], "etag": "", "last_modified": "newLMA"},
        "9005": {"status": 304, "items": [], "etag": "newB"},
    }
    out = poller.poll_subscription(cid, force=True)
    assert out["not_modified"] == 1
    assert "error" not in out
    assert _sub_row(library, cid)["feeds"] == [
        {**STORED_A, "etag": "oldA", "last_modified": "newLMA"},
        {**STORED_B, "etag": "newB", "last_modified": "LM2"},
    ]


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_poll_cannot_apply_old_feed_after_subscription_changes(env, monkeypatch, change):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    fetch = feed_mod.fetch_feed

    def change_during_fetch(*args, **kwargs):
        data = fetch(*args, **kwargs)
        path = f"/api/collections/{cid}/subscription"
        if change == "edit":
            client.put(path, json={"enabled": False, "feeds": [FEED_B]}).raise_for_status()
        else:
            client.delete(path).raise_for_status()
        return data

    monkeypatch.setattr(feed_mod, "fetch_feed", change_during_fetch)
    result = app.state.rss_poller.poll_subscription(cid)
    assert transfer_service.list_transfers(library.folder, library.config(), cid) == []
    assert result["submitted"] == 0 and not result.get("error")
    assert not _feed_items(library) and not _audit(library, cid, "tracking_error")
    if change == "edit":
        row = _sub_row(library, cid)
        assert not row["enabled"] and row["status"] == "paused"
        assert row["feeds"] == [STORED_B] and row["next_poll_at"] == 0
    else:
        assert tracking_service.get_subscription(library, cid) is None


def test_poll_submit_errors_mark_items_and_report_partial_error(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    secret = "qB 拒绝 http://qb.local/api?token=SECRET9"

    def failing_submit(*args, **kwargs):
        raise TransferError("QB_DOWN", secret, 502)

    fetch = feed_mod.fetch_feed

    def conditional(*args, **kwargs):
        if kwargs["etag"] or kwargs["last_modified"]:
            return {"status": 304, "items": []}
        return {**fetch(*args, **kwargs), "etag": "v1", "last_modified": "today"}

    monkeypatch.setattr(feed_mod, "fetch_feed", conditional)
    poll = app.state.rss_poller.poll_subscription
    with monkeypatch.context() as temporary:
        temporary.setattr(transfer_service, "submit", failing_submit)
        out = poll(cid, force=True)

    reason = mask_feed_url(secret)
    assert "SECRET9" not in reason
    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 3,
        "not_modified": 0,
        "completed": False,
        "status": "active",
        "error": "部分源异常：" + reason,
    }
    items = _feed_items(library)
    failed = [i for i in items if i["verdict"] == "submit_error"]
    assert [i["reason"] for i in failed] == [reason, reason]
    assert all(i["transfer_id"] is None for i in items)
    assert _audit(library, cid, "tracking_hit") == []
    row = _sub_row(library, cid)
    assert row["last_item_at"] == 0
    assert row["last_error"] == "部分源异常：" + reason

    assert poll(cid, force=True)["submitted"] == 2
    assert poll(cid)["not_modified"] == 1
    assert len(transfer_service.list_transfers(library.folder, library.config(), cid)) == 2


def test_poll_commits_hits_and_wakes_collection_after_submission(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    air_weekday = created["subscription"]["air_weekday"]
    submitted = []
    woken = []
    real_submit = transfer_service.submit

    def spy_submit(folder, config, collection, body):
        assert _held_by_another_thread(library.guard)
        result = real_submit(folder, config, collection, body)
        submitted.append(body["title"])
        return result

    real_wake = library.wake

    def spy_wake(collection_id, audit=None):
        woken.append((collection_id, len(submitted)))
        return real_wake(collection_id, audit)

    monkeypatch.setattr(transfer_service, "submit", spy_submit)
    monkeypatch.setattr(library, "wake", spy_wake)
    poller = app.state.rss_poller

    out = poller.poll_subscription(cid, force=True)

    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 2,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 3,
        "not_modified": 0,
        "completed": False,
        "status": "active",
    }
    assert len(submitted) == 2 and woken == [(cid, 1), (cid, 2)]
    assert _audit(library, cid, "tracking_hit") == [
        ("tracking_hit", f"S01E01 · {submitted[0]}"),
        ("tracking_hit", f"S01E02 · {submitted[1]}"),
    ]
    items = [i for i in _feed_items(library) if i["verdict"] == "submit"]
    transfers = {
        t["id"]: t for t in transfer_service.list_transfers(library.folder, library.config(), cid)
    }
    assert len(items) == 2 and {i["transfer_id"] for i in items} == set(transfers)
    assert sorted(json.loads(t["link_target_keys"])[0] for t in transfers.values()) == [
        "S01E01",
        "S01E02",
    ]
    row = _sub_row(library, cid)
    assert row["status"] == "active"
    assert row["last_error"] == ""
    assert row["last_polled_at"] == NOW
    assert row["last_item_at"] == NOW
    assert row["next_poll_at"] == NOW + poller_mod.next_poll_interval(air_weekday, NOW)
    assert row["feeds"][0]["etag"]
    assert _audit(library, cid, "tracking_error") == []


def test_failed_second_fetch_keeps_all_feeds_for_retry_and_masks_secret(env, monkeypatch):
    app, client, library = env
    second = {**FEED_B, "etag": "E2"}
    third = {"type": "mikan", "bangumi_id": "9006", "backup": True, "last_modified": "LM3"}
    cid = _subscribe(client, feeds=(FEED_A, second, third))["collection"]["id"]
    original = _sub_row(library, cid)["feeds"]
    script = FeedScript(
        {
            "9004": {"status": 304, "items": [], "etag": "E1", "last_modified": ""},
            "9005": RuntimeError("boom https://mikanani.me/RSS/MyBangumi?token=SECRET123"),
        }
    )
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    poller = app.state.rss_poller

    out = poller.poll_subscription(cid, force=True)

    err = mask_feed_url("轮询异常：boom https://mikanani.me/RSS/MyBangumi?token=SECRET123")[:300]
    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "not_modified": 0,
        "status": "error",
        "error": err,
    }
    row = _sub_row(library, cid)
    assert "SECRET123" not in err
    assert [c["feed"] for c in script.calls] == original[:2]
    assert row["feeds"] == [{**STORED_A, "etag": "E1"}, *original[1:]]
    assert row["status"] == "error"
    assert row["last_error"] == err
    assert row["next_poll_at"] == NOW + 120
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]

    script.calls.clear()
    script.behaviours = dict.fromkeys(("9004", "9005", "9006"), {"status": 304, "items": []})
    recovered = poller.poll_subscription(cid)
    assert recovered["status"] == "active" and recovered["not_modified"] == 3
    assert [c["feed"] for c in script.calls] == row["feeds"]
    assert [(c["etag"], c["last_modified"]) for c in script.calls] == [
        ("E1", ""), ("E2", ""), ("", "LM3")
    ]


def test_interrupted_poll_retries_unprocessed_items_with_previous_validators(env, monkeypatch):
    app, client, library = env
    original = {**FEED_A, "etag": "old", "last_modified": "yesterday"}
    cid = _subscribe(client, feeds=(original, FEED_B))["collection"]["id"]
    poller = app.state.rss_poller
    demo_fetch = feed_mod.fetch_feed
    interrupted = False

    def conditional(feed, config, **kwargs):
        nonlocal interrupted
        if feed["bangumi_id"] == FEED_B["bangumi_id"]:
            if not interrupted:
                interrupted = True
                raise RuntimeError("second feed interrupted")
            return {"status": 200, "items": []}
        if kwargs["etag"] == "new" or kwargs["last_modified"] == "today":
            return {"status": 304, "items": []}
        result = demo_fetch(feed, config, **kwargs)
        return {**result, "etag": "new", "last_modified": "today"}

    monkeypatch.setattr(feed_mod, "fetch_feed", conditional)
    assert poller.poll_subscription(cid)["status"] == "error"
    assert _feed_items(library) == []
    assert _sub_row(library, cid)["feeds"] == [original, STORED_B]

    recovered = poller.poll_subscription(cid)
    assert recovered["status"] == "active" and recovered["submitted"] == 2
    assert len(_feed_items(library)) == 5
    assert _sub_row(library, cid)["feeds"][0] == {
        **FEED_A, "etag": "new", "last_modified": "today"
    }
    assert poller.poll_subscription(cid)["not_modified"] == 1
    assert len(transfer_service.list_transfers(library.folder, library.config(), cid)) == 2


def test_interrupted_submission_keeps_first_hit_and_retries_only_the_rest(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    poller = app.state.rss_poller
    submit = poller._submit_episode
    accepted = []

    def interrupt_second(*args):
        if accepted:
            raise RuntimeError("第二集提交中断")
        transfer = submit(*args)
        accepted.append(transfer["id"])
        return transfer

    with monkeypatch.context() as patch:
        patch.setattr(poller, "_submit_episode", interrupt_second)
        assert poller.poll_subscription(cid)["status"] == "error"
    assert [r["transfer_id"] for r in _feed_items(library) if r["verdict"] == "submit"] == accepted
    assert not _sub_row(library, cid)["feeds"][0]["etag"]

    recovered = poller.poll_subscription(cid)
    assert recovered["status"] == "active" and recovered["submitted"] == 1
    transfers = transfer_service.list_transfers(library.folder, library.config(), cid)
    hits = [r for r in _feed_items(library) if r["verdict"] == "submit"]
    assert len(hits) == len(transfers) == 2
    assert {r["transfer_id"] for r in hits} == {t["id"] for t in transfers}


def test_unexpected_error_before_fetch_keeps_all_stored_feeds(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, feeds=(FEED_A, FEED_B))["collection"]["id"]

    def broken(*args, **kwargs):
        raise RuntimeError("x" * 400)

    monkeypatch.setattr(tracking_service, "adopt_appended_targets", broken)
    script = FeedScript({})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)

    out = app.state.rss_poller.poll_subscription(cid, force=True)

    assert out["status"] == "error"
    assert out["error"] == ("轮询异常：" + "x" * 400)[:300]
    assert len(out["error"]) == 300
    assert script.calls == []
    assert _sub_row(library, cid)["feeds"] == [STORED_A, STORED_B]


def test_unexpected_error_after_submissions_overrides_success(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]

    def late(*args, **kwargs):
        raise RuntimeError("late")

    monkeypatch.setattr(tracking_service, "evaluate_completion", late)
    poller = app.state.rss_poller

    out = poller.poll_subscription(cid, force=True)

    assert out == {
        "collection_id": cid,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "not_modified": 0,
        "status": "error",
        "error": "轮询异常：late",
    }
    # Work done before the failure stays: transfers, feed items and last_item_at.
    assert len(transfer_service.list_transfers(library.folder, library.config(), cid)) == 2
    assert len(_feed_items(library)) == 5
    row = _sub_row(library, cid)
    assert row["status"] == "error"
    assert row["last_item_at"] == NOW
    assert row["next_poll_at"] == NOW + 120
    assert row["feeds"][0]["etag"]


def test_upsert_validation_errors_are_reported_in_field_order(env):
    _app, _client, library = env
    invalid = [
        ("rules", {"resolution": "480p"}, "分辨率过滤仅支持 2160p / 1080p / 720p 或不限"),
        ("episode_offset", "x", "episode_offset 需要整数"),
        ("start_episode", 0, "start_episode 须在 1 至 2000 之间"),
        ("expected_total", True, "expected_total 需要整数"),
        ("air_weekday", 7, "air_weekday 须在 0 至 6 之间"),
        ("auto_complete_days", 2, "auto_complete_days 须在 3 至 180 之间"),
        ("subtitle_assumption", "softsub", "字幕形态声明无效"),
        ("allow_v2_replace", "yes", "allow_v2_replace 需要布尔值"),
        ("skip_specials", 1, "skip_specials 需要布尔值"),
        ("enabled", None, "enabled 需要布尔值"),
    ]
    body = dict(SEASON)
    body.update({key: value for key, value, _ in invalid})
    n_collections = library.store.one("SELECT COUNT(*) AS n FROM collections")["n"]
    for key, _value, message in invalid:
        with pytest.raises(HTTPException) as exc:
            tracking_service.upsert_subscription(library, dict(body))
        assert (exc.value.status_code, exc.value.detail) == (422, message)
        del body[key]
    # Without feeds and with nothing stored to fall back on, the feeds check fires last.
    with pytest.raises(HTTPException) as exc:
        tracking_service.upsert_subscription(library, dict(body))
    assert (exc.value.status_code, exc.value.detail) == (
        422,
        "请至少配置一个订阅来源（Mikan / AniBT / AnimeGarden / 自定义 RSS）",
    )
    # Validation happens before the tracking collection is created.
    assert library.store.one("SELECT COUNT(*) AS n FROM collections")["n"] == n_collections
    assert library.store.one("SELECT COUNT(*) AS n FROM subscriptions")["n"] == 0


def test_live_feed_cache_deduplicates_identical_url_within_ttl(monkeypatch):
    from types import SimpleNamespace

    feed_mod.clear_feed_cache()
    calls = []
    xml = demo.build_rss_xml(
        demo.default_entries("测试番", "喵萌奶茶屋", 1),
        "https://mikanani.me",
        "Mikan",
    )

    def fake_get_conditional(url, *, etag="", last_modified="", max_bytes=0):
        calls.append((url, etag, last_modified))
        return 200, xml, '"etag-1"', ""

    monkeypatch.setattr(
        feed_mod, "_mikan_http", lambda cfg: SimpleNamespace(get_conditional=fake_get_conditional)
    )
    spec = {
        "type": "mikan",
        "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9001&subgroupid=382",
    }
    first = feed_mod.fetch_feed(spec, {"mode": "live"}, mode="live", cache_ttl=60.0)
    second = feed_mod.fetch_feed(spec, {"mode": "live"}, mode="live", cache_ttl=60.0)
    assert len(calls) == 1
    assert first["status"] == 200 and second["items"] == first["items"]
    assert second["items"] is not first["items"]
    feed_mod.clear_feed_cache()


def test_pausing_after_first_submission_keeps_the_hit_in_poll_result(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    poller = app.state.rss_poller
    announce = poller._announce_hit

    def pause_after_hit(*args):
        announce(*args)
        client.put(f"/api/collections/{cid}/subscription", json={"enabled": False}).raise_for_status()

    monkeypatch.setattr(poller, "_announce_hit", pause_after_hit)
    result = poller.poll_subscription(cid)
    assert result["submitted"] == 1 and result["polled"] and result["status"] == "paused"
    assert len(transfer_service.list_transfers(library.folder, library.config(), cid)) == 1
    assert len(_feed_items(library)) == 1
