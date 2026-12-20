"""Source retirement through the real worker, with a deterministic qBittorrent endpoint."""

import shutil
from pathlib import Path

import pytest

from backend.library import Library
from backend.media import retirement
from backend.transfers import controls, service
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
    lib = Library(tmp_path / "state", "live")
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

    def refresh(cid):
        with lib.store.tx() as run:
            run("UPDATE collections SET lease='test' WHERE id=?", (cid,))
        lib.refresh(cid, "test")
        return lib.collection(cid)["report"]

    yield lib, root, qb, add, refresh
    lib.close()


def test_worker_retires_only_owned_manifest_and_preserves_library_on_restart(
    setup, tmp_path
):
    _lib, root, qb, add, refresh = setup
    cid, tid = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    assert report["source_cleanup"]["files"] == 4
    assert qb.commands == ["delete"]
    assert [f.name for f in root.rglob("*") if f.is_file()] == ["keep.txt"]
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
    two, again = add(6)
    assert tid == again
    assert refresh(one)["source_cleanup"]["status"] == "pending"
    assert (root / "Show S01E01.mkv").is_file() and not qb.commands
    assert refresh(two)["source_cleanup"]["status"] == "completed"
    assert refresh(one)["source_cleanup"]["status"] == "completed"
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 4


@pytest.mark.parametrize("case", ["unowned", "overlap", "unpublished-audio"])
def test_protects_sources_if_ownership_or_publication_is_unverified(setup, case):
    _lib, root, qb, add, refresh = setup
    cid, _tid = add()
    if case == "unowned":
        qb.jobs[0].update(tags="external", private=False)
    elif case == "overlap":
        qb.jobs.append(
            {**qb.jobs[0], "hash": "bb" * 20, "content_path": str(root / "Scans")}
        )
    else:
        p = root / "Mystery.mka"
        p.write_bytes(b"unmatched")
        qb.members.append(
            {
                "name": "Show/Mystery.mka",
                "size": 9,
                "index": 4,
                "priority": 1,
                "progress": 1,
            }
        )
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert not qb.commands and (root / "Show S01E01.mkv").exists()


def test_lost_ack_restamps_everything_and_preserves_a_replaced_source(setup):
    _lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.lost = True
    assert refresh(cid)["source_cleanup"]["status"] == "pending"
    assert not qb.jobs and (root / "Show S01E01.mkv").exists()
    p = root / "Scans/scan.jpg"
    p.write_bytes(b"my photo")
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "protected", report
    assert (
        p.read_bytes() == b"my photo"
        and (root / "Show S01E01.mkv").exists()
        and qb.commands == ["delete"]
    )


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
    _lib, root, qb, add, refresh = setup
    cid, _ = add()
    qb.ack = False
    first = refresh(cid)
    assert first["source_cleanup"]["status"] == "pending"
    assert (root / "Scans/scan.jpg").exists()
    Path(first["rows"][0]["destination"]).unlink()
    qb.ack = True
    second = refresh(cid)
    assert second["source_cleanup"]["status"] != "completed"
    assert qb.jobs and (root / "Show S01E01.mkv").exists()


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


@pytest.mark.parametrize("kind", ["fonts", "known_sub", "too_large"])
def test_archived_subtitles_need_library_receipts_but_fonts_can_be_removed(setup, kind):
    import zipfile

    _lib, pack, qb, add, refresh = setup
    archive = pack / ("[Fonts].zip" if kind == "fonts" else "Chinese subtitles.zip")
    if kind == "too_large":
        with archive.open("wb") as out:
            out.seek(97 * 1024**2)
            out.write(b"x")
    with zipfile.ZipFile(archive, "a") as bundle:
        if kind == "fonts":
            bundle.writestr("配套字体.ttf", b"font sample")
        else:
            bundle.writestr(
                "Show S01E01.cht.srt",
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
        if kind == "known_sub":
            assert any(
                "繁體字幕測試" in p.read_text("utf8")
                for p in (pack.parents[1] / "tv").rglob("*.srt")
            )


def test_output_disappears_while_downloader_acknowledges_removal(setup, monkeypatch):
    _lib, pack, qb, add, refresh = setup
    cid, _ = add()
    send = qb.control

    def command(action, torrent):
        send(action, torrent)
        if action == "delete":
            next((pack.parents[1] / "tv").rglob("S01E01*.mkv")).unlink()

    monkeypatch.setattr(qb, "control", command)
    assert refresh(cid)["source_cleanup"]["status"] == "protected"
    assert (pack / "Show S01E01.mkv").is_file()


def clutter(root):
    """What keeps a cleaned folder around: NAS index data, OS files and an empty folder."""
    thumbs = root / "SPs/@eaDir/NCOP.mkv"
    thumbs.mkdir(parents=True)
    (thumbs / "SYNOVIDEO_VIDEO_SCREENSHOT.jpg").write_bytes(b"thumbnail")
    (root / "Scans/Thumbs.db").write_bytes(b"cache")
    (root / "Scans/._scan.jpg").write_bytes(b"resource fork")
    (root / "CDs/Disc 1").mkdir(parents=True)


def test_retirement_leaves_no_empty_folders(setup):
    _lib, root, _qb, add, refresh = setup
    clutter(root)
    (root / "keep.txt").unlink()
    cid, _ = add()
    assert refresh(cid)["source_cleanup"]["status"] == "completed"
    assert not root.exists() and root.parent.is_dir()
