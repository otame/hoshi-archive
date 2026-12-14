"""固定 transfers.service.submit / _poll_one 现有行为的特征测试（重构前补齐未覆盖分支）。

trace 夹具把 service / controls 打开的每个数据库连接、执行的每条 SQL（动词 + 表名）
以及假下载器收到的每次调用记在同一个列表里，用来锁定副作用的先后顺序与事务边界。
"""

import base64
import re
from contextlib import contextmanager
from urllib.parse import quote_plus

import pytest
from test_transfers import bencode

from backend.transfers import controls, service, store
from backend.transfers.store import db as transfer_db
from backend.transfers.store import load
from backend.transfers.torrents import TransferError, magnet_payload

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


def _label(statement):
    text = " ".join(statement.split())
    head = text.split(" ")[0].upper()
    if head == "BEGIN":
        return "BEGIN"
    if head == "UPDATE":
        return "UPDATE " + text.split(" ")[1]
    keyword = "INTO" if head == "INSERT" else "FROM"
    return head + " " + re.search(rf"\b{keyword} (\w+)", text, re.IGNORECASE)[1]


class _TracedConn:
    def __init__(self, conn, events):
        self._conn, self._events = conn, events

    def execute(self, statement, params=()):
        self._events.append(_label(statement))
        return self._conn.execute(statement, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture
def trace(monkeypatch):
    events = []
    real = store.db

    @contextmanager
    def traced(data_dir, mode="demo"):
        events.append("db:open")
        try:
            with real(data_dir, mode) as conn:
                yield _TracedConn(conn, events)
        except BaseException:
            events.append("db:rollback")
            raise
        events.append("db:commit")

    monkeypatch.setattr(service, "db", traced)
    monkeypatch.setattr(controls, "db", traced)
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
    return service._poll_one(root, config, row, qb, [dict(r) for r in qb.rows], scope)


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


# ---------------------------------------------------------------- submit


def test_submit_rejects_malformed_idempotency_keys(tmp_path):
    config, c = {"mode": "demo"}, collection()
    for key in (123, "k" * 201):
        with pytest.raises(TransferError) as exc:
            service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show"), "idempotency_key": key})
        assert (exc.value.code, exc.value.message, exc.value.status) == (
            "INVALID_KEY",
            "请求标识无效",
            400,
        )
    ok = service.submit(
        tmp_path, config, c, {"magnet": magnet("a", "Show"), "idempotency_key": "k" * 200}
    )
    assert ok["status"] == "queued"


def test_submit_rejects_null_episode_offset_after_prepare_accepted_it(tmp_path):
    config, c = {"mode": "demo"}, collection()
    with pytest.raises(TransferError) as exc:
        service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show"), "episode_offset": None})
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "INVALID_INPUT",
        "集号偏移需要整数",
        422,
    )
    assert sql(tmp_path, "demo", "SELECT id FROM transfers") == []


def test_submit_with_prepared_payload_skips_prepare_but_validates_body(tmp_path, monkeypatch):
    config, c = {"mode": "demo"}, collection()
    monkeypatch.setattr(service, "prepare", lambda *a: pytest.fail("prepare called"))
    p = magnet_payload(magnet("a", "Show - 02"))
    prepared = (p, "manual", "public", "Show - 02", "")
    cases = [
        ({"role": "episode", "target_keys": []}, "单集下载任务必须指定唯一目标集号"),
        ({"role": "episode", "target_keys": ["S01E01", "S01E02"]}, "单集下载任务必须指定唯一目标集号"),
        ({"target_keys": ["S01E02"], "episode_offset": "1"}, "集号偏移需要整数"),
        ({"episode_offset": True}, "集号偏移需要整数"),
    ]
    for body, message in cases:
        with pytest.raises(TransferError) as exc:
            service.submit(tmp_path, config, c, body, prepared=prepared)
        assert (exc.value.code, exc.value.message, exc.value.status) == (
            "INVALID_INPUT",
            message,
            422,
        )
    row = service.submit(
        tmp_path,
        config,
        c,
        {"role": "episode", "target_keys": ["S01E02", " "], "episode_offset": 3},
        prepared=prepared,
    )
    assert row == {
        "id": row["id"],
        "title": "Show - 02",
        "source": "manual",
        "status": "queued",
        "message": "已记录提交意图",
        "progress": 0,
        "tier": "unknown",
    }
    assert sql(
        tmp_path, "demo", "SELECT collection, role, target_keys, episode_offset FROM links"
    ) == [("c1", "episode", '["S01E02"]', 3)]


def test_submit_normalises_revision_tier_retention_and_category(tmp_path):
    config, c = {"mode": "demo"}, collection()
    for revision in (0, -1, True, "2", 1.5):
        with pytest.raises(TransferError) as exc:
            service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show"), "revision": revision})
        assert (exc.value.message, exc.value.status) == ("修订版本号无效", 422)
    with pytest.raises(TransferError) as exc:
        service.submit(
            tmp_path, config, c, {"magnet": magnet("a", "Show"), "retention_mode": "forever"}
        )
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "INVALID_INPUT",
        "保种模式无效",
        422,
    )
    assert sql(tmp_path, "demo", "SELECT id FROM transfers") == []

    columns = "title, tier, revision, release_group, retention_mode, seed_ratio, seed_hours, qb_category"

    def submitted(char, title, **body):
        row = service.submit(tmp_path, config, c, {"magnet": magnet(char, title), **body})
        return sql(tmp_path, "demo", f"SELECT {columns} FROM transfers WHERE id=?", (row["id"],))[0]

    assert submitted("b", "[Orbit] Show - 02v3 [1080p]") == (
        "[Orbit] Show - 02v3 [1080p]", "unknown", 3, "Orbit", "retire_on_publish", 0.0, 0, ""
    )
    assert submitted(
        "c",
        "Show BD Remux",
        revision=5,
        tier="bogus",
        release_group="  " + "G" * 140,
        retention_mode="seed_until",
        seed_ratio=None,
        seed_hours=None,
        qb_category=None,
    ) == ("Show BD Remux", "unknown", 5, "G" * 128, "retire_on_publish", 0.0, 0, "")
    assert submitted(
        "d",
        "Show BD Remux",
        retention_mode="seed_until",
        seed_ratio=1.5,
        qb_category="  hoshi  ",
    ) == ("Show BD Remux", "remux", 1, "", "seed_until", 1.5, 0, "hoshi")
    assert submitted(
        "e", "Show", tier="web", retention_mode="seed_until", seed_hours=12
    ) == ("Show", "web", 1, "", "seed_until", 0.0, 12, "")
    assert submitted("f", "Show", retention_mode="keep_seeding", seed_ratio=2) == (
        "Show", "unknown", 1, "", "keep_seeding", 2.0, 0, ""
    )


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
    first("single", single)
    with pytest.raises(TransferError) as exc:
        replay("single", single)
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "NOT_SEASON_PACK",
        "种子名称未覆盖所选整季",
        422,
    )
    assert trace == [
        "db:open", "SELECT intents", "db:commit",
        "db:open", "SELECT season_pack_links", "db:rollback",
    ]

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
    assert exc.value.message == "种子正片文件清单未覆盖所选整季，请选择其他发行包"
    assert sql(tmp_path, "demo", "SELECT * FROM season_pack_links") == []

    # 能通过的重放补存整季核对记录，返回原任务。
    full = {"torrent_base64": torrent_b64("Show Complete", ["S01E01.mkv", "S01E02.mkv"])}
    receipt = first("full", full)
    assert replay("full", full, confirm_season_pack=True) == receipt
    assert trace == [
        "db:open", "SELECT intents", "db:commit",
        "db:open", "SELECT season_pack_links", "INSERT season_pack_links", "db:commit",
    ]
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
    assert trace == [
        "db:open", "SELECT intents", "db:commit",
        "db:open", "SELECT season_pack_links", "INSERT season_pack_links", "db:commit",
    ]
    assert sql(
        tmp_path,
        "demo",
        "SELECT confirmed FROM season_pack_links WHERE transfer_id=?",
        (receipt["id"],),
    ) == [(1,)]

    # 单集角色的重放不碰整季规则。
    assert replay("single", single, role="episode")["title"] == "Show Complete"
    assert trace == ["db:open", "SELECT intents", "db:commit"]


def test_submit_side_effect_order_for_new_merged_and_replayed_transfers(tmp_path, trace):
    config = {"mode": "demo"}
    pack = collection("c1", pack=True)
    body = {"magnet": magnet("a", "Show Complete"), "idempotency_key": "k"}
    created = service.submit(tmp_path, config, pack, body)
    assert trace == [
        "db:open", "SELECT intents", "db:commit",
        "db:open", "BEGIN", "SELECT identities", "SELECT intents",
        "INSERT transfers", "INSERT identities", "INSERT links",
        "INSERT season_pack_links", "INSERT intents", "SELECT transfers", "db:commit",
    ]
    trace.clear()
    assert service.submit(tmp_path, config, pack, body) == created
    assert trace == [
        "db:open", "SELECT intents", "db:commit",
        "db:open", "SELECT season_pack_links", "INSERT season_pack_links", "db:commit",
    ]
    trace.clear()
    merged = service.submit(
        tmp_path, config, collection("c2"), {"magnet": magnet("a", "Show Complete")}
    )
    assert merged["id"] == created["id"]
    assert trace == [
        "db:open", "db:commit",
        "db:open", "BEGIN", "SELECT identities",
        "UPDATE transfers", "INSERT identities", "INSERT links",
        "SELECT transfers", "db:commit",
    ]
    trace.clear()
    with pytest.raises(TransferError):
        service.submit(tmp_path, config, collection("c3"), {"magnet": magnet("a", "Show"), "seed_ratio": -1})
    assert trace == ["db:open", "db:commit"]


# ---------------------------------------------------------------- _poll_one


def test_poll_reports_other_client_without_touching_anything(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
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
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "qb.add",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    payload, tag = qb.added[0]
    assert tag == "animebd-" + t["id"]
    assert (payload.stop_at_metadata, payload.start_stopped, payload.category) == (False, False, "cat")
    assert (payload.private, payload.magnet) == (False, magnet("a", "Show"))
    saved = stored(tmp_path, "live", t["id"])
    assert (saved["status"], saved["message"]) == ("rejected", "下载器拒绝")


@pytest.mark.parametrize("created", [True, False])
def test_poll_survives_lost_add_response(tmp_path, trace, created):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, add_error=TransferError("NETWORK", "连接中断"), create_on_add=created)
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert assets == []
    head = ["db:open", "UPDATE transfers", "db:commit", "qb.add", "qb.torrents"]
    assert trace == head + ["db:open", "UPDATE transfers", "db:commit"]
    saved = stored(tmp_path, "live", t["id"])
    if created:
        assert issue is None
        assert (saved["status"], saved["message"], saved["remote_hash"]) == (
            "metadata",
            "等待种子元数据",
            "a" * 40,
        )
    else:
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
        assets, issue = poll(tmp_path, config, transfer_row(tmp_path, config, "c1", t["id"]), qb, c)
        message = "尚未查到下载器记录；核对任务后可重新提交"
        assert issue == {"code": "SUBMISSION_UNCERTAIN", "message": message, "transfer_id": t["id"]}
        saved = stored(tmp_path, "live", t["id"])
        assert (saved["status"], saved["message"]) == ("uncertain", message)
        assert len(qb.added) == 1


def test_poll_does_not_resubmit_when_another_poller_owns_the_queue_slot(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    row = transfer_row(tmp_path, config, "c1", t["id"])
    set_status(tmp_path, "live", t["id"], "submitting")
    trace.clear()
    qb = FakeQB(trace)
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert (assets, issue["code"]) == ([], "SUBMISSION_UNCERTAIN")
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    assert qb.added == [] and stored(tmp_path, "live", t["id"])["status"] == "uncertain"


@pytest.mark.parametrize(
    "status, expected",
    [
        ("rejected", ("CLIENT_REJECTED", "之前被拒绝", "rejected")),
        ("downloading", ("SUBMISSION_UNCERTAIN", "尚未查到下载器记录；核对任务后可重新提交", "uncertain")),
        ("metadata", ("SUBMISSION_UNCERTAIN", "尚未查到下载器记录；核对任务后可重新提交", "uncertain")),
    ],
)
def test_poll_missing_remote_task(tmp_path, trace, status, expected):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "live", t["id"], status, "之前被拒绝")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    code, message, final = expected
    assert poll(tmp_path, config, row, FakeQB(trace), c) == (
        [],
        {"code": code, "message": message, "transfer_id": t["id"]},
    )
    assert trace == ([] if status == "rejected" else ["db:open", "UPDATE transfers", "db:commit"])
    assert stored(tmp_path, "live", t["id"])["status"] == final


def test_poll_requires_remote_hash(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, rows=[{"tags": row["tag"], "state": "downloading", "progress": 0.5}])
    with pytest.raises(TransferError) as exc:
        poll(tmp_path, config, row, qb, c)
    assert (exc.value.code, exc.value.message, exc.value.status) == (
        "INVALID_RESPONSE",
        "下载器缺少任务标识",
        502,
    )
    assert trace == []


@pytest.mark.parametrize(
    "state, progress, status, message",
    [
        ("metaDL", 1, "metadata", "等待种子元数据"),
        ("checkingResumeData", 0.2, "checking", "下载器正在校验或搬移文件"),
        ("moving", 1, "checking", "下载器正在校验或搬移文件"),
        ("error", 0.3, "blocked", "请检查下载器中的任务状态"),
        ("missingFiles", 1, "blocked", "请检查下载器中的任务状态"),
        ("unknown", 1, "blocked", "请检查下载器中的任务状态"),
        ("pausedDL", 0.3, "paused_remote", "已在下载器暂停"),
        ("stoppedDL", 0.3, "paused_remote", "已在下载器暂停"),
        ("downloading", 0.3, "downloading", "正在下载"),
    ],
)
def test_poll_maps_remote_state_and_records_size(tmp_path, trace, state, progress, status, message):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(
        trace,
        rows=[remote_row("a", row["tag"], state=state, progress=progress, size=100, amount_left=70)],
    )
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert assets == []
    if status == "blocked":
        assert issue == {"code": "CLIENT_STATE", "message": message, "transfer_id": t["id"]}
    else:
        assert issue is None
    expected = [
        "db:open", "INSERT transfer_stats", "db:commit",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    if status in ("paused_remote", "downloading", "checking"):
        expected += ["db:open", "SELECT season_metadata_holds", "db:commit"]
        if progress < 1:
            expected += ["db:open", "SELECT controlled_stops", "db:commit"]
    assert trace == expected
    saved = stored(tmp_path, "live", t["id"])
    assert (saved["status"], saved["message"], saved["progress"], saved["remote_hash"]) == (
        status,
        message,
        progress,
        "a" * 40,
    )
    assert sql(tmp_path, "live", "SELECT * FROM transfer_stats") == [(t["id"], 30, 100)]


def test_poll_records_completed_bytes_when_amount_left_is_missing(tmp_path):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    qb = FakeQB([], rows=[remote_row("a", row["tag"], state="downloading", progress=0.4, size=100, completed=40)])
    poll(tmp_path, config, row, qb, c)
    assert sql(tmp_path, "live", "SELECT * FROM transfer_stats") == [(t["id"], 40, 100)]


@pytest.mark.parametrize("status", ["downloading", "paused_remote", "metadata"])
def test_poll_releases_metadata_hold(tmp_path, trace, status):
    config = live_config(tmp_path)
    c = collection()
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show")})
    set_status(tmp_path, "live", t["id"], "downloading")
    with transfer_db(tmp_path, "live") as conn:
        conn.execute("INSERT INTO season_metadata_holds VALUES(?)", (t["id"],))
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    state = {"downloading": "downloading", "paused_remote": "stoppedDL", "metadata": "metaDL"}[status]
    qb = FakeQB(trace, rows=[remote_row("a", row["tag"], state=state, progress=0.5)])
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    held = sql(tmp_path, "live", "SELECT * FROM season_metadata_holds")
    if status == "metadata":
        assert held == [(t["id"],)]
        assert trace == ["db:open", "UPDATE transfers", "db:commit"]
        return
    assert held == []
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "db:open", "SELECT season_metadata_holds", "db:commit",
        *(["qb.control:start"] if status == "paused_remote" else []),
        "db:open", "DELETE season_metadata_holds", "db:commit",
        "db:open", "SELECT controlled_stops", "db:commit",
    ]


def test_poll_episode_transfer_through_metadata_hold_to_ready(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=3)
    body = {"magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"]}
    t = service.submit(tmp_path, config, c, body)
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace)
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert trace == [
        "db:open", "UPDATE transfers", "SELECT links", "INSERT season_metadata_holds", "db:commit",
        "qb.add", "qb.torrents",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    payload, _ = qb.added[0]
    assert (payload.stop_at_metadata, payload.start_stopped) == (True, False)

    qb.rows[0].update(state="stoppedDL", progress=0.1, size=1000, amount_left=900)
    qb.file_rows = [
        {"name": "Show - 02.mkv", "priority": 1, "progress": 0.1},
        {"name": "NCOP.mkv", "priority": 1, "progress": 0.1},
    ]
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert trace == [
        "db:open", "INSERT transfer_stats", "db:commit",
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "SELECT season_metadata_holds", "db:commit",
        "qb.control:start",
        "db:open", "DELETE season_metadata_holds", "db:commit",
        "db:open", "SELECT controlled_stops", "db:commit",
    ]

    qb.rows[0].update(state="stalledUP", progress=1, amount_left=0, save_path=str(tmp_path / "dl"))
    qb.file_rows = disk_files(tmp_path, ["Show - 02.mkv", "NCOP.mkv"])
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    assets, issue = poll(tmp_path, config, row, qb, c)
    assert issue is None
    assert trace == [
        "db:open", "INSERT transfer_stats", "db:commit",
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "SELECT season_metadata_holds", "db:commit",
    ]
    base = {
        "size": 4,
        "release": "Show - 02",
        "transfer_id": t["id"],
        "tier": "unknown",
        "link_role": "episode",
        "link_target_keys": ["S01E02"],
        "episode_offset": 0,
        "revision": 1,
        "release_group": "",
    }
    assert assets == [
        {**base, "path": str((tmp_path / "dl" / "Show - 02.mkv").resolve()), "relative": "Show - 02.mkv", "index": 0},
        {**base, "path": str((tmp_path / "dl" / "NCOP.mkv").resolve()), "relative": "NCOP.mkv", "index": 1},
    ]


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
    # 单集分支在连接仍打开时就发出 stop（整季分支则是提交后才发）。
    tail = {
        "exclusive": ["db:open", "SELECT links", "qb.control:stop", "db:commit"],
        "shared": ["db:open", "SELECT links", "db:commit"],
        "paused": [],
        "complete": [],
    }[variant]
    assert trace == ["db:open", "UPDATE transfers", "db:commit", "qb.files", *tail]


def test_poll_episode_issue_lists_at_most_fifty_videos(tmp_path):
    config = live_config(tmp_path)
    c = collection(episodes=3)
    body = {"magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"]}
    t = service.submit(tmp_path, config, c, body)
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    names = [f"Show - {n:02d}.mkv" for n in range(1, 61)] + ["notes.txt"]
    qb = FakeQB([], rows=[remote_row("a", row["tag"], state="pausedDL", progress=0.5)],
                files=[{"name": n} for n in names])
    _, issue = poll(tmp_path, config, row, qb, c)
    assert issue["message"] == "单集订阅任务包含 60 个视频文件，已拒绝多集合集包"
    assert issue["assets"] == [{"relative": n} for n in names[:50]]


@pytest.mark.parametrize("pack", [False, True])
def test_poll_ready_with_empty_file_list_waits_without_second_lookup(tmp_path, trace, pack):
    config = live_config(tmp_path)
    c = collection(episodes=3, pack=pack)
    if pack:
        body = {"magnet": magnet("a", "Show Complete")}
    else:
        body = {"magnet": magnet("a", "Show - 02"), "role": "episode", "target_keys": ["S01E02"]}
    t = service.submit(tmp_path, config, c, body)
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, rows=[remote_row("a", row["tag"], state="stalledUP", progress=1)])
    assert poll(tmp_path, config, row, qb, c) == (
        [],
        {"code": "WAIT_FILES", "message": "等待下载器文件清单", "transfer_id": t["id"]},
    )
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    saved = stored(tmp_path, "live", t["id"])
    assert (saved["status"], saved["message"], saved["progress"]) == ("waiting_files", "等待下载器文件清单", 1)


def test_poll_pack_without_file_list_does_not_resume_controlled_stop(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=2, pack=True)
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show Complete")})
    set_status(tmp_path, "live", t["id"], "downloading")
    with transfer_db(tmp_path, "live") as conn:
        conn.execute("INSERT INTO controlled_stops VALUES(?)", (t["id"],))
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace, rows=[remote_row("a", row["tag"], state="downloading", progress=0.5)])
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert trace == ["db:open", "UPDATE transfers", "db:commit", "qb.files"]
    qb.file_rows = [{"name": "Show S01E01.mkv"}, {"name": "Show S01E02.mkv"}]
    trace.clear()
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "SELECT season_metadata_holds", "db:commit",
        "db:open", "SELECT controlled_stops", "db:commit",
        "qb.control:start",
        "db:open", "DELETE controlled_stops", "db:commit",
    ]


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
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "SELECT season_metadata_holds", "db:commit",
    ]


def test_poll_unconfirmed_pack_review_holds_and_lists_two_hundred_videos(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=2, pack=True)
    t = service.submit(tmp_path, config, c, {"magnet": magnet("a", "Show Complete")})
    set_status(tmp_path, "live", t["id"], "downloading")
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    names = [f"Feature {n:03d}.mkv" for n in range(250)]
    qb = FakeQB(
        trace,
        rows=[remote_row("a", row["tag"], state="downloading", progress=0.5)],
        files=[{"name": n} for n in names],
    )
    _, issue = poll(tmp_path, config, row, qb, c)
    assert (issue["code"], issue["message"]) == (
        "CHECK_SEASON_PACK",
        "文件清单的集号或分季方式需要核对，请查看来源并确认覆盖整季",
    )
    assert issue["assets"] == [{"relative": n} for n in names[:200]]
    assert trace == [
        "db:open", "UPDATE transfers", "db:commit",
        "qb.files",
        "db:open", "SELECT links", "INSERT season_metadata_holds", "db:commit",
        "qb.control:stop",
    ]
    assert sql(tmp_path, "live", "SELECT * FROM season_metadata_holds") == [(t["id"],)]


def test_poll_raw_pack_needing_review_is_added_stopped(tmp_path, trace):
    config = live_config(tmp_path)
    c = collection(episodes=2, pack=True)
    encoded = torrent_b64("Show BDRip", ["Feature A.mkv", "Feature B.mkv"])
    t = service.submit(tmp_path, config, c, {"torrent_base64": encoded, "qb_category": "bd"})
    row = transfer_row(tmp_path, config, "c1", t["id"])
    trace.clear()
    qb = FakeQB(trace)
    assert poll(tmp_path, config, row, qb, c) == ([], None)
    assert trace == [
        "db:open", "UPDATE transfers", "SELECT links", "SELECT links",
        "INSERT season_metadata_holds", "db:commit",
        "qb.add", "qb.torrents",
        "db:open", "UPDATE transfers", "db:commit",
    ]
    payload, _ = qb.added[0]
    assert (payload.stop_at_metadata, payload.start_stopped, payload.category) == (False, True, "bd")
    assert payload.raw == base64.b64decode(encoded) and payload.private is False
    assert load(row["hashes"]) == list(payload.hashes)
