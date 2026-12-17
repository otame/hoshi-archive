"""追番轮询与订阅保存的特征测试：拆分长函数之前，把现有行为（返回值、数据库写入、
审计记录、副作用顺序、校验报错顺序）逐项钉住。

覆盖 ``RssPoller._poll_subscription_locked`` 与 ``service.upsert_subscription``
中此前没有测试走到的分支；断言的是当前行为本身，包括看起来不理想的地方。
"""

import json
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import catalog
from backend.app import create_app
from backend.clock import ManualClock
from backend.library import Library
from backend.settings import mask_feed_url
from backend.tracking import feeds as feed_mod
from backend.tracking import poller as poller_mod
from backend.tracking import rules as rule_mod
from backend.tracking import service as tracking_service
from backend.transfers import service as transfer_service
from backend.transfers.torrents import TransferError

NOW = 1_791_000_000.0
STAMP = "2026-10-03T04:00:00+00:00"
KEYS = ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"]
WORK_REF = {"provider": "tmdb", "kind": "tv", "source_id": "900022"}
FEED_A = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
}
FEED_B = {
    "type": "mikan",
    "bangumi_id": "9005",
    "subgroup_id": "583",
    "subgroup_name": "北宇治字幕组",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9005&subgroupid=583",
}
STORED_A = {
    "bangumi_id": "9004",
    "etag": "",
    "last_modified": "",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "type": "mikan",
    "url": FEED_A["url"],
}
STORED_B = {
    "bangumi_id": "9005",
    "etag": "",
    "last_modified": "",
    "subgroup_id": "583",
    "subgroup_name": "北宇治字幕组",
    "type": "mikan",
    "url": FEED_B["url"],
}
DEMO_TITLES = [
    "[喵萌奶茶屋][潮汐电台][01][1080p][简日双语][WEB-DL]",
    "[喵萌奶茶屋][潮汐电台][02][1080p][简日双语][WEB-DL]",
    "[喵萌奶茶屋][潮汐电台][02.5 总集篇][1080p][简日双语][WEB-DL]",
    "[喵萌奶茶屋][潮汐电台][01][720p][简日双语][WEB-DL]",
    "[喵萌奶茶屋][潮汐电台][01-02 合集][1080p][WEB-DL]",
]


@pytest.fixture
def env(tmp_path):
    clock = ManualClock(NOW)
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock)
    return app, TestClient(app), app.state.library


def _subscribe(client, feeds=(FEED_A,), **extra) -> dict:
    res = client.post(
        "/api/subscriptions",
        json={"work_ref": WORK_REF, "order": "aired", "keys": KEYS, "feeds": list(feeds), **extra},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _sub_row(library, cid) -> dict:
    row = dict(library.store.one("SELECT * FROM subscriptions WHERE collection_id=?", (cid,)))
    row["feeds"] = json.loads(row["feeds"])
    row["rules"] = json.loads(row["rules"])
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
    """Stand-in for feeds.fetch_feed: per bangumi_id either delegates to the demo feed,
    raises a given exception, or returns a given payload. Records every call."""

    def __init__(self, behaviours: dict):
        self.behaviours = behaviours
        self.calls: list[dict] = []
        self._real = feed_mod.fetch_feed

    def __call__(self, feed_spec, config, **kwargs):
        self.calls.append({"feed": dict(feed_spec), **kwargs})
        behaviour = self.behaviours[feed_spec["bangumi_id"]]
        if behaviour == "demo":
            return self._real(feed_spec, config, **kwargs)
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour


# ---------------------------------------------------------------------------
# _poll_subscription_locked
# ---------------------------------------------------------------------------


def test_poll_without_subscription_raises_404(env):
    app, client, _library = env
    with pytest.raises(HTTPException) as exc:
        app.state.rss_poller.poll_subscription("no-such-collection")
    assert exc.value.status_code == 404
    assert exc.value.detail == "该片单未配置追番订阅"


@pytest.mark.parametrize(
    "sql, expected_status",
    [
        ("UPDATE subscriptions SET enabled=0", "active"),
        ("UPDATE subscriptions SET status='paused'", "paused"),
        ("UPDATE subscriptions SET status='completed'", "completed"),
        ("UPDATE collections SET state='paused'", "active"),
        ("UPDATE collections SET cancelled=1", "active"),
    ],
)
def test_unforced_poll_of_inactive_subscription_is_a_no_op(env, monkeypatch, sql, expected_status):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run(sql)
    before = _sub_row(library, cid)
    script = FeedScript({"9004": "demo"})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)

    out = app.state.rss_poller.poll_subscription(cid)

    assert out == {
        "collection_id": cid,
        "polled": False,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "status": expected_status,
    }
    assert list(out) == [
        "collection_id", "polled", "submitted", "submitted_v2", "submitted_primary",
        "skipped", "status",
    ]
    assert script.calls == []
    assert _sub_row(library, cid) == before
    assert _feed_items(library) == []


def test_unforced_poll_runs_for_error_status(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run("UPDATE subscriptions SET status='error'")
    script = FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    out = app.state.rss_poller.poll_subscription(cid)
    assert out["polled"] is True
    assert out["status"] == "active"
    assert len(script.calls) == 1


def test_poll_all_feeds_failing_records_error_with_backoff(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client, feeds=(FEED_A, FEED_B))
    cid = created["collection"]["id"]
    sub_id = created["subscription"]["id"]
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
    assert list(out) == [
        "collection_id", "polled", "submitted", "submitted_v2", "submitted_primary",
        "skipped", "not_modified", "status", "error",
    ]
    row = _sub_row(library, cid)
    assert row["status"] == "error"
    assert row["last_error"] == err
    assert row["last_polled_at"] == NOW
    assert row["next_poll_at"] == NOW + 120
    assert row["last_item_at"] == 0
    assert row["feeds"] == [STORED_A, STORED_B]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]
    assert poller._error_counts[sub_id] == 1
    # Both feeds were attempted, each with its stored validators.
    assert [c["feed"]["bangumi_id"] for c in script.calls] == ["9004", "9005"]
    assert [(c["etag"], c["last_modified"]) for c in script.calls] == [("", ""), ("", "")]

    # A second identical failure doubles the backoff but does not re-log the same error.
    out2 = poller.poll_subscription(cid, force=True)
    assert out2["status"] == "error"
    assert _sub_row(library, cid)["next_poll_at"] == NOW + 240
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]
    assert poller._error_counts[sub_id] == 2

    # Recovery clears the error counter and the stored error.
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
    out3 = poller.poll_subscription(cid, force=True)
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
    assert sub_id not in poller._error_counts
    assert _sub_row(library, cid)["last_error"] == ""


@pytest.mark.parametrize(
    "stored_status, expected", [("active", "paused"), ("paused", "paused"), ("completed", "completed")]
)
def test_forced_poll_of_disabled_subscription_keeps_inactive_status_on_failure(
    env, monkeypatch, stored_status, expected
):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run("UPDATE subscriptions SET enabled=0, status=?", (stored_status,))
    monkeypatch.setattr(feed_mod, "fetch_feed", FeedScript({"9004": ValueError("坏的 XML")}))
    out = app.state.rss_poller.poll_subscription(cid, force=True)
    assert out["status"] == expected
    assert out["error"] == "坏的 XML"
    assert _sub_row(library, cid)["status"] == expected


@pytest.mark.parametrize(
    "stored_status, expected", [("active", "paused"), ("paused", "paused"), ("completed", "completed")]
)
def test_forced_poll_of_disabled_subscription_keeps_inactive_status_on_success(
    env, monkeypatch, stored_status, expected
):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run("UPDATE subscriptions SET enabled=0, status=?", (stored_status,))
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}}),
    )
    out = app.state.rss_poller.poll_subscription(cid, force=True)
    assert out["status"] == expected
    assert "error" not in out
    assert _sub_row(library, cid)["status"] == expected


def test_submitted_items_update_round_bookkeeping(env, monkeypatch):
    """Each successful submit is noted in the in-flight map and seen-hash set handed to the
    rule engine; items without an infohash or target key are left out of them."""
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    items = [
        {"guid": "g1", "infohash": "ABCDEF", "title": "[G] 潮汐电台 - 01 [WEB-DL 1080p]",
         "download_url": "magnet:?xt=urn:btih:" + "a" * 40},
        {"guid": "g2", "title": "[G] 潮汐电台 - 02 [WEB-DL 1080p]",
         "download_url": "magnet:?xt=urn:btih:" + "b" * 40},
    ]
    decisions = [
        {"verdict": "submit", "reason": "r1",
         "parsed": {"target_key": "S01E01", "season": 1, "raw_episode": 1, "revision": 2, "group": "G"}},
        {"verdict": "submit_v2", "reason": "r2",
         "parsed": {"target_key": "", "season": 1, "raw_episode": 2, "revision": 1}},
    ]
    captured = {}

    def fake_batch(batch_items, sub, collection, **kwargs):
        captured["items"] = batch_items
        captured.update(kwargs)
        return [dict(d) for d in decisions]

    bodies = []

    def fake_submit(folder, config, collection, body):
        bodies.append(body)
        return {"id": f"T{len(bodies)}", **({"status": "downloading"} if len(bodies) == 1 else {})}

    monkeypatch.setattr(rule_mod, "evaluate_batch", fake_batch)
    monkeypatch.setattr(transfer_service, "submit", fake_submit)
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        FeedScript({"9004": {"status": 200, "items": items, "etag": "", "last_modified": ""}}),
    )

    out = app.state.rss_poller.poll_subscription(cid, force=True)

    assert (out["submitted"], out["submitted_v2"], out["skipped"]) == (1, 1, 0)
    # 每条都标着来自哪个订阅源、是不是备用字幕组的源。
    assert captured["items"] == [
        {**item, "backup": False, "feed_key": "mikan:9004:382"} for item in items
    ]
    assert captured["installed_versions"] == {}
    assert captured["global_exclude"] == library.config().get("rss_global_exclude")
    assert captured["allow_global_v2"] is False
    assert captured["in_flight"] == {
        "S01E01": {
            "transfer_id": "T1",
            "tier": "web",
            "revision": 2,
            "release_group": "G",
            "status": "downloading",
            "backup": False,
        }
    }
    assert captured["seen_hashes"] == {"abcdef"}
    sub_id = _sub_row(library, cid)["id"]
    assert [b["idempotency_key"] for b in bodies] == [f"rss:{sub_id}:g1", f"rss:{sub_id}:g2"]
    assert [b["demo_recipe"] for b in bodies] == ["rss_ep:1:1:2", "rss_ep:1:2:1"]
    assert _audit(library, cid, "tracking_hit") == [("tracking_hit", f"S01E01 · {items[0]['title']}")]
    assert _audit(library, cid, "tracking_v2") == [("tracking_v2", f" · {items[1]['title']}")]
    assert [(i["verdict"], i["reason"], i["transfer_id"]) for i in _feed_items(library)] == [
        ("submit", "r1", "T1"),
        ("submit_v2", "r2", "T2"),
    ]


def test_poll_partial_feed_failure_with_not_modified_feed(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client, feeds=(FEED_A, FEED_B))
    cid = created["collection"]["id"]
    sub_id = created["subscription"]["id"]
    air_weekday = created["subscription"]["air_weekday"]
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
    assert list(out)[-1] == "error"
    row = _sub_row(library, cid)
    assert row["status"] == "active"
    assert row["last_error"] == partial
    assert row["last_polled_at"] == NOW
    assert row["next_poll_at"] == NOW + poller_mod.next_poll_interval(air_weekday, NOW)
    assert row["feeds"] == [STORED_A, {**STORED_B, "etag": "E2", "last_modified": "LM2"}]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", partial)]
    assert poller._error_counts[sub_id] == 1

    # Stored validators are sent back on the next poll; the same partial error is not re-logged.
    out2 = poller.poll_subscription(cid, force=True)
    assert out2["error"] == partial
    assert [(c["etag"], c["last_modified"]) for c in script.calls[2:]] == [("", ""), ("E2", "LM2")]
    assert _audit(library, cid, "tracking_error") == [("tracking_error", partial)]
    assert poller._error_counts[sub_id] == 2


def test_poll_validators_only_overwritten_when_feed_returns_them(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, feeds=(FEED_A, FEED_B))["collection"]["id"]
    with library.store.tx() as run:
        stored = [
            {**STORED_A, "etag": "oldA", "last_modified": "oldLMA"},
            {**STORED_B, "etag": "oldB", "last_modified": "oldLMB"},
        ]
        run("UPDATE subscriptions SET feeds=?", (json.dumps(stored),))
    script = FeedScript(
        {
            "9004": {"status": 200, "items": [], "etag": "", "last_modified": "newLMA"},
            "9005": {"status": 304, "items": [], "etag": "newB"},
        }
    )
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    out = app.state.rss_poller.poll_subscription(cid, force=True)
    assert out["not_modified"] == 1
    assert "error" not in out
    assert _sub_row(library, cid)["feeds"] == [
        {**STORED_A, "etag": "oldA", "last_modified": "newLMA"},
        {**STORED_B, "etag": "newB", "last_modified": "oldLMB"},
    ]


def test_poll_submit_errors_mark_items_and_report_partial_error(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    secret = "qB 拒绝 http://qb.local/api?token=SECRET9"
    calls = []

    def failing_submit(*args, **kwargs):
        calls.append(args[3]["title"])
        raise TransferError("QB_DOWN", secret, 502)

    monkeypatch.setattr(transfer_service, "submit", failing_submit)
    monkeypatch.setattr(feed_mod, "fetch_feed", FeedScript({"9004": "demo"}))

    out = app.state.rss_poller.poll_subscription(cid, force=True)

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
    assert calls == DEMO_TITLES[:2]
    items = _feed_items(library)
    assert [(i["title"], i["verdict"]) for i in items] == [
        (DEMO_TITLES[0], "submit_error"),
        (DEMO_TITLES[1], "submit_error"),
        (DEMO_TITLES[2], "skipped_special"),
        (DEMO_TITLES[3], "skipped_regex"),
        (DEMO_TITLES[4], "skipped_regex"),
    ]
    assert [i["reason"] for i in items[:2]] == [reason, reason]
    assert all(i["transfer_id"] is None for i in items)
    assert all(i["seen_at"] == NOW for i in items)
    assert _audit(library, cid, "tracking_hit") == []
    row = _sub_row(library, cid)
    assert row["last_item_at"] == 0
    assert row["last_error"] == "部分源异常：" + reason


def test_partial_error_message_dedupes_and_truncates_joined_errors(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    counter = iter(range(100))

    def failing_submit(*args, **kwargs):
        raise TransferError("QB_DOWN", f"第{next(counter)}次失败" + "很长的错误说明" * 30, 502)

    monkeypatch.setattr(transfer_service, "submit", failing_submit)
    monkeypatch.setattr(feed_mod, "fetch_feed", FeedScript({"9004": "demo"}))
    out = app.state.rss_poller.poll_subscription(cid, force=True)
    first = "第0次失败" + "很长的错误说明" * 30
    second = "第1次失败" + "很长的错误说明" * 30
    expected = "部分源异常：" + "；".join([first, second])[:240]
    assert out["error"] == expected
    assert len(out["error"]) == len("部分源异常：") + 240
    assert _sub_row(library, cid)["last_error"] == expected


def test_poll_success_side_effect_order_and_records(env, monkeypatch):
    app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    sub_id = created["subscription"]["id"]
    air_weekday = created["subscription"]["air_weekday"]
    events = []

    def n_items():
        return library.store.one("SELECT COUNT(*) AS n FROM feed_items")["n"]

    real_submit = transfer_service.submit

    def spy_submit(folder, config, collection, body):
        events.append(("submit", body["title"], n_items()))
        assert _held_by_another_thread(library.guard)
        return real_submit(folder, config, collection, body)

    real_activity = library.record_activity
    real_wake = library.wake

    def spy_activity(action, detail, collection_id=None):
        events.append(("activity", action, detail, collection_id, n_items()))
        return real_activity(action, detail, collection_id)

    def spy_wake(collection_id, audit=None):
        events.append(("wake", collection_id, n_items()))
        return real_wake(collection_id, audit)

    monkeypatch.setattr(transfer_service, "submit", spy_submit)
    monkeypatch.setattr(library, "record_activity", spy_activity)
    monkeypatch.setattr(library, "wake", spy_wake)
    monkeypatch.setattr(feed_mod, "fetch_feed", FeedScript({"9004": "demo"}))
    poller = app.state.rss_poller
    poller._error_counts[sub_id] = 3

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
    assert events == [
        ("submit", DEMO_TITLES[0], 0),
        ("activity", "tracking_hit", f"S01E01 · {DEMO_TITLES[0]}", cid, 0),
        ("wake", cid, 0),
        ("submit", DEMO_TITLES[1], 1),
        ("activity", "tracking_hit", f"S01E02 · {DEMO_TITLES[1]}", cid, 1),
        ("wake", cid, 1),
    ]
    items = _feed_items(library)
    assert [i["verdict"] for i in items] == [
        "submit", "submit", "skipped_special", "skipped_regex", "skipped_regex",
    ]
    transfers = {
        t["id"]: t for t in transfer_service.list_transfers(library.folder, library.config(), cid)
    }
    assert {i["transfer_id"] for i in items[:2]} == set(transfers)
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
    assert row["updated"] == STAMP
    assert row["feeds"][0]["etag"]
    assert sub_id not in poller._error_counts
    assert _audit(library, cid, "tracking_error") == []


def test_poll_result_reports_completion(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    seen = []

    def fake_completion(lib, sub, collection):
        seen.append((sub["feeds"] == sub["feeds_masked"], collection["id"], "items" in sub))
        return {"completed": True}

    monkeypatch.setattr(tracking_service, "evaluate_completion", fake_completion)
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}}),
    )
    out = app.state.rss_poller.poll_subscription(cid, force=True)
    assert out["completed"] is True
    assert out["status"] == "completed"
    # Completion is evaluated on a freshly reloaded, masked subscription without items.
    assert seen == [(True, cid, False)]
    # The subscription row itself is still written as 'active' by the poller.
    assert _sub_row(library, cid)["status"] == "active"


def test_unexpected_error_mid_fetch_persists_only_feeds_handled_so_far(env, monkeypatch):
    """Current behaviour: an unexpected exception while fetching feed #2 writes back only
    feed #1, dropping the remaining feeds from the stored subscription."""
    app, client, library = env
    created = _subscribe(client, feeds=(FEED_A, FEED_B))
    cid = created["collection"]["id"]
    sub_id = created["subscription"]["id"]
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
    assert row["feeds"] == [{**STORED_A, "etag": "E1"}]
    assert row["status"] == "error"
    assert row["last_error"] == err
    assert row["next_poll_at"] == NOW + 120
    assert _audit(library, cid, "tracking_error") == [("tracking_error", err)]
    assert poller._error_counts[sub_id] == 1


def test_unexpected_error_before_fetch_keeps_all_stored_feeds(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, feeds=(FEED_A, FEED_B))["collection"]["id"]

    def broken(*args, **kwargs):
        raise RuntimeError("x" * 400)

    monkeypatch.setattr(tracking_service, "collect_in_flight", broken)
    script = FeedScript({"9004": "demo", "9005": "demo"})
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
    sub_id = created["subscription"]["id"]

    def late(*args, **kwargs):
        raise RuntimeError("late")

    monkeypatch.setattr(tracking_service, "evaluate_completion", late)
    monkeypatch.setattr(feed_mod, "fetch_feed", FeedScript({"9004": "demo"}))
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
    assert poller._error_counts[sub_id] == 1


def test_dynamic_poll_adopts_new_targets_before_fetching(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    episodes = [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"第{n}集", "date": ""}
        for n in range(1, 9)
    ]
    monkeypatch.setattr(catalog, "get_episodes", lambda *a, **kw: episodes)
    script = FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)

    app.state.rss_poller.poll_subscription(cid, force=True)

    seen = script.calls[0]["collection"]
    assert [t["key"] for t in seen["targets"]] == [f"S01E{n:02d}" for n in range(1, 9)]
    assert script.calls[0]["work"] == seen["work"]
    assert script.calls[0]["mode"] == "demo"
    assert script.calls[0]["data_dir"] == library.folder
    assert _sub_row(library, cid)["expected_total"] == 8


def test_non_dynamic_poll_skips_target_adoption(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run("UPDATE collections SET target_mode='frozen' WHERE id=?", (cid,))
    adopt_calls = []
    monkeypatch.setattr(
        tracking_service, "adopt_appended_targets", lambda *a, **kw: adopt_calls.append(a) or ["X"]
    )
    script = FeedScript({"9004": {"status": 304, "items": [], "etag": "", "last_modified": ""}})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    app.state.rss_poller.poll_subscription(cid, force=True)
    assert adopt_calls == []
    assert len(script.calls[0]["collection"]["targets"]) == 6


# ---------------------------------------------------------------------------
# upsert_subscription
# ---------------------------------------------------------------------------


def test_upsert_rejects_non_dict_body(env):
    _app, _client, library = env
    with pytest.raises(HTTPException) as exc:
        tracking_service.upsert_subscription(library, ["feeds"])
    assert exc.value.status_code == 422
    assert exc.value.detail == "订阅请求格式无效"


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
    body = {"work_ref": WORK_REF, "order": "aired", "keys": KEYS}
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


def test_upsert_create_stores_defaults_and_inferred_schedule(env):
    _app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    row = _sub_row(library, cid)
    assert row["enabled"] == 1
    assert row["status"] == "active"
    assert row["feeds"] == [STORED_A]
    assert row["rules"] == {
        "exclude_regex": "",
        "include_regex": "",
        "release_group": "",
        "resolution": "",
        "skip_batches": True,
    }
    assert (row["episode_offset"], row["start_episode"]) == (0, 1)
    # expected_total falls back to the target count, air_weekday to the first target date.
    assert row["expected_total"] == 6
    assert row["air_weekday"] == 5
    assert row["subtitle_assumption"] == "hardsub_zh_hans"
    assert (row["allow_v2_replace"], row["skip_specials"], row["auto_complete_days"]) == (0, 1, 21)
    assert (row["last_polled_at"], row["next_poll_at"], row["last_item_at"]) == (0, 0, 0)
    assert (row["created"], row["updated"]) == (STAMP, STAMP)
    col = created["collection"]
    assert (col["kind"], col["lifecycle"], col["target_mode"]) == ("tracking", "tracking", "dynamic")
    assert _audit(library, cid)[-1] == ("tracking_created", "订阅源：喵萌奶茶屋")
    assert created["subscription"]["feeds"] == created["subscription"]["feeds_masked"]


def test_upsert_feed_summary_falls_back_to_keyword_url_then_type(env, monkeypatch):
    _app, client, library = env
    created = _subscribe(client)
    cid = created["collection"]["id"]
    monkeypatch.setattr(
        tracking_service,
        "_normalize_feeds",
        lambda raw, config, mode="demo": [
            {"type": "mikan", "subgroup_name": "", "url": "https://mikanani.me/RSS/MyBangumi?token=S3"},
            {"type": "dmhy", "keyword": "潮汐电台"},
            {"type": "custom_rss", "url": ""},
        ],
    )
    tracking_service.upsert_subscription(library, {"feeds": [{}]}, collection_id=cid)
    assert _audit(library, cid)[-1] == (
        "tracking_updated",
        "订阅源：https://mikanani.me/RSS/MyBangumi?token=***, 潮汐电台, custom_rss",
    )


def test_upsert_update_keeps_stored_settings_when_omitted(env, monkeypatch):
    app, client, library = env
    created = _subscribe(
        client,
        rules={"resolution": "1080p", "release_group": "喵萌"},
        episode_offset=12,
        start_episode=3,
        expected_total=24,
        air_weekday=2,
        auto_complete_days=30,
        subtitle_assumption="detect",
        allow_v2_replace=True,
        skip_specials=False,
    )
    cid = created["collection"]["id"]
    with library.store.tx() as run:
        run(
            "UPDATE subscriptions SET next_poll_at=99, last_error='旧错误', last_polled_at=5, last_item_at=6"
        )
    before = _sub_row(library, cid)
    app.state.rss_poller.wake.clear()
    library.changed.clear()

    out = tracking_service.upsert_subscription(library, {"enabled": False}, collection_id=cid)

    after = _sub_row(library, cid)
    unchanged = (
        "id", "feeds", "rules", "episode_offset", "start_episode", "expected_total",
        "air_weekday", "subtitle_assumption", "allow_v2_replace", "skip_specials",
        "auto_complete_days", "last_polled_at", "last_item_at", "created",
    )
    assert {k: after[k] for k in unchanged} == {k: before[k] for k in unchanged}
    assert after["rules"]["resolution"] == "1080p"
    assert (after["episode_offset"], after["expected_total"], after["air_weekday"]) == (12, 24, 2)
    assert (after["enabled"], after["status"]) == (0, "paused")
    assert (after["next_poll_at"], after["last_error"]) == (0, "")
    assert _audit(library, cid)[-1] == ("tracking_updated", "订阅源：喵萌奶茶屋")
    assert out["subscription"]["status"] == "paused"
    assert "items" in out["subscription"]
    assert out["collection"]["id"] == cid
    assert app.state.rss_poller.wake.is_set()
    assert library.changed.is_set()


@pytest.mark.parametrize(
    "lifecycle, target_mode, enabled, expected",
    [
        ("archived", "frozen", True, ("archived", "frozen")),
        ("archived", "frozen", False, ("archived", "frozen")),
        ("aired", "frozen", True, ("tracking", "dynamic")),
        ("aired", "frozen", False, ("aired", "frozen")),
        ("collecting", "frozen", False, ("collecting", "frozen")),
        ("tracking", "dynamic", False, ("tracking", "dynamic")),
        ("legacy", "frozen", False, ("aired", "frozen")),
        ("legacy", "frozen", True, ("tracking", "dynamic")),
    ],
)
def test_upsert_lifecycle_transitions(env, lifecycle, target_mode, enabled, expected):
    _app, client, library = env
    cid = _subscribe(client)["collection"]["id"]
    with library.store.tx() as run:
        run(
            "UPDATE collections SET lifecycle=?, target_mode=?, kind='archive', next_run=77 WHERE id=?",
            (lifecycle, target_mode, cid),
        )
    tracking_service.upsert_subscription(library, {"enabled": enabled}, collection_id=cid)
    row = library.store.one(
        "SELECT kind, lifecycle, target_mode, next_run, updated FROM collections WHERE id=?", (cid,)
    )
    assert (row["lifecycle"], row["target_mode"]) == expected
    assert (row["kind"], row["next_run"], row["updated"]) == ("tracking", 0, STAMP)


def test_upsert_works_without_attached_poller(tmp_path):
    library = Library(tmp_path, "demo", clock=ManualClock(NOW))
    assert getattr(library, "rss_poller", None) is None
    out = tracking_service.upsert_subscription(
        library, {"work_ref": WORK_REF, "order": "aired", "keys": KEYS, "feeds": [FEED_A]}
    )
    cid = out["collection"]["id"]
    assert out["subscription"]["collection_id"] == cid
    assert library.changed.is_set()
    assert _audit(library, cid)[-1] == ("tracking_created", "订阅源：喵萌奶茶屋")


def test_upsert_existing_collection_without_subscription_runs_archive_guard(env, monkeypatch):
    _app, client, library = env
    col = client.post(
        "/api/collections", json={"work_ref": WORK_REF, "order": "aired", "keys": KEYS}
    ).json()
    guarded = []
    real_guard = tracking_service._guard_archive_owner_conflict

    def spy_guard(lib, existing_col, config):
        guarded.append(existing_col["id"])
        return real_guard(lib, existing_col, config)

    monkeypatch.setattr(tracking_service, "_guard_archive_owner_conflict", spy_guard)
    out = tracking_service.upsert_subscription(library, {"feeds": [FEED_A]}, collection_id=col["id"])
    assert guarded == [col["id"]]
    assert _audit(library, col["id"])[-1] == ("tracking_created", "订阅源：喵萌奶茶屋")
    assert out["collection"]["kind"] == "tracking"
    # Once a subscription exists, a later update skips the guard.
    tracking_service.upsert_subscription(library, {"enabled": True}, collection_id=col["id"])
    assert guarded == [col["id"]]


def test_upsert_new_request_reuses_owner_collection_and_its_stored_settings(env):
    _app, client, library = env
    first = _subscribe(client, episode_offset=4)
    cid = first["collection"]["id"]
    second = tracking_service.upsert_subscription(
        library, {"work_ref": WORK_REF, "order": "aired", "keys": KEYS}
    )
    assert second["collection"]["id"] == cid
    row = _sub_row(library, cid)
    assert row["episode_offset"] == 4
    assert row["feeds"] == [STORED_A]
    assert library.store.one("SELECT COUNT(*) AS n FROM subscriptions")["n"] == 1
    assert _audit(library, cid)[-1] == ("tracking_updated", "订阅源：喵萌奶茶屋")
