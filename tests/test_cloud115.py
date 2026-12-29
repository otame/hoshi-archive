"""Real transfer DB, filesystem and library. Remote APIs are deterministic fakes."""

import hashlib
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import archive_scope
from backend.app import create_app
from backend.clock import ManualClock
from backend.library import Library
from backend.transfers import acceleration, cloud_jobs, controls, openlist, service, web
from backend.transfers.client import QBittorrent
from backend.transfers.cloud_worker import CloudWorker
from backend.transfers.store import db
from backend.transfers.torrents import TransferError
from tests.http_fixtures import serve_http

pytestmark = pytest.mark.integration

HASH = "ab" * 20
MAGNET = "magnet:?xt=urn:btih:" + HASH
BODY = {"magnet": MAGNET + "&dn=Show&tr=https://tracker.invalid/passkey", "public_confirmed": True}
SAMPLE = Path(__file__).parents[1] / "backend/media/fixtures/sample.mkv"
VIDEO = SAMPLE.read_bytes()
SUB = b"1\n00:00:00,100 --> 00:00:00,400\n" + "字幕对白。\n".encode()
FILES = {"Show S01E01.mkv": VIDEO, "Show S01E01.chs.srt": SUB}


CONFIG = {"url": "http://openlist:5244", "token": "private-access", "folder": "/115/AnimeBD"}


def ok(data):
    return {"code": 200, "message": "success", "data": data}


def test_openlist_settings_are_private(tmp_path, monkeypatch):
    app = create_app(tmp_path, "live", start_worker=False)
    calls = []

    def request(url, method, **kwargs):
        assert kwargs["headers"]["Authorization"] == CONFIG["token"]
        assert url.startswith(CONFIG["url"] + "/api/")
        calls.append(url)
        if url.endswith("fs/list"):
            assert kwargs["json"]["path"] == CONFIG["folder"]
            return ok({"provider": "115 Cloud", "content": [], "total": 0})
        if url.endswith("fs/get"):
            assert method == "POST"
            return ok(
                {
                    "is_dir": True,
                    "provider": "115 Cloud"
                    if kwargs["json"]["path"] == CONFIG["folder"]
                    else "Local",
                }
            )
        assert method == "GET"
        if url.endswith("offline_download_tools"):
            assert kwargs["params"] == {"path": CONFIG["folder"]}
            return ok(["115 Cloud"])
        assert url.endswith("/task/offline_download/undone")
        return ok([])

    monkeypatch.setattr(openlist, "_request", request)
    with TestClient(app) as client:
        root = app.state.data_dir
        assert client.get("/api/openlist").json() == {"connected": False}
        assert client.post("/api/openlist/test", json=CONFIG).is_success
        assert not openlist.read(root)
        assert client.put("/api/openlist", json=CONFIG).is_success
        assert client.get("/api/openlist").json() == {
            "connected": True,
            "url": CONFIG["url"],
            "folder": CONFIG["folder"],
        }
        saved = openlist.read(root)
        assert saved["token"] == CONFIG["token"]
        assert client.put("/api/openlist", json={**CONFIG, "token": ""}).is_success
        assert client.put("/api/openlist", json={**CONFIG, "folder": "/other"}).status_code == 409
        assert openlist.read(root) == saved
        count = len(calls)
        for changes in (
            {"url": "http://other", "token": ""},
            {"folder": "/x/../y"},
            {"url": "http://user:password@openlist"},
            {"token": "bad\r\nheader"},
        ):
            assert client.put("/api/openlist", json={**CONFIG, **changes}).status_code == 409
        assert len(calls) == count
        assert "private-access" not in client.get("/api/settings").text
        assert not client.delete("/api/openlist").json()["connected"]
        assert not openlist.read(root)


@pytest.mark.parametrize(
    ("provider", "tools", "hint"),
    [("115 Open", ["115 Open"], "115 Cloud 目录"), ("115 Cloud", ["115 Open"], "115 临时目录")],
)
def test_only_115_cloud_mount_and_tool_are_accepted(monkeypatch, provider, tools, hint):
    def request(url, method, **kwargs):
        if url.endswith("offline_download_tools"):
            return ok(tools)
        if url.endswith("fs/list"):
            return ok({"provider": provider, "content": [], "total": 0})
        return ok({"is_dir": True, "provider": provider})

    monkeypatch.setattr(openlist, "_request", request)
    with pytest.raises(TransferError, match=hint):
        openlist.Client(CONFIG).test()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    lib = Library(tmp_path / "state", "live")
    lib.configure(
        {
            "download_root": str(tmp_path / "downloads"),
            "movie_root": str(tmp_path / "movies"),
            "tv_root": str(tmp_path / "tv"),
            "font_root": str(tmp_path / "fonts"),
        }
    )
    c = lib.create(
        {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "5", "year": 2026},
        "aired",
        [{"key": "S01E01", "season": 1, "episode": 1}],
        {"season_pack": True},
    )
    openlist._save(lib.folder, {**CONFIG, "id": "session"})
    calls = []
    task = {"id": "remote-1", "state": 2, "total_bytes": sum(map(len, FILES.values()))}
    items = [
        {
            "name": name,
            "size": len(data),
            "is_dir": False,
            "hash_info": {"sha1": hashlib.sha1(data).hexdigest().upper()},
        }
        for name, data in FILES.items()
    ]

    def request(url, method, **kwargs):
        assert kwargs["headers"]["Authorization"] == CONFIG["token"]
        assert url.startswith(CONFIG["url"] + "/api/")
        calls.append((url, kwargs))
        if url.endswith(("/undone", "/done")):
            assert method == "GET"
            if url.endswith("/undone") and "name" in task and task["state"] == 1:
                return ok([task])
            return ok([])
        assert method == "POST"
        if url.endswith("/info"):
            assert kwargs["params"] == {"tid": task["id"]}
            return ok(task)
        if url.endswith("/task/offline_download/cancel"):
            assert kwargs["params"] == {"tid": task["id"]}
            task["state"] = 3  # 已接收取消请求，尚未完成
            return ok(None)
        body = kwargs["json"]
        path = body["path"]
        assert path.startswith(CONFIG["folder"] + "/hoshi-")
        if url.endswith("/mkdir"):
            return ok(None)
        if url.endswith("/add_offline_download"):
            assert body == {
                "urls": [MAGNET],
                "tool": "115 Cloud",
                "path": path,
                "delete_policy": "delete_never",
            }
            task.setdefault("name", f"download {MAGNET} to (/user{path})")
            return ok({"tasks": [task]})
        if url.endswith("/list"):
            content = []
            if "name" in task and task["state"] == 2:
                content = items if path.endswith("/Show") else [{"name": "Show", "is_dir": True}]
            return ok({"provider": "115 Cloud", "total": len(content), "content": content})
        if url.endswith("/get"):
            i = list(FILES).index(path.rpartition("/")[2])
            return ok({**items[i], "provider": "115 Cloud", "raw_url": f"/p/{i}"})
        raise AssertionError(url)

    monkeypatch.setattr(openlist, "_request", request)
    monkeypatch.setattr(
        openlist,
        "stream",
        lambda url, offset, size, **kw: [list(FILES.values())[int(url[-1])][offset:]],
    )
    yield lib, c, task, calls
    lib.close()


def direct(lib, c):
    result = service.submit(lib.folder, lib.config(), c, {**BODY, "downloader": "115"})
    return result["id"]


def step(lib, tid):
    cloud_jobs.update(lib.folder, tid, due=0)
    CloudWorker(lib)._step()
    return cloud_jobs.job_for(lib.folder, tid)


def poll(lib, c):
    lib.downloads.step()
    return service.load_assets(lib.folder, lib.config(), c)


def refresh(lib, c):
    lib.downloads.step()
    while lib.download_events._step() == 0:
        pass
    assert lib._claim("test") == c["id"]
    lib.refresh(c["id"], "test")
    if lib.cleanup._step() == 0:
        assert lib._work_once()


def test_direct_saved_part_applies_before_local_files_arrive(setup):
    lib, c, *_ = setup
    part = {"season": 1, "index": 2, "label": 2, "first": 26, "last": 50}
    c = {**c, "targets": [
        {"season": 1, "episode": n, "key": f"S01E{n}"} for n in range(26, 51)
    ]}
    with lib.store.tx() as run:
        run("UPDATE collections SET targets=? WHERE id=?", (json.dumps(c["targets"]), c["id"]))
    tid = service.submit(
        lib.folder, lib.config(), c,
        {**BODY, "downloader": "115", "title": "Show S2 [01-25]"},
        search_scope={**c, "parts": [part]},
    )["id"]
    entries = [{"name": f"Show S2 [{n:02d}].mkv"} for n in range(1, 26)]
    cloud_jobs.update(lib.folder, tid, phase="review", manifest=json.dumps(entries))
    batch = poll(lib, c)
    assert batch["pack_manifests"] and not batch["assets"] and not batch["issues"]
    assert not archive_scope.discover(c, batch)


def test_direct_web_episode_stops_on_wrong_manifest_and_can_retry(setup):
    lib, c, *_ = setup
    body = {**BODY, "downloader": "115", "role": "episode", "target_keys": ["S01E01"]}
    with pytest.raises(TransferError, match="公开"):
        web.import_manual(lib, c, {**body, "public_confirmed": False})
    tid = web.import_manual(lib, c, body)["transfer"]["id"]
    assert step(lib, tid)["phase"] == "review"
    cloud_jobs.update(lib.folder, tid, manifest=json.dumps([{"name": "Show S01E02.mkv"}]))
    lib.downloads.step()
    assert service.load_assets(lib.folder, lib.config(), c)["issues"][0]["code"] == "NOT_SINGLE_EPISODE"
    assert cloud_jobs.job_for(lib.folder, tid)["phase"] == "failed"
    cloud_jobs.action(lib, c["id"], tid, "retry")
    assert step(lib, tid)["phase"] == "review"
    lib.downloads.step()
    assert cloud_jobs.job_for(lib.folder, tid)["phase"] == "sync"
    assert not service.load_assets(lib.folder, lib.config(), c)["issues"]
    for _ in FILES:
        step(lib, tid)
    assert step(lib, tid)["phase"] == "ready"
    lib.downloads.step()
    assets = service.load_assets(lib.folder, lib.config(), c)["assets"]
    assert len(assets) == len(FILES)
    assert all(a["link_role"] == "episode" and a["link_target_keys"] == ["S01E01"] for a in assets)
    lib._work_once()
    assert lib.cleanup._step() == 0
    assert lib._work_once()
    report = lib.collection(c["id"])["report"]
    assert report["rows"][0]["published"] and report["rows"][0]["transfer_id"] == tid
    assert report["source_cleanup"]["status"] == "completed"


def test_direct_pack_with_a_single_episode_resumes_once_that_episode_is_chosen(setup):
    """整季片单补一集：115 取回的只有这一集，指定后从核对处继续回传。"""
    lib, c, *_ = setup
    targets = [{"season": 1, "episode": n, "key": f"S01E{n:02d}"} for n in (1, 2, 3)]
    with lib.store.tx() as run:
        run("UPDATE collections SET targets=? WHERE id=?", (json.dumps(targets), c["id"]))
    c = lib.collection(c["id"])
    tid = direct(lib, c)
    assert step(lib, tid)["phase"] == "review"
    held, = poll(lib, c)["transfers"]
    assert held["status"] == "pack_incomplete"
    assert held["coverage"]["missing"] == ["S01E02", "S01E03"]
    with pytest.raises(TransferError, match="缺 S01E02"):
        service.confirm_manifest(lib.folder, lib.config(), c, tid, {"target_keys": ["S01E02"]})
    service.confirm_manifest(lib.folder, lib.config(), c, tid, {"target_keys": ["S01E01"]})
    assert not poll(lib, c)["issues"]
    for _ in FILES:
        step(lib, tid)
    assert step(lib, tid)["phase"] == "ready"
    refresh(lib, c)
    rows = lib.collection(c["id"])["report"]["rows"]
    assert [r["key"] for r in rows if r.get("published")] == ["S01E01"]


@pytest.mark.parametrize("gallery_video", [True, False])
def test_direct_gallery_and_unconfirmed_video(setup, tmp_path, gallery_video):
    lib, c, _, _ = setup
    tid = direct(lib, c)
    assert step(lib, tid)["phase"] == "review"
    poll(lib, c)
    for _ in FILES:
        job = step(lib, tid)
    folder = "图集" if gallery_video else "未分类"
    name = f"Show/{folder}/[DBD-Raws][Show][Images][1080P][BDRip].mkv"
    gallery = cloud_jobs.local_path(job, "files/" + name)
    gallery.parent.mkdir()
    gallery.write_bytes(VIDEO)
    manifest = json.loads(job["manifest"])
    manifest.append({
        "name": name, "size": len(VIDEO), "stamp": cloud_jobs.stamp(gallery),
        "sha1": hashlib.sha1(VIDEO).hexdigest(),
    })
    cloud_jobs.update(lib.folder, tid, manifest=json.dumps(manifest))
    assert step(lib, tid)["phase"] == "ready"
    refresh(lib, c)
    report = lib.collection(c["id"])["report"]
    if not gallery_video:
        assert len(report["scope_candidates"]) == 1
        assert "1 个视频待核对" in report["source_cleanup"]["message"]
        CloudWorker(lib)._cleanup()
        assert gallery.exists()
        assert cloud_jobs.local_path(job, "files/Show/Show S01E01.mkv").exists()
        return
    assert not report.get("scope_candidates")
    assert report["source_cleanup"]["status"] == "completed", report
    assert next((tmp_path / "tv").rglob("Other/*.mkv")).read_bytes() == VIDEO
    assert not (tmp_path / "downloads" / ".hoshi115" / tid).exists()


def _ready_direct(lib, c):
    tid = direct(lib, c)
    assert step(lib, tid)["phase"] == "review"
    poll(lib, c)
    for _ in FILES:
        step(lib, tid)
    assert step(lib, tid)["phase"] == "ready"
    return tid, Path(poll(lib, c)["assets"][0]["path"])


def test_lost_direct_video_is_rechecked_only_after_background_refresh_and_can_retry(setup):
    from backend.library.diagnostics import queues

    lib, c, _, _ = setup
    tid, path = _ready_direct(lib, c)
    path.rename(path.with_suffix(".bak"))
    before = cloud_jobs.job_for(lib.folder, tid)
    assert lib.preview(c["id"])["issues"][0]["code"] == "CLOUD115"
    assert cloud_jobs.job_for(lib.folder, tid) == before
    assert queues(lib)["cloud_worker"]["due"] == 0
    assert lib._work_once()
    assert queues(lib)["cloud_worker"]["due"] == 1
    assert step(lib, tid)["phase"] == "failed"
    assert queues(lib)["cloud_worker"]["due"] == 0
    assert poll(lib, c)["transfers"][0]["status"] == "blocked"
    cloud_jobs.action(lib, c["id"], tid, "retry")
    assert step(lib, tid)["phase"] == "review"
    poll(lib, c)
    for _ in FILES:
        step(lib, tid)
    assert step(lib, tid)["phase"] == "ready"
    assert path.read_bytes() == VIDEO and path.with_suffix(".bak").read_bytes() == VIDEO


def test_direct_recheck_waits_for_mount_then_protects_replaced_video(setup, tmp_path):
    lib, c, _, _ = setup
    tid, path = _ready_direct(lib, c)
    root = tmp_path / "downloads"
    away = root.rename(tmp_path / "away")
    root.mkdir()
    assert lib._work_once()
    assert step(lib, tid)["phase"] == "ready"
    root.rmdir()
    away.rename(root)
    path.write_bytes(b"replacement")
    assert step(lib, tid)["phase"] == "failed"
    assert path.read_bytes() == b"replacement"


def test_direct_recheck_never_reopens_an_installed_video(setup):
    lib, c, _, _ = setup
    tid, path = _ready_direct(lib, c)
    assert lib._work_once()
    dest = Path(lib.collection(c["id"])["report"]["rows"][0]["destination"])
    path.rename(path.with_suffix(".bak"))
    lib.wake(c["id"])
    assert lib._work_once()
    assert step(lib, tid)["phase"] == "ready"
    with pytest.raises(TransferError, match="已完成"):
        cloud_jobs.action(lib, c["id"], tid, "retry")
    assert dest.read_bytes() == VIDEO


def test_direct_manual_cleanup_retries_only_the_remaining_files(setup, monkeypatch):
    from backend.media import manual_cleanup

    lib, c, *_ = setup
    tid, path = _ready_direct(lib, c)
    ids = [c["id"]]
    preview = manual_cleanup.preview(lib, ids)
    assert preview["files"] == 2
    unlink = manual_cleanup._unlink_recorded

    def interrupt(base, item, sig):
        unlink(base, item, sig)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(manual_cleanup, "_unlink_recorded", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            manual_cleanup.run(lib, ids, preview["token"])
    retry = manual_cleanup.preview(lib, ids)
    assert retry["files"] == 1
    assert manual_cleanup.run(lib, ids, retry["token"])["files"] == 1
    assert not path.parent.exists()
    assert service.list_transfers(lib.folder, lib.config(), c["id"])[0]["status"] == "retired"


def test_direct_resume_verify_publish_and_cleanup_without_qb(setup, tmp_path, monkeypatch):
    lib, c, task, _ = setup
    tid = direct(lib, c)
    assert direct(lib, c) == tid
    task.update(state=1, progress=42)
    assert step(lib, tid)["cloud_progress"] == 0.42
    task.update(state=2)
    job = step(lib, tid)
    assert job["phase"] == "review"
    assert poll(lib, c)["assets"] == []
    part = cloud_jobs.local_path(job, "parts/" + hashlib.sha1(VIDEO).hexdigest() + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(VIDEO[:123])
    offsets = []

    def stream(url, offset, size, **kwargs):
        offsets.append(offset)
        return [list(FILES.values())[int(url[-1])][offset:]]

    monkeypatch.setattr(openlist, "stream", stream)
    assert step(lib, tid)["done"] == len(VIDEO)
    assert not poll(lib, c)["assets"]
    step(lib, tid)
    assert step(lib, tid)["phase"] == "ready"
    assert offsets == [123, 0]
    batch = poll(lib, c)
    assert len(batch["assets"]) == 2
    assert "private-access" not in str(batch)
    assert "passkey" not in str(batch)
    assert batch["transfers"][0]["status"] == "ready"
    directory = Path(batch["assets"][0]["path"]).parent
    (directory / "unrelated").write_text("keep")
    refresh(lib, c)
    report = lib.collection(c["id"])["report"]
    assert report["source_cleanup"]["status"] == "completed", report
    assert report["transfers"][0]["status"] == "retired"
    assert next((tmp_path / "tv").rglob("*.mkv")).read_bytes() == VIDEO
    assert [f.name for f in directory.iterdir()] == ["unrelated"]
    assert not part.parent.exists()


def test_direct_jobs_share_two_streams_and_keep_identical_files_separate(setup, monkeypatch):
    lib, c, *_ = setup
    other = service.submit(lib.folder, lib.config(), c, {
        **BODY, "downloader": "115", "magnet": MAGNET.replace(HASH, "cd" * 20)
    })
    tids = [direct(lib, c), other["id"]]
    files = [
        {"name": f"{i}.mkv", "size": len(VIDEO), "sha1": hashlib.sha1(VIDEO).hexdigest()}
        for i in (1, 2)
    ]
    folders = {}
    for tid in tids:
        cloud_jobs.update(lib.folder, tid, phase="sync", manifest=json.dumps(files), total=2 * len(VIDEO))
        folders[cloud_jobs.job_for(lib.folder, tid)["folder"]] = tid

    started = threading.Event()
    release = threading.Event()
    overlap = threading.Event()
    active = set()
    lock = threading.Lock()

    # 观察第二个文件开流时库里已有的回执，避免只检查最终文件、漏掉过期清单覆盖。
    committed = {}

    def stream(request, *args, **kwargs):
        folder, name = request
        if name == "2.mkv":
            job = cloud_jobs.job_for(lib.folder, folders[folder])
            committed[folder] = [f["name"] for f in json.loads(job["manifest"]) if f.get("stamp")]
        with lock:
            if folder in active or len(active) >= 2:
                overlap.set()
            active.add(folder)
            if len(active) == 2:
                started.set()
        assert release.wait(5)
        yield VIDEO
        with lock:
            active.discard(folder)

    monkeypatch.setattr(openlist.Client, "download_url", lambda self, folder, item: (folder, item["name"]))
    monkeypatch.setattr(openlist, "stream", stream)
    worker = CloudWorker(lib)
    worker.start()
    try:
        assert started.wait(5)
        assert not overlap.wait(0.2)
        release.set()
        deadline = time.monotonic() + 5
        for tid in tids:
            while (job := cloud_jobs.job_for(lib.folder, tid))["phase"] != "ready":
                assert time.monotonic() < deadline, job
                time.sleep(0.01)
            directory, completed = cloud_jobs.direct_files(job, lib.config())
            assert len(completed) == 2 and job["done"] == job["total"] == 2 * len(VIDEO)
            assert [(directory / f["name"]).read_bytes() for f in files] == [VIDEO, VIDEO]
        assert not overlap.is_set()
        assert committed == {folder: ["1.mkv"] for folder in folders}
    finally:
        release.set()
        worker.close()


@pytest.mark.parametrize("unwritable", [False, True], ids=["recorded", "database-unwritable"])
def test_unexpected_sync_failure_backs_off_and_is_reported(setup, monkeypatch, caplog, unwritable):
    lib, c, *_ = setup
    tid = direct(lib, c)
    cloud_jobs.update(lib.folder, tid, phase="sync", manifest="[]")
    calls = []

    def broken(self, client, job):
        calls.append(time.monotonic())
        raise sqlite3.OperationalError("secret-path is locked")

    monkeypatch.setattr(CloudWorker, "_sync", broken)
    if unwritable:
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("secret-path is locked")

        # 连失败次数都写不进去时，也不能立刻重来。
        monkeypatch.setattr(CloudWorker, "_error", locked)
    worker = CloudWorker(lib)
    with caplog.at_level("ERROR"):
        worker.start()
        try:
            time.sleep(1)
            assert len(calls) == 1
            assert worker.diagnostics()["errors"] == {"DATABASE_ERROR": 1}
        finally:
            worker.close()
    assert "OperationalError" in caplog.text and "secret-path" not in caplog.text
    job = cloud_jobs.job_for(lib.folder, tid)
    assert job["phase"] == "sync"
    if not unwritable:
        assert job["attempts"] == 1 and job["due"] > time.time()
        assert "稍后重试" in job["message"]


def test_worker_reclaims_only_completed_boost_staging(setup):
    lib, c, *_ = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    tid = service.submit(lib.folder, lib.config(), c, BODY)["id"]
    base = Path(lib.config()["download_root"])
    with db(lib.folder, "live") as con:
        cloud_jobs.create(con, tid, "boost", (HASH, "session", "/115", str(base)))
        con.execute("UPDATE transfers SET status='downloading' WHERE id=?", (tid,))
    job = cloud_jobs.job_for(lib.folder, tid)
    staged = cloud_jobs.local_path(job, "files/Show/01.mkv")
    changed = staged.with_name("02.mkv")
    staged.parent.mkdir(parents=True)
    staged.write_bytes(VIDEO)
    changed.write_bytes(VIDEO)
    part = cloud_jobs.local_path(job, "parts/" + HASH + ".part")
    part.parent.mkdir()
    part.write_bytes(b"partial")
    unknown = part.with_name("unrelated.part")
    unknown.write_bytes(b"keep")
    backup = cloud_jobs.local_path(job, "backup/0")
    backup.parent.mkdir()
    backup.write_bytes(b"backup")
    # 群晖在每个目录里放的索引，不能让空目录留下来。
    done = cloud_jobs.local_path(job, "files/Done/04.mkv")
    index = done.parent / "@eaDir" / "04.mkv"
    index.parent.mkdir(parents=True)
    done.write_bytes(VIDEO)
    index.write_bytes(b"index")
    manifest = [
        {"target": "Done/04.mkv", "stamp": cloud_jobs.stamp(done)},
        {"target": "Show/01.mkv", "stamp": cloud_jobs.stamp(staged)},
        {"target": "Show/02.mkv", "stamp": cloud_jobs.stamp(changed)},
        {"target": "Show/03.mkv", "sha1": HASH, "size": len(VIDEO)},
    ]
    changed.write_bytes(b"edited")
    cloud_jobs.update(lib.folder, tid, manifest=json.dumps(manifest), phase="sync", due=time.time() + 60)
    worker = CloudWorker(lib)
    worker._step()
    assert staged.exists() and part.exists()
    with db(lib.folder, "live") as con:
        con.execute("UPDATE transfers SET status='retired' WHERE id=?", (tid,))
    cloud_jobs.update(lib.folder, tid, phase="restoring")
    worker._cleanup()
    assert staged.exists() and part.exists()
    cloud_jobs.update(lib.folder, tid, phase="sync")
    worker._cleanup()
    assert not staged.exists() and not part.exists() and not done.parent.exists()
    assert changed.read_bytes() == b"edited"
    assert unknown.read_bytes() == b"keep" and backup.read_bytes() == b"backup"
    assert not poll(lib, c)["assets"]


def test_rejected_private_unconfirmed_and_pure_v2(setup):
    lib, c, _, _ = setup
    with pytest.raises(TransferError):
        service.submit(lib.folder, lib.config(), c, {"magnet": MAGNET, "downloader": "115"})
    for source, scope, hashes in [
        ("u2", "public", [HASH]),
        ("manual", "private", [HASH]),
        ("nyaa", "public", ["a" * 64]),
    ]:
        with pytest.raises(TransferError):
            cloud_jobs.check(lib.folder, lib.config(), source, scope, hashes, "pack", True)
    assert not service.list_transfers(lib.folder, lib.config(), c["id"])


def test_ambiguous_add_never_resubmits_or_sends_tracker(setup, monkeypatch):
    lib, c, _, _ = setup
    tid = direct(lib, c)
    calls = []

    def submit(client, job):
        def lost_response(route, **kwargs):
            assert route == "fs/add_offline_download"
            calls.append(kwargs["json"])
            openlist.retry()

        client._call = lost_response
        return original(client, job)

    original = openlist.Client.submit
    monkeypatch.setattr(openlist.Client, "submit", submit)
    assert step(lib, tid)["phase"] == "cloud"
    step(lib, tid)
    assert calls == [
        {
            "urls": [MAGNET],
            "path": CONFIG["folder"] + "/hoshi-" + tid,
            "tool": "115 Cloud",
            "delete_policy": "delete_never",
        }
    ]
    cloud_jobs.update(lib.folder, tid, submitted=time.time() - 181)
    assert step(lib, tid)["phase"] == "failed"
    lib.configure({"qb_url": "http://localhost:18913", "qb_api_key": "qbt_" + "a" * 28})
    cloud_jobs.action(lib, c["id"], tid, "fallback")
    row = service.list_transfers(lib.folder, lib.config(), c["id"])[0]
    assert row["client"] == service.client_key(lib.config()) and row["status"] == "queued"
    assert cloud_jobs.job_for(lib.folder, tid) is None


def test_bad_hash_blocks_media_and_retry_reuses_the_completed_task(setup, monkeypatch):
    lib, c, _, calls = setup
    tid = direct(lib, c)
    assert step(lib, tid)["phase"] == "review"
    poll(lib, c)
    with monkeypatch.context() as corrupt:
        corrupt.setattr(openlist, "stream", lambda url, offset, size, **kw: [b"x" * size])
        assert step(lib, tid)["phase"] == "failed"
    blocked = poll(lib, c)
    assert blocked["issues"][0]["code"] == "CLOUD115"
    assert not blocked["assets"] and not poll(lib, c)["assets"]
    cloud_jobs.action(lib, c["id"], tid, "retry")
    assert step(lib, tid)["phase"] == "review"
    assert len([url for url, _ in calls if url.endswith("add_offline_download")]) == 1
    openlist.disconnect(lib.folder)
    poll(lib, c)
    assert step(lib, tid)["phase"] == "failed"


@pytest.mark.parametrize("valid", [True, False])
def test_boost_skips_complete_files_and_rolls_back_failed_recheck(setup, monkeypatch, valid):
    lib, c, _, calls = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    result = service.submit(lib.folder, lib.config(), c, BODY)
    tid = result["id"]
    base = Path(lib.config()["download_root"])
    folder = base / "Show"
    folder.mkdir(parents=True)
    video = folder / "Show S01E01.mkv"
    subtitle = folder / "Show S01E01.chs.srt"
    video.write_bytes(VIDEO)
    subtitle.write_bytes(b"partial")
    remote = {
        "state": "stalledDL",
        "private": False,
        "hash": HASH,
        "progress": 0.8,
        "tags": "animebd-" + tid,
        "content_path": str(folder),
        "save_path": str(base),
    }
    commands = []

    class QB:
        def torrents(self):
            return [remote]

        def files(self, h):
            return [
                {"name": "Show/" + name, "size": len(data), "index": i, "progress": 0.3 if i else 1}
                for i, (name, data) in enumerate(FILES.items())
            ]

        def control(self, cmd, h):
            commands.append(cmd)
            if cmd == "stop":
                remote["state"] = "stoppedDL"
            if cmd == "recheck" and valid:
                remote.update(state="stoppedUP", progress=1)
            if cmd == "start":
                remote.update(state="downloading")

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda config: QB())
    poll(lib, c)
    assert controls.summaries(lib.folder, "live")[c["id"]]["accelerable"] == 1
    remote["private"] = True
    with pytest.raises(TransferError):
        cloud_jobs.action(lib, c["id"], tid, "boost")
    assert not calls
    remote["private"] = False
    cloud_jobs.action(lib, c["id"], tid, "boost")
    # 上次加速时回传过、之后 qB 自己下完的文件：新清单里没有它，暂存的那份要一起清掉。
    job = cloud_jobs.job_for(lib.folder, tid)
    stale, edited = (cloud_jobs.local_path(job, f"files/Show/{n}.jpg") for n in ("stale", "edited"))
    stale.parent.mkdir(parents=True)
    entries = []
    for path in (stale, edited):
        path.write_bytes(b"cover")
        entries.append({"target": "Show/" + path.name, "size": 5, "stamp": cloud_jobs.stamp(path)})
    edited.write_bytes(b"changed")
    cloud_jobs.update(lib.folder, tid, manifest=json.dumps(entries))
    assert step(lib, tid)["total"] == len(SUB)
    assert not stale.exists() and edited.read_bytes() == b"changed"
    edited.unlink()
    assert step(lib, tid)["done"] == len(SUB)
    assert subtitle.read_bytes() == b"partial"
    assert step(lib, tid)["phase"] == "checking"
    assert not poll(lib, c)["assets"]
    assert subtitle.read_bytes() == SUB
    assert commands == ["stop", "recheck"]
    if valid:
        assert step(lib, tid)["phase"] == "ready"
        assert subtitle.read_bytes() == SUB
        assert not (base / ".hoshi115" / tid).exists()
    else:
        assert step(lib, tid)["phase"] == "restoring"
        assert step(lib, tid)["phase"] == "failed"
        assert subtitle.read_bytes() == b"partial"
        assert commands == ["stop", "recheck", "recheck", "start"]
        # 回传是完整的，是内容没有通过校验：原任务继续，115 上还是这批文件时不再传一遍。
        cloud = controls.summaries(lib.folder, "live")[c["id"]]["cloud"]
        assert "校验没有通过" in cloud["message"] and cloud["failure"] == {
            "stage": "checking", "code": "QB_RECHECK",
            "expected": len(SUB), "actual": len(SUB), "valid": 0.8,
        }
        cloud_jobs.action(lib, c["id"], tid, "retry")
        job = step(lib, tid)
        assert job["phase"] == "failed" and json.loads(job["failure"])["code"] == "SAME_FILES"
        assert remote["state"] == "downloading" and subtitle.read_bytes() == b"partial"
    assert video.read_bytes() == VIDEO
    assert len([url for url, _ in calls if url.endswith("/get")]) == 1
    with db(lib.folder, "live") as con:
        assert con.execute("SELECT count(*) FROM transfers").fetchone()[0] == 1


def test_boost_moves_torrent_out_of_incomplete_folder_first(setup, monkeypatch):
    lib, c, _, calls = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    tid = service.submit(lib.folder, lib.config(), c, BODY)["id"]
    base = Path(lib.config()["download_root"])
    incomplete = base.parent / "incomplete"  # Outside the save path, as qB usually has it.
    (incomplete / "Show").mkdir(parents=True)
    (incomplete / "Show" / "Show S01E01.mkv").write_bytes(VIDEO)
    base.mkdir()
    remote = {
        "state": "stalledDL",
        "private": False,
        "hash": HASH,
        "progress": 0.5,
        "tags": "animebd-" + tid,
        "auto_tmm": True,
        "save_path": str(base),
        "download_path": str(incomplete),
        "content_path": str(incomplete / "Show"),
    }
    released = []

    class QB:
        def torrents(self):
            return [remote]

        def files(self, h):
            return [
                {"name": "Show/" + name, "size": len(data), "index": i, "progress": 0.3 if i else 1}
                for i, (name, data) in enumerate(FILES.items())
            ]

        def release_download_path(self, h, *, automatic):
            released.append((h, automatic))
            remote["state"] = "moving"  # qB clears download_path only once the move is done.

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda config: QB())
    poll(lib, c)
    assert controls.summaries(lib.folder, "live")[c["id"]]["accelerable"] == 1
    cloud_jobs.action(lib, c["id"], tid, "boost")
    assert released == [(HASH, True)]
    for _ in range(8):  # Waiting for qB never uses up the retries.
        job = step(lib, tid)
        assert (job["phase"], job["attempts"], job["message"]) == ("queued", 0, acceleration.MOVING)
    (incomplete / "Show").rename(base / "Show")
    remote.update(state="stalledDL", download_path="")  # content_path lags one status update.
    assert step(lib, tid)["attempts"] == 1
    assert not calls  # Nothing goes to OpenList before the files sit in the save path.
    remote["content_path"] = str(base / "Show")
    job = step(lib, tid)
    assert (job["phase"], job["total"]) == ("sync", len(SUB))
    assert released == [(HASH, True)]


def test_boost_many_starts_each_boostable_download_once(setup, monkeypatch):
    lib, c, _, _ = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    tid = service.submit(lib.folder, lib.config(), c, BODY)["id"]
    base = Path(lib.config()["download_root"])
    (base / "Show").mkdir(parents=True)
    remote = {
        "state": "stalledDL",
        "private": True,
        "hash": HASH,
        "progress": 0.5,
        "tags": "animebd-" + tid,
        "save_path": str(base),
        "content_path": str(base / "Show"),
    }

    class QB:
        def torrents(self):
            return [remote]

        def files(self, h):
            return [{"name": "Show/" + n, "size": len(d), "index": i, "progress": 0}
                    for i, (n, d) in enumerate(FILES.items())]

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda config: QB())
    poll(lib, c)

    def accelerable():
        return controls.summaries(lib.folder, "live")[c["id"]]["accelerable"]

    assert accelerable() == 1
    # qB 排队中的磁力显示为下载中，其实还没有清单：按钮和执行条件要一致。
    with db(lib.folder, "live") as con:
        con.execute("INSERT INTO season_metadata_holds VALUES(?)", (tid,))
    row = service.list_transfers(lib.folder, lib.config(), c["id"])[0]
    waiting = service.public_transfer(
        {**row, "submitted": 900, "review_attempts": 3, "review_due": 1000}
    )
    assert accelerable() == 0 and not waiting["boostable"]
    assert waiting["manifest_wait"] == {
        "since": 900, "attempts": 3, "checked": 992,
        "reason": "下载器还没有返回文件清单，可能仍在排队获取元数据",
    }
    assert not cloud_jobs.boost_many(lib, [c["id"]])["boosted"]
    with db(lib.folder, "live") as con:
        con.execute("DELETE FROM season_metadata_holds")
    assert accelerable() == 1
    result = cloud_jobs.boost_many(lib, [c["id"]])
    assert result["boosted"] == 0 and "公开" in result["skipped"][0]["reason"]
    remote["private"] = False
    assert cloud_jobs.boost_many(lib, [c["id"], c["id"], "missing"]) == {"boosted": 1, "skipped": []}
    assert cloud_jobs.job_for(lib.folder, tid)["kind"] == "boost"
    assert accelerable() == 0
    summary = controls.summaries(lib.folder, "live")[c["id"]]
    assert summary["cloud"] == {
        "kind": "boost", "phase": "queued", "message": "等待提交至 115",
        "progress": 0, "done": 0, "total": 0, "count": 1,
    }
    cloud_jobs.update(lib.folder, tid, phase="sync", cloud_progress=1, done=5, total=9)
    assert controls.summaries(lib.folder, "live")[c["id"]]["cloud"]["done"] == 5
    cloud_jobs.update(lib.folder, tid, phase="cancelled")
    assert "cloud" not in controls.summaries(lib.folder, "live")[c["id"]]
    cloud_jobs.update(lib.folder, tid, phase="queued")
    assert cloud_jobs.boost_many(lib, [c["id"]]) == {"boosted": 0, "skipped": []}
    with pytest.raises(TransferError):
        cloud_jobs.boost_many(lib, [])


@pytest.mark.parametrize("valid", [True, False])
def test_single_file_boost_with_sibling_and_rollback(setup, monkeypatch, valid):
    lib, c, _, _ = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    tid = service.submit(
        lib.folder,
        lib.config(),
        c,
        {
            **BODY,
            "role": "episode",
            "target_keys": ["S01E01"],
            "tier": "web",
        },
    )["id"]
    base = Path(lib.config()["download_root"])
    base.mkdir(parents=True, exist_ok=True)
    video = base / "Show S01E01.mkv"
    sibling = base / "Show S01E02.mkv"
    video.write_bytes(b"partial")
    sibling.write_bytes(b"untouched")
    task = dict(
        hash=HASH,
        state="stalledDL",
        private=False,
        progress=0.1,
        tags="animebd-" + tid,
        save_path=str(base),
        content_path=str(video),
    )

    class QB:
        def torrents(self):
            return [
                task,
                dict(
                    hash="c" * 40,
                    state="downloading",
                    content_path=str(sibling),
                    save_path=str(base),
                ),
                dict(hash="d" * 40, state="metaDL", content_path=str(base), save_path=str(base)),
            ]

        def files(self, h):
            assert h == HASH
            return [dict(name=video.name, index=0, size=len(VIDEO), progress=task["progress"])]

        def control(self, cmd, h):
            assert h == HASH
            if cmd == "stop":
                task["state"] = "stoppedDL"
            elif cmd == "recheck" and valid:
                task.update(state="stoppedUP", progress=1)
            elif cmd == "start":
                task.update(state="downloading")

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda cfg: QB())
    assert not poll(lib, c)["issues"]
    cloud_jobs.action(lib, c["id"], tid, "boost")
    assert step(lib, tid)["total"] == len(VIDEO)
    assert step(lib, tid)["done"] == len(VIDEO)
    assert step(lib, tid)["phase"] == "checking"
    assert video.read_bytes() == VIDEO
    if valid:
        assert step(lib, tid)["phase"] == "ready"
        assert poll(lib, c)["assets"][0]["link_target_keys"] == ["S01E01"]
    else:
        assert step(lib, tid)["phase"] == "restoring"
        assert step(lib, tid)["phase"] == "failed"
        assert video.read_bytes() == b"partial" and task["state"] == "downloading"
    assert sibling.read_bytes() == b"untouched"


def test_public_episode_boost_and_web_direct(setup):
    lib, *_ = setup
    # 公开索引共用同一校验。手动添加的额外确认由 WEB 导入用例覆盖。
    args = (lib.folder, lib.config(), "nyaa")
    assert (
        cloud_jobs.check(*args, "public", [HASH, "b" * 64], "episode", True, kind="boost")[0]
        == HASH
    )
    with pytest.raises(TransferError, match="直下"):
        cloud_jobs.check(*args, "public", [HASH], "episode", True)
    assert cloud_jobs.check(*args, "public", [HASH], "episode", True, tier="web")[0] == HASH
    for scope, hashes in [
        ("private", [HASH]),
        ("public", ["b" * 64]),
        ("public", [HASH, "c" * 40]),
    ]:
        with pytest.raises(TransferError):
            cloud_jobs.check(*args, scope, hashes, "episode", True, kind="boost")


def test_web_episode_boost_waits_for_public_qb_metadata(setup, monkeypatch):
    lib, c, _, calls = setup
    lib.configure({"qb_url": "http://localhost:18913"})
    body = {**BODY, "role": "episode", "target_keys": ["S01E01"]}
    tid = web.import_manual(lib, c, body)["transfer"]["id"]
    base = Path(lib.config()["download_root"])
    remote = {
        "state": "metaDL", "hash": HASH, "tags": "animebd-" + tid, "private": None,
        "progress": 0, "save_path": str(base), "content_path": str(base / "Show"),
    }
    torrents = []
    starts = []

    class QB:
        def add(self, payload, tag):
            assert payload.stop_at_metadata and tag == remote["tags"]
            torrents.append(remote)

        def torrents(self):
            return torrents

        def control(self, command, h):
            assert (command, h) == ("start", HASH)
            starts.append(h)

        def files(self, h):
            return [{"name": "Show/Show S01E01.mkv", "size": len(VIDEO), "progress": 0}]

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda config: QB())
    assert controls.summaries(lib.folder, "live")[c["id"]]["accelerable"] == 1
    assert poll(lib, c)["transfers"][0]["boostable"]
    assert cloud_jobs.boost_many(lib, [c["id"]], [tid]) == {"boosted": 1, "skipped": []}
    assert "等待 qB" in cloud_jobs.job_for(lib.folder, tid)["message"]
    job = step(lib, tid)
    assert job["phase"] == "queued" and not job["attempts"] and not calls
    # 暂扣等待清单和已发出启动请求等待 qB 确认时，都不应消耗加速重试次数。
    remote.update(state="stoppedDL", private=False)
    lib.downloads.sync._step()
    job = step(lib, tid)
    assert job["phase"] == "queued" and not job["attempts"] and not calls and not starts
    poll(lib, c)
    job = step(lib, tid)
    assert job["phase"] == "queued" and not job["attempts"] and not calls and starts == [HASH]
    remote.update(state="queuedDL", private=True)
    poll(lib, c)
    assert step(lib, tid)["phase"] == "failed" and not calls
    remote.update(private=False)
    cloud_jobs.action(lib, c["id"], tid, "retry")
    assert step(lib, tid)["phase"] == "sync"


@pytest.mark.slow
def test_23_episode_boosts_share_save_path_and_keep_conflict_checks(tmp_path, monkeypatch):
    app = create_app(tmp_path, "live", start_worker=False)
    lib = app.state.library
    base = tmp_path / "downloads"
    base.mkdir(exist_ok=True)
    lib.configure({"download_root": str(base), "qb_url": "http://localhost:18913"})
    openlist._save(lib.folder, {**CONFIG, "id": "session"})
    targets = [{"season": 1, "episode": ep, "key": f"S01E{ep}"} for ep in range(24, 47)]
    c = lib.create(
        {"kind": "tv", "title": "Show", "provider": "tmdb", "source_id": "5", "year": 2022},
        "aired",
        targets,
        {"season_pack": True},
    )
    cid = c["id"]
    ids, remotes, reads = [], [], []
    for t in targets:
        h = f"{t['episode']:040x}"
        name = "Show " + t["key"] + ".mkv"
        tid = service.submit(
            lib.folder,
            lib.config(),
            c,
            {
                "magnet": "magnet:?xt=urn:btih:" + h + "&dn=" + name.replace(" ", "+"),
                "role": "episode",
                "target_keys": [t["key"]],
                "tier": "web",
            },
        )["id"]
        ids.append(tid)
        remotes.append(
            {
                "state": "downloading" if len(ids) <= 3 else "queuedDL",
                "hash": h,
                "tags": "animebd-" + tid,
                "private": False,
                "progress": 0.1,
                "save_path": str(base),
                "content_path": str(base / name),
            }
        )
    other = {"hash": "d" * 40, "state": "metaDL", "content_path": "", "save_path": str(base)}
    other_file = "Show S01E47.mkv"

    class QB:
        def torrents(self):
            reads.append(True)
            return remotes + [other]

        def files(self, h):
            name = other_file if h == other["hash"] else f"Show S01E{int(h, 16)}.mkv"
            return [{"name": name, "size": 100, "index": 0, "progress": 0.1}]

    for mod in (service, acceleration):
        monkeypatch.setattr(mod, "QBittorrent", lambda cfg: QB())
    assert not poll(lib, c)["issues"]
    assert controls.summaries(lib.folder, "live")[cid]["accelerable"] == 23
    row = service.list_transfers(lib.folder, lib.config(), cid)[0]
    for conflicting in [remotes[0]["content_path"], str(base / "Show S01E24.mkv" / "child")]:
        other["content_path"] = conflicting
        with pytest.raises(TransferError, match="同一目录"):
            acceleration.inspect(lib.folder, lib.config(), row)
    other.update(state="downloading", content_path=str(base))
    other_file = "Show S01E24.mkv"
    with pytest.raises(TransferError, match="同一目录"):
        acceleration.inspect(lib.folder, lib.config(), row)
    other_file = "Show S01E47.mkv"
    acceleration.inspect(lib.folder, lib.config(), row)
    other.update(state="metaDL", content_path=str(base))
    client = TestClient(app)
    url = f"/api/collections/{cid}/transfers"
    assert all(t["boostable"] for t in client.get(url).json()["items"])
    assert client.post(url + "/boost", json={"ids": []}).status_code == 422
    assert client.post(url + "/" + ids[0] + "/openlist", json={"action": "boost"}).is_success
    reads.clear()
    picked = client.post(url + "/boost", json={"ids": [*ids[1:21], ids[1], "missing"]}).json()
    assert picked["boosted"] == 20 and len(picked["skipped"]) == 1
    assert reads == [True]
    other["content_path"] = ""
    assert client.post("/api/cloud-boost", json={"ids": [cid]}).json()["boosted"] == 2
    pending = controls.summaries(lib.folder, "live")[cid]
    assert pending["cloud"]["count"] == 23 and pending["accelerable"] == 0

    submitted = []

    class Cloud:
        def prepare(self, job):
            assert job["folder"].endswith(job["transfer_id"])

        def submit(self, job):
            submitted.append(job["transfer_id"])
            return {"id": job["transfer_id"], "state": 1, "progress": len(submitted)}

    monkeypatch.setattr(openlist, "Client", lambda connection: Cloud())
    worker = CloudWorker(lib)
    for _ in ids:
        worker._step()
    assert len(submitted) == 23 and set(submitted) == set(ids)
    summary = controls.summaries(lib.folder, "live")[cid]["cloud"]
    assert summary["phase"] == "cloud" and summary["progress"] == pytest.approx(0.12)
    for tid in ids:
        cloud_jobs.update(lib.folder, tid, phase="sync", done=20, total=100)
    summary = controls.summaries(lib.folder, "live")[cid]["cloud"]
    assert (summary["done"], summary["total"], summary["count"]) == (460, 2300, 23)


def test_qb_adds_without_incomplete_folder_and_can_release_it(monkeypatch):
    qb = QBittorrent({"qb_url": "http://localhost:18913"})
    sent = []
    monkeypatch.setattr(
        qb.http, "send", lambda url, data, headers: sent.append((url.rpartition("/")[2], data)) or b"Ok."
    )
    payload = SimpleNamespace(
        start_stopped=False, raw=b"", magnet=MAGNET, stop_at_metadata=False, category=""
    )
    qb.add(payload, "animebd-x")
    body = sent.pop()[1]
    assert b'name="useDownloadPath"\r\n\r\nfalse' in body
    assert b'name="ratioLimit"' not in body and b'name="seedingTimeLimit"' not in body
    assert b'name="inactiveSeedingTimeLimit"' not in body
    assert b'name="stopped"\r\n\r\nfalse' in body
    payload.stop_at_metadata = True
    qb.add(payload, "animebd-x")
    body = sent.pop()[1]
    assert b'name="stopped"\r\n\r\nfalse' in body
    assert b'name="stopCondition"\r\n\r\nMetadataReceived' in body
    qb.release_download_path(HASH, automatic=True)
    qb.release_download_path(HASH, automatic=False)
    assert sent == [
        ("setAutoManagement", f"hashes={HASH}&enable=false".encode()),
        ("setDownloadPath", f"id={HASH}&path=".encode()),
        ("setDownloadPath", f"id={HASH}&path=".encode()),
    ]


def test_unsafe_paths_and_mismatched_manifest_blocked(tmp_path):
    job = {"root": str(tmp_path), "transfer_id": "c" * 32}
    for name in ("../a", "C:/bad", "/tmp/a", "x\\y", "a/../b"):
        with pytest.raises(TransferError):
            cloud_jobs.local_path(job, name)
    with pytest.raises(TransferError):
        acceleration.match([{"name": "Show/a", "size": 3}], {"Show/a": (4, tmp_path)})
    with pytest.raises(TransferError):
        next(openlist.stream("https://not115.invalid/a", 0, 3))


def test_delete_collection_waits_for_openlist_submission_and_cancellation(setup):
    lib, c, task, calls = setup
    tid = direct(lib, c)
    task.update(state=1)
    job = step(lib, tid)
    # OpenList 已接收请求，但片单删除时还没拿到任务编号，列表也暂时查不到。
    cloud_jobs.update(lib.folder, tid, remote_id="")
    name = task.pop("name")
    with pytest.raises(HTTPException) as pending:
        lib.control_download(c["id"], "delete")
    assert pending.value.status_code == 409 and cloud_jobs.job_for(lib.folder, tid)

    task["name"] = name
    with pytest.raises(HTTPException, match="正在取消") as cancelling:
        lib.control_download(c["id"], "delete")
    assert cancelling.value.status_code == 409 and task["state"] == 3
    assert cloud_jobs.job_for(lib.folder, tid)["remote_id"] == job["remote_id"]
    # 取消中的任务已从 /undone 消失，按编号复核，不能重复取消或提前解绑。
    with pytest.raises(HTTPException, match="正在取消"):
        lib.control_download(c["id"], "delete")
    task["state"] = 4
    lib.clock = ManualClock(lib.now() + 20)
    assert lib.retry_control()
    assert not cloud_jobs.job_for(lib.folder, tid)
    assert [kw["params"] for url, kw in calls if url.endswith("/cancel")] == [
        {"tid": job["remote_id"]}
    ]


def test_delete_collection_preserves_cloud_download_if_another_task_uses_same_hash(setup, monkeypatch):
    lib, c, task, calls = setup
    tid = direct(lib, c)
    task.update(state=1)
    assert step(lib, tid)["remote_id"] == task["id"]
    other = {
        "id": "external", "state": 1,
        "name": f"download magnet:?dn=Other&xt=urn:btih:{HASH} to (/other)",
    }
    request = openlist._request

    def shared(url, method, **kwargs):
        if url.endswith("/undone"):
            return ok([task, other])
        return request(url, method, **kwargs)

    monkeypatch.setattr(openlist, "_request", shared)
    result = lib.control_download(c["id"], "delete")
    assert result["state"] == "deleted" and "未取消" in result["note"]
    assert task["state"] == 1 and not any(url.endswith("/cancel") for url, _ in calls)


def test_direct_pauses_retries_and_preserves_wrong_folder(setup):
    lib, c, task, calls = setup
    tid = direct(lib, c)
    lib.control_download(c["id"], "pause")
    assert step(lib, tid)["phase"] == "queued"
    assert not calls
    lib.control_download(c["id"], "resume")
    task.update(state=1)
    job = step(lib, tid)
    assert job["remote_id"] == "remote-1"
    name = task["name"]
    task.update(name=f"download {MAGNET} to (/other)")
    assert step(lib, tid)["phase"] == "failed"
    assert all("fs/get" not in u for u, _ in calls)
    assert "未取消" in cloud_jobs.cancel_download(lib.folder, tid)
    assert task["state"] == 1 and not any(url.endswith("/cancel") for url, _ in calls)
    cloud_jobs.action(lib, c["id"], tid, "retry")
    task.update(state=2, name=name)
    assert step(lib, tid)["phase"] == "review"
    assert not poll(lib, c)["issues"]
    lib.control_download(c["id"], "delete")
    assert not cloud_jobs.job_for(lib.folder, tid)


def test_download_range_restarts_without_leaking_tokens(monkeypatch):
    seen = []

    class Response:
        is_redirect = False
        status_code = 206
        headers = {"Content-Range": "bytes 2-4/5"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield b"cde" if self.status_code == 206 else b"abcde"

    def get(self, url, **kwargs):
        seen.append((url, kwargs))
        return Response()

    monkeypatch.setattr(openlist.requests.Session, "get", get)
    url = "http://cdnfhnfile.115cdn.net/test"
    assert list(openlist.stream(url, 2, 5)) == [b"cde"]
    assert seen[0][0].startswith("https://")
    assert seen[0][1]["headers"]["Range"] == "bytes=2-"
    assert "Authorization" not in seen[0][1]["headers"]
    base = CONFIG["url"]
    assert list(openlist.stream(base + "/p/file?sign=abc", 2, 5, base=base)) == [b"cde"]
    assert "Authorization" not in seen[-1][1]["headers"]
    for bad in (base + "/api/fs/get", "http://other:5244/p/file", base + "/p/%2e%2e/secret"):
        with pytest.raises(TransferError):
            list(openlist.stream(bad, 2, 5, base=base))
    Response.headers = {"Content-Range": "bytes 3-4/5"}
    with pytest.raises(TransferError):
        list(openlist.stream(url, 2, 5))
    Response.status_code = 200
    assert list(openlist.stream(url, 2, 5)) == [None, b"abcde"]


def test_openlist_failure_and_cloud_error_do_not_leak_details(setup, monkeypatch):
    lib, c, task, _ = setup
    task.update(state=7, error="private-access")
    job = step(lib, direct(lib, c))
    assert job["phase"] == "failed" and "配额" in job["message"]
    assert "private-access" not in job["message"]
    monkeypatch.setattr(
        openlist, "_request", lambda *a, **kw: {"code": 403, "message": "private-access"}
    )
    with pytest.raises(TransferError, match="权限") as error:
        openlist.Client(CONFIG).test()
    assert "private-access" not in str(error.value)


def test_lost_response_recovered_by_exact_task_and_path(setup, monkeypatch):
    lib, c, task, calls = setup
    tid = direct(lib, c)
    request = openlist._request

    def lost(url, method, **kwargs):
        if url.endswith("/done"):
            return ok([{**task, "id": "other", "name": f"download {MAGNET} to (/somewhere)"}, task])
        result = request(url, method, **kwargs)
        if url.endswith("add_offline_download"):
            openlist.retry()
        return result

    monkeypatch.setattr(openlist, "_request", lost)
    assert step(lib, tid)["phase"] == "cloud"
    job = step(lib, tid)
    assert job["phase"] == "review" and job["remote_id"] == "remote-1"
    assert len([u for u, _ in calls if u.endswith("add_offline_download")]) == 1


def test_directory_pagination_and_missing_integrity(monkeypatch):
    client = openlist.Client(CONFIG)
    pages = []

    def listing(route, *, json):
        pages.append(json)
        page = json["page"]
        return {
            "provider": "115 Cloud",
            "total": 2,
            "content": [
                {
                    "name": f"ep{page}.mkv",
                    "size": 123,
                    "is_dir": False,
                    "hashinfo": '{"SHA-1":"' + HASH + '"}',
                }
            ],
        }

    monkeypatch.setattr(client, "_call", listing)
    manifest = client.manifest("/115/x", {"total_bytes": 246})
    assert [f["name"] for f in manifest] == ["ep1.mkv", "ep2.mkv"]
    assert [q["refresh"] for q in pages] == [True, False]
    with pytest.raises(TransferError, match="大小"):
        client.manifest("/115/x", {"total_bytes": 123})
    for invalid in ("../escape", "ep.mkv"):
        monkeypatch.setattr(
            client,
            "entries",
            lambda path, name=invalid: [{"name": name, "size": 1, "is_dir": False}],
        )
        with pytest.raises(TransferError):
            client.manifest("/115/x", {})


def test_http_openlist_subpath_and_proxy_only_authenticate_api():
    requests = []
    item = {"name": "Show/01.mkv", "size": 5, "sha1": HASH}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    ok(
                        {
                            "provider": "115 Cloud",
                            "is_dir": False,
                            "size": 5,
                            "hash_info": {"sha1": HASH},
                            "raw_url": "/ol/p/movie?sign=temporary",
                        }
                    )
                ).encode()
            )

        def do_GET(self):
            requests.append((self.path, self.headers, None))
            self.send_response(206)
            self.send_header("Content-Range", "bytes 2-4/5")
            self.end_headers()
            self.wfile.write(b"cde")

    with serve_http(Handler) as host:
        base = host + "/ol"
        client = openlist.Client({**CONFIG, "url": base})
        url = client.download_url("/115/番剧", item)
        assert b"".join(openlist.stream(url, 2, 5, base=base)) == b"cde"
    api, download = requests
    assert api[0] == "/ol/api/fs/get" and api[2] == {"path": "/115/番剧/Show/01.mkv"}
    assert api[1]["Authorization"] == CONFIG["token"]
    assert download[0] == "/ol/p/movie?sign=temporary" and download[1]["Range"] == "bytes=2-"
    assert download[1]["User-Agent"] == api[1]["User-Agent"]
    assert "Authorization" not in download[1]


def test_remove_direct_download_waits_for_cancellation_and_preserves_shared_tasks(setup):
    lib, c, task, calls = setup
    task.update(state=1, progress=42)
    tid = direct(lib, c)
    job = step(lib, tid)
    other = lib.create(
        {**c["work"], "source_id": "6"}, c["order"], c["targets"], c["policy"]
    )
    service.share(lib.folder, "live", c["id"], tid, other["id"])
    assert not controls.removal_preview(lib, other["id"], tid)["cloud_removed"]
    controls.remove(lib, other["id"], tid)
    assert task["state"] == 1 and cloud_jobs.job_for(lib.folder, tid)
    assert controls.removal_preview(lib, c["id"], tid)["cloud_removed"]
    result = controls.remove_many(lib, c["id"], [tid])
    assert not result["removed"] and result["skipped"][0]["code"] == "DELETE_PENDING"
    assert task["state"] == 3 and cloud_jobs.job_for(lib.folder, tid)
    task["state"] = 4
    controls.remove(lib, c["id"], tid)
    assert not cloud_jobs.job_for(lib.folder, tid)
    assert [kw["params"] for url, kw in calls if url.endswith("/cancel")] == [
        {"tid": job["remote_id"]}
    ]


def test_remove_cloud_download_refuses_changed_connection(setup):
    lib, c, task, calls = setup
    task.update(state=1)
    tid = direct(lib, c)
    step(lib, tid)
    openlist._save(lib.folder, {**CONFIG, "id": "another-account"})
    with pytest.raises(TransferError, match="连接已变更"):
        controls.remove(lib, c["id"], tid)
    assert task["state"] == 1 and cloud_jobs.job_for(lib.folder, tid)
    assert not controls.removal_preview(lib, c["id"], tid)["can_remove"]
    assert not any(url.endswith("/cancel") for url, _ in calls)


def test_direct_removal_lists_the_actual_returned_files(setup):
    lib, c, *_ = setup
    tid, path = _ready_direct(lib, c)
    preview = controls.removal_preview(lib, c["id"], tid)
    assert sorted(preview["local_kept"]) == sorted(f"本地已回传文件留在原处：{name}" for name in FILES)
    controls.remove(lib, c["id"], tid)
    assert path.read_bytes() == VIDEO
