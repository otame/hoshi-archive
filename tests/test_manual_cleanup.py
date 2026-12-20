"""Removing download sources on request, for one or several orders."""

import shutil
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import fonts, manual_cleanup
from backend.media.core import MediaError
from backend.transfers import service
from tests.test_bd_cleanup import SAMPLE, clutter, setup  # noqa: F401  (fixture)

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


def test_protected_download_is_removed_after_the_user_confirms(cleaning, tmp_path):
    lib, root, qb, add, refresh = cleaning
    member(qb, root, "Mystery.mka", b"unmatched")
    cid, tid = add()
    assert refresh(cid)["source_cleanup"]["status"] == "protected"

    preview = manual_cleanup.preview(lib, [cid])
    item = preview["items"][0]
    assert preview["files"] == item["files"] == 5 and item["ready"] == 1
    assert item["unlinked_count"] == 0 and not item["skipped"]
    assert not qb.commands and (root / "Mystery.mka").exists()

    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["files"] == 5 and result["bytes"] == preview["bytes"]
    assert qb.commands == ["delete"] and not qb.jobs
    assert files_in(root) == ["keep.txt"]
    assert not (root / "SPs").exists() and not (root / "Scans").exists()
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 2

    stored = lib.collection(cid)["report"]
    assert stored["source_cleanup"]["status"] == "completed"
    assert stored["source_cleanup"]["files"] == 5
    assert stored["transfers"][0]["status"] == "retired"
    # The worker reaches the same state and does not log the cleanup a second time.
    report = refresh(cid)
    assert report["complete"] and report["source_cleanup"] == stored["source_cleanup"]
    assert report["transfers"][0]["status"] == "retired"
    log = cleanup_log(lib, cid)
    assert len(log) == 1 and log[0].startswith("已手动清理 5 个下载源文件")

    again = manual_cleanup.preview(lib, [cid])
    assert again["files"] == 0 and again["items"][0]["clean"] == 1
    with pytest.raises(HTTPException) as error:
        manual_cleanup.run(lib, [cid], again["token"])
    assert error.value.status_code == 409


def test_unpublished_videos_are_named_and_a_changed_file_needs_a_new_preview(cleaning):
    lib, root, qb, add, refresh = cleaning
    cid, _ = add(preview=True)
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    preview = manual_cleanup.preview(lib, [cid])
    item = preview["items"][0]
    assert item["unlinked_count"] == 2
    assert sorted(item["unlinked"]) == ["NCOP.mkv", "Show S01E01.mkv"]

    (root / "Scans/scan.jpg").write_bytes(b"a different scan")
    with pytest.raises(HTTPException) as error:
        manual_cleanup.run(lib, [cid], preview["token"])
    assert error.value.status_code == 409
    assert not qb.commands and (root / "Show S01E01.mkv").exists()


def test_shared_download_needs_every_order_selected(cleaning):
    lib, root, qb, add, _refresh = cleaning
    one, tid = add(preview=True)
    two, again = add(6, preview=True)
    assert tid == again

    alone = manual_cleanup.preview(lib, [one])
    assert alone["files"] == 0
    assert "《Show》也在使用这个下载" in alone["items"][0]["skipped"][0]["reason"]
    with pytest.raises(HTTPException):
        manual_cleanup.run(lib, [one], alone["token"])
    assert not qb.commands

    both = manual_cleanup.preview(lib, [one, two])
    assert both["transfers"] == 1 and both["files"] == 4
    assert [i["ready"] for i in both["items"]] == [1, 1]
    result = manual_cleanup.run(lib, [one, two], both["token"])
    assert result["files"] == 4 and qb.commands == ["delete"]
    assert files_in(root) == ["keep.txt"]
    assert all(cleanup_log(lib, cid) for cid in (one, two))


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


@pytest.mark.parametrize("collectable", [True, False])
def test_fonts_are_collected_before_their_download_is_removed(
    cleaning, tmp_path, monkeypatch, collectable
):
    lib, root, qb, add, _refresh = cleaning
    member(qb, root, "Fonts/Example.ttf", b"font sample")
    cid, _ = add(preview=True)
    if not collectable:

        def missing(config):
            raise MediaError("FONT_ROOT", "请在“设置 → 目录与入库”填写字体目录")

        monkeypatch.setattr(fonts, "font_root", missing)
    preview = manual_cleanup.preview(lib, [cid])
    assert preview["items"][0]["fonts"] == 1
    result = manual_cleanup.run(lib, [cid], preview["token"])
    collected = [p.read_bytes() for p in (tmp_path / "fonts").rglob("*.ttf")]
    if collectable:
        assert collected == [b"font sample"]
        assert result["files"] == 5 and files_in(root) == ["keep.txt"]
    else:
        assert not collected and result["files"] == 4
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


def test_paused_order_report_is_updated_without_the_worker(cleaning):
    lib, root, qb, add, refresh = cleaning
    member(qb, root, "Mystery.mka", b"unmatched")
    cid, _ = add()
    refresh(cid)
    lib.control_download(cid, "pause")
    preview = manual_cleanup.preview(lib, [cid])
    manual_cleanup.run(lib, [cid], preview["token"])
    c = lib.collection(cid)
    assert c["state"] == "paused"
    assert c["report"]["source_cleanup"]["status"] == "completed"
    assert files_in(root) == ["keep.txt"]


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
        service.poll_assets(library.folder, library.config(), library.collection(cid))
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
        service.poll_assets(library.folder, library.config(), library.collection(cid))
        assert not files_in(downloads)


def test_only_finished_downloads_count_as_cleanable():
    from backend.transfers import controls

    def finished(*rows):
        return controls.summary(
            [{"status": s, "completed": c, "total": t} for s, c, t in rows]
        )["finished"]

    assert finished(("downloading", 40, 100), ("metadata", None, None)) == 0
    assert finished(("downloading", 40, 100), ("ready", 100, 100)) == 1
    # A paused download keeps its byte counts; a finished one stays cleanable.
    assert finished(("paused_remote", 100, 100), ("paused_remote", 60, 100)) == 1
    assert finished(("retiring", 100, 100), ("retired", 100, 100)) == 0
    assert finished(("retired", 100, 100)) == 0
