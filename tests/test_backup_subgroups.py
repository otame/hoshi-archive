"""备用字幕组：主字幕组还没发布某集时先下备用字幕组的，主字幕组发布后再换成主字幕组的版本。
换了主字幕组，订阅之前从其他字幕组下的集也换成新主字幕组的；卡住的备用下载直接删掉。"""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.clock import ManualClock
from backend.library import Library
from backend.media import publish, retirement, workflow
from backend.media.subtitles import database as operations_db
from backend.tracking import feeds as feed_mod
from backend.tracking import poller as poller_mod
from backend.tracking import rules
from backend.tracking import service as tracking_service
from backend.transfers import service as transfer_service
from backend.transfers.store import db as transfer_db
from backend.transfers.torrents import TransferError

NOW = 1_791_000_000.0
KEYS = ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"]
WORK_REF = {"provider": "tmdb", "kind": "tv", "source_id": "900022"}
PRIMARY = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "370",
    "subgroup_name": "LoliHouse",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=370",
}
BACKUP = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
    "backup": True,
}
BACKUP_2 = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "583",
    "subgroup_name": "ANi",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=583",
    "backup": True,
}


# ---------------------------------------------------------------------------
# 规则判定
# ---------------------------------------------------------------------------

COLLECTION = {
    "id": "c1",
    "work": {"title": "潮汐电台", "kind": "tv"},
    "targets": [{"key": k, "season": 1, "episode": int(k[-2:])} for k in KEYS],
    "target_mode": "dynamic",
}
SUB = {"rules": {}, "feeds": [PRIMARY, BACKUP], "allow_v2_replace": False}


def _item(group, ep, *, backup=False, rev=1, ih=None):
    suffix = f"v{rev}" if rev > 1 else ""
    return {
        "guid": f"{group}-{ep}-{rev}",
        "title": f"[{group}] 潮汐电台 - {ep:02d}{suffix} [1080p][WEB-DL]",
        "group": group,
        "infohash": ih or f"{group}{ep}{rev}".encode().hex().ljust(40, "0")[:40],
        "backup": backup,
    }


def _web(group, *, backup, tid="T"):
    return {"tier": "web", "revision": 1, "release_group": group, "transfer_id": tid, "backup": backup}


def _decide(items, **kwargs):
    return rules.evaluate_batch(items, SUB, COLLECTION, **kwargs)


def test_backup_release_is_taken_while_the_primary_has_none():
    [d] = _decide([_item("喵萌奶茶屋", 1, backup=True)])
    assert d["verdict"] == "submit"
    assert d["parsed"]["backup"] is True
    assert d["parsed"]["target_key"] == "S01E01"


def test_primary_wins_over_a_backup_released_in_the_same_round():
    # 备用字幕组的源排在前面也一样：同一集只下主字幕组的。
    backup, primary = _decide(
        [_item("喵萌奶茶屋", 1, backup=True), _item("LoliHouse", 1)]
    )
    assert primary["verdict"] == "submit"
    assert "backup" not in primary["parsed"]
    assert backup["verdict"] == "skipped_backup"
    assert "主字幕组也发布了 S01E01" in backup["reason"]


def test_primary_release_replaces_an_installed_backup_episode():
    installed = {"S01E01": _web("喵萌奶茶屋", backup=True)}
    [d] = _decide([_item("LoliHouse", 1)], installed_versions=installed)
    assert d["verdict"] == "submit_primary"
    assert "替换已入库的其他字幕组版本" in d["reason"]
    # 备用字幕组的下载还在做种（在途）时照样换。
    [d] = _decide(
        [_item("LoliHouse", 1)],
        installed_versions=installed,
        in_flight={"S01E01": {**_web("喵萌奶茶屋", backup=True), "status": "seeding"}},
    )
    assert d["verdict"] == "submit_primary"


def test_primary_replacement_is_not_submitted_twice():
    installed = {"S01E01": _web("喵萌奶茶屋", backup=True)}
    flight = {"S01E01": {**_web("LoliHouse", backup=False, tid="T2"), "status": "downloading"}}
    [d] = _decide([_item("LoliHouse", 1)], installed_versions=installed, in_flight=flight)
    assert d["verdict"] == "skipped_in_flight"


def test_primary_waits_while_the_backup_download_is_still_running():
    flight = {"S01E01": {**_web("喵萌奶茶屋", backup=True), "status": "downloading"}}
    [d] = _decide([_item("LoliHouse", 1)], in_flight=flight)
    assert d["verdict"] == "deferred_primary"
    assert "入库后再换成主字幕组的版本" in d["reason"]


def test_primary_is_downloaded_at_once_when_the_backup_download_is_stuck():
    flight = {
        "S01E01": {**_web("喵萌奶茶屋", backup=True), "status": "downloading", "stuck": True}
    }
    [d] = _decide([_item("LoliHouse", 1)], in_flight=flight)
    assert d["verdict"] == "submit"
    assert "超过 1 小时没下完" in d["reason"]


@pytest.mark.parametrize("installed_group", ["喵萌奶茶屋&LoliHouse", ""])
def test_a_release_of_the_installed_group_is_no_replacement(installed_group):
    # 合作发布里有同一个组，或读不出组名：都不算换组，按修订版的规则走。
    installed = {"S01E01": _web(installed_group, backup=True)}
    [d] = _decide([_item("LoliHouse", 1)], installed_versions=installed)
    assert d["verdict"] == "skipped_lower_rev"


def test_a_release_of_the_running_group_waits_for_that_download():
    flight = {
        "S01E01": {**_web("LoliHouse", backup=True), "status": "downloading", "stuck": True}
    }
    [d] = _decide([_item("LoliHouse", 1)], in_flight=flight)
    assert d["verdict"] == "skipped_in_flight"


def test_which_downloads_the_current_primary_subgroup_replaces():
    loli = rules.feed_key(PRIMARY)
    miao = rules.feed_key(BACKUP)
    keyword = {"type": "anibt", "keyword": "潮汐电台"}
    named = tracking_service._Roles([PRIMARY, BACKUP], {})
    # 记着来源的：来自现在的主订阅源就不换，备用字幕组的、换下来的旧主字幕组的都换。
    assert not named.replaceable({"feed_key": loli, "group": "LoliHouse"})
    assert named.replaceable({"feed_key": miao, "group": "喵萌奶茶屋", "backup": True})
    assert named.replaceable({"feed_key": "mikan:9004:583", "group": "ANi"})
    # 别的源下的、但就是现在的主字幕组（合作发布也算）：不换。
    assert not named.replaceable({"feed_key": "mikan:9004:999", "group": "LoliHouse&ANi"})
    # 这个功能之前下的没记来源：按组名对照现在的主字幕组。
    assert not named.replaceable({"group": "LoliHouse"})
    assert named.replaceable({"group": "ANi"})
    assert not named.replaceable({"group": ""})
    # 主订阅源不限字幕组：只换备用字幕组的。
    anyone = tracking_service._Roles([keyword, BACKUP], {})
    assert anyone.names is None
    assert not anyone.replaceable({"feed_key": "anibt:旧关键词", "group": "ANi"})
    assert anyone.replaceable({"feed_key": miao, "group": "喵萌奶茶屋", "backup": True})
    assert not anyone.replaceable({"group": "ANi"})
    # 设了「限定字幕组」就说得出主字幕组。
    limited = tracking_service._Roles([keyword], {"release_group": "LoliHouse"})
    assert limited.replaceable({"feed_key": "anibt:旧关键词", "group": "ANi"})
    assert not limited.replaceable({"feed_key": "anibt:旧关键词", "group": "LoliHouse"})


@pytest.mark.parametrize(
    "installed",
    [
        _web("LoliHouse", backup=False),  # 主字幕组的已经在了
        _web("ANi", backup=True),  # 另一个备用字幕组的已经在了
        {**_web("Plex", backup=False), "transfer_id": ""},  # 不是追番下的
    ],
)
def test_backup_release_never_replaces_an_installed_episode(installed):
    [d] = _decide(
        [_item("喵萌奶茶屋", 1, backup=True)], installed_versions={"S01E01": installed}
    )
    assert d["verdict"] == "skipped_backup"


def test_primary_never_replaces_versions_the_subscription_did_not_get_from_a_backup():
    # Plex 里认领的、以前手动下的：主字幕组的发布不去洗它们。
    installed = {"S01E01": _web("SomeGroup", backup=False)}
    [d] = _decide([_item("LoliHouse", 1)], installed_versions=installed)
    assert d["verdict"] == "skipped_lower_rev"
    installed = {"S01E01": {**_web("喵萌奶茶屋", backup=True), "tier": "bdrip"}}
    [d] = _decide([_item("LoliHouse", 1)], installed_versions=installed)
    assert d["verdict"] == "skipped_already_bd"


def test_release_group_filter_applies_to_the_primary_feed_only():
    sub = {**SUB, "rules": {"release_group": "LoliHouse"}}
    [backup] = rules.evaluate_batch([_item("喵萌奶茶屋", 2, backup=True)], sub, COLLECTION)
    assert backup["verdict"] == "submit"
    [other] = rules.evaluate_batch([_item("喵萌奶茶屋", 2)], sub, COLLECTION)
    assert other["verdict"] == "skipped_regex"


def test_a_joint_release_in_both_feeds_counts_as_the_primary_one():
    same = _item("LoliHouse", 3)
    kept = rules.without_backup_copies([({}, {**same, "backup": True}), ({}, same)])
    assert [item["backup"] for _, item in kept] == [False]


# ---------------------------------------------------------------------------
# 保存订阅
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    app = create_app(
        data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=ManualClock(NOW)
    )
    return app, TestClient(app), app.state.library


def _subscribe(client, feeds, **extra):
    return client.post(
        "/api/subscriptions",
        json={"work_ref": WORK_REF, "order": "aired", "keys": KEYS, "feeds": feeds, **extra},
    )


def test_subscription_keeps_backup_groups_and_needs_a_primary(env):
    app, client, library = env
    res = _subscribe(client, [BACKUP])
    assert res.status_code == 422
    assert "请选一个主字幕组" in res.json()["detail"]

    # 主字幕组又被勾成备用的那份按主字幕组算，重复的备用只留一份。
    res = _subscribe(client, [PRIMARY, BACKUP, {**PRIMARY, "backup": True}, BACKUP, BACKUP_2])
    assert res.status_code == 200, res.text
    sub = res.json()["subscription"]
    assert [(f["subgroup_name"], f.get("backup")) for f in sub["feeds"]] == [
        ("LoliHouse", None),
        ("喵萌奶茶屋", True),
        ("ANi", True),
    ]
    cid = res.json()["collection"]["id"]
    detail = library.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='tracking_created'", (cid,)
    )["detail"]
    assert detail == "订阅源：LoliHouse；备用字幕组：喵萌奶茶屋、ANi"

    res = client.put(f"/api/collections/{cid}/subscription", json={"feeds": [{**PRIMARY, "backup": "yes"}]})
    assert res.status_code == 422

    dashboard = client.get("/api/tracking/dashboard").json()
    cards = [c for day in dashboard["schedule"] for c in day["items"]] + dashboard["unscheduled"]
    card = next(c for c in cards if c["collection_id"] == cid)
    assert card["subgroup"] == "LoliHouse"
    assert card["backup_groups"] == ["喵萌奶茶屋", "ANi"]
    listed = next(c for c in client.get("/api/collections").json()["items"] if c["id"] == cid)
    assert listed["subscription"]["subgroup"] == "LoliHouse"


def test_preview_reads_the_primary_and_backup_feeds_together(env, monkeypatch):
    app, client, library = env
    script = _FeedScript({"370": [(3, "")], "382": [(3, ""), (4, "")]})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    res = client.post(
        "/api/subscriptions/preview",
        json={"work_ref": WORK_REF, "order": "aired", "keys": KEYS, "feeds": [PRIMARY, BACKUP]},
    )
    assert res.status_code == 200, res.text
    out = res.json()
    got = [(i["feed"], i["backup"], i["parsed"]["target_key"], i["verdict"]) for i in out["items"]]
    assert got == [
        ("LoliHouse", False, "S01E03", "submit"),
        ("喵萌奶茶屋", True, "S01E03", "skipped_backup"),
        ("喵萌奶茶屋", True, "S01E04", "submit"),
    ]
    assert out["summary"]["would_submit"] == 2
    assert out["feed_errors"] == []


# ---------------------------------------------------------------------------
# 从轮询到入库
# ---------------------------------------------------------------------------


class _FeedScript:
    """每个字幕组一个离线订阅源：{subgroup_id: [(集号, 变体)]}，变体 "mp4" 下成 .mp4。"""

    def __init__(self, entries):
        self.entries = entries
        self.calls = []

    def __call__(self, feed_spec, config, **kwargs):
        sid = feed_spec["subgroup_id"]
        self.calls.append((sid, kwargs.get("etag", "")))
        group = feed_spec["subgroup_name"]
        rows = [
            {
                "title": f"[{group}][潮汐电台][{ep:02d}][1080p][WEB-DL]",
                "recipe": f"rss_ep:1:{ep}:1" + (f":{variant}" if variant else ""),
            }
            for ep, variant in self.entries.get(sid, [])
        ]
        xml = feed_mod._build_demo_rss_xml(rows, "https://mikanani.me", group)
        return {
            "status": 200,
            "items": feed_mod.parse_tracking_feed(xml, "mikan", "https://mikanani.me", config),
            "etag": f"etag-{sid}-{len(rows)}",
            "last_modified": "",
        }


def _poll(client, cid):
    res = client.post(f"/api/collections/{cid}/subscription/poll")
    assert res.status_code == 200, res.text
    return res.json()


def _items(client, cid):
    sub = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    return {(i["parsed"].get("group"), i["parsed"].get("target_key")): i for i in sub["items"]}


def _versions(data_dir, cid, key):
    with operations_db(data_dir) as db:
        rows = db.execute(
            """SELECT release_group, state, transfer_id, dest FROM episode_versions
               WHERE collection=? AND target=? ORDER BY created, rowid""",
            (cid, key),
        ).fetchall()
    return [dict(r) for r in rows]


def _row(client, cid, key):
    rows = client.get(f"/api/collections/{cid}").json()["report"]["rows"]
    return next(r for r in rows if r["key"] == key)


def test_backup_episode_is_replaced_once_the_primary_releases_it(env, monkeypatch):
    app, client, library = env
    library: Library
    cid = _subscribe(client, [PRIMARY, BACKUP]).json()["collection"]["id"]
    script = _FeedScript({"370": [], "382": [(1, "mp4")]})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)

    # 主字幕组还没出：下备用字幕组的（.mp4）。
    out = _poll(client, cid)
    assert (out["submitted"], out["submitted_primary"]) == (1, 0)
    assert _items(client, cid)[("喵萌奶茶屋", "S01E01")]["parsed"]["backup"] is True
    library._work_once()
    backup_dest = Path(_row(client, cid, "S01E01")["destination"])
    assert backup_dest.suffix == ".mp4" and backup_dest.is_file()
    [backup_version] = _versions(library.folder, cid, "S01E01")
    assert (backup_version["release_group"], backup_version["state"]) == ("喵萌奶茶屋", "installed")

    # 主字幕组出了（.mkv）：下主字幕组的来换。
    script.entries["370"] = [(1, "")]
    out = _poll(client, cid)
    assert (out["submitted"], out["submitted_primary"]) == (0, 1)
    items = _items(client, cid)
    assert items[("LoliHouse", "S01E01")]["verdict"] == "submit_primary"
    activity = [a["label"] for a in client.get("/api/activity").json()["items"]]
    assert "主字幕组洗版" in activity

    library._work_once()
    row = _row(client, cid, "S01E01")
    assert row["status"] == "published" and row["release_group"] == "LoliHouse"
    primary_dest = Path(row["destination"])
    assert primary_dest == backup_dest.with_suffix(".mkv") and primary_dest.is_file()
    assert not backup_dest.exists()
    old, new = _versions(library.folder, cid, "S01E01")
    assert (old["release_group"], old["state"]) == ("喵萌奶茶屋", "superseded")
    assert (new["release_group"], new["state"]) == ("LoliHouse", "installed")
    swapped = library.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='group_swapped'", (cid,)
    )
    assert swapped["detail"] == "1 集换成了主字幕组的版本，删除 1 个其他字幕组的旧文件"

    # 备用字幕组那个下载的集都被换掉了：可以照常清理下载源文件。
    collection = library.collection(cid)
    assert retirement._transfer_superseded(library.folder, collection, old["transfer_id"])

    # 再轮询不会重复下载，也不会换回去。
    out = _poll(client, cid)
    assert (out["submitted"], out["submitted_primary"]) == (0, 0)
    library._work_once()
    assert _row(client, cid, "S01E01")["release_group"] == "LoliHouse"
    assert len(_versions(library.folder, cid, "S01E01")) == 2


def test_primary_waits_for_a_running_backup_download_then_replaces_it(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, [PRIMARY, BACKUP]).json()["collection"]["id"]
    script = _FeedScript({"370": [], "382": [(2, "")]})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    assert _poll(client, cid)["submitted"] == 1  # 备用字幕组的在下载，片库还没处理

    script.entries["370"] = [(2, "")]
    out = _poll(client, cid)
    assert (out["submitted"], out["submitted_primary"]) == (0, 0)
    assert _items(client, cid)[("LoliHouse", "S01E02")]["verdict"] == "deferred_primary"
    # 主订阅源的缓存标记清掉了，下一轮完整重读，不会因为 304 拖到下周。
    feeds = json.loads(
        library.store.one("SELECT feeds FROM subscriptions WHERE collection_id=?", (cid,))["feeds"]
    )
    assert [(f["subgroup_name"], f["etag"]) for f in feeds] == [
        ("LoliHouse", ""),
        ("喵萌奶茶屋", "etag-382-1"),
    ]

    library._work_once()  # 备用字幕组的入库
    assert _row(client, cid, "S01E02")["release_group"] == "喵萌奶茶屋"
    out = _poll(client, cid)
    assert out["submitted_primary"] == 1
    library._work_once()
    row = _row(client, cid, "S01E02")
    assert (row["status"], row["release_group"]) == ("published", "LoliHouse")
    assert [v["state"] for v in _versions(library.folder, cid, "S01E02")] == [
        "superseded",
        "installed",
    ]


def test_both_released_in_one_round_only_the_primary_is_downloaded(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, [PRIMARY, BACKUP, BACKUP_2]).json()["collection"]["id"]
    monkeypatch.setattr(
        feed_mod, "fetch_feed", _FeedScript({"370": [(3, "")], "382": [(3, "")], "583": [(3, "")]})
    )
    out = _poll(client, cid)
    assert (out["submitted"], out["submitted_primary"]) == (1, 0)
    items = _items(client, cid)
    assert items[("LoliHouse", "S01E03")]["verdict"] == "submit"
    assert items[("喵萌奶茶屋", "S01E03")]["verdict"] == "skipped_backup"
    assert items[("ANi", "S01E03")]["verdict"] == "skipped_backup"


def _set_transfer(library, tid, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    with transfer_db(library.folder, "demo") as conn:
        conn.execute(f"UPDATE transfers SET {cols} WHERE id=?", (*fields.values(), tid))


def _transfer_ids(library, cid):
    return [t["id"] for t in transfer_service.list_transfers(library.folder, library.config(), cid)]


def test_switching_the_primary_replaces_what_the_old_primary_downloaded(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, [PRIMARY]).json()["collection"]["id"]
    script = _FeedScript({"370": [(1, "mp4")], "382": [(1, "")]})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    assert _poll(client, cid)["submitted"] == 1
    library._work_once()
    assert _row(client, cid, "S01E01")["release_group"] == "LoliHouse"

    # 换成喵萌奶茶屋当主字幕组，原来的 LoliHouse 留作备用。
    res = client.put(
        f"/api/collections/{cid}/subscription",
        json={"feeds": [{**BACKUP, "backup": False}, {**PRIMARY, "backup": True}]},
    )
    assert res.status_code == 200, res.text
    out = _poll(client, cid)
    assert out["submitted_primary"] == 1
    items = _items(client, cid)
    assert items[("喵萌奶茶屋", "S01E01")]["verdict"] == "submit_primary"
    assert items[("LoliHouse", "S01E01")]["verdict"] != "submit_primary"
    library._work_once()
    row = _row(client, cid, "S01E01")
    assert (row["status"], row["release_group"]) == ("published", "喵萌奶茶屋")
    assert [(v["release_group"], v["state"]) for v in _versions(library.folder, cid, "S01E01")] == [
        ("LoliHouse", "superseded"),
        ("喵萌奶茶屋", "installed"),
    ]
    # 稳定下来：再轮询、再处理都不会换回去。
    assert _poll(client, cid)["submitted_primary"] == 0
    library._work_once()
    assert _row(client, cid, "S01E01")["release_group"] == "喵萌奶茶屋"


def test_stuck_backup_download_is_dropped_for_the_primary_release(env, monkeypatch):
    app, client, library = env
    cid = _subscribe(client, [PRIMARY, BACKUP]).json()["collection"]["id"]
    script = _FeedScript({"370": [], "382": [(2, "")]})
    monkeypatch.setattr(feed_mod, "fetch_feed", script)
    assert _poll(client, cid)["submitted"] == 1
    [backup_tid] = _transfer_ids(library, cid)
    # 交给下载器半小时还没下完：不算卡住，主字幕组的照旧等它。
    _set_transfer(library, backup_tid, status="downloading", progress=0.4, submitted=time.time() - 1800)
    script.entries["370"] = [(2, "")]
    assert _poll(client, cid)["submitted"] == 0
    assert _items(client, cid)[("LoliHouse", "S01E02")]["verdict"] == "deferred_primary"
    assert _transfer_ids(library, cid) == [backup_tid]

    # 下载器忙、这一轮删不掉：主字幕组的照下，备用的下一轮再删。
    _set_transfer(library, backup_tid, submitted=time.time() - 2 * 3600)
    real_remove = poller_mod.transfer_controls.remove
    calls = []

    def busy_once(library_, cid_, tid):
        calls.append(tid)
        if len(calls) == 1:
            raise TransferError("DELETE_PENDING", "qB 正在删除这个任务，请稍后再试", 409)
        return real_remove(library_, cid_, tid)

    monkeypatch.setattr(poller_mod.transfer_controls, "remove", busy_once)
    out = _poll(client, cid)
    assert out["submitted"] == 1
    primary_item = _items(client, cid)[("LoliHouse", "S01E02")]
    assert primary_item["verdict"] == "submit"
    assert "超过 1 小时没下完" in primary_item["reason"]
    assert backup_tid in _transfer_ids(library, cid) and len(_transfer_ids(library, cid)) == 2

    _poll(client, cid)
    assert calls == [backup_tid, backup_tid]
    assert _transfer_ids(library, cid) == [primary_item["transfer_id"]]
    backup_item = _items(client, cid)[("喵萌奶茶屋", "S01E02")]
    assert backup_item["reason"] == "主字幕组的版本已在下载或已入库，这个没下完的下载已删除"
    removed = library.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='transfer_removed'", (cid,)
    )
    assert removed["detail"].startswith("S01E02 改下主字幕组的版本，删掉了没下完的其他字幕组下载")

    library._work_once()
    row = _row(client, cid, "S01E02")
    assert (row["status"], row["release_group"]) == ("published", "LoliHouse")


# ---------------------------------------------------------------------------
# 入库规划
# ---------------------------------------------------------------------------


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )
    return Library(tmp_path, "demo", clock=ManualClock(NOW))


WORK = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "900001",
    "title": "Hoshi Archive",
    "original_title": "Hoshi Archive",
    "year": 2023,
}


def _file(lib, name, data, transfer, group):
    path = lib.folder / "downloads" / transfer / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {
        "path": str(path),
        "relative": name,
        "size": len(data),
        "release": name,
        "transfer_id": transfer,
        "tier": "web",
        "release_group": group,
    }


def _plan_and_apply(lib, c, assets, roles):
    c = {**lib.collection(c["id"]), "transfer_roles": roles}
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    result = publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock)
    return plan, result


def _targets(*keys):
    return [{"key": k, "season": 1, "episode": int(k[-2:]), "title": k} for k in keys]


def test_unpublished_primary_download_wins_over_the_backup_one(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False}, kind="tracking")
    backup = _file(lib, "[B] Hoshi Archive - 01.mkv", b"backup", "tr_b", "B")
    primary = _file(lib, "[A] Hoshi Archive - 01.mkv", b"primary", "tr_a", "A")
    # 不知道哪个是主字幕组的时候照旧问用户。
    plan, _ = _plan_and_apply(lib, c, [backup, primary], {})
    assert plan["rows"][0]["status"] == "mapping_conflict"
    plan, result = _plan_and_apply(lib, c, [backup, primary], {"tr_b": True, "tr_a": False})
    assert result["published"] == ["S01E01"]
    assert Path(plan["rows"][0]["destination"]).read_bytes() == b"primary"


def test_backup_file_changed_by_hand_is_kept(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False}, kind="tracking")
    roles = {"tr_b": True, "tr_a": False}
    backup = _file(lib, "[B] Hoshi Archive - 01.mkv", b"backup", "tr_b", "B")
    plan, _ = _plan_and_apply(lib, c, [backup], roles)
    dest = Path(plan["rows"][0]["destination"])
    dest.write_bytes(b"edited by hand")

    primary = _file(lib, "[A] Hoshi Archive - 01.mkv", b"primary", "tr_a", "A")
    plan, result = _plan_and_apply(lib, c, [backup, primary], roles)
    assert plan["rows"][0]["status"] == "group_swap_blocked"
    assert not result["published"]
    assert dest.read_bytes() == b"edited by hand"
