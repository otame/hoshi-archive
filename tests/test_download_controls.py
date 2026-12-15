import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.transfers import controls, service
from backend.transfers.torrents import TransferError


class DownloadClient:
    def __init__(self):
        self.rows = []
        self.calls = []
        self.fail = False

    def torrents(self):
        if self.fail:
            raise TransferError("UNAVAILABLE", "下载器暂不可用", 503)
        return self.rows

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


HASH = "a" * 40


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    remote = DownloadClient()
    monkeypatch.setattr(controls, "QBittorrent", lambda _: remote)
    monkeypatch.setattr(service, "QBittorrent", lambda _: remote)
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as api:
        library = api.app.state.library
        library.configure({"qb_url": "http://localhost:18510"})

        def make(number):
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
                {"magnet": "magnet:?xt=urn:btih:" + HASH + "&dn=Season+One"},
            )
            service.poll_assets(library.folder, library.config(), c)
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


def test_control_failure_persists_and_is_retried_on_reopen(setup, tmp_path):
    api, lib, qb, make = setup
    a = make(1)
    qb.fail = True
    url = "/api/collections/" + a
    assert api.post(url + "/pause").status_code == 503
    assert api.get(url).json()["state"] == "pausing"
    qb.fail = False
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as reopened:
        reopened.app.state.library.refresh(a, "retry")
        assert reopened.get(url).json()["state"] == "paused"
        assert qb.calls == [("stop", HASH)]
        qb.fail = True
        assert reopened.delete(url).status_code == 503
        assert reopened.get(url).json()["state"] == "deleting"
        qb.fail = False
        assert reopened.delete(url).status_code == 200
        assert reopened.get(url).status_code == 404


def test_deleting_unsubmitted_download_needs_no_downloader(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        response = api.post(
            "/api/collections",
            json={
                "work_ref": {
                    "provider": "tmdb",
                    "kind": "movie",
                    "source_id": "900002",
                },
                "keys": ["movie"],
            },
        )
        cid = response.json()["id"]
        url = "/api/collections/" + cid
        assert api.post(url + "/pause").json()["state"] == "paused"
        assert api.post(url + "/resume").json()["state"] == "active"
        assert api.delete(url).json()["state"] == "deleted"
        assert not api.get("/api/collections").json()["items"]


def _transfers(api, cid):
    return api.get(f"/api/collections/{cid}/transfers").json()["items"]


def test_removing_a_wrong_download_deletes_its_task_and_files(setup):
    api, lib, qb, make = setup
    cid = make(1)
    [transfer] = _transfers(api, cid)
    gone = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert gone.status_code == 200, gone.text
    assert gone.json()["message"] == "已删除 qB 里的任务和下载的文件"
    assert qb.calls == [("delete", HASH, "files")] and not qb.rows
    assert _transfers(api, cid) == []
    assert api.get(f"/api/collections/{cid}").json()["state"] == "active"
    logged = lib.store.one(
        "SELECT detail FROM audit WHERE collection_id=? AND action='transfer_removed'", (cid,)
    )
    assert logged and logged["detail"].startswith("Season One：")
    again = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert again.status_code == 404


def test_a_shared_download_is_only_unlinked_until_its_last_list(setup):
    api, lib, qb, make = setup
    a, b = make(1), make(2)
    [transfer] = _transfers(api, a)
    first = api.delete(f"/api/collections/{a}/transfers/{transfer['id']}")
    assert "其他片单还在用" in first.json()["message"]
    assert not qb.calls and len(qb.rows) == 1
    assert _transfers(api, a) == [] and [t["id"] for t in _transfers(api, b)] == [transfer["id"]]
    last = api.delete(f"/api/collections/{b}/transfers/{transfer['id']}")
    assert last.status_code == 200 and qb.calls == [("delete", HASH, "files")]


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
    service.poll_assets(lib.folder, lib.config(), lib.collection(cid))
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


def test_a_download_qb_has_not_listed_yet_waits(setup):
    api, lib, qb, make = setup
    cid = make(1)
    qb.rows.clear()
    [transfer] = _transfers(api, cid)
    with controls.db(lib.folder, "live") as con:
        con.execute(
            "UPDATE transfers SET status='submitting', submitted=? WHERE id=?",
            (time.time(), transfer["id"]),
        )
    wait = api.delete(f"/api/collections/{cid}/transfers/{transfer['id']}")
    assert wait.status_code == 409 and wait.json()["detail"]["code"] == "SUBMIT_PENDING"
    assert len(_transfers(api, cid)) == 1
