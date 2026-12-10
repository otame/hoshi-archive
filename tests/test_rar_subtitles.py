"""RAR subtitle packs that come with a download: unpacked, renamed for Plex, cleaned up.

All titles are fictional and every archive is written by `rar_samples`.
"""

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
import rarfile

from backend.media import MediaError, apply_plan, build_plan, import_subtitles
from backend.media import fonts, pack_sources, rar, subtitles
from backend.media.subtitles import language
from backend.transfers.store import db as transfer_db
from rar_samples import rar4, rar5
from test_bd_cleanup import setup  # noqa: F401

SAMPLE = Path(__file__).resolve().parents[1] / "backend/media/fixtures/sample.mkv"


def srt(text):
    return f"1\n00:00:00,100 --> 00:00:00,400\n{text}\n".encode()


SC, TC, JA = srt("简体对白。"), srt("繁體對白。"), srt("日本語の台詞。")


@pytest.fixture
def no_tools(monkeypatch):
    monkeypatch.setattr(rar, "decoders", lambda: [])


# --- Reading -----------------------------------------------------------------------------


def test_volume_names():
    assert rar.is_volume("a/Subs.rar") and rar.is_volume("Subs.R00")
    assert not rar.is_volume("Subs.zip") and not rar.is_volume("Subs.z01")
    assert not rar.continues("Subs.rar") and not rar.continues("Subs.part1.rar")
    assert not rar.continues("Subs.part01.rar")
    assert rar.continues("Subs.part2.rar") and rar.continues("Subs.PART10.RAR")
    assert rar.continues("Subs.r00") and rar.continues("Subs.s01")


@pytest.mark.parametrize("writer", [rar5, rar4])
def test_rar_volumes_with_nested_folders_unpack_like_zip(tmp_path, writer, no_tools):
    members = {
        "星轨档案 [BD]/SC/[Orbit] 星轨档案 [01].srt": SC,
        "星轨档案 [BD]/TC/[Orbit] 星轨档案 [01].srt": TC,
        "星轨档案 [BD]/JP/[Orbit] 星轨档案 [01].jp.srt": JA,
        "Fonts/思源黑体.otf": b"font",
        "说明.txt": b"readme",
    }
    volumes = writer(tmp_path / "Subs", members, volume_size=40)
    assert len(volumes) > 2
    found = subtitles.unpack(volumes[0].name, volumes[0], subtitles.SIDECARS)
    assert dict(found) == {n: d for n, d in members.items() if n.endswith(".srt")}
    assert [language(n) for n, _ in found] == ["zh-Hans", "zh-Hant", "ja"]
    assert rar.volumes(volumes[0]) == volumes
    with pytest.raises(MediaError) as later:
        rar.files(volumes[1])
    assert later.value.code in {"ARCHIVE_VOLUME", "SUBTITLE_INVALID"}
    volumes[-1].unlink()
    with pytest.raises(MediaError, match="分卷不全"):
        subtitles.unpack(volumes[0].name, volumes[0], subtitles.SIDECARS)


def test_uploaded_rar_bytes_are_imported(tmp_path, no_tools):
    (path,) = rar5(tmp_path / "pack", {"[Orbit] 星轨档案 [01].SC.srt": SC})
    result = import_subtitles(tmp_path, {"id": "c1", "work": {}}, path.name, path.read_bytes())
    assert not result["issues"]
    (item,) = result["items"]
    assert item["language"] == "zh-Hans" and Path(item["path"]).read_bytes() == SC


@pytest.mark.parametrize(
    "members, code",
    [
        ({"../escape.srt": SC}, "ARCHIVE_UNSAFE"),
        ({"a/../../evil.srt": SC}, "ARCHIVE_UNSAFE"),
        ({"inner.zip": b"PK", "01.srt": SC}, "ARCHIVE_UNSAFE"),
        ({"01.srt": SC, "01.SRT": SC}, "ARCHIVE_UNSAFE"),
    ],
)
def test_unsafe_rar_members_are_refused(tmp_path, members, code):
    (path,) = rar5(tmp_path / "bad", members)
    with pytest.raises(MediaError) as error:
        subtitles.unpack(path.name, path.read_bytes())
    assert error.value.code == code


def test_encrypted_oversized_and_corrupt_rar_are_refused(tmp_path, monkeypatch):
    (locked,) = rar4(tmp_path / "locked", {"01.srt": SC}, encrypted={"01.srt"})
    with pytest.raises(MediaError, match="加密"):
        subtitles.unpack(locked.name, locked.read_bytes())
    (broken,) = rar5(tmp_path / "broken", {"01.srt": SC}, corrupt="01.srt")
    with pytest.raises(MediaError) as error:
        subtitles.unpack(broken.name, broken.read_bytes())
    assert error.value.code == "SUBTITLE_INVALID"
    (big,) = rar5(tmp_path / "big", {"01.srt": SC})
    monkeypatch.setattr(subtitles, "LIMIT_FILE", 8)
    with pytest.raises(MediaError, match="单个文件超过大小限制"):
        subtitles.unpack(big.name, big.read_bytes())


def fake_tool(folder, name, output):
    """A stand-in decoder that prints fixed bytes, like `unrar p` would."""
    payload = folder / (name + ".out")
    payload.write_bytes(output)
    script = folder / name
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"sys.stdout.buffer.write(open({str(payload)!r}, 'rb').read())\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.mark.skipif(os.name == "nt", reason="stand-in tools are shell scripts")
def test_compressed_members_try_each_decoder_until_the_crc_matches(
    tmp_path, monkeypatch
):
    name = "[Orbit] 星轨档案 [01].SC.srt"
    (path,) = rar5(tmp_path / "packed", {name: SC}, compressed={name})
    with rar.opened(path) as archive:
        _, infos = rar.listing(archive)
        assert infos[name].compress_type != rarfile.RAR_M0

        monkeypatch.setattr(rar, "decoders", lambda: [])
        with pytest.raises(MediaError) as missing:
            rar.extract(archive, infos[name], lambda s: rar.read_bounded(s, 1 << 20))
        assert missing.value.code == "RAR_TOOL" and "unrar" in missing.value.message

        monkeypatch.setattr(rarfile, "UNRAR_TOOL", fake_tool(tmp_path, "wrong", b"x" * len(SC)))
        monkeypatch.setattr(rarfile, "UNAR_TOOL", fake_tool(tmp_path, "right", SC))
        tools = [rarfile.ToolSetup(rarfile.UNRAR_CONFIG), rarfile.ToolSetup(rarfile.UNAR_CONFIG)]
        monkeypatch.setattr(rar, "decoders", lambda: tools)
        budget = [100]
        data = rar.extract(
            archive, infos[name], lambda s: rar.read_bounded(s, 1 << 20, budget), budget
        )
        assert data == SC and budget == [100 - len(SC)]

        monkeypatch.setattr(rar, "decoders", lambda: tools[:1])
        with pytest.raises(MediaError) as wrong:
            rar.extract(archive, infos[name], lambda s: rar.read_bounded(s, 1 << 20))
        assert wrong.value.code == "RAR_TOOL"


@pytest.mark.skipif(not shutil.which("bsdtar"), reason="bsdtar is not installed")
def test_bsdtar_reads_names_with_brackets_literally(tmp_path, monkeypatch):
    # Solid and split members are named on bsdtar's command line, where "[01]" is a pattern.
    name = "SC/[Orbit] 星轨档案 [01].srt"
    (path,) = rar5(tmp_path / "solid", {name: SC, "SC/[Orbit] 星轨档案 0.srt": TC})
    monkeypatch.setattr(rarfile, "FORCE_TOOL", True)
    bsdtar = next(s for s in rar._TOOLS if isinstance(s, rar._Bsdtar))
    with rar.opened(path) as archive:
        with rar._open(archive, archive.getinfo(name), bsdtar) as stream:
            assert stream.read() == SC


def test_language_suffixes_for_japanese():
    assert language("[Orbit] 星轨档案 [01].jp.ass") == "ja"
    assert language("Subs/JP/[Orbit] 星轨档案 [01].ass") == "ja"
    assert language("[Orbit] 星轨档案 [JP BD]/01.ass") == "und"
    assert language("[Orbit] 星轨档案 [01].jpsc.ass") == "zh-Hans"


def test_online_rar_packs_follow_decoder_availability(tmp_path, monkeypatch):
    address = pack_sources.GROUP_PREFIX + "Orbit.Archive.BD.chs.rar"
    monkeypatch.setattr(
        pack_sources, "group_index", lambda folder: {address: "Orbit.Archive.BD.chs.rar"}
    )
    collection = {"work": {"title": "Orbit Archive"}}
    monkeypatch.setattr(rar, "available", lambda: False)
    assert not pack_sources.group_packages(tmp_path, collection)["items"][0]["supported"]
    with pytest.raises(MediaError, match="未安装 RAR 解压组件"):
        pack_sources.get_package(tmp_path, {"id": "c"}, "nekomoe", "", address)
    monkeypatch.setattr(rar, "available", lambda: True)
    assert pack_sources.group_packages(tmp_path, collection)["items"][0]["supported"]


# --- A download with a RAR subtitle pack ------------------------------------------------


@pytest.fixture
def library(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    config = {
        "mode": "demo",
        "download_root": str(downloads),
        "tv_root": str(tmp_path / "TV"),
        "movie_root": str(tmp_path / "Movies"),
        "publish_mode": "auto",
    }
    collection = {
        "id": "c1",
        "work": {
            "title": "星轨档案",
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "900001",
            "year": 2023,
        },
        "order": "aired",
        "policy": {},
        "targets": [
            {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"第{n}话"}
            for n in (1, 2)
        ],
    }
    assets = []
    for n in (1, 2):
        video = downloads / f"[Orbit] 星轨档案 - S01E{n:02d} [BD 1080p].mkv"
        shutil.copyfile(SAMPLE, video)
        assets.append(
            {"path": str(video), "relative": video.name, "transfer_id": "torrent"}
        )
    return tmp_path, config, collection, assets


def test_bundled_rar_set_is_paired_and_renamed_for_plex(library, no_tools):
    data, config, collection, assets = library
    downloads = Path(config["download_root"])
    members = {}
    for n in (1, 2):
        stem = f"[Orbit] 星轨档案 - S01E{n:02d} [BD 1080p]"
        members[f"Subs/简体/{stem}.srt"] = srt(f"第{n}话简体。")
        members[f"Subs/繁體/{stem}.srt"] = srt(f"第{n}話繁體。")
        members[f"Subs/JP/{stem}.srt"] = srt(f"第{n}話の台詞。")
    volumes = rar5(downloads / "[Orbit] Subtitles", members, volume_size=90)
    before = sorted(p.name for p in downloads.iterdir())
    assets += [
        {"path": str(v), "relative": v.name, "transfer_id": "torrent"} for v in volumes
    ]
    plan = build_plan(data, config, collection, assets)
    assert not [i for i in plan["issues"] if "字幕" in i["message"]], plan["issues"]
    assert all(row["subtitle_satisfied"] for row in plan["rows"])
    assert apply_plan(data, config, collection, plan)["issues"] == []
    for n, row in enumerate(plan["rows"], 1):
        dst = Path(row["destination"])
        assert dst.parent.name == "S01" and f"S01E{n:02d}" in dst.name
        assert dst.with_suffix(".zh.srt").read_bytes() == members[
            f"Subs/简体/[Orbit] 星轨档案 - S01E{n:02d} [BD 1080p].srt"
        ]
        assert dst.with_suffix(".chi.srt").read_bytes() == srt(f"第{n}話繁體。")
        assert dst.with_suffix(".ja.srt").read_bytes() == srt(f"第{n}話の台詞。")
    library_files = {p.name for p in Path(config["tv_root"]).rglob("*") if p.is_file()}
    assert not any(name.endswith((".rar", ".r00", ".txt")) for name in library_files)
    # Unpacking never writes beside the download, which may still be seeding.
    assert sorted(p.name for p in downloads.iterdir()) == before


def test_rar_import_waits_for_a_decoder_and_is_not_cached(library, no_tools, monkeypatch):
    data, config, collection, assets = library
    downloads = Path(config["download_root"])
    name = "[Orbit] 星轨档案 - S01E01 [BD 1080p].chs.srt"
    (path,) = rar5(downloads / "Subs", {name: SC}, compressed={name})
    assets.append({"path": str(path), "relative": path.name, "transfer_id": "torrent"})
    plan = build_plan(data, config, collection, assets)
    assert any(i["code"] == "RAR_TOOL" for i in plan["issues"]), plan["issues"]
    assert not plan["rows"][0]["subtitle_satisfied"]

    monkeypatch.setattr(rarfile, "UNRAR_TOOL", fake_tool(data, "unrar", SC))
    monkeypatch.setattr(rar, "decoders", lambda: [rarfile.ToolSetup(rarfile.UNRAR_CONFIG)])
    import time

    later = time.time() + 60  # the failed attempt is retried after a short pause
    monkeypatch.setattr(time, "time", lambda: later)
    plan = build_plan(data, config, collection, assets)
    assert not any(i["code"] == "RAR_TOOL" for i in plan["issues"])
    assert plan["rows"][0]["subtitle_satisfied"]


def test_rar_fonts_are_collected_from_the_first_volume(tmp_path, no_tools):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    volumes = rar4(
        downloads / "Fonts",
        {"字体/思源黑体.otf": b"rar font " * 10, "readme.txt": b"about"},
        volume_size=32,
    )
    config = {
        "mode": "live",
        "download_root": str(downloads),
        "font_root": str(tmp_path / "Fonts"),
    }
    assets = [{"path": str(v), "relative": v.name} for v in volumes]
    result = fonts.collect(tmp_path / "state", config, {"id": "one"}, assets)
    assert result["added"] == 1 and not result["problems"], result
    assert list(result["covered"]) == [str(volumes[0])]
    assert (tmp_path / "Fonts/思源黑体.otf").read_bytes() == b"rar font " * 10
    assert not list((tmp_path / "Fonts").glob(".hoshi-font-*"))


# --- Source cleanup through the real worker ----------------------------------------------


def add_rar(qb, root, writer, members, **options):
    volumes = writer(root / "Subs", members, **options)
    for volume in volumes:
        qb.members.append(
            {
                "name": "Show/" + volume.name,
                "size": volume.stat().st_size,
                "priority": 1,
                "index": len(qb.members),
                "progress": 1,
            }
        )
    return volumes


def without_loose_subtitle(qb, root):
    (root / "Show S01E01.chs.srt").unlink()
    qb.members[:] = [m for m in qb.members if not m["name"].endswith(".srt")]


PACK = {
    "Show [BD]/SC/Show S01E01.srt": SC,
    "Show [BD]/TC/Show S01E01.srt": TC,
    "Show [BD]/JP/Show S01E01.srt": JA,
    "Show [BD]/Fonts/思源黑体.otf": b"bundled font",
    "Show [BD]/说明.txt": b"readme",
}


@pytest.mark.parametrize("writer", [rar5, rar4])
def test_retirement_removes_every_volume_after_the_subtitles_are_published(
    setup, writer, no_tools  # noqa: F811
):
    lib, root, qb, add, refresh = setup
    without_loose_subtitle(qb, root)
    volumes = add_rar(qb, root, writer, PACK, volume_size=60)
    assert len(volumes) > 2
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    assert not any(v.exists() for v in volumes)
    assert (root / "keep.txt").exists()
    (video,) = (root.parents[1] / "tv").rglob("*S01E01*.mkv")
    assert video.with_suffix(".zh.srt").read_bytes() == SC
    assert video.with_suffix(".chi.srt").read_bytes() == TC
    assert video.with_suffix(".ja.srt").read_bytes() == JA
    assert (Path(lib.config()["font_root"]) / "思源黑体.otf").read_bytes() == b"bundled font"
    published = [p.name for p in (root.parents[1] / "tv").rglob("*") if p.is_file()]
    assert not any(n.endswith((".rar", ".r00", ".txt", ".otf")) for n in published)


def test_seeding_download_keeps_its_rar_volumes_untouched(setup, no_tools):  # noqa: F811
    lib, root, qb, add, refresh = setup
    without_loose_subtitle(qb, root)
    volumes = add_rar(qb, root, rar5, PACK, volume_size=60)
    contents = {v: v.read_bytes() for v in volumes}
    listing = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
    cid, tid = add()
    with transfer_db(lib.folder, "live") as db:
        db.execute("UPDATE transfers SET retention_mode='keep_seeding' WHERE id=?", (tid,))
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "seeding", report
    (video,) = (root.parents[1] / "tv").rglob("*S01E01*.mkv")
    assert video.with_suffix(".chi.srt").read_bytes() == TC
    assert {v: v.read_bytes() for v in volumes} == contents
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == listing
    assert not qb.commands


def test_unreadable_rar_keeps_the_whole_download(setup, no_tools):  # noqa: F811
    _lib, root, qb, add, refresh = setup
    name = "Show [BD]/TC/Show S01E01.srt"
    volumes = add_rar(qb, root, rar5, {name: TC}, compressed={name})
    cid, _ = add()
    report = refresh(cid)
    # The order waits for its subtitle, so nothing of the download is removed.
    assert report["source_cleanup"]["status"] in {"pending", "protected"}, report
    assert any(i["code"] == "RAR_TOOL" for i in report["issues"]), report["issues"]
    assert all(v.exists() for v in volumes) and (root / "Show S01E01.mkv").exists()
    assert not qb.commands


def test_a_missing_later_volume_keeps_the_download(setup, no_tools):  # noqa: F811
    _lib, root, qb, add, refresh = setup
    volumes = add_rar(qb, root, rar5, PACK, volume_size=60)
    qb.members[:] = [m for m in qb.members if not m["name"].endswith(volumes[-1].name)]
    volumes[-1].unlink()
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] in {"pending", "protected"}, report
    assert any("分卷不全" in i["message"] for i in report["issues"]), report["issues"]
    assert all(v.exists() for v in volumes[:-1]) and not qb.commands
