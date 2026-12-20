"""RAR subtitle packs that come with a download, volume sets included: unpacked,
renamed for Plex, fonts collected and cleaned up with the download.

All titles are fictional and every archive is written by `rar_builder`.
"""

import shutil
from pathlib import Path

import pytest
from rar_builder import rar4_set, rar5, rar5_set
from test_bd_cleanup import setup  # noqa: F401

from backend.media import MediaError, apply_plan, build_plan, fonts, rar, subtitles
from backend.media.subtitles import language
from backend.transfers.store import db as transfer_db

SAMPLE = Path(__file__).resolve().parents[1] / "backend/media/fixtures/sample.mkv"


def srt(text):
    return f"1\n00:00:00,100 --> 00:00:00,400\n{text}\n".encode()


SC, TC, JA = srt("简体对白。"), srt("繁體對白。"), srt("日本語の台詞。")


# --- Reading -----------------------------------------------------------------------------


def test_volume_names():
    assert rar.is_volume("a/Subs.rar") and rar.is_volume("Subs.R00")
    assert not rar.is_volume("Subs.zip") and not rar.is_volume("Subs.z01")
    assert not rar.continues("Subs.rar") and not rar.continues("Subs.part1.rar")
    assert not rar.continues("Subs.part01.rar")
    assert rar.continues("Subs.part2.rar") and rar.continues("Subs.PART10.RAR")
    assert rar.continues("Subs.r00") and rar.continues("Subs.s01")


@pytest.mark.parametrize("writer", [rar5_set, rar4_set])
def test_rar_volumes_with_nested_folders_unpack_like_zip(tmp_path, writer):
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
    assert rar.volume_set(volumes[0]) == volumes
    assert rar.files(volumes[0]) == tuple(members)
    with pytest.raises(MediaError) as later:
        rar.files(volumes[1])
    assert later.value.code == "ARCHIVE_VOLUME"
    # Uploaded or downloaded bytes are a single file: a volume is refused there.
    with pytest.raises(MediaError, match="不支持分卷"):
        subtitles.unpack(volumes[0].name, volumes[0].read_bytes())
    volumes[-1].unlink()
    with pytest.raises(MediaError, match="分卷不全，缺少 " + volumes[-1].name):
        subtitles.unpack(volumes[0].name, volumes[0], subtitles.SIDECARS)


def test_a_later_volume_that_is_a_link_is_refused(tmp_path):
    volumes = rar5_set(tmp_path / "Subs", {"01.srt": SC, "02.srt": TC}, volume_size=30)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    moved = volumes[1].rename(elsewhere / volumes[1].name)
    try:
        volumes[1].symlink_to(moved)
    except OSError:
        pytest.skip("this system cannot create symbolic links")
    with pytest.raises(MediaError, match="是链接或不在同一文件夹"):
        subtitles.unpack(volumes[0].name, volumes[0], subtitles.SIDECARS)


def test_only_the_chosen_members_of_a_set_are_read(tmp_path):
    # Skipped members split across volumes must not shift the members after them.
    members = {f"{n:02d}.srt": srt(f"第{n}话。" * n) for n in range(1, 7)}
    volumes = rar5_set(tmp_path / "Subs", members, volume_size=33)
    for names in (["06.srt"], ["02.srt", "05.srt"], ["05.srt", "01.srt"]):
        found = rar.read(volumes[0], names, 1 << 20, 1 << 20, volumes=True)
        assert found == [(n, members[n]) for n in names]


def test_a_corrupt_set_and_size_limits_are_refused(tmp_path, monkeypatch):
    members = {"01.srt": SC, "02.srt": TC}
    broken = rar5_set(tmp_path / "broken", members, volume_size=30, corrupt="02.srt")
    with pytest.raises(MediaError) as error:
        subtitles.unpack(broken[0].name, broken[0], subtitles.SIDECARS)
    assert error.value.code == "SUBTITLE_INVALID"
    fine = rar5_set(tmp_path / "fine", members, volume_size=30)
    monkeypatch.setattr(subtitles, "LIMIT_FILE", len(SC) - 1)
    with pytest.raises(MediaError, match="单个文件超过大小限制"):
        subtitles.unpack(fine[0].name, fine[0], subtitles.SIDECARS)


def test_language_suffixes_for_japanese():
    assert language("[Orbit] 星轨档案 [01].jp.ass") == "ja"
    assert language("Subs/JP/[Orbit] 星轨档案 [01].ass") == "ja"
    assert language("[Orbit] 星轨档案 [JP BD]/01.ass") == "und"
    assert language("[Orbit] 星轨档案 [01].jpsc.ass") == "zh-Hans"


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


def season_pack():
    members = {}
    for n in (1, 2):
        stem = f"[Orbit] 星轨档案 - S01E{n:02d} [BD 1080p]"
        members[f"Subs/简体/{stem}.srt"] = srt(f"第{n}话简体。")
        members[f"Subs/繁體/{stem}.srt"] = srt(f"第{n}話繁體。")
        members[f"Subs/JP/{stem}.srt"] = srt(f"第{n}話の台詞。")
    return members


@pytest.mark.integration
def test_bundled_rar_set_is_paired_and_renamed_for_plex(library):
    data, config, collection, assets = library
    downloads = Path(config["download_root"])
    members = season_pack()
    volumes = rar5_set(downloads / "[Orbit] Subtitles", members, volume_size=90)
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
        assert dst.with_suffix(".zh.srt").read_bytes() == srt(f"第{n}话简体。")
        assert dst.with_suffix(".chi.srt").read_bytes() == srt(f"第{n}話繁體。")
        assert dst.with_suffix(".ja.srt").read_bytes() == srt(f"第{n}話の台詞。")
    library_files = {p.name for p in Path(config["tv_root"]).rglob("*") if p.is_file()}
    assert not any(name.endswith((".rar", ".r00", ".txt")) for name in library_files)
    # Unpacking never writes beside the download, which may still be seeding.
    assert sorted(p.name for p in downloads.iterdir()) == before


@pytest.mark.integration
def test_a_set_still_downloading_is_read_once_every_volume_is_complete(library):
    data, config, collection, assets = library
    downloads = Path(config["download_root"])
    volumes = rar4_set(downloads / "[Orbit] Subtitles", season_pack(), volume_size=90)
    parts = [
        {"path": str(v), "relative": v.name, "transfer_id": "torrent"} for v in volumes
    ]
    parts[-1]["complete"] = False
    plan = build_plan(data, config, collection, assets + parts)
    assert not any(row["subtitle_satisfied"] for row in plan["rows"])
    assert not [i for i in plan["issues"] if "字幕归档" in i["message"]], plan["issues"]
    del parts[-1]["complete"]
    plan = build_plan(data, config, collection, assets + parts)
    assert all(row["subtitle_satisfied"] for row in plan["rows"]), plan["issues"]


@pytest.mark.integration
def test_an_encrypted_bundled_rar_is_refused(library):
    data, config, collection, assets = library
    downloads = Path(config["download_root"])
    pack = downloads / "[Orbit] Subtitles.rar"
    pack.write_bytes(
        rar5(("[Orbit] 星轨档案 - S01E01 [BD 1080p].srt", SC), password="pw")
    )
    assets.append({"path": str(pack), "relative": pack.name, "transfer_id": "torrent"})
    plan = build_plan(data, config, collection, assets)
    assert any("不支持加密压缩包" in i["message"] for i in plan["issues"]), plan[
        "issues"
    ]
    assert not plan["rows"][0]["subtitle_satisfied"]


@pytest.mark.integration
def test_rar_fonts_are_collected_from_the_first_volume(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    volumes = rar4_set(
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


@pytest.mark.integration
@pytest.mark.parametrize("writer", [rar5_set, rar4_set])
def test_retirement_removes_every_volume_after_the_subtitles_are_published(
    setup,  # noqa: F811
    writer,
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
    assert (
        Path(lib.config()["font_root"]) / "思源黑体.otf"
    ).read_bytes() == b"bundled font"
    published = [p.name for p in (root.parents[1] / "tv").rglob("*") if p.is_file()]
    assert not any(n.endswith((".rar", ".r00", ".txt", ".otf")) for n in published)


@pytest.mark.integration
def test_seeding_download_keeps_its_rar_volumes_untouched(setup):  # noqa: F811
    lib, root, qb, add, refresh = setup
    without_loose_subtitle(qb, root)
    volumes = add_rar(qb, root, rar5_set, PACK, volume_size=60)
    contents = {v: v.read_bytes() for v in volumes}
    listing = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
    cid, tid = add()
    with transfer_db(lib.folder, "live") as db:
        db.execute(
            "UPDATE transfers SET retention_mode='keep_seeding' WHERE id=?", (tid,)
        )
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "seeding", report
    (video,) = (root.parents[1] / "tv").rglob("*S01E01*.mkv")
    assert video.with_suffix(".chi.srt").read_bytes() == TC
    assert {v: v.read_bytes() for v in volumes} == contents
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == listing
    assert not qb.commands


@pytest.mark.integration
def test_unreadable_rar_keeps_the_whole_download(setup):  # noqa: F811
    _lib, root, qb, add, refresh = setup
    name = "Show [BD]/TC/Show S01E01.srt"
    volumes = add_rar(qb, root, rar5_set, {name: TC}, corrupt=name)
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] in {"pending", "protected"}, report
    assert all(v.exists() for v in volumes) and (root / "Show S01E01.mkv").exists()
    assert not qb.commands


@pytest.mark.integration
def test_a_missing_later_volume_keeps_the_download(setup):  # noqa: F811
    _lib, root, qb, add, refresh = setup
    volumes = add_rar(qb, root, rar5_set, PACK, volume_size=60)
    qb.members[:] = [m for m in qb.members if not m["name"].endswith(volumes[-1].name)]
    volumes[-1].unlink()
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] in {"pending", "protected"}, report
    assert any("分卷不全" in i["message"] for i in report["issues"]), report["issues"]
    assert all(v.exists() for v in volumes[:-1]) and not qb.commands
