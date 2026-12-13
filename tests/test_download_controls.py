from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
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

    def control(self, cmd, ident):
        row = next(x for x in self.rows if x["hash"] == ident)
        self.calls.append((cmd, ident))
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
