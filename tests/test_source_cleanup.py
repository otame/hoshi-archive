"""下载残留分类、字体归档与清理保护。"""

import shutil
import zipfile
from pathlib import Path

import pytest
from test_bd_cleanup import SAMPLE, clutter, setup  # noqa: F401

from backend.media import (
    core,
    fonts,
    library_roots,
    manual_cleanup,
    retirement,
)
from backend.media.core import MediaError, classify
from backend.transfers import service

pytestmark = pytest.mark.integration


def member(qb, root, name, data=b"synthetic member"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    qb.members.append(
        {
            "name": "Show/" + name,
            "size": len(data),
            "priority": 1,
            "index": len(qb.members),
            "progress": 1,
        }
    )
    return path


UNIDENTIFIED = ["Show S01E01.mks", "SPs/PV.vob", "Extra.bin", "Setup.exe", "SPs/disc.mdf"]
OLDER_CONTAINERS = ["SPs/Interview.wmv", "SPs/PV.mpg", "SPs/CM01.flv", "SPs/Menu.ogm"]
COLLECTIBLES = [
    "Scans/booklet.pdf",
    "CDs/OST Vol.1/01.flac",
    "CDs/OST Vol.1/01.tta",
    "CDs/OST Vol.1/cover.png",
    "readme.txt",
    "CDs/OST Vol.1/01.cue",
]


def test_leftover_members_are_sorted_by_name():
    """The rules behind the cleanups below. Each rule is also run once end to end."""
    for name in UNIDENTIFIED:
        assert classify("Show/" + name, 1) == "auxiliary", name
        assert not retirement.disposable("Show/" + name), name
    # Episode audio outside an album folder is not a collectible.
    assert classify("Show/Show S01E01.tta", 1) == "audio"
    assert not retirement.disposable("Show/Show S01E01.tta")
    for name in OLDER_CONTAINERS:
        assert classify("Show/" + name, 1) == "extra", name
    for name in COLLECTIBLES:
        assert retirement.disposable("Show/" + name), name


@pytest.mark.parametrize("name", ["Show S01E01.mks", "Show S01E01.tta"])
def test_unidentified_members_keep_the_whole_download(setup, name):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, name)
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] != "completed"
    assert path.exists() and (root / "Show S01E01.mkv").exists()
    assert qb.commands == []


def test_extras_are_published_and_collectibles_removed_from_the_same_download(setup, tmp_path):  # noqa: F811
    _, root, qb, add, refresh = setup
    clutter(root)
    (root / "keep.txt").unlink()
    path = member(qb, root, OLDER_CONTAINERS[0])
    scan = member(qb, root, "Scans/booklet.pdf")
    album = member(qb, root, "CDs/OST Vol.1/01.flac")
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    published = list((tmp_path / "tv").rglob("Other/*" + path.suffix))
    assert len(published) == 1 and published[0].read_bytes() == b"synthetic member"
    assert not path.exists() and not scan.exists() and not album.exists()
    assert not root.exists() and root.parent.is_dir()


def test_an_archive_with_uncollected_fonts_still_keeps_the_download(setup):  # noqa: F811
    """只有不明文件的压缩包单独留下（见 test_bd_cleanup），字体还没收齐的不行。"""
    _, root, qb, add, refresh = setup
    path = root / "Bonus.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("game/data.pak", b"unknown")
        archive.writestr("Title.ttf", b"")  # 空字体收集不了。
    qb.members.append(
        {
            "name": "Show/Bonus.zip",
            "size": path.stat().st_size,
            "priority": 1,
            "index": 9,
            "progress": 1,
        }
    )
    cid, _ = add()
    cleanup = refresh(cid)["source_cleanup"]
    assert cleanup["status"] == "protected" and "字体尚未全部收集" in cleanup["message"]
    assert path.exists() and (root / "Show S01E01.mkv").exists() and not qb.commands


def font_dir(lib):
    return Path(lib.config()["font_root"])


def test_fonts_are_collected_once_before_the_source_is_removed(setup):  # noqa: F811
    lib, root, qb, add, refresh = setup
    loose = member(qb, root, "Fonts/方正准圆.ttf", b"font one")
    duplicate = member(qb, root, "Subs/copy.TTF", b"font one")
    other = member(qb, root, "Subs/方正准圆.ttf", b"a different font, same name")
    pack = root / "[Fonts].zip"
    with zipfile.ZipFile(pack, "w") as archive:
        archive.writestr("a/方正准圆.ttf", b"font one")
        archive.writestr("a/华康.otf", b"font three")
        archive.writestr("说明.txt", b"about")
    qb.members.append(
        {
            "name": "Show/[Fonts].zip",
            "size": pack.stat().st_size,
            "priority": 1,
            "index": 20,
            "progress": 1,
        }
    )
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    assert not any(p.exists() for p in (loose, duplicate, other, pack))
    stored = {p.name: p.read_bytes() for p in font_dir(lib).iterdir() if p.suffix}
    assert sorted(stored.values()) == sorted(
        [b"font one", b"a different font, same name", b"font three"]
    )
    assert stored["方正准圆.ttf"] in (b"font one", b"a different font, same name")
    assert "华康.otf" in stored and len(stored) == 3
    assert not list(font_dir(lib).glob(".hoshi-font-*"))
    assert report["fonts"] == {"files": 3, "problems": []}


def test_font_source_survives_loss_of_collected_font_during_unlinks(setup, monkeypatch):  # noqa: F811
    lib, root, qb, add, refresh = setup
    source = member(qb, root, "Fonts/Title.ttf")
    dest = font_dir(lib) / "Title.ttf"
    cid, _ = add()
    unlink = retirement._unlink_recorded

    def lose_output(base, path, signature):
        unlink(base, path, signature)
        if path == root / "Show S01E01.mkv":
            dest.unlink()

    monkeypatch.setattr(retirement, "_unlink_recorded", lose_output)
    report = refresh(cid)
    assert qb.commands == ["delete"] and not (root / "Show S01E01.mkv").exists()
    assert source.is_file()
    assert report["source_cleanup"]["status"] == "protected"


def single_episodes(lib, qb, broken=()):
    """每集一个下载，各带一个同名字体包；整季还缺第 4 集，入库前要预览。"""
    folder = Path(lib.config()["download_root"])
    c = lib.create(
        {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "5", "year": 2026},
        "aired",
        [{"key": f"S01E0{n}", "season": 1, "episode": n} for n in range(1, 5)],
        {"preview": True},
    )
    members, packs = {}, {}
    for n in range(1, 4):
        root, digest = folder / f"Show - 0{n}", f"{n}{n}" * 20
        root.mkdir()
        shutil.copyfile(SAMPLE, root / f"Show S01E0{n}.mkv")
        (root / f"Show S01E0{n}.chs.srt").write_text(
            f"1\n00:00:00,100 --> 00:00:00,400\n第 {n} 集对白。\n", "utf8"
        )
        packs[n] = root / "Show Fonts.zip"
        with zipfile.ZipFile(packs[n], "w") as archive:
            archive.writestr("方正准圆.ttf", b"font one")
            # 空字体收集不了。
            archive.writestr("Title.ttf", b"" if n in broken else b"font 3" if n == 3 else b"font two")
        members[digest] = [
            {"name": f"{root.name}/{p.name}", "size": p.stat().st_size, "priority": 1,
             "index": i, "progress": 1}
            for i, p in enumerate(sorted(root.iterdir()))
        ]
        sent = service.submit(lib.folder, lib.config(), c, {
            "magnet": f"magnet:?xt=urn:btih:{digest}&dn=Show+-+0{n}",
            "role": "episode", "target_keys": [f"S01E0{n}"],
        })
        qb.jobs.append({
            "hash": digest, "tags": "animebd-" + sent["id"], "size": 100, "amount_left": 0,
            "progress": 1, "state": "uploading", "save_path": str(folder), "content_path": str(root),
        })

    def control(command, digest):
        if command == "stop":
            next(j for j in qb.jobs if j["hash"] == digest)["state"] = "stoppedUP"
        elif command == "delete":
            qb.commands.append(digest)
            qb.jobs = [j for j in qb.jobs if j["hash"] != digest]

    qb.files, qb.control = members.__getitem__, control
    return c["id"], packs


def test_font_packs_of_finished_episodes_are_collected_before_the_season_is_complete(setup, monkeypatch):  # noqa: F811
    lib, _, qb, _, refresh = setup
    monkeypatch.setattr(manual_cleanup, "QBittorrent", lambda cfg: qb)
    cid, packs = single_episodes(lib, qb, broken=[2])
    report = refresh(cid)
    # 还没确认入库：字体也不收集。
    assert not font_dir(lib).exists() or not list(font_dir(lib).glob("*.ttf"))
    plan = lib.preview(cid)
    lib.apply(plan["id"], plan["plan_version"])
    report = refresh(cid)
    assert [r["published"] for r in report["rows"]] == [True, True, True, False]
    # 整季没收齐，第 1 集自己的下载照样清理；读不出来的包留着，并说明是哪一个、为什么。
    for _ in range(4):
        report = refresh(cid)
    assert [p.exists() for p in packs.values()] == [False, True, False]
    stored = [b"font 3", b"font one", b"font two"]
    assert sorted(p.read_bytes() for p in font_dir(lib).glob("*.ttf")) == stored
    [kept] = report["fonts"]["packages"]
    assert (kept["relative"], kept["status"]) == ("Show - 02/Show Fonts.zip", "failed")
    assert "字体文件为空" in kept["reason"] and not report["fonts"]["directory"]
    assert report["source_cleanup"]["message"].endswith("Show - 02/Show Fonts.zip")

    # 手动预览、执行和自动清理说的一样：包留下，其余删掉，成品和做种任务照旧。
    preview = manual_cleanup.preview(lib, [cid])
    [shown] = preview["items"][0]["font_packages"]
    assert (shown["status"], shown["reason"]) == ("failed", kept["reason"])
    result = manual_cleanup.run(lib, [cid], preview["token"])
    assert result["files"] == preview["files"] == 2
    assert [p.exists() for p in packs.values()] == [False, True, False]
    assert kept["reason"] in result["items"][0]["kept"][0]["reason"]
    assert all(Path(r["destination"]).is_file() for r in report["rows"] if r["published"])
    assert len(qb.commands) == 3


def test_unreadable_font_archive_is_reported_and_kept(setup):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, "Fonts.7z", b"7z\xbc\xaf'\x1c not really an archive")
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] != "completed"
    assert path.exists() and (root / "Show S01E01.mkv").exists()


def test_seven_zip_fonts_are_extracted(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    source = tmp_path / "downloads" / "Fonts.7z"
    source.parent.mkdir()
    with py7zr.SevenZipFile(source, "w") as archive:
        archive.writestr(b"seven zip font", "字体/思源黑体.otf")
        archive.writestr(b"text", "readme.txt")
    config = {
        "mode": "live",
        "download_root": str(source.parent),
        "font_root": str(tmp_path / "Fonts"),
    }
    asset = {"path": str(source), "relative": "Fonts.7z"}
    first = fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert first["added"] == 1 and not first["problems"], first
    assert (tmp_path / "Fonts/思源黑体.otf").read_bytes() == b"seven zip font"
    again = fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert again["added"] == 0 and again["covered"] == first["covered"]
    # 无字体压缩包首次扫描后写入空负缓存，后续刷新不再重新打开压缩包；已收集的字体包亦不再重开。
    scans = tmp_path / "downloads" / "Scans.zip"
    with zipfile.ZipFile(scans, "w") as archive:
        archive.writestr("booklet/01.jpg", b"jpeg")
    scans_asset = {"path": str(scans), "relative": "Scans.zip"}
    assert fonts.collect(tmp_path / "state", config, {"id": "one"}, [scans_asset])["packages"] == []
    opened = []
    real_zip = fonts.zipfile.ZipFile

    def track_zip(p, *a, **k):
        opened.append(Path(p).name)
        return real_zip(p, *a, **k)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(fonts.zipfile, "ZipFile", track_zip)
        monkeypatch.setattr(
            py7zr, "SevenZipFile", lambda *a, **k: pytest.fail("已收齐字体包不应再次打开")
        )
        cached = fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset, scans_asset])
        assert cached["covered"] == first["covered"] and opened == []
    finally:
        monkeypatch.undo()
    # A font that was deleted from the folder is collected again while its source exists.
    (tmp_path / "Fonts/思源黑体.otf").unlink()
    fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert (tmp_path / "Fonts/思源黑体.otf").is_file()


def test_uncollected_fonts_keep_the_download(setup, monkeypatch):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, "Fonts/font.ttf", b"font")

    def full(config):
        raise MediaError("NO_SPACE", "字体目录所在卷空间不足")

    monkeypatch.setattr(fonts, "font_root", full)
    cid, _ = add()
    report = refresh(cid)
    assert report["fonts"]["problems"] == ["Show/Fonts/font.ttf：字体目录所在卷空间不足"]
    assert report["fonts"]["directory"] == "字体目录所在卷空间不足"
    assert "字体尚未收集" in report["source_cleanup"]["message"]
    assert path.exists() and (root / "Show S01E01.mkv").exists() and not qb.commands


def test_fonts_collect_unmounted_blocks_all_assets_and_dry_run_is_readonly(tmp_path):
    data = tmp_path / "state"
    dl = tmp_path / "dl"
    fr = tmp_path / "fonts"
    dl.mkdir()
    fr.mkdir()
    f1 = dl / "a.ttf"
    f2 = dl / "b.ttf"
    f1.write_bytes(b"font-a")
    f2.write_bytes(b"font-b")
    cfg = {"download_root": str(dl), "font_root": str(fr)}
    col = {"id": "c-unmount"}
    collected = fonts.collect(data, cfg, col, [{"path": str(f1)}])
    assert collected["added"] == 1
    assert (fr / library_roots.MARKER).is_file() and (fr / "a.ttf").is_file()
    # The mount disappears with its marker and the previously collected font.
    fr.rename(tmp_path / "unmounted")
    fr.mkdir()
    res = fonts.collect(data, cfg, col, [{"path": str(f1)}, {"path": str(f2)}])
    assert res["covered"] == {}
    assert len(res["problems"]) == 2
    assert list(fr.iterdir()) == []
    reply = library_roots.reregister(data, fr, confirmed=False)
    assert reply is not None
    assert reply["ok"] is False and reply["confirm"] is True
    assert list(fr.iterdir()) == []

    # Remount and verify dry_run does not write files
    fr2 = tmp_path / "fonts2"
    fr2.mkdir()
    cfg2 = {"download_root": str(dl), "font_root": str(fr2)}
    dry = fonts.collect(data, cfg2, col, [{"path": str(f1)}], dry_run=True)
    assert dry["covered"] == {}
    assert dry["added"] == 0
    assert list(fr2.iterdir()) == []


def test_font_root_rejects_library_and_download_overlap(tmp_path):
    tv = tmp_path / "tv"
    tv.mkdir()
    with pytest.raises(core.MediaError) as exc:
        fonts.font_root({"font_root": str(tv / "sub"), "tv_root": str(tv)})
    assert exc.value.code == "FONT_ROOT"
    config = {
        "download_root": str(tmp_path / "dl"),
        "font_root": str(tmp_path / "dl/Fonts"),
    }
    with pytest.raises(MediaError):
        fonts.font_root(config)
