"""下载残留分类、字体归档与清理保护。"""

import zipfile
from pathlib import Path

import pytest
from test_bd_cleanup import setup  # noqa: F401

from backend.media import (
    core,
    fonts,
    library_roots,
    retirement,
)
from backend.media.core import MediaError, classify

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
    path = member(qb, root, OLDER_CONTAINERS[0])
    scan = member(qb, root, "Scans/booklet.pdf")
    album = member(qb, root, "CDs/OST Vol.1/01.flac")
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    published = list((tmp_path / "tv").rglob("Other/*" + path.suffix))
    assert len(published) == 1 and published[0].read_bytes() == b"synthetic member"
    assert not path.exists() and not scan.exists() and not album.exists()


def test_unidentified_archive_members_are_protected(setup):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = root / "Bonus.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("game/data.pak", b"unknown")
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
    assert cleanup["status"] == "protected" and "data.pak" in cleanup["message"]
    assert path.exists()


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
    assert "字体尚未收集" in report["source_cleanup"]["message"]
    assert path.exists() and (root / "Show S01E01.mkv").exists() and not qb.commands


def test_reregister_refuses_silent_replace_of_unmounted_font_root(tmp_path):
    data = tmp_path / "state"
    dl = tmp_path / "dl"
    fr = tmp_path / "fonts"
    dl.mkdir()
    fr.mkdir()
    f = dl / "demo.ttf"
    f.write_bytes(b"TTF-DATA")
    cfg = {"download_root": str(dl), "font_root": str(fr)}
    col = {"id": "c-fonts"}
    collected = fonts.collect(data, cfg, col, [{"path": str(f)}])
    assert collected["added"] == 1
    # Simulate unmounted empty font_root (marker and font files vanish).
    for child in list(fr.iterdir()):
        child.unlink()
    reply = library_roots.reregister(data, fr, confirmed=False)
    assert reply is not None
    assert reply["ok"] is False and reply["confirm"] is True


def test_fonts_collect_unmounted_blocks_all_assets_and_dry_run_is_readonly(tmp_path):
    data = tmp_path / "state"
    dl = tmp_path / "dl"
    fr = tmp_path / "fonts"
    dl.mkdir()
    fr.mkdir()
    library_roots.ensure_root(data, fr)
    (fr / library_roots.MARKER).unlink()
    f1 = dl / "a.ttf"
    f2 = dl / "b.ttf"
    f1.write_bytes(b"font-a")
    f2.write_bytes(b"font-b")
    cfg = {"download_root": str(dl), "font_root": str(fr)}
    col = {"id": "c-unmount"}
    res = fonts.collect(data, cfg, col, [{"path": str(f1)}, {"path": str(f2)}])
    assert res["covered"] == {}
    assert len(res["problems"]) == 2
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


def test_retirement_archive_covered_normalizes_backslashes(tmp_path):
    zip_path = tmp_path / "subs.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr(r"Sub\01.chs.srt", "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    asset = {"path": str(zip_path), "relative": "subs.zip", "transfer_id": "t1"}
    col = {"id": "c1"}
    # Register a done bundle receipt for the zip so _archive_covered checks normalized member paths.
    from backend.media.cleanup import _receipt

    _receipt(
        tmp_path,
        "c1",
        "bundle-v2:" + core.token([str(zip_path), core.stamp(zip_path), "t1"]),
        {"items": [{"label": "Sub/01.chs.srt", "path": str(tmp_path / "x.srt")}], "issues": []},
        "done",
    )
    dst_sub = tmp_path / "x.srt"
    dst_sub.write_text("hi", encoding="utf-8")
    plan = {
        "files": [
            {
                "source": str(dst_sub),
                "destination": str(dst_sub),
                "kind": "subtitle",
                "mode": "existing",
            }
        ]
    }
    assert (
        retirement._archive_covered(
            tmp_path, col, "t1", asset, plan, {"covered": {}, "outputs": {}}
        )
        == core.stamp(zip_path)
    )
