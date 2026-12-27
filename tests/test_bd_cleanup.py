"""Source retirement through the real worker, with a deterministic qBittorrent endpoint."""

import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend.clock import ManualClock
from backend.library import Library
from backend.media import library_roots, publish, retirement
from backend.transfers import controls, review, service
from backend.transfers.store import db
from backend.transfers.torrents import TransferError

pytestmark = pytest.mark.integration

HASH = "aa" * 20
SAMPLE = Path(__file__).parents[1] / "backend/media/fixtures/sample.mkv"


class Downloader:
    def __init__(self, members):
        self.members = members
        self.jobs = []
        self.commands = []
        self.ack = True
        self.lost = False

    def torrents(self):
        return self.jobs.copy()

    def files(self, h):
        return self.members

    def control(self, command, h):
        assert h == HASH
        if command == "stop":
            self.jobs[0]["state"] = "stoppedUP"
            return
        assert command == "delete"
        self.commands.append(command)
        if self.ack:
            self.jobs = [r for r in self.jobs if r["hash"] != h]
        if self.lost:
            raise TransferError("LOST", "响应丢失")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    lib = Library(tmp_path / "state", "live", clock=ManualClock())
    dl = tmp_path / "downloads"
    root = dl / "Show"
    root.mkdir(parents=True)
    filenames = [
        "Show S01E01.mkv",
        "Show S01E01.chs.srt",
        "SPs/NCOP.mkv",
        "Scans/scan.jpg",
    ]
    for name in filenames:
        p = root / name
        p.parent.mkdir(exist_ok=True)
        if p.suffix == ".mkv":
            shutil.copyfile(SAMPLE, p)
        elif p.suffix == ".srt":
            p.write_text("1\n00:00:00,100 --> 00:00:00,400\n字幕对白。\n", "utf8")
        else:
            p.write_bytes(b"scan")
    (root / "keep.txt").write_text("user file")
    files = [
        {
            "name": "Show/" + name,
            "size": (root / name).stat().st_size,
            "priority": 1,
            "index": n,
            "progress": 1,
        }
        for n, name in enumerate(filenames)
    ]
    qb = Downloader(files)
    for mod in (retirement, controls, service):
        monkeypatch.setattr(mod, "QBittorrent", lambda cfg: qb)
    lib.configure(
        {
            "qb_url": "http://localhost:18912",
            "download_root": str(dl),
            "tv_root": str(tmp_path / "tv"),
            "movie_root": str(tmp_path / "movies"),
            "font_root": str(tmp_path / "fonts"),
        }
    )

    def add(source=5, *, preview=False):
        c = lib.create(
            {
                "title": "Show",
                "kind": "tv",
                "provider": "tmdb",
                "source_id": str(source),
                "year": 2026,
            },
            "aired",
            [{"key": "S01E01", "season": 1, "episode": 1}],
            {"preview": preview},
        )
        r = service.submit(
            lib.folder,
            lib.config(),
            c,
            {"magnet": "magnet:?xt=urn:btih:" + HASH + "&dn=Show"},
        )
        if not qb.jobs:
            qb.jobs.append(
                {
                    "hash": HASH,
                    "tags": "animebd-" + r["id"],
                    "size": 100,
                    "amount_left": 0,
                    "progress": 1,
                    "state": "uploading",
                    "save_path": str(dl),
                    "content_path": str(root),
                }
            )
        return c["id"], r["id"]

    def publish(cid):
        while lib.download_events._step() == 0:
            pass
        with lib.store.tx() as run:
            run("UPDATE collections SET lease='test',lease_until=?,next_run=-1 WHERE id=?", (lib.now()+120, cid))
        lib.refresh(cid, "test")

    def refresh(cid, *, cleanup=True):
        lib.downloads.step()
        publish(cid)
        if cleanup and lib.cleanup._step() == 0:
            publish(cid)
        return lib.collection(cid)["report"]

    yield lib, root, qb, add, refresh
    lib.close()


def skip_second_episode(lib, qb, cid, tid, progress=0.2):
    unwanted = {"name": "Show/Show S01E02.mkv", "size": 1000, "priority": 0, "index": 4}
    qb.members.append({**unwanted, "progress": progress})
    scope = {"targets": [{"key": "S01E01", "season": 1, "episode": 1}],
             "selected": {"keys": ["S01E01"], "offset": 0, "files": {"Show S01E02.mkv": ""}}}
    manifest = review._manifest(qb.members, ready=True, skipped={unwanted["name"]})
    with db(lib.folder, "live") as conn:
        conn.execute("INSERT INTO season_pack_links VALUES(?,?,?,0)", (cid, tid, json.dumps(scope)))
        conn.execute("INSERT OR REPLACE INTO transfer_observations(transfer_id,manifest) VALUES(?,?)",
                     (tid, json.dumps(manifest)))


@pytest.mark.parametrize("change", ["late", "same_size", "different_size"])
def test_deselected_member_cannot_claim_a_new_file(setup, change):
    lib, root, qb, add, refresh = setup
    cid, tid = add()
    skip_second_episode(lib, qb, cid, tid, progress=0 if change == "late" else 0.2)
    path = root / "Show S01E02.mkv"
    if change != "late":
        path = path.with_name(path.name + ".!qB")
        path.write_bytes(b"partial")
    assert refresh(cid, cleanup=False)["complete"]
    replacement = root / "replacement"
    contents = b"private" if change == "same_size" else b"unrelated" * 200
    replacement.write_bytes(contents)
    replacement.replace(path)
    report = refresh(cid)
    assert path.read_bytes() == contents
    assert report["source_cleanup"]["status"] == "protected"
    assert not qb.commands


def test_worker_copies_and_retires_only_owned_manifest_and_preserves_library_on_refresh(
    setup, tmp_path, monkeypatch
):
    lib, root, qb, add, refresh = setup
    monkeypatch.setattr(publish, "_link", lambda *a: False)
    cid, tid = add()
    # 定为不入库、由星轨在 qB 里设成不下载的一集，设置之前写进来的残片随下载源一起清掉。
    leftover = root / "Show S01E02.mkv.!qB"
    leftover.write_bytes(b"partial")
    skip_second_episode(lib, qb, cid, tid)
    assert refresh(cid, cleanup=False)["complete"]
    assert not qb.commands and (root / "Show S01E01.mkv").exists()
    assert retirement._stored(lib.folder, cid, "source-proof:" + tid)
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report["source_cleanup"]
    assert report["source_cleanup"]["files"] == 5
    assert qb.commands == ["delete"]
    assert [f.name for f in root.rglob("*") if f.is_file()] == ["keep.txt"]
    assert not list((tmp_path / "tv").rglob("*.part"))
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 2
    assert len(list((tmp_path / "tv").rglob("*.srt"))) == 1
    report = refresh(cid)
    assert report["complete"] and report["source_cleanup"]["status"] == "completed"
    assert any(e.get("published") and e["type"] == "extra" for e in report["extras"])
    assert report["transfers"][0]["status"] == "retired"
    assert report["rows"][0]["covering_transfers"] == [tid] and qb.commands == [
        "delete"
    ]
    _, second = add(source=6)
    assert second != tid


def test_shared_download_waits_for_every_library(setup, tmp_path):
    _lib, root, qb, add, refresh = setup
    one, tid = add()
    assert refresh(one, cleanup=False)["complete"]
    two, again = add(6)
    assert tid == again
    assert refresh(one)["source_cleanup"]["status"] == "pending"
    assert (root / "Show S01E01.mkv").is_file() and not qb.commands
    assert refresh(two)["source_cleanup"]["status"] == "completed"
    assert refresh(one)["source_cleanup"]["status"] == "completed"
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 4


def test_overlapping_download_keeps_both_sources(setup):
    _lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.jobs.append(
        {**qb.jobs[0], "hash": "bb" * 20, "content_path": str(root / "Scans")}
    )
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert not qb.commands and (root / "Show S01E01.mkv").exists()
    assert (root / "Scans/scan.jpg").exists()


def test_new_download_in_pack_during_delete_ack_stops_local_unlink(setup, monkeypatch):
    _, root, qb, add, refresh = setup
    cid, _ = add()
    send = qb.control

    def command(action, torrent):
        send(action, torrent)
        if action == "delete":
            qb.jobs.append({"hash": "bb" * 20, "content_path": str(root / "Scans")})

    monkeypatch.setattr(qb, "control", command)
    report = refresh(cid)
    assert qb.commands == ["delete"]
    assert (root / "Scans/scan.jpg").is_file() and (root / "Show S01E01.mkv").is_file()
    assert report["transfers"][0]["status"] == "blocked"
    assert "人工核对" in report["source_cleanup"]["message"]


def test_lost_ack_restamps_everything_and_preserves_a_replaced_source(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.lost = True
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    assert not qb.jobs and (root / "Show S01E01.mkv").exists()
    p = root / "Scans/scan.jpg"
    p.write_bytes(b"my photo")
    lib.clock.advance(60)
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "protected", report
    assert (
        p.read_bytes() == b"my photo"
        and (root / "Show S01E01.mkv").exists()
        and qb.commands == ["delete"]
    )
    assert lib.control_download(cid, "pause")["state"] == "paused"


def test_lost_ack_recovers_after_library_remount_without_reissuing_delete(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.lost = True
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    assert not qb.jobs and qb.commands == ["delete"]
    marker = Path(lib.config()["tv_root"]) / library_roots.MARKER
    original = marker.read_bytes()
    marker.unlink()
    lib.clock.advance(60)
    assert lib.cleanup._step() == 0
    assert (root / "Show S01E01.mkv").exists() and (root / "Scans/scan.jpg").exists()
    marker.write_bytes(original)
    lib.clock.advance(60)
    assert refresh(cid)["source_cleanup"]["status"] == "completed"
    assert qb.commands == ["delete"] and not (root / "Show S01E01.mkv").exists()


def test_manual_preview_must_be_applied_and_legacy_opt_in_is_explicit(setup):
    lib, _root, qb, add, refresh = setup
    cid, _tid = add(preview=True)
    assert refresh(cid)["source_cleanup"]["status"] == "pending" and not qb.commands
    plan = lib.preview(cid)
    lib.apply(plan["id"], plan["plan_version"])
    with lib.store.tx() as run:
        run("INSERT INTO retained_downloads VALUES(?)", (cid,))
    assert refresh(cid)["source_cleanup"]["status"] == "legacy" and not qb.commands
    preview = retirement.preview_existing(lib, [cid])
    assert preview[cid]["files"] == 4 and not qb.commands
    retirement.include_existing(lib, [cid])
    assert refresh(cid)["source_cleanup"]["status"] == "completed"


def test_failed_remote_ack_and_late_destination_loss_preserve_source(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.ack = False
    first = refresh(cid)
    assert first["source_cleanup"]["status"] == "pending"
    assert (root / "Scans/scan.jpg").exists()
    Path(first["rows"][0]["destination"]).unlink()
    qb.ack = True
    lib.clock.advance(60)
    second = refresh(cid)
    assert second["source_cleanup"]["status"] != "completed"
    assert qb.jobs and (root / "Show S01E01.mkv").exists()


def test_cleanup_rechecks_mount_after_publication(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    (Path(lib.config()["tv_root"]) / library_roots.MARKER).unlink()
    assert lib.cleanup._step() == 0
    assert not qb.commands and (root / "Show S01E01.mkv").exists()


def test_magnets_awaiting_metadata_do_not_stop_cleanup(setup):
    """磁力取得元数据前只有共用的保存目录，不能当成占用了整个下载目录。"""
    lib, root, qb, add, refresh = setup
    cid, tid = add()
    assert refresh(cid, cleanup=False)["complete"]
    save = str(root.parent)
    with ThreadPoolExecutor() as pool, lib.work:
        assert pool.submit(lib.cleanup._step).result(timeout=10) == 0
        assert qb.commands == ["delete"] and not qb.jobs
        qb.jobs += [
            {"hash": "bb" * 20, "state": "checkingResumeData", "save_path": save, "content_path": ""},
            {"hash": "cc" * 20, "state": "metaDL", "save_path": save, "content_path": save},
        ]
    lib.clock.advance(60)
    assert refresh(cid)["source_cleanup"]["status"] == "completed"
    assert service.list_transfers(lib.folder, lib.config(), cid)[0]["status"] == "retired"
    assert [p.name for p in root.rglob("*") if p.is_file()] == ["keep.txt"]


def test_new_download_in_pack_during_another_publication_stops_local_unlink(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    with ThreadPoolExecutor() as pool, lib.work:
        assert pool.submit(lib.cleanup._step).result(timeout=10) == 0
        assert qb.commands == ["delete"] and not qb.jobs
        assert (root / "Show S01E01.mkv").exists()
        qb.jobs.append({"hash": "bb" * 20, "content_path": str(root / "Scans")})
    lib.clock.advance(60)
    assert lib.cleanup._step() == 0
    assert (root / "Show S01E01.mkv").exists() and (root / "Scans/scan.jpg").exists()
    assert qb.commands == ["delete"]
    report = refresh(cid)
    assert "人工核对" in report["source_cleanup"]["message"]
    # qB 任务是清理时移除的，成品都在。不能报成丢了任务，引导重新下载。
    [transfer] = report["transfers"]
    assert transfer["status"] == "blocked" and "人工核对" in transfer["message"]
    assert transfer["verified_keys"] == ["S01E01"]
    assert report["complete"] and not report["issues"]
    assert lib.collection(cid)["lifecycle"] == "archived"
    assert lib.control_download(cid, "pause")["state"] == "paused"
    assert lib.control_download(cid, "delete")["state"] == "deleted"
    assert qb.commands == ["delete"] and (root / "Scans/scan.jpg").exists()


def test_changed_mapping_after_remote_retirement_preserves_sources_and_unlocks_order(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    with ThreadPoolExecutor() as pool, lib.work:
        assert pool.submit(lib.cleanup._step).result(timeout=10) == 0
        assert qb.commands == ["delete"] and not qb.jobs
        lib.decide(cid, "map", {"relative": "Show/Show S01E01.mkv", "keys": ["S01E01"]})
    lib.clock.advance(60)
    assert lib.cleanup._step() == 0
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "protected"
    assert "人工核对" in report["source_cleanup"]["message"]
    assert lib.control_download(cid, "pause")["state"] == "paused"
    assert (root / "Show S01E01.mkv").exists() and (root / "Scans/scan.jpg").exists()
    assert qb.commands == ["delete"]


def test_mapping_saved_during_final_source_check_stops_unlink(setup, monkeypatch):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    entered, resume = threading.Event(), threading.Event()
    check = retirement._check_sources

    def check_sources(*args):
        if not qb.jobs:
            entered.set()
            assert resume.wait(10)
        return check(*args)

    monkeypatch.setattr(retirement, "_check_sources", check_sources)
    with ThreadPoolExecutor() as pool:
        task = pool.submit(lib.cleanup._step)
        try:
            assert entered.wait(5)
            lib.decide(cid, "map", {"relative": "Show/Show S01E01.mkv", "keys": []})
        finally:
            resume.set()
        task.result(timeout=5)
    assert qb.commands == ["delete"]
    assert (root / "Show S01E01.mkv").exists() and (root / "Scans/scan.jpg").exists()
    assert "人工核对" in refresh(cid)["source_cleanup"]["message"]
    assert lib.control_download(cid, "pause")["state"] == "paused"


def test_changed_subtitle_decision_stops_retirement_even_if_qb_still_has_task(setup):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.ack = False
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    assert qb.jobs and qb.commands == ["delete"]
    lib.decide(cid, "waive", {"key": "S01E01"})
    qb.ack = True
    lib.clock.advance(60)
    assert lib.cleanup._step() == 0
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    lib.clock.advance(600)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert qb.jobs and qb.commands == ["delete"] and (root / "Show S01E01.mkv").exists()
    assert lib.control_download(cid, "pause")["state"] == "paused"


@pytest.mark.parametrize("change", ["none", "priority", "save_path"])
def test_replaced_collectible_stays_protected_on_republication(setup, change):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    if change == "save_path":
        root = Path(shutil.copytree(root, root.parent / "other" / "Show"))
        qb.jobs[0].update(save_path=str(root.parent), content_path=str(root))
    path = root / "Scans/scan.jpg"
    replacement = root / "local.jpg"
    replacement.write_bytes(b"mine")  # Same size as the original scan.
    replacement.replace(path)
    if change == "priority":
        qb.members[0]["priority"] = 6
    elif change == "none":
        assert lib.cleanup._step() == 0
    assert not qb.commands
    lib.clock.advance(60)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert path.read_bytes() == b"mine" and not qb.commands


def test_cleanup_rechecks_selection_after_slow_manifest_without_holding_media_locks(
    setup, monkeypatch
):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    entered, resume = threading.Event(), threading.Event()

    def files(_):
        entered.set()
        assert resume.wait(10)
        return qb.members

    monkeypatch.setattr(qb, "files", files)
    with ThreadPoolExecutor() as pool:
        task = pool.submit(lib.cleanup._step)
        try:
            assert entered.wait(5)
            assert lib.work.acquire(blocking=False)
            try:
                assert lib.guard.acquire(blocking=False)
                try:
                    with lib.store.tx() as run:
                        run("UPDATE collections SET targets='[]' WHERE id=?", (cid,))
                finally:
                    lib.guard.release()
            finally:
                lib.work.release()
        finally:
            resume.set()
        task.result(timeout=5)
    assert not qb.commands and (root / "Show S01E01.mkv").exists()


def test_cleanup_resumes_interrupted_unlinks_without_reissuing_delete(setup, monkeypatch):
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    assert refresh(cid, cleanup=False)["complete"]
    unlink = retirement._unlink_recorded
    removed = []

    def interrupted(base, path, expected):
        if removed:
            raise OSError("interrupted")
        unlink(base, path, expected)
        removed.append(path)

    with monkeypatch.context() as patch:
        patch.setattr(retirement, "_unlink_recorded", interrupted)
        assert lib.cleanup._step() == 0
    assert removed and not removed[0].exists() and qb.commands == ["delete"]
    lib.close()
    lib.clock.advance(60)
    restarted = Library(lib.folder, "live", clock=lib.clock)
    try:
        assert restarted.cleanup._step() == 0
        assert service.list_transfers(lib.folder, restarted.config(), cid)[0]["status"] == "retired"
        assert [p.name for p in root.rglob("*") if p.is_file()] == ["keep.txt"]
        assert qb.commands == ["delete"]
    finally:
        restarted.close()


@pytest.mark.parametrize("retention", ["retire_on_publish", "keep_seeding"])
def test_only_a_seeding_download_shares_its_files_with_the_library(setup, tmp_path, retention):
    """做种的任务用硬链接，不另占空间；不做种的入库后就是独立文件，下载目录不留东西。"""
    lib, root, qb, add, refresh = setup
    (root / "keep.txt").unlink()
    cid, tid = add()
    with db(lib.folder, "live") as conn:
        conn.execute("UPDATE transfers SET retention_mode=? WHERE id=?", (retention, tid))
    assert refresh(cid, cleanup=False)["complete"]
    seeding = retention == "keep_seeding"
    published = [p for p in (tmp_path / "tv").rglob("*") if p.suffix in {".mkv", ".srt"}]
    assert len(published) == 3 and {p.stat().st_nlink for p in published} == {1 + seeding}
    assert refresh(cid)["source_cleanup"]["status"] == ("seeding" if seeding else "completed")
    assert root.exists() == bool(qb.jobs) == seeding
    assert all(p.stat().st_nlink == 1 + seeding for p in published)


def test_files_the_library_did_not_take_stay_behind_alone(setup):
    """说不准能不能丢的文件单独留下，其余照常清理；移除任务后重试也认得同一份清单。"""
    import zipfile

    lib, root, qb, add, refresh = setup
    with zipfile.ZipFile(root / "OP.zip", "w") as archive:
        archive.writestr("OP/01 Opening.flac", b"music")
        archive.writestr("game/data.pak", b"unknown")
    (root / "Extras").mkdir()
    (root / "Extras" / "project.xyz").write_bytes(b"unknown")
    for name in ("OP.zip", "Extras/project.xyz"):
        qb.members.append({"name": "Show/" + name, "size": (root / name).stat().st_size,
                           "priority": 1, "index": len(qb.members), "progress": 1})
    cid, tid = add()
    qb.ack = False
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    assert (root / "Show S01E01.mkv").exists()
    qb.ack = True
    lib.clock.advance(60)
    cleanup = refresh(cid)["source_cleanup"]
    assert (cleanup["status"], cleanup["files"]) == ("completed", 4), cleanup
    assert "OP.zip 等 2 个文件没有入库" in cleanup["message"]
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()) == [
        "Extras/project.xyz", "OP.zip", "keep.txt",
    ]
    assert service.list_transfers(lib.folder, lib.config(), cid)[0]["status"] == "retired"
    assert any("OP.zip" in r["detail"] for r in lib.store.all(
        "SELECT detail FROM audit WHERE action='source_cleanup' AND collection_id=?", (cid,)))


@pytest.mark.parametrize("shared", [False, True])
def test_single_file_torrent_takes_its_own_folder_along(setup, shared):
    """只有一个文件的种子，下载器给出的内容路径是文件本身；种子自带的外层文件夹也要清掉。"""
    _lib, pack, qb, add, refresh = setup
    base, own = pack.parent, pack.parent / "category" / "[Group] Show"
    clip = own / "BD" / "Show S01E01.mkv"
    clip.parent.mkdir(parents=True)
    shutil.copyfile(SAMPLE, clip)
    (clip.parent / "@eaDir").mkdir()
    (clip.parent / "@eaDir" / "thumb.jpg").write_bytes(b"thumbnail")
    if shared:
        (own / "mine.txt").write_text("user file")
    cid, _ = add()
    qb.jobs[0].update(save_path=str(base / "category"), content_path=str(clip))
    qb.members = [{**qb.members[0], "name": "[Group] Show/BD/" + clip.name}]
    result = refresh(cid)
    assert result["source_cleanup"]["status"] == "completed", result
    # 保存目录是大家共用的，空了也不删；文件夹里有别的文件时只删自己的那一层。
    assert (base / "category").is_dir() and not clip.parent.exists()
    assert own.exists() == shared and (pack / "Show S01E01.mkv").exists()


def test_single_file_torrent_removes_only_that_file(setup):
    _lib, pack, qb, add, refresh = setup
    cid, _ = add()
    clip = pack / "Show S01E01.mkv"
    qb.jobs[0].update(save_path=str(pack), content_path=str(clip))
    qb.members = [{**qb.members[0], "name": clip.name}]
    result = refresh(cid)
    assert result["source_cleanup"]["status"] == "completed", result
    assert result["source_cleanup"]["files"] == 1
    assert not clip.exists() and (pack / "keep.txt").exists()
    assert (pack / "Show S01E01.chs.srt").exists()


def test_cleaned_downloads_are_counted_while_another_one_still_waits(setup):
    lib, _pack, _qb, add, refresh = setup
    cid, tid = add()
    done = refresh(cid)["source_cleanup"]
    assert done["status"] == "completed" and "cleaned" not in done
    with service.db(lib.folder, "live") as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(transfers)")]
        old = dict(conn.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone())
        late = {**old, "id": "late", "status": "metadata", "hashes": '["' + "ee" * 20 + '"]', "tag": "late"}
        conn.execute(
            f"INSERT INTO transfers({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
            [late[name] for name in columns],
        )
        conn.execute(
            "INSERT INTO links(collection,transfer_id,role) VALUES(?,'late','episode')", (cid,)
        )
    collection = lib.collection(cid)
    summary = retirement.prepare(lib, lib.config(), collection, [], {}, collection["report"])
    # 整张片单还在等，已经清掉的那一个照实列出来。
    assert (summary["status"], summary["files"], summary["waiting"]) == ("pending", 0, 1)
    assert summary["cleaned"] == {"transfers": 1, "files": done["files"], "bytes": done["bytes"]}


@pytest.mark.parametrize("kind", ["known_sub", "too_large"])
def test_archived_subtitles_need_library_receipts(setup, kind):
    import zipfile

    _lib, pack, qb, add, refresh = setup
    archive = pack / "Chinese subtitles.zip"
    if kind == "too_large":
        with archive.open("wb") as out:
            out.seek(97 * 1024**2)
            out.write(b"x")
    with zipfile.ZipFile(archive, "a") as bundle:
        # Windows 出包时可能以反斜杠分隔目录，仍须对应到实际入库的字幕。
        bundle.writestr(
            r"Sub\Show S01E01.cht.srt",
            "1\n00:00:00,010 --> 00:00:00,320\n繁體字幕測試。\n",
        )
    qb.members.append(
        {
            "name": "Show/" + archive.name,
            "size": archive.stat().st_size,
            "priority": 1,
            "index": len(qb.members),
            "progress": 1,
        }
    )
    cid, _ = add()
    result = refresh(cid)
    if kind == "too_large":
        assert archive.exists() and result["source_cleanup"]["status"] == "protected"
    else:
        assert (
            not archive.exists() and result["source_cleanup"]["status"] == "completed"
        ), result
        assert any(
            "繁體字幕測試" in p.read_text("utf8")
            for p in (pack.parents[1] / "tv").rglob("*.srt")
        )


def corrupt_copy(path):
    st = path.stat()
    path.write_bytes(b"x" * st.st_size)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_same_stamp_output_change_stops_retirement(setup, monkeypatch):
    _, pack, qb, add, refresh = setup
    cid, _ = add()
    send = qb.control

    def command(action, torrent):
        send(action, torrent)
        if action == "delete":
            corrupt_copy(next((pack.parents[1] / "tv").rglob("S01E01*.mkv")))

    monkeypatch.setattr(qb, "control", command)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert (pack / "Show S01E01.mkv").read_bytes() == SAMPLE.read_bytes()


def large_video(root, qb):
    video = root / "Show S01E01.mkv"
    video.write_bytes(SAMPLE.read_bytes() + b" " * 65536)
    qb.members[0]["size"] = video.stat().st_size
    return video


def edit_middle(path):
    st = path.stat()
    with path.open("r+b") as out:
        out.seek(8192)
        out.write(b"edit")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_unsampled_output_change_after_download_removal_stops_cleanup(setup, monkeypatch):
    _, root, qb, add, refresh = setup
    video = large_video(root, qb)
    cid, _ = add()
    send = qb.control

    def command(action, torrent):
        send(action, torrent)
        if action == "delete":
            edit_middle(next((root.parents[1] / "tv").rglob("S01E01*.mkv")))

    monkeypatch.setattr(qb, "control", command)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert video.is_file() and qb.commands == ["delete"]


def test_output_disappears_while_downloader_acknowledges_removal(setup, monkeypatch):
    lib, pack, qb, add, refresh = setup
    cid, _ = add()
    send = qb.control

    def command(action, torrent):
        send(action, torrent)
        if action == "delete":
            next((pack.parents[1] / "tv").rglob("S01E01*.mkv")).unlink()

    monkeypatch.setattr(qb, "control", command)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert (pack / "Show S01E01.mkv").is_file()
    assert lib.control_download(cid, "pause")["state"] == "paused"


def clutter(root):
    """What keeps a cleaned folder around: NAS index data, OS files and an empty folder."""
    thumbs = root / "SPs/@eaDir/NCOP.mkv"
    thumbs.mkdir(parents=True)
    (thumbs / "SYNOVIDEO_VIDEO_SCREENSHOT.jpg").write_bytes(b"thumbnail")
    (root / "Scans/Thumbs.db").write_bytes(b"cache")
    (root / "Scans/._scan.jpg").write_bytes(b"resource fork")
    (root / "CDs/Disc 1").mkdir(parents=True)
