import base64
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_transfers import bencode

from backend.app import create_app
from backend.selection import resolve
from backend.transfers import service
from backend.transfers.client import QBittorrent
from backend.transfers.store import db, dumps, load
from backend.transfers.torrents import torrent_payload
from tests.transfer_fixtures import advance_downloads

REF = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
KEYS = [f"S01E{n:02d}" for n in range(1, 13)]


def torrent(title, paths, v2):
    info = {b"name": title.encode()}
    if v2:
        tree = {}
        for path in paths:
            branch = tree
            for part in path.split("/"):
                branch = branch.setdefault(part.encode(), {})
            branch[b""] = {b"length": 1}
        info.update({b"meta version": 2, b"file tree": tree})
    else:
        info.update(
            {
                b"pieces": b"x" * 20,
                b"files": [
                    {b"length": 1, b"path": [part.encode() for part in path.split("/")]}
                    for path in paths
                ],
            }
        )
    return base64.b64encode(bencode({b"info": info})).decode()


@pytest.mark.integration
def test_file_manifest_precedes_pack_claims_and_manual_override(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post(
            "/api/collections", json={"work_ref": REF, "keys": KEYS}
        ).json()
        endpoint = "/api/collections/" + order["id"] + "/transfers"

        def submit(paths, confirmed=False, *, v2=False):
            return api.post(
                endpoint,
                json={
                    "torrent_base64": torrent("Show S01 [01-12]", paths, v2),
                    "confirm_season_pack": confirmed,
                },
            )

        incomplete = [
            [f"Show S02E{n:02d}.mkv" for n in range(1, 13)],
            ["Show S01E01.mkv", "NCOP01.mkv", "特典/Show S01E02-E12.mkv"],
            ["Show S01E01.mkv", "Show S01E01 alternate.mkv"],
            ["extras/NCED01.mkv", "subtitles/01-12.ass"],
            ["S01 Complete/E01.mkv", "S01 Complete/ED E02-E12.mkv"],
        ]
        for paths in incomplete:
            # 目录层级用 v2 文件树，其余用 v1 文件列表。
            response = submit(paths, True, v2=any("/" in path for path in paths))
            assert (
                response.status_code == 422
                and response.json()["detail"]["code"] == "NOT_SEASON_PACK"
            ), paths
        assert api.get(endpoint).json()["items"] == []
        for paths in [
            ["Show S01E01-S01E12.mkv"],
            ["S01E01E02.mkv", "S01E03+E04.mkv", "S01E05-E12.mkv"],
            [f"Show 第{n}話.mkv" for n in range(1, 13)],
            [f"S01E{n:02d}.mkv" for n in range(1, 13)] + ["Season 2/01.mkv"],
        ]:
            assert submit(paths).status_code == 202, paths
        assert submit(["Season 01/[01–06].mkv", "Season 01/[07-12].mkv"], v2=True).status_code == 202
        unclear = ["Show feature A.mkv", "Show feature B.mkv"]
        assert submit(unclear).status_code == 202
        assert submit(unclear, True).status_code == 202


@pytest.mark.integration
def test_verified_split_cour_uses_local_numbering_only_after_review(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        selected = api.post(
            "/api/collections",
            json={"work_ref": REF, "subject_id": 3304, "keys": KEYS[6:]},
        )
        assert selected.status_code == 200
        endpoint = "/api/collections/" + selected.json()["id"] + "/transfers"
        body = {
            "torrent_base64": torrent(
                "Show Complete", [f"[{n:02d}].mkv" for n in range(1, 7)], False
            )
        }
        assert api.post(endpoint, json=body).status_code == 202
        assert (
            api.post(endpoint, json={**body, "confirm_season_pack": True}).status_code
            == 202
        )
        body["torrent_base64"] = torrent("Show Complete", ["Show S01E07-E12.mkv"], True)
        assert api.post(endpoint, json=body).status_code == 202
        body["torrent_base64"] = torrent("Show Complete", ["Show S02E07-E12.mkv"], True)
        assert (
            api.post(endpoint, json={**body, "confirm_season_pack": True}).status_code
            == 422
        )


@pytest.mark.integration
@pytest.mark.parametrize("legacy", [False, True])
def test_contradictory_release_creates_no_transfer_or_empty_collection(
    tmp_path, legacy
):
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    selection = {"work_ref": REF, "keys": KEYS, "sources": ["nyaa"]}
    with TestClient(app) as api:
        if legacy:
            old = resolve(lib, selection)
            old["policy"].pop("season_pack")
            existing = lib.create(**old)
        sid = api.post("/api/work-searches", json=selection).json()["id"]
        with db(lib.folder, "demo") as conn:
            items = load(
                conn.execute(
                    "SELECT items FROM results WHERE search_id=?", (sid,)
                ).fetchone()[0]
            )
            hit = items[0]
            origin = hit["origins"][0]
            params = dict(parse_qsl(urlsplit(origin["_download"]).query))
            origin["_download"] = "magnet:?" + urlencode(
                {**params, "dn": "Show S01E01.mkv"}
            )
            conn.execute(
                "UPDATE results SET items=? WHERE search_id=?", (dumps(items), sid)
            )
        response = api.post(
            "/api/work-searches/" + sid + "/download",
            json={
                "release_id": hit["id"],
                "origin_id": origin["id"],
                "confirm_season_pack": True,
            },
        )
        assert response.status_code == 422
        assert len(api.get("/api/collections").json()["items"]) == int(legacy)
        if legacy:
            assert (
                api.get("/api/collections/" + existing["id"] + "/transfers").json()[
                    "items"
                ]
                == []
            )
            assert "season_pack" not in lib.collection(existing["id"])["policy"]


class FakeDownloader:
    def __init__(self):
        self.rows = []
        self.paths = []
        self.calls = []
        self.holds = []

    def torrents(self):
        return self.rows

    def files(self, ident):
        return [
            {"name": path, "priority": priority, "progress": 0.1}
            for path, priority in self.paths
        ]

    def add(self, payload, tag):
        self.holds.append(payload.stop_at_metadata)
        self.rows.append(
            {
                "hash": payload.hashes[0],
                "tags": tag,
                "size": 10000,
                "amount_left": 9990,
                "state": "metaDL",
                "progress": 0.001,
                "private": False,
            }
        )

    def control(self, command, ident):
        self.calls.append(command)
        self.rows[0]["state"] = {"stop": "stoppedDL", "start": "downloading"}[command]


@pytest.mark.integration
@pytest.mark.parametrize("owner", ["exclusive", "external", "shared"])
def test_delayed_metadata_checks_only_selected_files_and_protects_other_users(
    tmp_path, monkeypatch, owner
):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    scope = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in range(1, 4)],
        "policy": {"season_pack": True},
    }
    ident = "b" * 40
    payload = {"magnet": "magnet:?xt=urn:btih:" + ident + "&dn=Show+S01+Complete"}
    q = FakeDownloader()
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    if owner == "external":
        q.rows.append(
            {
                "hash": ident,
                "tags": "outside",
                "state": "metaDL",
                "progress": 0.01,
                "private": False,
            }
        )
    service.submit(tmp_path, config, scope, payload)
    if owner == "shared":
        service.submit(
            tmp_path,
            config,
            {"id": "other", "policy": {}, "targets": scope["targets"][:1]},
            payload,
        )
    assert not advance_downloads(tmp_path, config, scope)["assets"]
    assert q.holds == {"exclusive": [True], "external": [], "shared": [False]}[owner]
    q.rows[0]["state"] = "downloading"
    q.paths = [("Show S01E01.mkv", 1), ("NCOP.mkv", 1), ("Show S01E02-E03.mkv", 0)]
    invalid = advance_downloads(tmp_path, config, scope)
    assert (
        invalid["assets"] == []
        and invalid["transfers"][0]["status"] == "pack_incomplete"
    )
    assert q.calls == (["stop"] if owner == "exclusive" else [])
    q.rows[0]["state"] = "stoppedDL"
    q.paths = [("Show S01E01-E03.mkv", 1)]
    advance_downloads(tmp_path, config, scope)
    assert q.calls == (["stop", "start"] if owner == "exclusive" else [])
    # After passing the metadata hold, a manual pause stays paused.
    q.rows[0]["state"] = "stoppedDL"
    advance_downloads(tmp_path, config, scope)
    assert q.calls == (["stop", "start"] if owner == "exclusive" else [])


@pytest.mark.integration
def test_uncertain_delayed_pack_requires_confirmation_and_missing_cannot_be_overridden(
    tmp_path, monkeypatch
):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    scope = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in (1, 2)],
        "policy": {"season_pack": True},
    }
    q = FakeDownloader()
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    t = service.submit(
        tmp_path,
        config,
        scope,
        {"magnet": "magnet:?xt=urn:btih:" + "e" * 40 + "&dn=Show+Complete"},
    )
    advance_downloads(tmp_path, config, scope)
    q.rows[0]["state"] = "stoppedDL"
    names = [f"Feature {n:03d}.mkv" for n in range(250)]
    q.paths = [(name, 1) for name in names]
    pending = advance_downloads(tmp_path, config, scope)
    assert pending["transfers"][0]["status"] == "pack_review"
    issue, = pending["issues"]
    assert (issue["code"], issue["message"]) == (
        "CHECK_SEASON_PACK",
        "文件清单的集号或分季方式需要核对，请查看来源并确认覆盖整季",
    )
    assert issue["assets"] == [{"relative": n} for n in names[:200]]
    assert q.calls == []
    # 核对期间 qB 意外开始下载，必须先停下，等人工确认后才能启动。
    q.rows[0]["state"] = "downloading"
    assert advance_downloads(tmp_path, config, scope)["issues"] == [issue]
    assert q.calls == ["stop"]
    with db(tmp_path, "live") as conn:
        assert conn.execute("SELECT transfer_id FROM season_metadata_holds").fetchone()[0] == t["id"]
    service.confirm_manifest(tmp_path, config, scope, t["id"])
    advance_downloads(tmp_path, config, scope)
    assert q.calls == ["stop", "start"]
    q.paths = [("E01.mkv", 1), ("Ending.mkv", 1)]
    assert (
        advance_downloads(tmp_path, config, scope)["transfers"][0]["status"]
        == "pack_incomplete"
    )
    assert q.calls == ["stop", "start", "stop"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "case", ["unknown", "complete", "external", "legacy_confirmed"]
)
def test_raw_torrent_first_add_and_review(tmp_path, monkeypatch, case):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    selection = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in (1, 2)],
        "policy": {"season_pack": True},
    }
    names = (
        ["S01E01.mkv", "S01E02.mkv"]
        if case == "complete"
        else ["Feature A.mkv", "Feature B.mkv"]
    )
    encoded = torrent("Show BDRip", names, False)
    payload = torrent_payload(base64.b64decode(encoded))
    sent = []
    wire = QBittorrent(config)
    monkeypatch.setattr(
        wire.http, "send", lambda url, data, headers: sent.append(data) or b"Ok."
    )
    q = FakeDownloader()
    q.paths = [(name, 1) for name in names]

    def add(p, tag):
        wire.add(p, tag)
        q.rows.append(
            {
                "hash": p.hashes[0],
                "tags": tag,
                "state": "stoppedDL" if p.start_stopped else "downloading",
                "progress": 0,
                "private": False,
            }
        )

    monkeypatch.setattr(q, "add", add)
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    if case == "external":
        q.rows.append(
            {
                "hash": payload.hashes[0],
                "tags": "outside",
                "state": "stoppedDL",
                "progress": 0,
                "private": False,
            }
        )
    body = {"torrent_base64": encoded, "idempotency_key": "retry"}
    if case == "legacy_confirmed":
        body["confirm_season_pack"] = True
    receipt = service.submit(tmp_path, config, selection, body)
    report = advance_downloads(tmp_path, config, selection)
    if case == "external":
        assert sent == []
    else:
        assert len(sent) == 1 and payload.raw in sent[0]
        assert (b'name="stopped"\r\n\r\ntrue' in sent[0]) == (case == "unknown")
        assert b'name="stopCondition"' not in sent[0]
    assert q.calls == []
    if case in ("unknown", "external"):
        assert report["transfers"][0]["status"] == "pack_review"
        assert not service.list_transfers(tmp_path, config, selection["id"])[0][
            "pack_confirmed"
        ]
        assert service.submit(tmp_path, config, selection, body)["id"] == receipt["id"]
        assert (
            advance_downloads(tmp_path, config, selection)["transfers"][0]["status"]
            == "pack_review"
        )
        service.confirm_manifest(tmp_path, config, selection, receipt["id"])
        advance_downloads(tmp_path, config, selection)
        advance_downloads(tmp_path, config, selection)
        assert q.calls == (["start"] if case == "unknown" else [])
        assert q.rows[0]["state"] == (
            "downloading" if case == "unknown" else "stoppedDL"
        )
    else:
        assert report["transfers"][0]["status"] == "downloading"
