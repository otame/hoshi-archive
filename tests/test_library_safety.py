"""挂载点、文件归属、下载复用和并发发布保护。"""

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_bd_cleanup import HASH, setup  # noqa: F401

from backend import plex
from backend.app import create_app
from backend.library import Library
from backend.maintenance import prune
from backend.media import (
    core,
    fonts,
    layout_migration,
    library_roots,
    mux_publish,
    network,
    publish,
    retirement,
    staging,
    subtitles,
    workflow,
)
from backend.media.core import MediaError
from backend.transfers import service, torrents
from backend.transfers.store import db as transfer_db

pytestmark = pytest.mark.integration

WORK = {
    "title": "Show",
    "kind": "tv",
    "provider": "tmdb",
    "source_id": "5",
    "year": 2026,
}
TARGET = [{"key": "S01E01", "season": 1, "episode": 1}]


def job(root, transfer):
    return {
        "hash": HASH,
        "tags": "animebd-" + transfer["id"],
        "size": 100,
        "amount_left": 0,
        "progress": 1,
        "state": "uploading",
        "save_path": str(root.parent),
        "content_path": str(root),
    }


def test_lost_library_mount_stops_publishing_and_keeps_the_report(setup, tmp_path):  # noqa: F811
    lib, root, qb, add, refresh = setup
    qb.ack = False  # keep the source, as if the cleanup were still waiting
    cid, _ = add()
    first = refresh(cid)
    assert first["progress"]["published"] == 1
    tv = tmp_path / "tv"
    tv.rename(tmp_path / "unmounted")
    for empty in (False, True):
        if empty:
            tv.mkdir()
        report = refresh(cid)
        assert report["issues"][-1]["code"] == "LIBRARY_UNMOUNTED"
        assert report["progress"]["published"] == 1 and not report["complete"]
        assert not list(tv.rglob("*")) and (root / "Show S01E01.mkv").exists()
    tv.rmdir()
    (tmp_path / "unmounted").rename(tv)
    qb.ack = True
    lib.clock.advance(60)  # The cleanup worker retries independently of the media refresh.
    assert refresh(cid)["source_cleanup"]["status"] == "completed"


def test_snapshot_preview_and_confirmation_reject_superseded_inputs(setup, monkeypatch):  # noqa: F811
    lib, _, qb, add, _ = setup
    cid, _ = add(preview=True)
    lib.downloads.step()
    while lib.download_events._step() == 0:
        pass
    monkeypatch.setattr(qb, "torrents", lambda: pytest.fail("入库不应查询下载器"))
    assert lib._claim("snapshot") == cid
    lib.refresh(cid, "snapshot")
    assert lib.collection(cid)["progress"]["downloaded"] == 1
    preview = lib.preview(cid)
    lib.wake(cid)
    with pytest.raises(HTTPException) as stale:
        lib.apply(preview["id"], preview["plan_version"])
    assert stale.value.status_code == 409
    assert not list(Path(lib.config()["tv_root"]).rglob("*.mkv"))
    current = lib.preview(cid)
    # 确认后立即返回，由后台写入。
    assert lib.apply(current["id"], current["plan_version"])["scheduled"]
    assert lib.collection(cid)["progress"]["published"] == 0
    assert lib._claim("confirmed") == cid
    lib.refresh(cid, "confirmed")
    assert lib.collection(cid)["progress"]["published"] == 1


@pytest.mark.parametrize("manual", [False, True])
def test_new_decision_during_copy_keeps_the_file_but_not_a_confirmation(
    setup, monkeypatch, manual  # noqa: F811
):
    lib, root, qb, add, _ = setup
    lib.default["publish_mode"] = "copy"
    lib.staging.start()
    scans = []
    monkeypatch.setattr(plex, "request_scan", lambda folder, cfg, paths, log: scans.append(paths))
    cid, _ = add(preview=manual)
    qb.members = qb.members[:1]
    if manual:
        assert lib._work_once()
        preview = lib.preview(cid)
        assert lib.apply(preview["id"], preview["plan_version"])["scheduled"]
    copying, resume, staged = threading.Event(), threading.Event(), threading.Event()
    copy, wrote = publish.copy_to_staging, staging.write
    videos = []

    def paused(src, tmp):
        copy(src, tmp)
        if src.suffix == ".mkv":
            videos.append(src)
            copying.set()
            assert resume.wait(10)

    def write(*args):
        try:
            return wrote(*args)
        finally:
            staged.set()

    monkeypatch.setattr(publish, "copy_to_staging", paused)
    monkeypatch.setattr(staging, "write", write)
    try:
        # 复制在暂存线程里等着，入库这一轮照常结束，决定也能马上保存。
        assert lib._work_once() and copying.wait(10)
        assert not lib.collection(cid)["report"]["complete"]
        lib.decide(cid, "waive", {"key": "S01E01"})
    finally:
        resume.set()
    assert staged.wait(10)
    while lib._work_once():
        pass
    tv = Path(lib.config()["tv_root"])
    current = lib.collection(cid)
    if manual:
        # 确认的是改动之前的计划：文件已经写好也不能放进媒体库，要重新预览。
        assert [i["code"] for i in current["report"]["issues"]] == ["PREVIEW_CHANGED"]
        assert not list(tv.rglob("*.mkv")) and not scans
        lib.staging.close()
        lib.staging.thread = None
        lib.staging.step()
        assert not list(tv.rglob("*.part"))
        preview = lib.preview(cid)
        assert lib.apply(preview["id"], preview["plan_version"])["scheduled"]
        lib.staging.stopped.clear()
        assert lib._work_once()
        current = lib.collection(cid)
    # 源文件没变，已经写好的副本直接用，不再复制。
    assert len(videos) == 1 + manual
    assert current["progress"]["published"] == 1 and not qb.commands
    dest = Path(current["report"]["rows"][0]["destination"])
    assert scans == [[str(dest.parent.parent)]]


def test_container_layer_is_never_published_to(setup, tmp_path, monkeypatch):  # noqa: F811
    _, root, qb, add, refresh = setup
    monkeypatch.setattr(library_roots, "container_unmounted", lambda path: True)
    cid, _ = add()
    assert refresh(cid)["issues"][-1]["code"] == "LIBRARY_UNMOUNTED"
    assert not (tmp_path / "tv").exists() and not qb.commands
    assert (root / "Show S01E01.mkv").exists()


def test_library_filled_by_an_earlier_version_is_accepted_only_when_visible(tmp_path):
    state, root = tmp_path / "state", (tmp_path / "TV").resolve()
    root.mkdir()
    video = root / "Show.mkv"
    with subtitles.database(state) as db:
        db.execute("INSERT INTO published VALUES('c','S01E01','src',?)", (str(video),))
    with pytest.raises(MediaError):
        library_roots.ensure_root(state, root)
    asked = library_roots.reregister(state, root)
    assert asked["confirm"] and not (root / library_roots.MARKER).exists()
    video.write_bytes(b"visible")
    library_roots.ensure_root(state, root)
    assert (root / library_roots.MARKER).is_file()
    (root / library_roots.MARKER).unlink()
    with pytest.raises(MediaError):
        library_roots.ensure_root(state, root)
    assert library_roots.reregister(state, root)["ok"]
    library_roots.ensure_root(state, root)


def test_directory_test_can_accept_a_replaced_library(tmp_path):
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        roots = {
            "tv_root": str(tmp_path / "TV"),
            "movie_root": str(tmp_path / "Movies"),
            "download_root": str(tmp_path / "dl"),
        }
        assert client.put("/api/settings", json=roots).status_code == 200
        folder = app.state.library.folder
        root = Path(roots["tv_root"]).resolve()
        library_roots.ensure_root(folder, root)
        with subtitles.database(folder) as db:
            db.execute(
                "INSERT INTO published VALUES('c','S01E01','s',?)",
                (str(root / "gone.mkv"),),
            )
        (root / library_roots.MARKER).unlink()
        probe = {"service": "tv_root"}
        asked = client.post("/api/settings/test", json=probe).json()
        assert not asked["ok"] and asked["confirm"]
        done = client.post("/api/settings/test", json={**probe, "confirm": True}).json()
        assert done["ok"]
        library_roots.ensure_root(folder, root)


def test_replace_owned_subtitle_only_replaces_hoshi_owned_files(tmp_path):
    data = tmp_path / "state"
    src_dir = tmp_path / "subs"
    lib_dir = tmp_path / "tv"
    src_dir.mkdir()
    lib_dir.mkdir()
    s1 = src_dir / "v1.chs.srt"
    s2 = src_dir / "v2.chs.srt"
    s1.write_text("1\n00:00:01,000 --> 00:00:02,000\nv1\n", encoding="utf-8")
    s2.write_text("1\n00:00:01,000 --> 00:00:02,000\nv2\n", encoding="utf-8")
    dst = lib_dir / "Show" / "Season 01" / "Show - S01E01.zh-Hans.srt"
    cfg = {"publish_mode": "copy"}
    publish._write(data, cfg, lib_dir, s1, dst, core.stamp(s1), "copy")
    assert publish.subtitle_owned(data, dst)
    publish._replace_owned_subtitle(data, cfg, lib_dir, s2, dst, core.stamp(s2), "copy")
    assert dst.read_text(encoding="utf-8") == s2.read_text(encoding="utf-8")
    assert publish.subtitle_owned(data, dst)

    # A foreign user-created subtitle must NOT be replaced.
    foreign = lib_dir / "Show" / "Season 01" / "Show - S01E02.zh-Hans.srt"
    foreign.write_text("user manual subtitle", encoding="utf-8")
    assert not publish.subtitle_owned(data, foreign)
    with pytest.raises(core.MediaError) as exc:
        publish._replace_owned_subtitle(data, cfg, lib_dir, s2, foreign, core.stamp(s2), "copy")
    assert exc.value.code == "TARGET_CONFLICT"


@pytest.mark.parametrize("private, accepted", [(False, True), (True, False), (None, False)])
def test_existing_public_torrent_is_reused(setup, private, accepted):  # noqa: F811
    _, root, qb, add, refresh = setup
    cid, _ = add()
    qb.jobs[0].update(tags="external", private=private)
    report = refresh(cid)
    codes = {i["code"] for i in report["issues"]}
    assert ("PRIVATE_SCOPE_CONFLICT" not in codes) == accepted
    if accepted:
        assert report["source_cleanup"]["status"] == "protected"
    assert (root / "Show S01E01.mkv").exists() and not qb.commands


def test_same_release_can_be_downloaded_again_after_its_files_are_lost(
    setup, tmp_path, monkeypatch  # noqa: F811
):
    lib, root, qb, _add, refresh = setup
    saved = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    c = lib.create(WORK, "aired", TARGET, {})
    payload = torrents.magnet_payload("magnet:?xt=urn:btih:" + HASH + "&dn=Show")
    monkeypatch.setattr(
        service, "prepare", lambda *a: (payload, "nyaa", "public", "Show", "")
    )
    body = {"release_id": "x", "origin_id": "y", "idempotency_key": "release:x:y"}

    def submit():
        order = lib.collection(c["id"])
        return service.submit(lib.folder, lib.config(), order, dict(body))

    first = submit()
    qb.jobs.append(job(root, first))
    assert refresh(c["id"])["source_cleanup"]["status"] == "completed"
    # Nothing is missing yet: a repeated click must not download the season again.
    assert submit()["id"] == first["id"]
    for path in (tmp_path / "tv").rglob("S01E01*.mkv"):
        path.unlink()
    # 只有在挂载可靠时才能判定成品丢失，临时掉盘不得重下。
    marker = tmp_path / "tv" / library_roots.MARKER
    original = marker.read_bytes()
    marker.unlink()
    assert submit()["id"] == first["id"]
    marker.write_bytes(original)
    second = submit()
    assert second["id"] != first["id"] and second["status"] == "queued"
    assert submit()["id"] == second["id"]
    for path, data in saved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    qb.jobs.append(job(root, second))
    report = refresh(c["id"])
    assert report["rows"][0]["published"], report
    assert report["source_cleanup"]["status"] == "completed"


def stamped_modules():
    from backend.media import cleanup, episode_audio, matroska, release_assets, staging

    return (
        core,
        publish,
        staging,
        mux_publish,
        workflow,
        matroska,
        release_assets,
        episode_audio,
        layout_migration,
        cleanup,
        network,
        retirement,
        fonts,
    )


@pytest.mark.slow
@pytest.mark.parametrize("stored", ["current", "legacy"])
def test_remuxed_episode_survives_a_new_device_number(setup, monkeypatch, stored):  # noqa: F811
    try:
        ffmpeg = core.media_executable("ffmpeg", {})
    except MediaError:
        pytest.skip("ffmpeg is not available")
    _, root, qb, add, refresh = setup
    sound = root / "Show S01E01.mka"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=d=4", "-c:a", "flac", sound],
        check=True,
    )
    qb.members.append(
        {
            "name": "Show/" + sound.name,
            "size": sound.stat().st_size,
            "priority": 1,
            "index": 9,
            "progress": 1,
        }
    )
    real = core.stamp
    if stored == "legacy":
        # What the previous version wrote: identities including the device number.
        def legacy(path):
            return [Path(path).stat().st_dev, *real(path)[1:]]

        for module in stamped_modules():
            if hasattr(module, "stamp"):
                monkeypatch.setattr(module, "stamp", legacy)
        monkeypatch.setattr(
            mux_publish, "stamp_tokens", lambda p: (core.token(legacy(p)),) * 2
        )
    cid, _ = add()
    report = refresh(cid)
    assert report["rows"][0]["audio_mux"] and report["source_cleanup"]["status"] == "completed"
    monkeypatch.undo() if stored == "legacy" else None
    if stored == "legacy":
        monkeypatch.setattr(retirement, "QBittorrent", lambda cfg: qb)
        monkeypatch.setattr(service, "QBittorrent", lambda cfg: qb)
        assert refresh(cid)["rows"][0]["published"]  # adopts the new form
    original = Path.stat

    def remounted(self, **kw):
        st = original(self, **kw)
        return os.stat_result(
            (st.st_mode, st.st_ino, st.st_dev + 7, *st[3:10]),
            {
                "st_mtime_ns": st.st_mtime_ns,
                "st_atime_ns": st.st_atime_ns,
                "st_ctime_ns": st.st_ctime_ns,
            },
        )

    monkeypatch.setattr(Path, "stat", remounted)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(os.path.realpath(self)))
    report = refresh(cid)
    assert report["rows"][0]["published"] and report["complete"], report["rows"][0]


def test_stopped_order_can_be_resumed(setup):  # noqa: F811
    lib, *_ = setup
    c = lib.create(WORK, "aired", TARGET, {})
    lib.stop_collection(c["id"])
    assert lib.create(WORK, "aired", TARGET, {})["cancelled"]
    body = {"magnet": "magnet:?xt=urn:btih:" + HASH}
    with pytest.raises(torrents.TransferError):
        service.submit(lib.folder, lib.config(), lib.collection(c["id"]), body)
    lib.control_download(c["id"], "resume")
    resumed = lib.collection(c["id"])
    assert not resumed["cancelled"] and resumed["state"] == "active"
    assert service.submit(lib.folder, lib.config(), resumed, body)["status"] == "queued"


def test_deleted_order_releases_its_episode_order_once_its_files_are_gone(setup):  # noqa: F811
    lib, _root, _qb, add, refresh = setup
    cid, _ = add()
    refresh(cid)
    lib.control_download(cid, "delete")
    root = Path(lib.config()["tv_root"]).resolve()
    c = lib.create({**WORK, "external_ids": {}}, "dvd", TARGET, {})
    assert lib._order_conflict(c)
    with pytest.raises(MediaError):
        publish.order_allowed(lib.folder, root, c, claim=True)
    for path in root.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
    assert not lib._order_conflict(c)
    publish.order_allowed(lib.folder, root, c, claim=True)
    other = lib.create(WORK, "aired", TARGET, {})
    with pytest.raises(MediaError):
        publish.order_allowed(lib.folder, root, other)


def test_commands_and_uploads_proceed_during_a_long_copy(setup, monkeypatch, buffered_copy):  # noqa: F811
    lib, _root, qb, add, refresh = setup
    cid, _ = add()
    copying, finish = threading.Event(), threading.Event()
    original = shutil.copyfileobj

    def slow(*args):
        copying.set()
        assert finish.wait(20)
        return original(*args)

    monkeypatch.setattr(publish, "_link", lambda *a: False)
    monkeypatch.setattr(publish.shutil, "copyfileobj", slow)
    thread = threading.Thread(target=refresh, args=(cid,))
    thread.start()
    try:
        assert copying.wait(10)
        started = time.monotonic()
        with subtitles.database(lib.folder) as db:
            db.execute("INSERT INTO requests VALUES('x','y','done','{}',0)")
        other = lib.create({**WORK, "source_id": "9"}, "aired", TARGET, {})
        lib.decide(other["id"], "waive", {"key": "S01E01"})
        lib.control_download(cid, "pause")
        assert time.monotonic() - started < 5
    finally:
        finish.set()
        thread.join(20)
    assert lib.collection(cid)["state"] == "paused"
    assert not qb.commands  # a paused order is not retired by the running pass


def test_pausing_between_publishing_and_cleanup_keeps_the_source(setup, monkeypatch):  # noqa: F811
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    collect = fonts.collect

    def pause_first(*args):
        lib.control_download(cid, "pause")
        return collect(*args)

    monkeypatch.setattr(fonts, "collect", pause_first)
    refresh(cid)
    assert lib.collection(cid)["state"] == "paused"
    assert not qb.commands and (root / "Show S01E01.mkv").exists()
    monkeypatch.setattr(fonts, "collect", collect)
    lib.control_download(cid, "resume")
    assert refresh(cid)["source_cleanup"]["status"] == "completed"


def test_manual_plan_reports_a_busy_worker(setup, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    lib, *_ = setup
    c = lib.create(WORK, "aired", TARGET, {"preview": True})
    monkeypatch.setattr("backend.library.BUSY_TIMEOUT", 0.2)
    held, release = threading.Event(), threading.Event()

    def hold():
        with lib.work:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    with pytest.raises(HTTPException) as busy:
        lib.preview(c["id"])
    release.set()
    thread.join()
    assert busy.value.status_code == 409


def test_previews_wait_in_line_once_per_order_while_the_library_is_busy(tmp_path, monkeypatch):
    def start_wait(seconds):
        monkeypatch.setattr("backend.library.plan_jobs.START_WAIT", seconds)

    # 片库被占着时任务开始不了，等多久都是白等：等一下就拿任务号。
    busy_wait = 0.05
    # 片库空闲时当场出结果，任务一开始就不再等；机器再忙也只是慢一点，不会被当成排队。
    idle_wait = 60
    start_wait(busy_wait)
    monkeypatch.setattr("backend.library.BUSY_TIMEOUT", 0.1)  # 等不到就重排，不报错。
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    first, second = (
        lib.create({**WORK, "source_id": str(n)}, "aired", TARGET, {"preview": True})["id"]
        for n in (5, 6)
    )
    planned = []
    monkeypatch.setattr(
        lib, "_manual_plan", lambda c, plan=lib._manual_plan: planned.append(c["id"]) or plan(c)
    )
    held, release = threading.Event(), threading.Event()

    def organise():
        with lib.work:
            held.set()
            release.wait(10)

    worker = threading.Thread(target=organise)
    worker.start()
    held.wait(5)
    with TestClient(app) as client:
        urls = [f"/api/collections/{cid}/plans" for cid in (first, second)]
        waiting = [client.post(url) for url in (urls[0], urls[0], urls[1])]
        assert [r.status_code for r in waiting] == [202] * 3
        assert waiting[0].headers.get("retry-after")
        one, again, two = (r.json() for r in waiting)
        assert one["task"] == again["task"] and (one["state"], one["position"]) == ("queued", 1)
        assert one.get("retry_after") and one["position"] == 1
        assert two["position"] == 2 and not planned
        # 整理繁忙时详情接口展示分离后的整理阶段与活动预览任务，POST /refresh 不阻塞且幂等返回 Retry-After。
        det = client.get(f"/api/collections/{first}").json()
        assert det["organize_progress"]["active_plan_task"]["task"] == one["task"]
        r1 = client.post(f"/api/collections/{first}/refresh")
        r2 = client.post(f"/api/collections/{first}/refresh")
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.headers.get("retry-after") and r2.headers.get("retry-after")
        assert not planned
        listed = client.get("/api/collections")
        assert "decisions" not in listed.json()["items"][0]
        parts = [p.split(";")[0] for p in listed.headers["server-timing"].split(", ")]
        assert parts == ["queue", "read", "entries", "posters", "json"]
        opened = client.get(f"/api/collections/{first}").headers["server-timing"]
        assert [p.split(";")[0] for p in opened.split(", ")] == [
            "queue", "read", "transfers", "tiers", "readiness", "status", "siblings", "history", "json",
        ]
        release.set()
        worker.join()
        for url, task in zip(urls, (one["task"], two["task"])):
            deadline = time.monotonic() + 10
            while (job := client.get(f"{url}/{task}").json())["state"] in ("queued", "running"):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert job["state"] == "done" and job["plan"]["plan_version"]
        assert planned == [first, second]
        assert client.get(f"{urls[1]}/{one['task']}").status_code == 404
        start_wait(idle_wait)
        ready = client.post(urls[0]).json()  # 空闲时当场返回预览。

        # 确认入库时片库正忙：按这一版计划排队，轮到再核对；期间计划变了就不执行，历史里写明。
        monkeypatch.setattr("backend.library.planning.CONFIRM_WAIT", 0.05)
        url, body = f"/api/plans/{ready['id']}/apply", {"plan_version": ready["plan_version"]}
        for changed in (False, True):
            start_wait(busy_wait)
            held.clear()
            release.clear()
            worker = threading.Thread(target=organise)
            worker.start()
            held.wait(5)
            assert client.post(url, json={"plan_version": "old"}).status_code == 409
            queued = client.post(url, json=body).json()["queued"]
            assert (queued["kind"], queued["state"]) == ("apply", "queued")
            assert client.post(url, json=body).json()["queued"]["task"] == queued["task"]
            if changed:
                lib.wake(first)
            release.set()
            worker.join()
            deadline = time.monotonic() + 10
            while (job := client.get(f"{urls[0]}/{queued['task']}").json())["state"] in ("queued", "running"):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            if changed:
                assert job["state"] == "failed" and "重新预览" in job["message"]
            else:
                assert job["state"] == "done" and job["applied"]["scheduled"] is True
                start_wait(idle_wait)
                ready = client.post(urls[0]).json()
                url, body = f"/api/plans/{ready['id']}/apply", {"plan_version": ready["plan_version"]}
        history = client.get(f"/api/collections/{first}").json()["history"]
        assert [h["action"] for h in history].count("plan_unapplied") == 1


def test_old_lookups_are_pruned_and_receipts_are_kept(tmp_path):
    lib = Library(tmp_path, "live")
    now = time.time()
    old = now - 90 * 86400
    with transfer_db(lib.folder, "live") as db:
        for name, created in (("old", old), ("new", now)):
            db.execute("INSERT INTO searches VALUES(?,?,'{}',?)", (name, "c", created))
            db.execute(
                "INSERT INTO results VALUES(?,'nyaa','[]','ok','',0,0,0)", (name,)
            )
    with subtitles.database(lib.folder) as db:
        for ident in ("search:x", "paid:1", "source-proof:t", "bundle-v2:x"):
            db.execute("INSERT INTO requests VALUES('c',?,'done','{}',?)", (ident, old))
        db.execute("INSERT INTO requests VALUES('c','page:1','pending','{}',?)", (old,))
    prune(lib.folder, lib.store, "live")
    with transfer_db(lib.folder, "live") as db:
        assert [r[0] for r in db.execute("SELECT id FROM searches")] == ["new"]
        assert [r[0] for r in db.execute("SELECT search_id FROM results")] == ["new"]
    with subtitles.database(lib.folder) as db:
        kept = {r[0] for r in db.execute("SELECT id FROM requests")}
    assert kept == {"paid:1", "source-proof:t", "bundle-v2:x", "page:1"}
    lib.close()
