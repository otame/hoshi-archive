"""Removing download sources on request, for one or several orders."""

import io
import shutil
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import fonts, manual_cleanup, retirement
from backend.media.core import MediaError
from backend.transfers import service
from tests.test_bd_cleanup import SAMPLE, clutter, corrupt_copy, edit_middle, large_video, setup  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration


@pytest.fixture
def cleaning(setup, monkeypatch):  # noqa: F811
    _lib, _root, qb, _add, _refresh = setup
    monkeypatch.setattr(manual_cleanup, "QBittorrent", lambda cfg: qb)
    monkeypatch.setattr(manual_cleanup.time, "sleep", lambda seconds: None)
    return setup


def member(qb, root, name, data=b"x"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, Path):
        shutil.copyfile(data, path)
    else:
        path.write_bytes(data)
    qb.members.append(
        {
            "name": "Show/" + name,
            "size": path.stat().st_size,
            "priority": 1,
            "index": len(qb.members),
            "progress": 1,
        }
    )
    return path


def cleanup_log(lib, cid):
    return [
        r["detail"]
        for r in lib.store.all(
            "SELECT detail FROM audit WHERE collection_id=? AND action IN ('cleanup','source_cleanup') ORDER BY seq",
            (cid,),
        )
    ]


def files_in(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def test_protected_download_is_removed_on_confirmation_even_while_paused(cleaning, tmp_path):
    lib, root, qb, add, refresh = cleaning
    member(qb, root, "Mystery.mka", b"unmatched")
    member(qb, root, "Menu/menu.png", b"menu picture")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("Subs/01.ass.bak", b"left over")
    member(qb, root, "Subs.zip", packed.getvalue())
    cid, _ = add()
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert not qb.commands and (root / "Show S01E01.mkv").exists()

    lib.control_download(cid, "pause")
    (tmp_path / "elsewhere.mkv").hardlink_to(root / "Show S01E01.mkv")
    preview = manual_cleanup.preview(lib, [cid])
    item = preview["items"][0]
    assert preview["files"] == item["files"] == 7 and item["ready"] == 1
    # 自动清理拦下的每个文件都逐项列出，只有一份的写明；字幕包、图片也不漏。
    listed = {p["name"]: (p["bytes"], p["only"]) for p in item["protected"]}
    assert {"Mystery.mka", "Menu/menu.png", "Subs.zip"} <= listed.keys()
    assert listed["Subs.zip"] == (len(packed.getvalue()), True)
    assert not any(name.endswith(".mkv") for name in listed)
    picture = next(p["id"] for p in item["protected"] if p["name"] == "Menu/menu.png")
    assert item["unlinked_count"] == 0 and not item["skipped"]
    assert not qb.commands and (root / "Mystery.mka").exists()

    assert item["published"] == {"done": 1, "total": 1} and item["seeding"] == 0  # 已经暂停
    # 另有硬链接的文件：删掉下载的那一份，磁盘空间不会变。
    linked = sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and p.stat().st_nlink > 1)
    assert linked and preview["free_bytes"] == preview["bytes"] - linked

    with pytest.raises(HTTPException) as gone:
        manual_cleanup.run(lib, [cid], preview["token"], ["不存在"])
    assert gone.value.status_code == 409 and not qb.commands
    result = manual_cleanup.run(lib, [cid], preview["token"], [picture])
    spared = len(b"menu picture")
    assert result["files"] == 6 and result["bytes"] == preview["bytes"] - spared
    assert result["free_bytes"] == preview["free_bytes"] - spared
    # 响应丢失后重复提交，得到当时的结果，不再动下载器。
    assert manual_cleanup.run(lib, [cid], preview["token"]) == {**result, "repeated": True}
    assert qb.commands == ["delete"] and not qb.jobs
    assert files_in(root) == ["Menu/menu.png", "keep.txt"]
    assert not (root / "SPs").exists() and not (root / "Scans").exists()
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 2

    order = lib.collection(cid)
    assert order["state"] == "paused"
    stored = order["report"]
    assert stored["source_cleanup"]["status"] == "completed"
    assert stored["source_cleanup"]["files"] == 6
    assert stored["transfers"][0]["status"] == "retired"
    # The worker reaches the same state and does not log the cleanup a second time.
    lib.control_download(cid, "resume")
    report = refresh(cid)
    assert report["complete"] and report["source_cleanup"] == stored["source_cleanup"]
    assert report["transfers"][0]["status"] == "retired"
    log = cleanup_log(lib, cid)
    assert len(log) == 1 and log[0].startswith("已手动清理 6 个下载源文件")

    again = manual_cleanup.preview(lib, [cid])
    assert again["files"] == 0 and again["items"][0]["clean"] == 1
    with pytest.raises(HTTPException) as error:
        manual_cleanup.run(lib, [cid], again["token"])
    assert error.value.status_code == 409


def test_unpublished_videos_are_named_and_a_changed_file_needs_a_new_preview(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add(preview=True)
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    qb.jobs[0]["state"] = "stalledUP"
    preview = manual_cleanup.preview(lib, [cid])
    item = preview["items"][0]
    assert item["unlinked_count"] == 2
    assert sorted(item["unlinked"]) == ["NCOP.mkv", "Show S01E01.mkv"]
    assert item["seeding"] == 1
    # 还没入库的正片只有这一份，排在最前。
    first = item["protected"][0]
    assert first["name"] == "Show S01E01.mkv" and first["only"] and "像是正片" in first["reason"]
    videos = [p for p in item["protected"] if p["name"].endswith(".mkv")]
    assert {(p["name"], p["bytes"]) for p in videos} == {
        (name, (root / name).stat().st_size) for name in ("SPs/NCOP.mkv", "Show S01E01.mkv")
    }

    (root / "Scans/scan.jpg").write_bytes(b"a different scan")
    with pytest.raises(HTTPException) as error:
        manual_cleanup.run(lib, [cid], preview["token"])
    assert error.value.status_code == 409
    assert not qb.commands and (root / "Show S01E01.mkv").exists()


def test_shared_download_needs_every_order_selected(cleaning, tmp_path):
    lib, root, qb, add, _refresh = cleaning
    member(qb, root, "Fonts/Example.ttf", b"font sample")
    one, tid = add(preview=True)
    two, again = add(6, preview=True)
    assert tid == again

    alone = manual_cleanup.preview(lib, [one])
    assert alone["files"] == 0
    assert "《Show》也在使用这个下载" in alone["items"][0]["skipped"][0]["reason"]
    with pytest.raises(HTTPException):
        manual_cleanup.run(lib, [one], alone["token"])
    assert not qb.commands and not list((tmp_path / "fonts").rglob("*.ttf"))

    both = manual_cleanup.preview(lib, [one, two])
    assert both["transfers"] == 1 and both["files"] == 5
    assert [i["ready"] for i in both["items"]] == [1, 1]
    assert [i["fonts"] for i in both["items"]] == [1, 1]
    result = manual_cleanup.run(lib, [one, two], both["token"])
    assert result["files"] == 5 and qb.commands == ["delete"]
    assert [p.read_bytes() for p in (tmp_path / "fonts").rglob("*.ttf")] == [b"font sample"]
    assert files_in(root) == ["keep.txt"]
    for cid in (one, two):
        assert cleanup_log(lib, cid)
        [transfer] = service.list_transfers(lib.folder, lib.config(), cid)
        assert transfer["status"] == "retired"


@pytest.mark.parametrize(
    "case, reason",
    [
        ("downloading", "下载尚未完成"),
        ("checking", "正在校验"),
        ("unowned", "不是由片库添加的"),
        ("missing", "找不到这个任务"),
        ("invalid_member", "种子文件清单含有无效路径，已保留源文件"),
    ],
)
def test_downloads_that_cannot_be_attributed_are_kept(cleaning, case, reason):
    lib, root, qb, add, _refresh = cleaning
    cid, _ = add(preview=True)
    if case == "downloading":
        qb.jobs[0].update(progress=0.5)
    elif case == "checking":
        qb.jobs[0].update(state="checkingUP")
    elif case == "unowned":
        qb.jobs[0].update(tags="external")
    elif case == "invalid_member":
        qb.members[0]["name"] = "Show/../Show/Show S01E01.mkv"
    else:
        qb.jobs.clear()
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["files"] == 0
    assert reason in preview["items"][0]["skipped"][0]["reason"]
    assert (root / "Show S01E01.mkv").exists() and not qb.commands


@pytest.mark.parametrize("change", [{"priority": 0}, {"progress": 0.5}, {"size": 123456}])
def test_unverified_torrent_member_is_kept(cleaning, change):
    lib, root, qb, add, _ = cleaning
    cid, _ = add(preview=True)
    path = root / "keep.txt"
    qb.members.append({"name": "Show/keep.txt", "priority": 1, "progress": 1,
                       "size": path.stat().st_size, "index": 4, **change})
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["files"] == 4
    [item] = preview["items"]
    assert item["kept"] == 1
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["files"] == 4 and result["items"][0]["kept"][0]["name"].endswith("keep.txt")
    assert path.read_text() == "user file"


def test_lost_downloader_reply_is_finished_by_the_next_request(cleaning):
    lib, root, qb, add, _refresh = cleaning
    cid, tid = add(preview=True)
    preview = manual_cleanup.preview(lib, [cid])
    qb.lost = True
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["failed"] == 1 and result["files"] == 0
    assert not qb.jobs and (root / "Show S01E01.mkv").exists()
    assert "未能清理" in cleanup_log(lib, cid)[0]

    qb.lost = False
    retry = manual_cleanup.preview(lib, [cid])
    assert retry["files"] == 4 and not retry["items"][0]["skipped"]
    result = manual_cleanup.run(lib, [cid], retry["token"])
    assert result["files"] == 4 and qb.commands == ["delete"]
    assert files_in(root) == ["keep.txt"]
    transfer = service.list_transfers(lib.folder, lib.config(), cid)[0]
    assert transfer["status"] == "retired"


def test_other_torrent_takes_over_directory_during_delete(cleaning, monkeypatch):
    lib, root, qb, add, _ = cleaning
    cid, _ = add(preview=True)
    preview = manual_cleanup.preview(lib, [cid])
    control = qb.control

    def takeover(action, ident):
        control(action, ident)
        qb.jobs.append({"hash": "bb" * 20, "content_path": str(root / "Scans")})

    monkeypatch.setattr(qb, "control", takeover)
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["failed"] == 1 and result["files"] == 0
    assert (root / "Scans/scan.jpg").read_bytes() == b"scan"
    assert manual_cleanup.preview(lib, [cid])["files"] == 0


def test_external_task_with_same_hash_blocks_cleanup_recovery(cleaning):
    lib, root, qb, add, _ = cleaning
    cid, _ = add(preview=True)
    external = {**qb.jobs[0], "tags": "external"}
    qb.lost = True
    preview = manual_cleanup.preview(lib, [cid])
    assert manual_cleanup.run(lib, [cid], preview["token"])["failed"] == 1
    qb.jobs.append(external)
    retry = manual_cleanup.preview(lib, [cid])
    assert retry["files"] == 0 and "不是由片库添加" in retry["items"][0]["skipped"][0]["reason"]
    assert (root / "Show S01E01.mkv").is_file() and qb.commands == ["delete"]


def test_missing_output_requires_a_new_confirmation_and_offers_keep(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add()
    report = refresh(cid, cleanup=False)
    first = manual_cleanup.preview(lib, [cid])
    assert first["items"][0]["unlinked_count"] == 0
    Path(report["rows"][0]["destination"]).unlink()
    with pytest.raises(HTTPException) as stale:
        manual_cleanup.run(lib, [cid], first["token"])
    assert stale.value.status_code == 409 and not qb.commands
    current = manual_cleanup.preview(lib, [cid])
    item = current["items"][0]
    assert item["published"]["done"] == 0 and item["unlinked"] == ["Show S01E01.mkv"]
    video = next(f for f in item["protected"] if f["name"] == "Show S01E01.mkv")
    assert video["only"]
    manual_cleanup.run(lib, [cid], current["token"], [video["id"]])
    assert (root / "Show S01E01.mkv").is_file()


def test_same_stamp_output_change_invalidates_confirmation(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add()
    report = refresh(cid, cleanup=False)
    before = manual_cleanup.preview(lib, [cid])
    corrupt_copy(Path(report["rows"][0]["destination"]))
    with pytest.raises(HTTPException) as stale:
        manual_cleanup.run(lib, [cid], before["token"])
    assert stale.value.status_code == 409 and not qb.commands
    retry = manual_cleanup.preview(lib, [cid])
    assert retry["items"][0]["unlinked"] == ["Show S01E01.mkv"]
    assert retry["items"][0]["published"]["done"] == 0
    assert (root / "Show S01E01.mkv").read_bytes() == SAMPLE.read_bytes()


def test_manual_cleanup_rechecks_unsampled_content_before_confirming(cleaning):
    lib, root, qb, add, refresh = cleaning
    video = large_video(root, qb)
    cid, _ = add()
    report = refresh(cid, cleanup=False)
    before = manual_cleanup.preview(lib, [cid])
    edit_middle(Path(report["rows"][0]["destination"]))
    with pytest.raises(HTTPException) as stale:
        manual_cleanup.run(lib, [cid], before["token"])
    assert stale.value.status_code == 409 and not qb.commands
    assert video.is_file()


def test_output_disappears_during_remote_removal(cleaning, monkeypatch):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add()
    report = refresh(cid, cleanup=False)
    preview = manual_cleanup.preview(lib, [cid])
    control = qb.control

    def remove(action, ident):
        control(action, ident)
        Path(report["rows"][0]["destination"]).unlink()

    monkeypatch.setattr(qb, "control", remove)
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["failed"] == 1 and (root / "Show S01E01.mkv").is_file()


def test_local_write_failure_can_retry_without_removing_task_again(cleaning, monkeypatch):
    lib, root, qb, add, _ = cleaning
    cid, _ = add(preview=True)
    preview = manual_cleanup.preview(lib, [cid])
    unlink = manual_cleanup._unlink_recorded

    def denied(base, path, sig):
        if path.suffix == ".mkv":
            raise PermissionError(13, "read only")
        unlink(base, path, sig)

    with monkeypatch.context() as patch:
        patch.setattr(manual_cleanup, "_unlink_recorded", denied)
        result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["failed"] == 1 and result["files"] == 2 and result["transfers"] == 0
    assert result["items"][0]["errors"] and len(result["items"][0]["kept"]) == 2
    retry = manual_cleanup.preview(lib, [cid])
    assert retry["files"] == 2 and not retry["items"][0]["clean"]
    assert manual_cleanup.run(lib, [cid], retry["token"])["files"] == 2
    assert qb.commands == ["delete"] and files_in(root) == ["keep.txt"]


def test_stopped_automatic_cleanup_is_finished_on_confirmation(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add()
    qb.lost = True
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    qb.lost = False
    scan = root / "Scans/scan.jpg"
    # 磁力还没有元数据，但会存进这个下载的目录。
    qb.jobs.append({"hash": "bb" * 20, "state": "metaDL", "content_path": "",
                    "save_path": str(scan.parent)})
    lib.clock.advance(60)
    assert "人工核对" in refresh(cid)["source_cleanup"]["message"]

    blocked = manual_cleanup.preview(lib, [cid])
    assert blocked["files"] == 0
    assert "另一下载任务" in blocked["items"][0]["skipped"][0]["reason"]
    qb.jobs.clear()
    scan.write_bytes(b"my photo")
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["files"] == 3 and preview["items"][0]["kept"] == 1
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["files"] == 3 and qb.commands == ["delete"]
    assert files_in(root) == ["Scans/scan.jpg", "keep.txt"]
    report = refresh(cid)
    assert report["transfers"][0]["status"] == "retired" and report["complete"]


def test_stopped_cleanup_does_not_claim_unselected_files_from_legacy_receipt(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, tid = add()
    qb.lost = True
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    qb.lost = False
    foreign = root / "keep.txt"
    _, journal = manual_cleanup._receipt(lib.folder, "source-cleanup", tid)
    journal["leftovers"] = [str(foreign)]
    journal["records"][str(foreign)] = manual_cleanup.stamp(foreign)
    manual_cleanup._receipt(lib.folder, "source-cleanup", tid, journal)
    assert retirement.protect_remaining(lib, tid)
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["files"] == 4 and preview["items"][0]["kept"] == 1
    assert manual_cleanup.run(lib, [cid], preview["token"])["files"] == 4
    assert files_in(root) == ["keep.txt"]


def test_pending_manual_cleanup_without_original_mapping_keeps_sources(cleaning):
    lib, root, qb, add, _ = cleaning
    cid, tid = add(preview=True)
    qb.lost = True
    preview = manual_cleanup.preview(lib, [cid])
    assert manual_cleanup.run(lib, [cid], preview["token"])["failed"] == 1
    _, journal = manual_cleanup._receipt(lib.folder, manual_cleanup.JOURNAL, tid)
    journal.pop("content", None)
    manual_cleanup._receipt(lib.folder, manual_cleanup.JOURNAL, tid, journal)
    retry = manual_cleanup.preview(lib, [cid])
    assert retry["files"] == 0 and "缺少下载目录映射" in retry["items"][0]["skipped"][0]["reason"]
    assert (root / "Show S01E01.mkv").is_file()


def test_uncollected_fonts_survive_manual_cleanup(cleaning, tmp_path, monkeypatch):
    lib, root, qb, add, _refresh = cleaning
    member(qb, root, "Fonts/Example.ttf", b"font sample")
    cid, _ = add(preview=True)

    def missing(config):
        raise MediaError("FONT_ROOT", "请在“设置 → 目录与入库”填写字体目录")

    monkeypatch.setattr(fonts, "font_root", missing)
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["items"][0]["fonts"] == 1 and preview["files"] == 4
    assert [(p["name"], p["status"]) for p in preview["items"][0]["font_packages"]] == [
        ("Fonts/Example.ttf", "failed")
    ]
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert not list((tmp_path / "fonts").rglob("*.ttf")) and result["files"] == 4
    assert files_in(root) == ["Fonts/Example.ttf", "keep.txt"]
    kept = result["items"][0]["kept"]
    assert kept[0]["name"] == "Example.ttf" and "字体未能收集" in kept[0]["reason"]
    transfer = service.list_transfers(lib.folder, lib.config(), cid)[0]
    assert transfer["status"] == "retired"


@pytest.mark.parametrize("own_files", [False, True])
def test_cleanup_leaves_no_empty_folders(cleaning, own_files):
    lib, root, qb, add, _refresh = cleaning
    member(qb, root, "CDs/[260101] OP/01.flac", b"flac")
    clutter(root)
    (root / "keep.txt").unlink()
    if own_files:
        (root / "SPs/notes.txt").write_text("my notes")
    cid, _ = add(preview=True)
    preview = manual_cleanup.preview(lib, [cid])
    manual_cleanup.run(lib, [cid], preview["token"])
    if own_files:
        # A folder with one of the user's own files stays, with only that file in it.
        assert files_in(root) == ["SPs/notes.txt"]
        assert sorted(p.name for p in root.rglob("*") if p.is_dir()) == ["SPs"]
    else:
        assert not root.exists() and root.parent.is_dir()


def test_demo_orders_can_be_cleaned_through_the_api(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        order = api.post(
            "/api/collections",
            json={
                "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
                "keys": ["movie"],
                "policy": {"preview": True},
            },
        ).json()
        cid = order["id"]
        found = api.post(f"/api/collections/{cid}/searches", json={"sources": ["nyaa"]})
        release = next(i for i in found.json()["items"] if i["type"] == "bdrip")
        assert api.post(
            f"/api/collections/{cid}/transfers", json={"release_id": release["id"]}
        ).is_success
        library.downloads.step()
        downloads = library.folder / "downloads"
        assert files_in(downloads)

        assert api.post("/api/source-cleanup/preview", json={"ids": []}).status_code == 422
        preview = api.post("/api/source-cleanup/preview", json={"ids": [cid]}).json()
        assert preview["files"] == len(files_in(downloads)) > 0
        stale = api.post("/api/source-cleanup", json={"ids": [cid], "token": "stale"})
        assert stale.status_code == 409
        done = api.post(
            "/api/source-cleanup", json={"ids": [cid], "token": preview["token"]}
        ).json()
        assert done["files"] == preview["files"] and not files_in(downloads)
        transfer = service.list_transfers(library.folder, library.config(), cid)[0]
        assert transfer["status"] == "retired"
        # A retired demo download is not written again.
        library.downloads.step()
        assert not files_in(downloads)


def test_only_finished_downloads_count_as_cleanable():
    from backend.transfers import controls

    def summary(*rows):
        return controls.summary(
            [{"status": s, "completed": c, "total": t} for s, c, t in rows]
        )

    assert summary(("downloading", 40, 100), ("metadata", None, None))["finished"] == 0
    assert summary(("downloading", 40, 100), ("ready", 100, 100))["finished"] == 1
    # A paused download keeps its byte counts; a finished one stays cleanable.
    assert summary(("paused_remote", 100, 100), ("paused_remote", 60, 100))["finished"] == 1
    assert summary(("retiring", 100, 100), ("retired", 100, 100))["finished"] == 0
    assert summary(("retired", 100, 100))["finished"] == 0
    active = summary(("retired", 1000, 1000), ("downloading", 400, 1000))
    assert active["count"] == 1 and active["finished"] == 0
    assert active["completed_bytes"] == 400
    assert active["fraction"] == pytest.approx(0.4)
