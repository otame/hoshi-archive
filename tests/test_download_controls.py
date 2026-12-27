import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_bd_cleanup import setup as completed_download  # noqa: F401

from backend.app import create_app
from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.transfers import controls, service
from backend.transfers.torrents import TransferError

pytestmark = pytest.mark.integration


class DownloadClient:
    def __init__(self):
        self.rows = []
        self.calls = []
        self.fail = False

    def torrents(self):
        if self.fail:
            raise TransferError("UNAVAILABLE", "下载器暂不可用", 503)
        return self.rows

    def files(self, ident):
        return []

    def add(self, payload, tag):
        self.rows.append(
            dict(
                hash=payload.hashes[0],
                tags=tag,
                state="downloading",
                progress=0.25,
                size=4096,
                amount_left=3072,
                private=False,
            )
        )

    def control(self, cmd, ident, delete_files=False):
        row = next(x for x in self.rows if x["hash"] == ident)
        self.calls.append((cmd, ident, "files") if delete_files else (cmd, ident))
        if cmd == "delete":
            self.rows.remove(row)
        else:
            row["state"] = {"start": "downloading", "stop": "stoppedDL"}[cmd]

    def delete_many(self, hashes):
        for h in hashes:
            self.control("delete", h, delete_files=True)
        return set()


HASH = "a" * 40


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    remote = DownloadClient()
    monkeypatch.setattr(controls, "QBittorrent", lambda _: remote)
    monkeypatch.setattr(service, "QBittorrent", lambda _: remote)
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as api:
        library = api.app.state.library
        library.configure({"qb_url": "http://localhost:18510"})

        def make(number, **options):
            c = library.create(
                {
                    "title": "Test series",
                    "kind": "tv",
                    "provider": "tmdb",
                    "source_id": str(number),
                    "year": 2025,
                },
                "aired",
                [{"key": "S01E01", "season": 1, "episode": 1}],
                {},
            )
            service.submit(
                library.folder,
                library.config(),
                c,
                {"magnet": "magnet:?xt=urn:btih:" + HASH + "&dn=Season+One", **options},
            )
            library.downloads.step()
            return c["id"]

        yield api, library, remote, make


def test_live_progress_shared_control_and_remaining_files(setup, tmp_path):
    api, lib, qb, make = setup
    a, b = make(1), make(2)

    def get(cid):
        return api.get("/api/collections/" + cid).json()

    def action(cid, op):
        return api.post(f"/api/collections/{cid}/{op}")

    assert get(a)["download_progress"] == dict(
        count=1,
        known=1,
        finished=0,
        completed_bytes=1024,
        total_bytes=4096,
        fraction=0.25,
        statuses=["downloading"],
        accelerable=1,  # A public pack qB is downloading: 115 can boost it.
    )
    assert action(a, "pause").json()["state"] == "paused" and not qb.calls
    assert "共享" in get(a)["control_note"]
    assert action(b, "pause").json()["state"] == "paused" and qb.calls == [
        ("stop", HASH)
    ]
    assert "已在下载器暂停" in get(b)["control_note"]
    # 暂停后不再同步下载器，进度和传输列表也要显示已暂停。
    assert get(b)["download_progress"]["statuses"] == ["paused_remote"]
    (task,) = api.get(f"/api/collections/{b}/transfers").json()["items"]
    assert task["status"] == "paused_remote"
    # 旧版本暂停后停在「正在下载」的记录，重启时改过来；还有别的片单在下的不动。
    with service.db(lib.folder, "live") as conn:
        conn.execute("UPDATE transfers SET status='downloading'")
    controls.mark_paused(lib.folder, [b])
    assert get(b)["download_progress"]["statuses"] == ["downloading"]
    Library(lib.folder, "live").close()
    assert get(b)["download_progress"]["statuses"] == ["paused_remote"]
    api.post(f"/api/collections/{b}/resume", headers={"X-Hoshi-Client": "browser"})
    assert "来自网页操作" in get(b)["history"][0]["detail"]
    assert "来自接口调用" in get(b)["history"][1]["detail"]
    action(b, "pause")
    qb.calls[:] = qb.calls[:1]
    assert action(a, "resume").json()["state"] == "active" and qb.calls[-1] == (
        "start",
        HASH,
    )
    held = tmp_path / "untouched.mkv"
    held.write_bytes(b"source data")
    # Removing the active user of a job still linked to a paused list stops it.
    assert api.delete("/api/collections/" + a).json()["state"] == "deleted"
    assert qb.calls[-1] == ("stop", HASH) and len(qb.rows) == 1
    assert api.get("/api/collections/" + a).status_code == 404
    assert [c["id"] for c in api.get("/api/collections").json()["items"]] == [b]
    with ThreadPoolExecutor(2) as pool:
        out = list(
            pool.map(
                lambda _: api.delete("/api/collections/" + b).status_code, range(2)
            )
        )
    assert out == [200, 200] and qb.calls.count(("delete", HASH)) == 1 and not qb.rows
    assert held.read_bytes() == b"source data"
    again = make(2)
    assert again != b and get(again)["state"] == "active"


def test_remote_identity_and_external_stop_are_respected(setup):
    api, lib, qb, make = setup
    a = make(1)
    remote = qb.rows[0]
    remote["state"] = "stoppedDL"
    url = "/api/collections/" + a
    assert api.post(url + "/pause").status_code == 200
    assert api.post(url + "/resume").status_code == 200
    assert not qb.calls
    remote["state"] = "downloading"
    tag = remote["tags"]
    remote["tags"] = ""
    qb.rows.append({**remote, "hash": "b" * 40, "tags": tag})
    assert "外部任务" in api.post(url + "/pause").json()["note"]
    assert "外部任务" in api.delete(url).json()["note"]
    assert not qb.calls and len(qb.rows) == 2


def test_lost_delete_response_remains_recoverable(setup, monkeypatch):
    api, lib, qb, make = setup
    cid = make(1)
    url = "/api/collections/" + cid
    control = qb.control

    def lost_response(command, ident):
        control(command, ident)
        raise TransferError("UNAVAILABLE", "连接中断", 503)

    monkeypatch.setattr(qb, "control", lost_response)
    assert api.delete(url).status_code == 503
    assert api.get(url).json()["state"] == "deleting"
    assert api.delete(url).json()["state"] == "deleted"
    assert qb.calls == [("delete", HASH)] and not qb.rows


def test_slow_release_lookup_allows_pause_and_cannot_add_a_late_transfer(setup, monkeypatch):
    api, lib, qb, make = setup
    cid = make(1)
    base = f"/api/collections/{cid}"
    started, release = Event(), Event()
    original = service.prepare

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "prepare", blocked)
    monkeypatch.setattr("backend.transfers.routes.with_parts", lambda request, collection: collection)
    with ThreadPoolExecutor(2) as pool:
        add = pool.submit(api.post, base + "/transfers", json={"magnet": "magnet:?xt=urn:btih:" + "b" * 40})
        try:
            assert started.wait(5)
            pause = pool.submit(api.post, base + "/pause")
            assert pause.result(timeout=5).json()["state"] == "paused"
        finally:
            release.set()
        assert add.result(timeout=5).status_code == 409
    assert qb.calls == [("stop", HASH)]
    assert len(service.list_transfers(lib.folder, lib.config(), cid)) == 1


def test_new_pause_wins_while_resume_is_in_flight(setup, monkeypatch):
    api, lib, qb, make = setup
    cid = make(1)
    url = "/api/collections/" + cid
    api.post(url + "/pause").raise_for_status()
    started, release, saved = Event(), Event(), Event()
    control, tx = qb.control, lib.store.tx

    def blocked_start(cmd, ident):
        if cmd == "start":
            started.set()
            assert release.wait(10)
        control(cmd, ident)

    @contextmanager
    def observe_commit(*args, **kwargs):
        with tx(*args, **kwargs) as run:
            yield run
        if lib.collection(cid)["state"] == "pausing":
            saved.set()

    monkeypatch.setattr(qb, "control", blocked_start)
    # qB 已接收 start，列表仍是上次暂停时的快照。
    stale = [dict(qb.rows[0])]
    monkeypatch.setattr(qb, "torrents", lambda: stale)
    monkeypatch.setattr(lib.store, "tx", observe_commit)
    with ThreadPoolExecutor(2) as pool:
        resume = pool.submit(api.post, url + "/resume")
        try:
            assert started.wait(5)
            pause = pool.submit(api.post, url + "/pause")
            assert saved.wait(5)
            assert qb.calls == [("stop", HASH)]
        finally:
            release.set()
        assert resume.result().status_code == 409
        assert pause.result().json()["state"] == "paused"
    assert qb.calls == [("stop", HASH), ("start", HASH), ("stop", HASH)]
    assert qb.rows[0]["state"] == "stoppedDL"
    assert lib.collection(cid)["state"] == "paused"


def test_pause_supersedes_an_automatic_release_with_a_lost_response(setup, monkeypatch):
    api, lib, qb, make = setup
    control = qb.control

    def lose_start_response(cmd, ident):
        control(cmd, ident)
        if cmd == "start":
            raise TransferError("UNAVAILABLE", "连接中断", 503)

    monkeypatch.setattr(qb, "control", lose_start_response)
    monkeypatch.setattr(qb, "torrents", lambda: [dict(r, state="stoppedDL") for r in qb.rows])
    monkeypatch.setattr(qb, "files", lambda ident: [{"name": "Test series S01E01.mkv"}])
    cid = make(1, role="episode", target_keys=["S01E01"])
    assert qb.calls == [("start", HASH)]
    assert api.post(f"/api/collections/{cid}/pause").json()["state"] == "paused"
    lib.downloads.step()
    assert qb.calls == [("start", HASH), ("stop", HASH)]
    assert qb.rows[0]["state"] == "stoppedDL"


def test_control_failure_persists_and_is_retried_on_reopen(setup, tmp_path):
    api, lib, qb, make = setup
    a = make(1)
    qb.fail = True
    url = "/api/collections/" + a
    assert api.post(url + "/pause").status_code == 503
    assert api.get(url).json()["state"] == "pausing"
    asked = api.get(url).json()["history"][0]
    assert asked["action"] == "control"
    assert "已请求暂停" in asked["detail"] and "来自接口调用" in asked["detail"]
    qb.fail = False
    clock = ManualClock(lib.now())
    with TestClient(create_app(tmp_path, "live", start_worker=False, clock=clock)) as reopened:
        restored = reopened.app.state.library
        restored.wake(a)
        assert not restored.retry_control() and not qb.calls
        clock.advance(20)
        assert restored.retry_control()
        paused = reopened.get(url).json()
        assert paused["state"] == "paused" and "后台重试" in paused["history"][0]["detail"]
        assert qb.calls == [("stop", HASH)]
        qb.fail = True
        assert reopened.delete(url).status_code == 503
        assert reopened.get(url).json()["state"] == "deleting"
        qb.fail = False
        assert reopened.delete(url).status_code == 200
        assert reopened.get(url).status_code == 404


def _transfers(api, cid):
    return api.get(f"/api/collections/{cid}/transfers").json()["items"]


def test_wrong_download_cannot_be_published_while_qb_removes_it(
    completed_download, monkeypatch, tmp_path  # noqa: F811
):
    lib, root, qb, add, _ = completed_download
    cid, tid = add()
    lib.downloads.step()
    lib.download_events._step()
    assert service.load_assets(lib.folder, lib.config(), lib.collection(cid))["assets"]
    entered, resume = Event(), Event()
    send = qb.control

    def delete(action, ident, *, delete_files):
        assert action == "delete" and delete_files
        entered.set()
        assert resume.wait(10)
        for item in qb.members:
            (root.parent / item["name"]).unlink()
        send(action, ident)

    monkeypatch.setattr(qb, "control", delete)
    with ThreadPoolExecutor() as pool:
        removing = pool.submit(controls.remove, lib, cid, tid)
        try:
            assert entered.wait(5)
            pool.submit(lib._work_once).result(timeout=5)
        finally:
            resume.set()
        removing.result(timeout=5)
    lib._work_once()
    assert not service.list_transfers(lib.folder, lib.config(), cid)
    assert qb.commands == ["delete"] and not (root / "Show S01E01.mkv").exists()
    assert not ledger.active_versions(lib.folder, cid)
    assert not list((tmp_path / "tv").rglob("*.mkv"))


def test_removal_refuses_a_download_during_publication(completed_download, monkeypatch):  # noqa: F811
    from backend.media import publish

    lib, root, qb, add, _ = completed_download
    cid, tid = add()
    entered, resume = Event(), Event()
    write = publish._write

    def publishing(*args):
        entered.set()
        assert resume.wait(10)
        return write(*args)

    monkeypatch.setattr(publish, "_write", publishing)
    send = qb.control
    monkeypatch.setattr(qb, "control", lambda action, h, **kw: send(action, h))
    with ThreadPoolExecutor() as pool:
        task = pool.submit(lib._work_once)
        try:
            assert entered.wait(5)
            with pytest.raises(TransferError) as refused:
                controls.remove(lib, cid, tid)
            assert refused.value.status == 409
        finally:
            resume.set()
        task.result(timeout=5)
    assert not qb.commands and (root / "Show S01E01.mkv").exists()
    assert ledger.active_versions(lib.folder, cid)["S01E01"]["transfer_id"] == tid


def test_restart_after_interrupted_removal_requires_fresh_qb_confirmation(
    completed_download, monkeypatch  # noqa: F811
):
    from backend.library import Library

    lib, _, qb, add, _ = completed_download
    cid, tid = add()
    lib.downloads.step()
    assert service.load_assets(lib.folder, lib.config(), lib.collection(cid))["assets"]

    def interrupted(*args, **kwargs):
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(qb, "control", interrupted)
        with pytest.raises(SystemExit):
            controls.remove(lib, cid, tid)
    lib.close()
    restarted = Library(lib.folder, "live", clock=lib.clock)
    try:
        collection = restarted.collection(cid)
        assert not service.load_assets(lib.folder, restarted.config(), collection)["assets"]
        restarted.downloads.step()
        assert service.load_assets(lib.folder, restarted.config(), collection)["assets"]
    finally:
        restarted.close()


def test_a_shared_download_is_only_unlinked_until_its_last_list(setup):
    api, lib, qb, make = setup
    a, b = make(1), make(2)
    [transfer] = _transfers(api, a)
    first = api.delete(f"/api/collections/{a}/transfers/{transfer['id']}")
    assert "其他片单还在用" in first.json()["message"]
    assert not qb.calls and len(qb.rows) == 1
    assert _transfers(api, a) == [] and [t["id"] for t in _transfers(api, b)] == [transfer["id"]]

    # 整张片单删除时只移除它独占的单集，另一张片单还在下载共享的整包。
    c = make(3)
    collection = lib.collection(c)
    episode = "b" * 40
    service.submit(
        lib.folder, lib.config(), collection,
        {"magnet": "magnet:?xt=urn:btih:" + episode, "role": "episode", "target_keys": ["S01E01"]},
    )
    lib.downloads.step()
    result = api.delete("/api/collections/" + c).json()
    assert result["state"] == "deleted" and "1 个 qB 任务已移除" in result["note"]
    assert "共享" in result["note"] and qb.calls == [("delete", episode)]
    assert [(r["hash"], r["state"]) for r in qb.rows] == [(HASH, "downloading")]
    assert _transfers(api, b)[0]["status"] == "downloading"

    url = f"/api/collections/{b}/transfers/{transfer['id']}"
    qb.rows[0].update(content_path=lib.config()["download_root"] + "/Show")
    last = api.delete(url)
    assert last.status_code == 200, last.text
    assert last.json()["message"] == "已删除 qB 里的任务和下载的文件"
    assert not qb.rows and _transfers(api, b) == []
    assert api.get(f"/api/collections/{b}").json()["state"] == "active"
    logged = lib.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='transfer_removed'", (b,)
    )
    assert logged and logged["detail"].startswith("Season One：")
    assert api.delete(url).status_code == 404
    assert qb.calls == [("delete", episode), ("delete", HASH, "files")]


def test_removal_leaves_tasks_star_track_did_not_add(setup):
    api, lib, qb, make = setup
    cid = make(1)
    qb.rows[0]["tags"] = ""
    [transfer] = _transfers(api, cid)
    gone = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert "不是星轨添加的" in gone.json()["message"]
    assert not qb.calls and len(qb.rows) == 1 and _transfers(api, cid) == []


def test_a_download_already_gone_from_qb_can_still_be_removed(setup):
    api, lib, qb, make = setup
    cid = make(1)
    qb.rows.clear()
    lib.downloads.step()
    [transfer] = _transfers(api, cid)
    assert transfer["status"] == "uncertain"
    gone = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert gone.json()["message"] == "qB 里已经没有这个任务" and not qb.calls
    assert _transfers(api, cid) == []


def test_a_download_with_files_in_the_library_is_not_removed(setup):
    api, lib, qb, make = setup
    cid = make(1)
    [transfer] = _transfers(api, cid)
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/dl/e1.mkv", dest="/tv/e1.mkv",
            tier="bdrip", transfer_id=transfer["id"],
        )
    kept = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert kept.status_code == 409 and "已经有文件入库" in kept.json()["detail"]["message"]
    assert not qb.calls and len(qb.rows) == 1 and len(_transfers(api, cid)) == 1


def test_a_download_qb_has_not_listed_yet_waits(setup, monkeypatch):
    api, lib, qb, make = setup
    visible = "c" * 40
    with monkeypatch.context() as delayed:
        delayed.setattr(qb, "torrents", lambda: [r for r in qb.rows if r["hash"] != HASH])
        cid = make(1)
        url = "/api/collections/" + cid
        [transfer] = _transfers(api, cid)
        wait = api.delete(f"{url}/transfers/{transfer['id']}")
        assert wait.status_code == 409 and wait.json()["detail"]["code"] == "SUBMIT_PENDING"
        assert _transfers(api, cid) == [transfer]

        # 删整单时先处理可见任务，等 qB 列出第一条再自动补删。
        c = lib.collection(cid)
        service.submit(lib.folder, lib.config(), c, {"magnet": "magnet:?xt=urn:btih:" + visible})
        lib.downloads.step()
        assert [t["status"] for t in _transfers(api, cid)] == ["submitting", "downloading"]
        assert api.delete(url).status_code == 409
        assert api.get(url).json()["state"] == "deleting"
        assert qb.calls == [("delete", visible)] and _transfers(api, cid) == [transfer]
    lib.clock = ManualClock(lib.now() + 20)
    assert lib.retry_control()
    assert api.get(url).status_code == 404
    assert qb.calls == [("delete", visible), ("delete", HASH)] and not qb.rows


def test_batch_remove_one_snapshot_and_partial_protection(setup, monkeypatch):
    api, lib, qb, make = setup
    cid, other = make(1), make(2)
    shared = _transfers(api, cid)[0]["id"]
    c = lib.collection(cid)
    tasks = {}
    for ep in range(24, 47):
        h = f"{ep:040x}"
        tid = service.submit(
            lib.folder,
            lib.config(),
            c,
            {
                "magnet": f"magnet:?xt=urn:btih:{h}&dn=Show+S01E{ep}",
                "role": "episode",
                "target_keys": [f"S01E{ep}"],
                "tier": "web",
            },
        )["id"]
        tasks[ep] = tid
        if ep != 25:
            qb.rows.append(dict(hash=h, tags="" if ep == 24 else "animebd-" + tid))
    with controls.db(lib.folder, "live") as con:
        con.execute("UPDATE transfers SET status='downloading'")
        con.execute(
            "UPDATE transfers SET status='submitting',submitted=? WHERE id=?",
            (time.time(), tasks[25]),
        )
        con.execute("UPDATE transfers SET status='retiring' WHERE id=?", (tasks[26],))
        con.execute("UPDATE transfers SET status='retired' WHERE id=?", (tasks[27],))
        con.execute(
            """INSERT INTO cloud_jobs(transfer_id,kind,btih,account,folder,root,phase)
            VALUES(?,'boost','h','a','f','r','checking')""",
            (tasks[28],),
        )
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, cid, "S01E29", source="/dl/e29", dest="/tv/e29", tier="web", transfer_id=tasks[29]
        )
    for task in qb.rows:
        task["content_path"] = lib.config()["download_root"] + "/" + task["hash"]
    reads = []
    monkeypatch.setattr(qb, "torrents", lambda: reads.append(True) or list(qb.rows))
    url = f"/api/collections/{cid}/transfers/remove"
    assert api.post(url, json={"ids": []}).status_code == 422
    assert api.post(url, json={"ids": [1]}).status_code == 422
    response = api.post(url, json={"ids": [shared, *tasks.values(), tasks[30], "missing"]})
    assert response.status_code == 200, response.text
    result = response.json()
    assert reads == [True]
    assert set(result["removed"]) == {shared, tasks[24], *(tasks[n] for n in range(30, 47))}
    assert {s["code"] for s in result["skipped"]} == {
        "CLOUD_BUSY",
        "CLEANUP_PENDING",
        "PUBLISHED",
        "SUBMIT_PENDING",
        "NOT_FOUND",
    }
    assert "跳过 6 个" in result["message"]
    assert {r["id"] for r in _transfers(api, cid)} == {tasks[n] for n in range(25, 30)}
    assert _transfers(api, other)[0]["id"] == shared
    assert {r["hash"] for r in qb.rows} >= {HASH, f"{24:040x}"}
    assert qb.calls == [("delete", f"{n:040x}", "files") for n in range(30, 47)]
    assert lib.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='transfers_removed'", (cid,)
    )


def test_batch_delete_confirms_only_selected_hashes(monkeypatch):
    qb = controls.QBittorrent({"qb_url": "http://localhost:18510"})
    other = "b" * 40
    sent, checks = [], []
    monkeypatch.setattr(qb.http, "send", lambda url, data, headers: sent.append((url, data)))
    monkeypatch.setattr(
        qb,
        "_info",
        lambda query: checks.append(query) or ([{"hash": other}] if len(checks) == 1 else []),
    )
    assert not qb.delete_many([HASH, other])
    assert len(sent) == 1 and sent[0][0].endswith("/torrents/delete")
    assert b"deleteFiles=true" in sent[0][1]
    assert checks == [f"?hashes={HASH}%7C{other}", f"?hashes={other}"]
    with pytest.raises(TransferError):
        qb.delete_many(["all"])


def test_remove_protects_another_qb_task_using_the_same_content(setup, tmp_path):
    api, lib, qb, make = setup
    root = tmp_path / "downloads"
    lib.configure({"download_root": str(root)})
    cid = make(1)
    [transfer] = _transfers(api, cid)
    url = f"/api/collections/{cid}/transfers"
    tid = transfer["id"]
    qb.rows[0].update(content_path=str(root / "Show"), save_path=str(root))
    qb.rows.append({**qb.rows[0], "tags": "foreign", "hash": "b" * 40})
    refused = api.delete(f"{url}/{tid}")
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "CLEANUP_OVERLAP"
    assert not api.get(f"{url}/{tid}/removal-preview").json()["can_remove"]
    qb.rows[1]["content_path"] = str(root / "Show" / "Sub")
    result = api.post(f"{url}/remove", json={"ids": [tid]}).json()
    assert not result["removed"] and result["skipped"][0]["code"] == "CLEANUP_OVERLAP"
    assert not qb.calls and len(qb.rows) == 2 and _transfers(api, cid) == [transfer]


def test_remove_refuses_unknown_qb_content_path(setup):
    api, _, qb, make = setup
    cid = make(1)
    [transfer] = _transfers(api, cid)
    refused = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "PATH_UNMAPPED"
    assert not qb.calls and _transfers(api, cid) == [transfer]


def test_batch_removal_rechecks_overlap_after_dropping_metadata(setup, monkeypatch):
    api, lib, qb, make = setup
    cid = make(1)
    [first] = _transfers(api, cid)
    second = service.submit(
        lib.folder, lib.config(), lib.collection(cid),
        {"magnet": "magnet:?xt=urn:btih:" + "b" * 40},
    )["id"]
    lib.downloads.step()
    root = lib.config()["download_root"]
    qb.rows[0].update(content_path=root + "/Show", save_path=root)
    qb.rows[1].update(content_path="", save_path=root, state="metaDL")
    external = {**qb.rows[0], "tags": "external", "hash": "c" * 40}
    original = qb.control

    def intervening_task(cmd, ident, delete_files=False):
        original(cmd, ident, delete_files)
        if ident == "b" * 40:
            qb.rows.append(external)

    monkeypatch.setattr(qb, "control", intervening_task)
    monkeypatch.setattr(qb, "torrents", lambda: list(qb.rows))
    result = controls.remove_many(lib, cid, [first["id"], second])
    assert result["removed"] == [second]
    assert [item["code"] for item in result["skipped"]] == ["CLEANUP_OVERLAP"]
    assert qb.calls == [("delete", "b" * 40)]
    assert [item["id"] for item in _transfers(api, cid)] == [first["id"]]
