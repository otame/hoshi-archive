"""下载提交、幂等重放、元数据等待与下载器控制的事务边界。"""

import base64
from contextlib import contextmanager
from urllib.parse import quote_plus

import pytest
from test_transfers import bencode

from backend.clock import ManualClock
from backend.library import Library
from backend.transfers import controls, observations, review, scheduler, service, store
from backend.transfers.store import db as transfer_db
from backend.transfers.torrents import TransferError
from tests.transfer_fixtures import advance_downloads

pytestmark = pytest.mark.integration

WORK = {"title": "Show", "original_title": "Show", "kind": "tv", "aliases": []}


def collection(cid="c1", episodes=2, pack=False):
    return {
        "id": cid,
        "work": WORK,
        "targets": [
            {"key": f"S01E{n:02d}", "season": 1, "episode": n}
            for n in range(1, episodes + 1)
        ],
        "policy": {"season_pack": True} if pack else {},
    }


def magnet(char, name):
    return f"magnet:?xt=urn:btih:{char * 40}&dn={quote_plus(name)}"


def torrent_b64(name, paths):
    info = {
        b"name": name.encode(),
        b"pieces": b"x" * 20,
        b"files": [{b"length": 1, b"path": [p.encode()]} for p in paths],
    }
    return base64.b64encode(bencode({b"info": info})).decode()


def live_config(tmp_path, **extra):
    return {
        "mode": "live",
        "qb_url": "http://127.0.0.1:19876",
        "download_root": str(tmp_path / "dl"),
        "path_mappings": [],
        **extra,
    }


def transfer_row(root, config, cid, ident):
    return next(r for r in service.list_transfers(root, config, cid) if r["id"] == ident)


def stored(root, mode, ident):
    with transfer_db(root, mode) as conn:
        return dict(conn.execute("SELECT * FROM transfers WHERE id=?", (ident,)).fetchone())


def sql(root, mode, query, params=()):
    with transfer_db(root, mode) as conn:
        return [tuple(r) for r in conn.execute(query, params).fetchall()]


@pytest.fixture
def trace(monkeypatch):
    events = []
    real = store.db

    @contextmanager
    def traced(data_dir, mode="demo"):
        start = len(events)
        try:
            with real(data_dir, mode) as conn:
                yield conn
                pending = conn.in_transaction
        except BaseException:
            events.append("db:rollback")
            raise
        # 只记录实际事务和跨下载器调用的连接边界，不依赖内部 SELECT 的数量、表名或顺序。
        if pending or len(events) != start:
            events.append("db:commit")

    for module in (service, controls, observations, review, scheduler):
        monkeypatch.setattr(module, "db", traced)
    return events


class FakeQB:
    def __init__(self, events, rows=(), files=(), add_error=None, create_on_add=True):
        self.events = events
        self.rows = [dict(r) for r in rows]
        self.file_rows = [dict(f) for f in files]
        self.add_error = add_error
        self.create_on_add = create_on_add
        self.added = []

    def torrents(self):
        self.events.append("qb.torrents")
        return [dict(r) for r in self.rows]

    def files(self, ident):
        self.events.append("qb.files")
        return [dict(f) for f in self.file_rows]

    def add(self, payload, tag):
        self.events.append("qb.add")
        self.added.append((payload, tag))
        if self.create_on_add:
            self.rows.append(
                {
                    "hash": payload.hashes[0],
                    "tags": tag,
                    "state": "metaDL",
                    "progress": 0,
                    "private": False,
                }
            )
        if self.add_error:
            raise self.add_error

    def control(self, command, ident):
        self.events.append("qb.control:" + command)


def poll(root, config, row, qb, scope):
    batch = advance_downloads(root, {"stop_completed": False, **config}, scope, qb=qb)
    assert [t["id"] for t in batch["transfers"]] == [row["id"]]
    assert len(batch["issues"]) <= 1
    return batch["assets"], next(iter(batch["issues"]), None)


def set_status(root, mode, ident, status, message="x"):
    with transfer_db(root, mode) as conn:
        conn.execute(
            "UPDATE transfers SET status=?, message=? WHERE id=?", (status, message, ident)
        )


def remote_row(ident_char, tag, **fields):
    return {"hash": ident_char * 40, "tags": tag, "private": False, **fields}


def disk_files(tmp_path, names, size=4, progress=1):
    folder = tmp_path / "dl"
    folder.mkdir(exist_ok=True)
    rows = []
    for index, name in enumerate(names):
        (folder / name).write_bytes(b"x" * size)
        rows.append(
            {"name": name, "priority": 1, "progress": progress, "size": size, "index": index}
        )
    return rows


def test_submit_refuses_hash_still_retiring_from_other_collection(tmp_path):
    config = {"mode": "demo"}
    first = service.submit(tmp_path, config, collection("c1"), {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "demo", first["id"], "retiring")
    with pytest.raises(TransferError) as exc:
        service.submit(tmp_path, config, collection("c2"), {"magnet": magnet("a", "Show")})
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "CLEANUP_PENDING",
        "上一片单正在清理此种子，请稍后重试",
        409,
    )
    assert sql(tmp_path, "demo", "SELECT collection FROM links") == [("c1",)]


def test_submit_detects_idempotency_conflict_that_appears_during_prepare(tmp_path, monkeypatch):
    config, c = {"mode": "demo"}, collection()
    real_prepare = service.prepare

    def racing_prepare(root, cfg, scope, body):
        prepared = real_prepare(root, cfg, scope, body)
        monkeypatch.setattr(service, "prepare", real_prepare)
        service.submit(root, cfg, c, {"magnet": magnet("b", "Other"), "idempotency_key": "k"})
        return prepared

    monkeypatch.setattr(service, "prepare", racing_prepare)
    with pytest.raises(TransferError) as exc:
        service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show"), "idempotency_key": "k"})
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "IDEMPOTENCY_CONFLICT",
        "该请求标识已用于另一种子",
        409,
    )
    assert sql(tmp_path, "demo", "SELECT title FROM transfers") == [("Other",)]
    assert len(sql(tmp_path, "demo", "SELECT * FROM identities")) == 1


def test_submit_replay_revalidates_season_pack_for_intent_without_pack_link(tmp_path, trace):
    config = {"mode": "demo"}
    plain, pack = collection(episodes=2), collection(episodes=2, pack=True)

    def first(key, body):
        return service.submit(tmp_path, config, plain, {**body, "idempotency_key": key})

    def replay(key, body, **extra):
        trace.clear()
        return service.submit(
            tmp_path, config, plain, {**body, "idempotency_key": key, **extra}, search_scope=pack
        )

    # 种子名标的是单集：标题本身能过，名称核对拒绝。
    single = {"magnet": magnet("a", "Show S01E05"), "title": "Show Complete"}
    single_receipt = first("single", single)
    with pytest.raises(TransferError) as exc:
        replay("single", single)
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "NOT_SEASON_PACK",
        "种子名称未覆盖所选整季",
        422,
    )
    assert trace[-1] == "db:rollback"

    # 记录的标题标明另一集：season_pack.require 先拒绝。
    titled = {"magnet": magnet("b", "Show"), "title": "Show S01E07"}
    first("titled", titled)
    with pytest.raises(TransferError) as exc:
        replay("titled", titled)
    assert exc.value.message == "该发行包标注的季或集数未覆盖所选整季"

    # 种子文件清单缺集：require_manifest 拒绝。
    missing = {"torrent_base64": torrent_b64("Show Complete", ["Show S01E01.mkv"])}
    first("missing", missing)
    with pytest.raises(TransferError) as exc:
        replay("missing", missing)
    assert exc.value.message == (
        "种子正片文件清单未覆盖所选整季：缺 S01E02。可以只收清单里有的集，或选择其他发行包"
    )
    assert sql(tmp_path, "demo", "SELECT * FROM season_pack_links") == []

    # 能通过的重放补存整季核对记录，返回原任务。
    full = {"torrent_base64": torrent_b64("Show Complete", ["S01E01.mkv", "S01E02.mkv"])}
    receipt = first("full", full)
    assert replay("full", full, confirm_season_pack=True) == receipt
    links = sql(tmp_path, "demo", "SELECT collection, transfer_id, selection, confirmed FROM season_pack_links")
    assert links == [
        (
            "c1",
            receipt["id"],
            '{"policy":{"season_pack":true},"targets":[{"season":1,"episode":1},'
            '{"season":1,"episode":2}],"link_source":null}',
            1,
        )
    ]

    # 磁力链接没有文件清单，只核对标题与种子名。
    vague = {"magnet": magnet("c", "Show Complete")}
    vague_receipt = first("vague", vague)
    assert replay("vague", vague) == vague_receipt
    assert sql(
        tmp_path,
        "demo",
        "SELECT confirmed FROM season_pack_links WHERE transfer_id=?",
        (vague_receipt["id"],),
    ) == [(0,)]

    # 已有核对记录时不再复核，只把确认标记取最大值。
    assert replay("full", full) == receipt
    assert sql(
        tmp_path,
        "demo",
        "SELECT confirmed FROM season_pack_links WHERE transfer_id=?",
        (receipt["id"],),
    ) == [(1,)]

    # 单集角色的重放不碰整季规则。
    assert replay("single", single, role="episode")["title"] == "Show Complete"
    assert trace == []
    assert sql(
        tmp_path, "demo", "SELECT transfer_id FROM season_pack_links WHERE transfer_id=?",
        (single_receipt["id"],),
    ) == []


def test_submit_side_effect_order_for_new_merged_and_replayed_transfers(tmp_path, trace):
    # 创建、重放确认和合并都只提交一个写事务。
    config = {"mode": "demo"}
    pack = collection("c1", pack=True)
    body = {"magnet": magnet("a", "Show Complete"), "idempotency_key": "k"}
    created = service.submit(tmp_path, config, pack, body)
    tid = created["id"]
    assert trace == ["db:commit"]
    confirmations = "SELECT transfer_id, confirmed FROM season_pack_links"
    assert sql(tmp_path, "demo", confirmations) == [(tid, 0)]
    trace.clear()
    assert service.submit(tmp_path, config, pack, {**body, "confirm_season_pack": True}) == created
    assert trace == ["db:commit"]
    assert sql(tmp_path, "demo", confirmations) == [(tid, 1)]
    trace.clear()
    merged = service.submit(
        tmp_path, config, collection("c2"), {"magnet": magnet("a", "Show Complete"), "revision": 2}
    )
    assert merged["id"] == tid
    assert trace == ["db:commit"]
    trace.clear()
    with pytest.raises(TransferError):
        service.submit(tmp_path, config, collection("c3"), {"magnet": magnet("a", "Show"), "seed_ratio": -1})
    assert trace == []
    assert sql(tmp_path, "demo", "SELECT id, revision FROM transfers") == [(tid, 2)]
    assert sql(tmp_path, "demo", "SELECT collection, key, transfer_id FROM intents") == [("c1", "k", tid)]
    assert sql(tmp_path, "demo", "SELECT collection, transfer_id FROM links ORDER BY collection") == [
        ("c1", tid), ("c2", tid),
    ]


def _queued_transfer(tmp_path):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    return config, c, t


def test_poll_reports_other_client_without_touching_anything(tmp_path, trace):
    config, c, t = _queued_transfer(tmp_path)
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace)
    result = poll(tmp_path, {**config, "qb_url": "http://127.0.0.1:1"}, row, qb, c)
    assert result == (
        [],
        {
            "code": "CLIENT_CHANGED",
            "message": "此下载任务属于另一下载器，请在「设置 → 下载与字幕 → qBittorrent」恢复原连接",
            "field": "qb_url",
            "fields": ["qb_url"],
            "settings": {"section": "download", "panel": "qbittorrent"},
            "transfer_id": t["id"],
        },
    )
    assert trace == []


def test_poll_marks_queued_transfer_rejected_by_client(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show"), "qb_category": "cat"})
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(
        trace,
        add_error=TransferError("CLIENT_REJECTED", "下载器拒绝"),
        create_on_add=False,
    )
    assert poll(tmp_path, config, row, qb, c) == (
        [],
        {"code": "CLIENT_REJECTED", "message": "下载器拒绝", "transfer_id": t["id"]},
    )
    assert trace == ["qb.torrents", "db:commit", "qb.add", "db:commit"]
    payload, tag = qb.added[0]
    assert tag == "animebd-" + t["id"]
    assert (payload.stop_at_metadata, payload.start_stopped, payload.category) == (False, False, "cat")
    assert (payload.private, payload.magnet) == (False, magnet("a", "Show"))
    saved = stored(tmp_path, "live", t["id"])
    assert (saved["status"], saved["message"]) == ("rejected", "下载器拒绝")
    # A later poll with no remote match preserves the rejection without another add.
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    assert poll(tmp_path, config, row, qb, c) == (
        [],
        {"code": "CLIENT_REJECTED", "message": "下载器拒绝", "transfer_id": t["id"]},
    )
    assert not trace and len(qb.added) == 1


def test_lost_add_response_without_confirmation_waits_then_reports_uncertainty(tmp_path, trace):
    config, c, t = _queued_transfer(tmp_path)
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, add_error=TransferError("NETWORK", "连接中断"), create_on_add=False)
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert assets == []
    assert trace == ["qb.torrents", "db:commit", "qb.add", "qb.torrents", "db:commit"]
    saved = stored(tmp_path, "live", t["id"])
    # qBittorrent may still be taking it in: no warning while the submission is fresh.
    assert issue is None
    assert (saved["status"], saved["message"]) == ("submitting", "等待下载器确认")
    assert saved["submitted"] > 0
    assert poll(tmp_path, config, transfer_row(tmp_path, config, "c1", t["id"]), qb, c) == ([], None)
    sql(
        tmp_path,
        "live",
        "UPDATE transfers SET submitted=submitted-? WHERE id=?",
        (service.SUBMIT_GRACE + 1, t["id"]),
    )
    trace.clear()
    assets, issue = poll(tmp_path, config, transfer_row(tmp_path, config, "c1", t["id"]), qb, c)
    assert not assets and [e for e in trace if e.startswith("qb.")] == ["qb.torrents"]
    message = "尚未查到下载器记录；核对任务后可重新提交"
    assert issue == {"code": "SUBMISSION_UNCERTAIN", "message": message, "transfer_id": t["id"]}
    saved = stored(tmp_path, "live", t["id"])
    assert (saved["status"], saved["message"]) == ("uncertain", message)
    assert len(qb.added) == 1


@pytest.mark.parametrize("variant", ["exclusive", "shared", "paused", "complete"])
def test_poll_episode_mismatch_stops_only_exclusive_running_download(tmp_path, trace, variant):
    config = live_config(tmp_path)
    c = collection(episodes=3)
    body = {"magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"]}
    t = service.submit(tmp_path, config, c, body)
    if variant == "shared":
        service.submit(tmp_path, config, collection("c2", episodes=3), body)
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    state = "pausedDL" if variant == "paused" else "downloading"
    progress = 1 if variant == "complete" else 0.5
    qb = FakeQB(
        trace,
        rows=[remote_row("a", row["tag"], state=state, progress=progress)],
        files=[{"name": "Show - 03.mkv", "priority": 1}, {"name": "Show - 04.mkv", "priority": 0}],
    )
    assert poll(tmp_path, config, row, qb, c) == (
        [],
        {
            "code": "NOT_SINGLE_EPISODE",
            "message": "单集视频解析为 S01E03，与目标 S01E02 不符",
            "transfer_id": t["id"],
            "assets": [{"relative": "Show - 03.mkv"}],
        },
    )
    # 独占检查退出数据库上下文之后才允许调用下载器。
    tail = ["qb.torrents", "qb.control:stop"] if variant == "exclusive" else []
    assert [e for e in trace if e.startswith("qb.")] == ["qb.torrents", "qb.files", *tail]
    if variant == "exclusive":
        assert trace[trace.index("qb.control:stop") - 1] == "db:commit"


def test_poll_pack_without_file_list_does_not_resume_controlled_stop(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=2, pack=True)
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show Complete")})
    set_status(tmp_path, "live", t["id"], "downloading")
    with transfer_db(tmp_path, "live") as conn:
        conn.execute("INSERT INTO controlled_stops VALUES(?)", (t["id"],))
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, rows=[remote_row("a", row["tag"], state="pausedDL", progress=0.4, size=100, completed=40)])
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert [e for e in trace if e.startswith("qb.")] == ["qb.torrents", "qb.files"]
    assert sql(tmp_path, "live", "SELECT * FROM transfer_stats") == [(t["id"], 40, 100)]
    assert sql(tmp_path, "live", "SELECT * FROM controlled_stops") == [(t["id"],)]
    sql(tmp_path, "live", "UPDATE transfer_observations SET review_due=0")
    qb.file_rows = [{"name": "Show S01E01.mkv"}, {"name": "Show S01E02.mkv"}]
    trace.clear()
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert [e for e in trace if e.startswith("qb.")] == [
        "qb.torrents", "qb.files", "qb.files", "qb.torrents", "qb.control:start",
    ]
    assert trace.index("qb.files") < trace.index("db:commit", trace.index("qb.files")) < trace.index("qb.control:start")
    assert trace[-1] == "db:commit"
    assert sql(tmp_path, "live", "SELECT * FROM controlled_stops") == []


def test_poll_confirmed_ova_pack_counts_specials_as_episodes(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=2, pack=True)
    t = service.submit(
        tmp_path, config, c, {"magnet": magnet("a", "Show OVA"), "confirm_season_pack": True}
    )
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    files = disk_files(tmp_path, ["Show OVA 01.mkv", "Show OVA 02.mkv"])
    qb = FakeQB(
        trace,
        rows=[remote_row("a", row["tag"], state="stalledUP", progress=1, save_path=str(tmp_path / "dl"))],
        files=files,
    )
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert issue is None
    assert [(a["relative"], a["link_role"], a["specials_as_episodes"]) for a in assets] == [
        ("Show OVA 01.mkv", "pack", True),
        ("Show OVA 02.mkv", "pack", True),
    ]
    assert [e for e in trace if e.startswith("qb.")] == ["qb.torrents", "qb.files"]


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    lib = Library(tmp_path, "live", clock=ManualClock())
    cfg = {**lib.config(), **live_config(tmp_path)}
    monkeypatch.setattr(lib, "config", lambda: cfg)
    c = lib.create({**WORK, "provider": "tmdb", "source_id": "1"}, "aired",
                   collection()["targets"], {"season_pack": True})
    qb = FakeQB([], create_on_add=False)
    monkeypatch.setattr(service, "QBittorrent", lambda config: qb)
    yield lib, c, qb
    lib.close()


@pytest.fixture
def reviewed_magnet(scheduled):
    """清单比下一次 qB 任务列表先到，上次列表仍显示零进度下载中。"""
    lib, c, qb = scheduled
    service.submit(lib.folder, lib.config(), c, {"magnet": magnet("a", "Show Complete")})
    lib.downloads.commands.run(manual=True)
    payload, tag = qb.added[0]
    assert payload.stop_at_metadata
    qb.rows = [remote_row("a", tag, state="downloading", progress=0, completed=0, size=8)]
    lib.downloads.sync._step()
    lib.downloads.review.run(manual=True)
    lib.clock.advance(2)
    qb.file_rows = [{"name": f"Show S01E0{n}.mkv", "size": 4} for n in (1, 2)]
    lib.downloads.review.run(manual=True)
    assert any(e["status"] == "verified" for e in store.pending_events(lib.folder, "live"))
    assert "qb.control:start" not in qb.events
    lib.clock.advance(3)
    return lib, qb


def test_metadata_stop_reported_after_review_still_releases_once(reviewed_magnet):
    lib, qb = reviewed_magnet
    qb.rows[0].update(state="stoppedDL", content_path="/downloads/Show")
    lib.downloads.step()
    assert qb.events.count("qb.control:start") == 1
    # qB 的列表暂时还没更新，不能反复请求启动。
    lib.clock.advance(30)
    lib.downloads.step()
    assert qb.events.count("qb.control:start") == 1


def test_running_after_review_preserves_later_manual_stop_at_zero_progress(reviewed_magnet):
    lib, qb = reviewed_magnet
    lib.downloads.sync._step()
    qb.rows[0]["state"] = "stoppedDL"
    lib.downloads.step()
    assert "qb.control:start" not in qb.events


def test_stop_after_first_bytes_is_not_a_metadata_stop(reviewed_magnet):
    lib, qb = reviewed_magnet
    qb.rows[0].update(state="stoppedDL", completed=1)
    lib.downloads.step()
    assert "qb.control:start" not in qb.events


def test_resume_during_metadata_fetch_keeps_the_body_on_hold(scheduled, monkeypatch):
    lib, c, qb = scheduled
    monkeypatch.setattr(controls, "QBittorrent", lambda _: qb)
    qb.create_on_add = True
    tid = service.submit(lib.folder, lib.config(), c, {
        "magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"],
    })["id"]
    lib.downloads.step()
    assert qb.added[0][0].stop_at_metadata and qb.rows[0]["state"] == "metaDL"
    paused = lib.control_download(c["id"], "pause")
    assert paused["state"] == "paused" and "元数据" in paused["note"]
    assert "qb.control:stop" not in qb.events
    # qB 在元数据到达后自行停下，片单仍处于暂停状态。
    qb.rows[0]["state"] = "stoppedDL"
    qb.file_rows = [{"name": "Show - 02.mkv"}]
    lib.downloads.step()
    assert "qb.control:start" not in qb.events
    assert sql(lib.folder, "live", "SELECT * FROM season_metadata_holds") == [(tid,)]
    # 错集仍受暂扣保护，直到选中的文件与目标相符。
    qb.file_rows = [{"name": "Show - 01.mkv"}]
    lib.control_download(c["id"], "resume")
    lib.downloads.step()
    assert service.load_assets(lib.folder, lib.config(), c)["issues"][0]["code"] == "NOT_SINGLE_EPISODE"
    assert "qb.control:start" not in qb.events
    qb.file_rows = [{"name": "Show - 02.mkv"}]
    lib.clock.advance(30)
    lib.downloads.step()
    assert qb.events.count("qb.control:start") == 1
    assert not sql(lib.folder, "live", "SELECT * FROM season_metadata_holds")
    assert not sql(lib.folder, "live", "SELECT * FROM controlled_stops")


def test_saved_single_episode_mapping_unblocks_unnumbered_special_and_rechecks_on_second_video(
    scheduled,
):
    """无数字标题的单一特别篇保存 S00E06 映射后复核通过；增加第二个视频时重新拦下。"""
    lib, _, qb = scheduled
    special = lib.create(
        {"provider": "tmdb", "kind": "tv", "source_id": "99006", "title": "侦探歌剧"},
        "aired",
        [{"key": "S00E06", "season": 0, "episode": 6, "title": "心灵的问候"}],
        {"preview": True, "season_pack": True},
    )
    service.submit(
        lib.folder,
        lib.config(),
        special,
        {"magnet": magnet("f", "Special Unnumbered"), "role": "episode", "target_keys": ["S00E06"]},
    )
    lib.downloads.step()
    qb.rows = [remote_row("f", qb.added[0][1], state="stoppedDL", progress=0)]
    qb.file_rows = [{"name": "Special_Kokoro_no_Aisatsu_BD.mkv"}]
    lib.downloads.step()
    # 未保存映射前：无数字标题且文件名未命中片名 -> NOT_SINGLE_EPISODE。
    assert service.load_assets(lib.folder, lib.config(), special)["issues"][0]["code"] == "NOT_SINGLE_EPISODE"
    assert "qb.control:start" not in qb.events

    # 保存唯一文件到 S00E06 的手动映射并复核 -> 校验通过并恢复下载。
    lib.decide(
        special["id"],
        "map",
        {"relative": "Special_Kokoro_no_Aisatsu_BD.mkv", "keys": ["S00E06"]},
    )
    refreshed = lib.collection(special["id"])
    lib.downloads.step()
    assert not service.load_assets(lib.folder, lib.config(), refreshed)["issues"]
    assert qb.events.count("qb.control:start") == 1

    # 增加第二个视频文件后重新要求核对，不能沿用旧的单文件映射放行。
    qb.file_rows = [
        {"name": "Special_Kokoro_no_Aisatsu_BD.mkv"},
        {"name": "Another_Episode.mkv"},
    ]
    lib.invalidate_reviews(special["id"])
    lib.clock.advance(30)
    lib.downloads.step()
    assert service.load_assets(lib.folder, lib.config(), refreshed)["issues"][0]["code"] == "NOT_SINGLE_EPISODE"


def test_transfer_submit_invalid_combo_names_fields_and_retry_creates_one_transfer(tmp_path):
    """已指定发行与来源但附带互斥字段时 400 点出具体字段与允许组合；修正后同标识重提仅建一单。"""
    from fastapi.testclient import TestClient

    from backend.app import create_app

    app = create_app(tmp_path, "demo", start_worker=False)
    client = TestClient(app)
    created = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
        },
    ).json()
    cid = created["id"]
    found = client.post(f"/api/collections/{cid}/searches", json={}).json()
    hit = next(item for item in found["items"] if item["type"] == "bdrip")
    origin_id = hit["origins"][0]["id"]
    idem = "h68-same-key-001"

    bad = client.post(
        f"/api/collections/{cid}/transfers",
        headers={"Idempotency-Key": idem},
        json={
            "release_id": hit["id"],
            "origin_id": origin_id,
            "target_keys": ["S01E01", "S01E02"],
            "subtitle_assumption": "detect",
        },
    )
    assert bad.status_code == 400
    detail = bad.json()["detail"]
    assert "subtitle_assumption" in detail["fields"] and "release_id" in detail["fields"]
    assert detail["allowed_combinations"]
    assert not client.get(f"/api/collections/{cid}").json()["report"].get("transfers")

    # 保留同一 release_id、origin_id 与 Idempotency-Key 去掉冲突字段重提 -> 202 且重复提交只建 1 个传输。
    ok1 = client.post(
        f"/api/collections/{cid}/transfers",
        headers={"Idempotency-Key": idem},
        json={"release_id": hit["id"], "origin_id": origin_id},
    )
    ok2 = client.post(
        f"/api/collections/{cid}/transfers",
        headers={"Idempotency-Key": idem},
        json={"release_id": hit["id"], "origin_id": origin_id},
    )
    assert ok1.status_code == 202 and ok2.status_code == 202
    assert ok1.json()["id"] == ok2.json()["id"]


def test_resume_of_a_legacy_stopped_magnet_explains_how_to_recover(scheduled, monkeypatch):
    lib, c, qb = scheduled
    monkeypatch.setattr(controls, "QBittorrent", lambda _: qb)
    qb.create_on_add = True
    tid = service.submit(lib.folder, lib.config(), c, {
        "magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"],
    })["id"]
    lib.downloads.step()
    lib.control_download(c["id"], "pause")
    qb.rows[0]["state"] = "stoppedDL"
    sql(lib.folder, "live", "INSERT OR IGNORE INTO controlled_stops VALUES(?)", (tid,))
    result = lib.control_download(c["id"], "resume")
    lib.downloads.step()
    assert "重新提交" in result["note"]
    assert "qb.control:start" not in qb.events and len(qb.added) == 1


@pytest.mark.parametrize("change", ["equal_size", "path"])
def test_release_checks_the_current_selection_and_path(scheduled, change):
    lib, c, qb = scheduled
    service.submit(lib.folder, lib.config(), c, {
        "magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"],
    })
    lib.downloads.step()
    qb.rows = [remote_row("a", qb.added[0][1], state="stoppedDL", progress=0, size=4, save_path="/a")]
    qb.file_rows = [{"name": "Show - 02.mkv", "size": 4}, {"name": "Show - 01.mkv", "size": 4, "priority": 0}]
    lib.downloads.sync._step()
    lib.downloads.review.run(manual=True)
    if change == "equal_size":
        qb.file_rows[0]["priority"], qb.file_rows[1]["priority"] = 0, 1
    else:
        qb.rows[0]["save_path"] = "/b"
    lib.downloads.commands.run(manual=True)
    assert "qb.control:start" not in qb.events
    if change == "equal_size":
        lib.downloads.step()
        assert service.load_assets(lib.folder, lib.config(), c)["issues"][0]["code"] == "NOT_SINGLE_EPISODE"
        assert "qb.control:start" not in qb.events


def test_stop_completed_retries_until_the_downloader_confirms(scheduled, monkeypatch):
    lib, c, qb = scheduled
    service.submit(lib.folder, lib.config(), c, {"magnet": magnet("a", "Show Complete")})
    lib.downloads.step()
    qb.rows = [remote_row("a", qb.added[0][1], state="uploading", progress=1)]
    attempts = []

    def stop(cmd, ident):
        assert (cmd, ident) == ("stop", "a" * 40)
        attempts.append(lib.now())
        if len(attempts) == 1:
            raise TransferError("UPSTREAM_TIMEOUT", "timeout")

    monkeypatch.setattr(qb, "control", stop)
    lib.downloads.step()
    lib.downloads.step()
    assert len(attempts) == 1
    assert lib.downloads.sync._step() == 5  # 还没停下来，不能按保种的节奏放慢。
    lib.clock.advance(5)
    lib.downloads.step()
    assert len(attempts) == 2
    # 请求已返回，但下载器仍在上传。重试间隔应延长。
    lib.clock.advance(5)
    lib.downloads.step()
    assert len(attempts) == 2
    lib.clock.advance(5)
    lib.downloads.step()
    assert len(attempts) == 3
    qb.rows[0]["state"] = "stoppedUP"
    lib.clock.advance(120)
    lib.downloads.step()
    assert len(attempts) == 3


def test_scheduled_release_waits_for_the_manifest_and_remote_confirmation(scheduled, tmp_path, trace):
    lib, c, qb = scheduled
    cfg = lib.config()
    tid = service.submit(tmp_path, cfg, c, {
        "magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"],
    })["id"]
    qb.add_error = TransferError("NETWORK", "响应丢失")
    qb.events = trace
    trace.clear()
    lib.downloads.step()
    assert trace == ["qb.torrents", "db:commit", "qb.add", "qb.torrents", "db:commit"]
    assert stored(tmp_path, "live", tid)["status"] == "submitting"
    payload, tag = qb.added[0]
    assert (payload.stop_at_metadata, payload.start_stopped) == (True, False)
    assert sql(tmp_path, "live", "SELECT * FROM season_metadata_holds") == [(tid,)]
    qb.rows = [remote_row("a", tag, state="stoppedDL", progress=0, size=4, tracker="secret")]
    lib.downloads.step()
    assert "qb.control:start" not in qb.events
    names = ["Show - 02.mkv", "NCOP.mkv"]
    qb.file_rows = [{"name": name, "size": 4, "progress": 0, "key": "secret"} for name in names]
    lib.clock.advance(2)
    trace.clear()
    lib.downloads.step()
    assert len(qb.added) == 1
    assert [e for e in trace if e.startswith("qb.")] == [
        "qb.torrents", "qb.files", "qb.files", "qb.torrents", "qb.control:start",
    ]
    assert trace.index("qb.files") < trace.index("db:commit", trace.index("qb.files")) < trace.index("qb.control:start")
    assert trace[-1] == "db:commit"
    assert not sql(tmp_path, "live", "SELECT * FROM season_metadata_holds")
    row = transfer_row(tmp_path, cfg, c["id"], tid)
    assert row["status"] == "paused_remote" and row["requested"] == lib.now()
    qb.rows[0].update(state="downloading", progress=0.25, completed=1)
    lib.downloads.step()
    events = store.pending_events(tmp_path, "live")
    assert [e["kind"] for e in events].count("requested") == 1
    store.ack_events(tmp_path, "live", events[-1]["seq"])
    qb.rows[0].update(progress=0.5, completed=2)
    lib.downloads.step()
    assert not store.pending_events(tmp_path, "live")
    assert sql(tmp_path, "live", "SELECT completed,total FROM transfer_stats") == [(2, 4)]
    assert "secret" not in str(sql(tmp_path, "live", "SELECT * FROM transfer_observations"))
    # qB 先报告完成，清单和本地文件随后才到。远端进度与本地等待分开显示。
    qb.rows[0].update(state="stoppedUP", progress=1, completed=4, save_path=cfg["download_root"])
    qb.file_rows = []
    trace.clear()
    lib.downloads.step()
    waiting = service.load_assets(tmp_path, cfg, c)
    assert trace.count("qb.files") == 1
    assert not waiting["assets"] and waiting["issues"] == [
        {"code": "WAIT_FILES", "message": "等待核对下载器文件清单", "transfer_id": tid},
    ]
    assert stored(tmp_path, "live", tid)["status"] == "ready"
    assert waiting["transfers"][0]["status"] == "waiting_files"
    qb.file_rows = disk_files(tmp_path, names)
    lib.clock.advance(2)
    trace.clear()
    lib.downloads.step()
    assert [e for e in trace if e.startswith("qb.")] == ["qb.torrents", "qb.files"]
    qb.events.clear()
    ready = service.load_assets(tmp_path, cfg, c)
    assert not ready["issues"]
    assert ready["assets"] == [
        {
            "path": str((tmp_path / "dl" / name).resolve()), "relative": name, "index": index,
            "size": 4, "release": "Show - 02", "transfer_id": tid, "tier": "unknown",
            "link_role": "episode", "link_target_keys": ["S01E02"], "episode_offset": 0,
            "revision": 1, "release_group": "", "moves": True,
        }
        for index, name in enumerate(names)
    ]
    (tmp_path / "dl" / "Show - 02.mkv").unlink()
    assert service.load_assets(tmp_path, cfg, c)["issues"][0]["code"] == "WAIT_FILES"
    assert not qb.events


def test_scheduler_shares_one_manifest_but_keeps_separate_pack_results(scheduled, tmp_path):
    lib, c, qb = scheduled
    cfg = lib.config()
    second = lib.create({**c["work"], "source_id": "2"}, "aired",
                        collection(episodes=3)["targets"], c["policy"])
    body = {"magnet": magnet("a", "Show Complete")}
    tid = service.submit(tmp_path, cfg, c, body)["id"]
    lib.downloads.step()
    service.submit(tmp_path, cfg, second, body)
    qb.rows = [remote_row("a", qb.added[0][1], state="stoppedDL", progress=0)]
    sql(tmp_path, "live", "UPDATE transfer_observations SET review_due=0")
    qb.file_rows = [{"name": "Show S01E01.mkv"}, {"name": "Show S01E02.mkv"}]
    lib.downloads.step()
    assert qb.events.count("qb.files") == 1 and "qb.control:start" not in qb.events
    assert not service.load_assets(tmp_path, cfg, c)["issues"]
    assert service.load_assets(tmp_path, cfg, second)["transfers"][0]["status"] == "pack_incomplete"
    assert len(sql(tmp_path, "live", "SELECT version FROM transfer_observations")) == 1
    assert len(sql(tmp_path, "live", "SELECT fingerprint FROM transfer_reviews")) == 2
    old = store.pending_events(tmp_path, "live")[-1]
    with transfer_db(tmp_path, "live") as conn:
        controls._forget(conn, c["id"], tid, shared=True)
        controls._forget(conn, second["id"], tid, shared=False)
    store.ack_events(tmp_path, "live", old["seq"])
    assert [e["collection"] for e in store.pending_events(tmp_path, "live")] == [c["id"], second["id"]]
    assert not sql(tmp_path, "live", "SELECT version FROM transfer_observations")


def test_malformed_torrent_cannot_block_progress_for_its_neighbours(scheduled, tmp_path):
    lib, c, qb = scheduled
    cfg = lib.config()
    for letter in ("a", "b"):
        service.submit(tmp_path, cfg, c, {"magnet": magnet(letter, "Show Complete")})
    lib.downloads.step()
    bad = remote_row("a", qb.added[0][1], state="downloading", progress=0.25)
    del bad["hash"]
    with pytest.raises(TransferError) as exc:
        service.remote_progress(bad)
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "INVALID_RESPONSE", "下载器缺少任务标识", 502,
    )
    qb.rows = [bad, remote_row("b", qb.added[1][1], state="downloading", progress=0.5)]
    qb.events.clear()
    lib.downloads.sync._step()
    assert qb.events == ["qb.torrents"]
    first, second = service.list_transfers(tmp_path, cfg, c["id"])
    assert first["sync_error"] == "INVALID_RESPONSE" and not first["remote_hash"]
    assert (second["status"], second["progress"]) == ("downloading", 0.5)
    batch = service.load_assets(tmp_path, cfg, c)
    assert not batch["assets"] and not batch["issues"]


def test_deselected_files_invalidate_the_ready_snapshot(scheduled, tmp_path):
    lib, c, qb = scheduled
    cfg = lib.config()
    service.submit(tmp_path, cfg, c, {"magnet": magnet("a", "Show Complete")})
    lib.downloads.step()
    qb.rows = [remote_row("a", qb.added[0][1], state="stoppedUP", progress=1,
                          save_path=cfg["download_root"])]
    qb.file_rows = disk_files(tmp_path, ["Show S01E01.mkv", "Show S01E02.mkv"])
    lib.downloads.step()
    assert len(service.load_assets(tmp_path, cfg, c)["assets"]) == 2
    for file in qb.file_rows:
        file["priority"] = 0
    lib.clock.advance(60)
    lib.downloads.step()
    assert not service.load_assets(tmp_path, cfg, c)["assets"]
    assert store.pending_events(tmp_path, "live")[-1]["media"] == 1


@pytest.fixture
def seeding(scheduled, tmp_path):
    """已下载完、只在保种的任务。"""
    lib, c, qb = scheduled
    cfg = lib.config()
    tid = service.submit(tmp_path, cfg, c, {
        "magnet": magnet("a", "Show Complete"), "retention_mode": "keep_seeding",
    })["id"]
    lib.downloads.step()
    qb.rows = [remote_row("a", qb.added[0][1], state="uploading", progress=1, completed=8, size=8,
                          save_path=cfg["download_root"])]
    qb.file_rows = disk_files(tmp_path, ["Show S01E01.mkv", "Show S01E02.mkv"])
    lib.downloads.step()
    assert len(service.load_assets(tmp_path, cfg, c)["assets"]) == 2
    return lib, tid, qb


def test_seeding_task_is_watched_slowly_and_only_changes_are_saved(seeding, tmp_path, trace):
    lib, tid, qb = seeding
    sync, review_wake = lib.downloads.sync, lib.downloads.review.wake_event
    observed = "SELECT observed FROM transfer_observations"
    [(before,)] = sql(tmp_path, "live", observed)

    def step():
        trace.clear()
        review_wake.clear()
        return sync._step()

    lib.clock.advance(30)
    qb.rows[0].update(ratio=2.5, upspeed=1024, seeding_time=600)
    assert step() == 30 and not trace and not review_wake.is_set()
    assert sql(tmp_path, "live", observed) == [(before,)]
    from backend.library.diagnostics import queues

    assert queues(lib)["qb"]["last_observed_at"] == lib.now()  # 不写库也要能看出同步正常。
    # 用户在 qB 里重新校验，完成后又挪了位置：每次变化都保存并立即安排核对。
    qb.rows[0].update(state="checkingUP")
    assert step() == 5 and trace == ["db:commit"] and review_wake.is_set()
    assert stored(tmp_path, "live", tid)["status"] == "checking"
    qb.rows[0].update(state="uploading", save_path=str(tmp_path / "moved"))
    assert step() == 30 and trace == ["db:commit"] and review_wake.is_set()
    # 断线时逐次拉长重试。恢复后即使任务没变，也要清掉错误并重新核对。
    listed = qb.torrents
    qb.torrents = lambda: (_ for _ in ()).throw(TransferError("UPSTREAM_TIMEOUT", "timeout", 502))
    assert [step() for _ in range(6)] == [5, 10, 20, 40, 60, 60]
    assert sql(tmp_path, "live", "SELECT sync_error FROM transfer_observations") == [("UPSTREAM_TIMEOUT",)]
    qb.torrents = listed
    assert step() == 30 and trace == ["db:commit"] and review_wake.is_set()


def test_finished_manifest_is_reread_less_often_until_something_changes(seeding, tmp_path):
    lib, _, qb = seeding
    due = "SELECT review_due FROM transfer_observations"

    def wait():
        """到期前不读清单，到期时读一次。返回这次等了多久。"""
        [(at,)] = sql(tmp_path, "live", due)
        delay = at - lib.now()
        for step, reads in ((delay - 1, 0), (1, 1)):
            qb.events.clear()
            lib.clock.advance(step)
            lib.downloads.step()
            assert qb.events.count("qb.files") == reads
        return delay

    assert [wait() for _ in range(7)] == [60, 120, 240, 480, 960, 1800, 1800]
    qb.rows[0]["save_path"] = str(tmp_path / "moved")
    qb.events.clear()
    lib.downloads.step()
    assert "qb.files" in qb.events
    assert [wait(), wait()] == [60, 120]
    # 同等大小的改选不会反映在任务列表里，靠复核发现，之后重新从短间隔开始。
    qb.file_rows[0]["priority"] = 0
    assert [wait(), wait()] == [240, 60]


@pytest.mark.parametrize("action", ["pause", "delete"])
def test_late_list_cannot_restore_a_stopped_episode(scheduled, tmp_path, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_download_controls import DownloadClient

    lib, c, _ = scheduled
    cfg = lib.config()
    qb = DownloadClient()
    for module in (controls, service):
        monkeypatch.setattr(module, "QBittorrent", lambda cfg: qb)
    tid = service.submit(tmp_path, cfg, c, {
        "magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"],
    })["id"]
    lib.downloads.step()
    assert stored(tmp_path, "live", tid)["progress"] == 0.25
    entered, release = Event(), Event()

    def late_list():
        if not entered.is_set():
            snapshot = [dict(qb.rows[0], progress=0.75, amount_left=1024)]
            entered.set()
            assert release.wait(15)
            return snapshot
        return qb.rows

    monkeypatch.setattr(qb, "torrents", late_list)
    with ThreadPoolExecutor(max_workers=1) as pool:
        sync = pool.submit(lib.downloads.sync._step)
        try:
            assert entered.wait(10)
            lib.control_download(c["id"], action)
        finally:
            release.set()
        sync.result(timeout=10)
    # 已经排队的核对晚于暂停或删除执行时，也不能再向 qB 请求文件清单。
    monkeypatch.setattr(qb, "files", lambda _: pytest.fail("已停止的任务仍在读取文件清单"))
    review.review(lib.downloads.review, tid)
    lib.clock.advance(60)
    lib.downloads.step()
    if action == "pause":
        assert lib.collection(c["id"])["state"] == "paused"
        assert stored(tmp_path, "live", tid)["progress"] == 0.25
        assert qb.rows[0]["state"] == "stoppedDL"
        assert qb.calls == [("stop", "a" * 40)]
    else:
        assert lib.store.one("SELECT state FROM collections WHERE id=?", (c["id"],))["state"] == "deleted"
        assert not service.list_transfers(tmp_path, cfg, c["id"])
        assert not qb.rows and qb.calls == [("delete", "a" * 40)]
