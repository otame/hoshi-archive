"""下载 BD 入库时，先清除媒体库里同一集的旧版本（WEB 或其他组 BD），只动本季。"""

import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from media_fixtures import (  # noqa: F401
    ASS,
    WORK,
    StagingQueue,
    _file,
    _run,
    _targets,
    media_library,
)

from backend.media import approval, ledger, publish, replace, staging, workflow
from backend.media.core import MediaError, media_executable, probe, stamp
from backend.media.subtitles import database as operations_db

pytestmark = pytest.mark.integration


def _videos(folder):
    return sorted(p.name for p in Path(folder).iterdir() if p.suffix in {".mkv", ".mp4"})


def test_bd_download_clears_web_versions_and_subtitles_from_another_collection(lib):
    keys = ("S01E01", "S01E02")
    web = lib.create(WORK, "aired", _targets(*keys), {"preview": False}, kind="tracking")
    web_assets = []
    for key in keys:
        name = f"[Group] Hoshi Archive - {key} [WEB-DL 1080p]"
        web_assets.append(
            _file(lib, name + ".mp4", f"web-{key}".encode(), "tr_web", "web", name)
        )
        web_assets.append(_file(lib, name + ".chs.ass", ASS, "tr_web", "web", name))
    plan, result, _, _ = _run(lib, web, web_assets)
    assert result["published"] == list(keys) and not result["issues"]
    season = Path(plan["rows"][0]["destination"]).parent
    # 追番目录与剧集库可能不同；旧版本无论放在哪个库都会被清除。
    assert _videos(season) == [Path(r["destination"]).name for r in plan["rows"]]
    old_files = {p for p in season.iterdir()}
    assert any(p.suffix == ".ass" for p in old_files)

    bd = lib.create(WORK, "aired", _targets(*keys), {"preview": False, "pack": "bd"})
    bd_assets = [
        _file(
            lib,
            f"[VCB-Studio] Hoshi Archive - {key} [BDRip 1080p].mkv",
            f"bd-{key}".encode(),
            "tr_bd",
            "bdrip",
            "[VCB-Studio] Hoshi Archive [BDRip 1080p]",
        )
        for key in keys
    ]
    bd_plan, bd_result, _, bd_report = _run(lib, bd, bd_assets)
    assert [r["key"] for r in bd_result["replaced"]] == list(keys)
    assert all(
        r["tier"] == "bdrip" and r["from"] == ["web"] and r["collections"] == [web["id"]]
        for r in bd_result["replaced"]
    )
    assert {Path(p) for r in bd_result["replaced"] for p in r["removed"]} == old_files
    assert bd_plan["rows"][0]["replaces"][0]["collection"] == web["id"]
    assert not bd_result["issues"]
    bd_season = Path(bd_plan["rows"][0]["destination"]).parent
    # 旧 mp4 与外挂字幕全部删除，只剩 BD 正片。
    assert not any(p.exists() for p in old_files)
    assert _videos(bd_season) == sorted(
        Path(r["destination"]).name for r in bd_plan["rows"]
    )
    assert all(
        Path(r["destination"]).read_bytes() == f"bd-{r['key']}".encode()
        for r in bd_plan["rows"]
    )
    assert bd_report["complete"] is True

    # 旧片单：这两集记为已换成 BD，下载目录里的 WEB 源也不会再入库。
    _, again, web_after, web_report = _run(lib, web, web_assets)
    assert not again["published"] and not again["issues"]
    assert [r["status"] for r in web_after["rows"]] == ["replaced", "replaced"]
    assert all(r["published"] and r["replaced"] for r in web_after["rows"])
    assert not [f for f in web_after["files"] if f["kind"] == "video"]
    assert not any(p.exists() for p in old_files)
    assert web_report["complete"] is True

    with operations_db(lib.folder) as db:
        states = {
            (r["collection"], r["state"])
            for r in db.execute("SELECT collection, state FROM episode_versions")
        }
        assert not db.execute(
            "SELECT 1 FROM published WHERE collection=?", (web["id"],)
        ).fetchone()
    assert states == {(web["id"], "replaced"), (bd["id"], "installed")}

    # 片源标签只算 BD；追更规则把这两集当作已有 BD，不会再抓 WEB。
    summaries = ledger.collection_library_summaries(
        lib.folder, [lib.collection(web["id"]), lib.collection(bd["id"])]
    )
    assert summaries[web["id"]]["published_count"] == 0
    assert summaries[web["id"]]["source_tier"] is None
    assert summaries[bd["id"]]["source_tier"] == "bd"
    assert ledger.library_versions(lib.folder, web["id"])["S01E01"]["tier"] == "bdrip"

    activity = lib.store.all(
        "SELECT detail FROM audit WHERE action='replaced' AND collection_id=?", (bd["id"],)
    )
    assert [a["detail"] for a in activity] == ["已用 BD 版替换 2 集WEB版本，删除 4 个旧文件"]


def test_same_name_bd_replaces_web_instead_of_target_conflict(lib):
    web = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    name = "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    web_plan, _, _, _ = _run(
        lib, web, [_file(lib, name + ".mkv", b"web", "tr_web", "web", name)]
    )
    dest = Path(web_plan["rows"][0]["destination"])
    assert dest.read_bytes() == b"web"

    bd = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False, "pack": "bd"})
    release = "[VCB-Studio] Hoshi Archive [BDRip 1080p]"
    bd_plan, result, _, _ = _run(
        lib,
        bd,
        [_file(lib, "[VCB-Studio] Hoshi Archive - S01E01 [BDRip].mkv", b"bd", "tr_bd", "bdrip", release)],
    )
    # 以前这里会报「目标文件已存在且内容不同」；现在先删旧版再入库。
    assert Path(bd_plan["rows"][0]["destination"]) == dest
    assert not result["issues"] and result["published"] == ["S01E01"]
    assert dest.read_bytes() == b"bd"
    assert _videos(dest.parent) == [dest.name]


def test_bd_replaces_other_group_bd_and_its_extras_only_in_that_season(lib):
    a_release = "[GroupA] Hoshi Archive S1-S2 [BDRip 1080p]"
    a = lib.create(
        WORK, "aired", _targets("S01E01", "S01E02", "S02E01"), {"preview": False}
    )
    a_assets = [
        _file(lib, f"Hoshi S1/[GroupA] Hoshi Archive - {k} [BDRip].mkv", f"A-{k}".encode(), "tr_a", "bdrip", a_release)
        for k in ("S01E01", "S01E02")
    ] + [
        _file(lib, "Hoshi S2/[GroupA] Hoshi Archive - S02E01 [BDRip].mkv", b"A-S02E01", "tr_a", "bdrip", a_release),
        _file(lib, "Hoshi S1/SPs/NCOP1.mkv", b"A-NCOP1", "tr_a", "bdrip", a_release),
        _file(lib, "Hoshi S2/SPs/NCED1.mkv", b"A-NCED1", "tr_a", "bdrip", a_release),
    ]
    a_plan, a_result, _, a_report = _run(lib, a, a_assets)
    assert not a_result["issues"]
    show = Path(a_plan["rows"][0]["destination"]).parents[1]
    s1_other, s2_other = show / "S01" / "Other", show / "S02" / "Other"
    assert (s1_other / "NCOP1.mkv").read_bytes() == b"A-NCOP1"
    assert (s2_other / "NCED1.mkv").read_bytes() == b"A-NCED1"
    assert a_report["complete"] is True

    b_release = "[GroupB] Hoshi Archive [BDRip 1080p]"
    b = lib.create(WORK, "aired", _targets("S01E01", "S01E02"), {"preview": False, "pack": "b"})
    b_assets = [
        _file(lib, f"[GroupB] Hoshi Archive - {k} [BDRip].mkv", f"B-{k}".encode(), "tr_b", "bdrip", b_release)
        for k in ("S01E01", "S01E02")
    ] + [_file(lib, "SPs/NCOP1.mkv", b"B-NCOP1", "tr_b", "bdrip", b_release)]
    b_plan, b_result, _, b_report = _run(lib, b, b_assets)
    assert not b_result["issues"], b_result["issues"]
    assert b_plan["extra_cleanup"] == [[a["id"], "tr_a", 1]]
    # 第一季：A 组正片和 Other 里的特典都换成 B 组，特典沿用干净的原名。
    assert _videos(show / "S01") == sorted(
        Path(r["destination"]).name for r in b_plan["rows"]
    )
    assert all(
        Path(r["destination"]).read_bytes() == f"B-{r['key']}".encode()
        for r in b_plan["rows"]
    )
    assert _videos(s1_other) == ["NCOP1.mkv"]
    assert (s1_other / "NCOP1.mkv").read_bytes() == b"B-NCOP1"
    # 第二季完全不动。
    assert len(_videos(show / "S02")) == 1
    assert (s2_other / "NCED1.mkv").read_bytes() == b"A-NCED1"
    s2_video = next(Path(r["destination"]) for r in a_plan["rows"] if r["key"] == "S02E01")
    assert s2_video.read_bytes() == b"A-S02E01"
    assert b_report["complete"] is True

    # 再跑几轮：A 组的旧特典不回来，B 组的新特典也不会被反复删除重建。
    for _ in range(2):
        _, again_a, a_after, _ = _run(lib, a, a_assets)
        _, again_b, b_after, b_report = _run(lib, b, b_assets)
        assert again_a["published"] == ["S02E01"]  # Only its own season-2 file.
        assert not again_a["replaced"] and not again_b["replaced"]
        assert not again_a["issues"] and not again_b["issues"]
        assert not [f for f in a_after["files"] if f.get("mode") != "existing"]
        assert not [f for f in b_after["files"] if f.get("mode") != "existing"]
    assert {r["key"]: r["status"] for r in a_after["rows"]} == {
        "S01E01": "replaced",
        "S01E02": "replaced",
        "S02E01": "published",
    }
    assert "extra_cleanup" not in b_after
    assert b_report["complete"] is True
    assert (s1_other / "NCOP1.mkv").read_bytes() == b"B-NCOP1"
    assert (s2_other / "NCED1.mkv").read_bytes() == b"A-NCED1"


def test_newly_downloaded_bd_in_same_collection_wins_over_installed_one(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    old = _file(lib, "[GroupA] Hoshi Archive - S01E01 [BDRip].mkv", b"A", "tr_a", "bdrip", "[GroupA] Hoshi Archive [BDRip]")
    plan, _, _, _ = _run(lib, c, [old])
    dest = Path(plan["rows"][0]["destination"])
    assert dest.read_bytes() == b"A"

    new = _file(lib, "[GroupB] Hoshi Archive - S01E01 [BDRip].mkv", b"B", "tr_b", "bdrip", "[GroupB] Hoshi Archive [BDRip]")
    # 旧下载还在下载目录：新下的 BD 仍然胜出，而不是报「多个文件对应同一集」。
    plan, result, after, _ = _run(lib, c, [old, new])
    assert result["published"] == ["S01E01"] and not result["issues"]
    assert result["replaced"][0]["key"] == "S01E01"
    assert dest.read_bytes() == b"B"
    assert _videos(dest.parent) == [dest.name]
    with operations_db(lib.folder) as db:
        rows = {
            r["transfer_id"]: r["state"]
            for r in db.execute("SELECT transfer_id, state FROM episode_versions")
        }
    assert rows == {"tr_a": "superseded", "tr_b": "installed"}
    # 下一轮保持 B，不会再换回 A。
    _, again, after, _ = _run(lib, c, [old, new])
    assert not again["replaced"] and not again["issues"]
    assert after["rows"][0]["source"] == new["path"]
    assert after["rows"][0]["status"] == "published"
    assert dest.read_bytes() == b"B"


@pytest.mark.slow
def test_same_collection_bd_with_audio_replaces_old_mp4(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    old = _file(lib, "Hoshi Archive S01E01.mp4", b"web", "tr_web", "web", "WEB-DL")
    plan, result, _, _ = _run(lib, c, [old])
    assert not result["issues"]
    old_dest = Path(plan["rows"][0]["destination"])

    sample = Path(workflow.__file__).parent / "fixtures/sample.mkv"
    feature = _file(
        lib, "Hoshi Archive S01E01.mkv", sample.read_bytes(), "tr_bd", "bdrip", "BDRip"
    )
    surround = subprocess.check_output([
        media_executable("ffmpeg", {}), "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", "anullsrc=r=48000:cl=5.1:d=4", "-c:a", "flac", "-f", "matroska", "pipe:1",
    ])
    sidecar = _file(lib, "Hoshi Archive S01E01.mka", surround, "tr_bd", "bdrip", "BDRip")
    _, result, after, _ = _run(lib, c, [old, feature, sidecar])

    assert not result["issues"] and result["published"] == ["S01E01"]
    assert result["replaced"][0]["removed"] == [str(old_dest)]
    dest = Path(after["rows"][0]["destination"])
    assert _videos(dest.parent) == [dest.name] and dest == old_dest.with_suffix(".mkv")
    assert after["rows"][0]["audio_mux"] == {"added": 1, "channels": 6, "track": 1}
    tracks = [s for s in probe(dest, {})["streams"] if s["codec_type"] == "audio"]
    assert [(s["channels"], s["disposition"]["default"]) for s in tracks] == [(6, 1)]

    # 再来一版同名的 BD：封装期间旧成品留在原处，封装好以后才换下来。
    release = "[GroupB] Hoshi Archive - S01E01 [BDRip]"
    newer = [_file(lib, release + suffix, data, "tr_b", "bdrip", release)
             for suffix, data in ((".mkv", sample.read_bytes()), (".mka", surround))]
    c = lib.collection(c["id"])
    cfg = lib._config_for(c)
    queue = StagingQueue(lib.folder, cfg, deferred=True)

    def publish_once():
        plan = workflow.build_plan(lib.folder, cfg, c, [old, feature, sidecar, *newer], c["decisions"])
        assert plan["rows"][0]["source"] == newer[0]["path"]
        return publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock, stager=queue.stager(c))

    installed = stamp(dest)
    assert publish_once()["staging"] == ["S01E01"] and stamp(dest) == installed
    assert queue.write() and stamp(dest) == installed
    result = publish_once()
    assert result["published"] == ["S01E01"] and result["replaced"][0]["key"] == "S01E01"
    assert stamp(dest) != installed and _videos(dest.parent) == [dest.name]


def test_web_download_never_replaces_an_installed_bd(lib):
    bd = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    plan, _, _, _ = _run(
        lib, bd, [_file(lib, "[VCB-Studio] Hoshi Archive - S01E01 [BDRip].mkv", b"bd", "tr_bd", "bdrip", "[VCB-Studio] Hoshi Archive [BDRip]")]
    )
    dest = Path(plan["rows"][0]["destination"])
    web = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False, "pack": "web"})
    name = "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    web_plan, result, _, _ = _run(
        lib, web, [_file(lib, name + ".mkv", b"web", "tr_web", "web", name)]
    )
    # 只有 BD 会替换旧版；WEB 遇到已入库的 BD 仍按原规则停在目标冲突。
    assert "replaces" not in web_plan["rows"][0]
    assert web_plan["rows"][0]["status"] == "target_conflict"
    assert not result["replaced"] and not result["published"]
    assert dest.read_bytes() == b"bd"


def test_movie_bd_replaces_web_movie_and_its_extras(lib):
    movie = {**WORK, "kind": "movie", "source_id": "900002", "title": "Hoshi Movie"}
    targets = [{"key": "movie", "title": "Hoshi Movie"}]
    web = lib.create(movie, "aired", targets, {"preview": False})
    name = "[Group] Hoshi Movie [WEB-DL 1080p]"
    web_plan, _, _, _ = _run(lib, web, [_file(lib, name + ".mp4", b"web", "tr_web", "web", name)])
    old = Path(web_plan["rows"][0]["destination"])
    assert old.read_bytes() == b"web"

    bd = lib.create(movie, "aired", targets, {"preview": False, "pack": "bd"})
    release = "[VCB-Studio] Hoshi Movie [BDRip 1080p]"
    bd_plan, result, _, report = _run(
        lib,
        bd,
        [
            _file(lib, "[VCB-Studio] Hoshi Movie [BDRip 1080p].mkv", b"bd", "tr_bd", "bdrip", release),
            _file(lib, "SPs/Trailer.mkv", b"trailer", "tr_bd", "bdrip", release),
        ],
    )
    assert not result["issues"] and result["replaced"][0]["key"] == "movie"
    new = Path(bd_plan["rows"][0]["destination"])
    assert not old.exists() and new.read_bytes() == b"bd"
    assert _videos(new.parent) == [new.name]
    assert (new.parent / "Other" / "Trailer.mkv").read_bytes() == b"trailer"
    assert report["complete"] is True


def _bd(lib, group, key, data, transfer, extra=None):
    release = f"[{group}] Hoshi Archive [BDRip 1080p]"
    assets = [
        _file(lib, f"[{group}] Hoshi Archive - {key} [BDRip].mkv", data, transfer, "bdrip", release)
    ]
    if extra:
        assets.append(_file(lib, "SPs/NCOP1.mkv", extra, transfer, "bdrip", release))
    return assets


def _replace_rows(lib):
    with operations_db(lib.folder) as db:
        return [dict(r) for r in db.execute("SELECT collection, item FROM replaced")]


def test_old_pack_still_seeding_never_takes_back_a_newer_installed_bd(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    old = _bd(lib, "GroupA", "S01E01", b"A", "tr_a")
    new = _bd(lib, "GroupB", "S01E01", b"B", "tr_b")
    plan, _, _, _ = _run(lib, c, old)
    dest = Path(plan["rows"][0]["destination"])
    _run(lib, c, old + new)
    assert dest.read_bytes() == b"B"
    # B 的下载已清理，只剩还在做种的 A：A 不会再把 B 换掉。
    _, again, after, _ = _run(lib, c, old)
    assert not again["replaced"] and not again["issues"]
    assert dest.read_bytes() == b"B"
    assert after["rows"][0]["status"] == "published"


@pytest.fixture
def merged_web(lib):
    keys = ("S01E01", "S01E02")
    web = lib.create(WORK, "aired", _targets(*keys), {"preview": False})
    name = "Hoshi Archive S01E01-E02"
    assets = [
        _file(lib, name + ".mkv", b"web", "web", "web", name),
        _file(lib, name + ".chs.ass", ASS, "web", "web", name),
    ]
    plan, result, _, _ = _run(lib, web, assets)
    assert not result["issues"] and result["published"] == list(keys)
    merged = Path(plan["rows"][0]["destination"])
    [subtitle] = merged.parent.glob("*.ass")
    return web, assets, merged, subtitle


def test_return_of_a_merged_download_does_not_downgrade_the_upgraded_episode(lib, merged_web):
    c, old, merged, subtitle = merged_web
    first = _bd(lib, "GroupA", "S01E01", b"bd1", "bd1")
    plan, _, _, _ = _run(lib, c, first)
    bd1 = Path(plan["rows"][0]["destination"])
    # Only the original download is visible again. E02 still needs that source.
    _, result, after, _ = _run(lib, c, old)
    assert not result["issues"] and not result["replaced"]
    assert [(r["tier"], r["destination"]) for r in after["rows"]] == [
        ("bdrip", str(bd1)), ("web", str(merged))
    ]
    assert bd1.read_bytes() == b"bd1" and merged.read_bytes() == b"web" and subtitle.exists()
    # A later full pack must still be able to replace the registered BD file.
    new = _bd(lib, "GroupB", "S01E01", b"new1", "new") + _bd(
        lib, "GroupB", "S01E02", b"new2", "new"
    )
    _, result, after, _ = _run(lib, c, new)
    assert not result["issues"] and not after["issues"]
    assert [Path(r["destination"]).read_bytes() for r in after["rows"]] == [b"new1", b"new2"]
    assert not merged.exists() and not subtitle.exists()


@pytest.mark.parametrize("interruption", ["pause", "stale_source", "first_write_failed"])
def test_interrupted_split_keeps_merged_file_until_every_episode_is_installed(
    lib, merged_web, interruption
):
    web, _, merged, subtitle = merged_web
    keys = ("S01E01", "S01E02")
    c = web if interruption == "pause" else lib.create(
        WORK, "aired", _targets(*keys), {"preview": False, "pack": "bd"}
    )
    c = lib.collection(c["id"])
    cfg = lib._config_for(c)
    assets = _bd(lib, "GroupA", keys[0], b"one", "bd") + _bd(lib, "GroupA", keys[1], b"two", "bd")
    plan = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    assert not plan["issues"]
    first_failed = interruption == "first_write_failed"
    if first_failed:
        conflict = Path(plan["rows"][0]["destination"])
        conflict.write_bytes(b"unrelated")
    elif interruption == "stale_source":
        Path(assets[1]["path"]).unlink()
    proceed = iter([True, False, False]).__next__ if interruption == "pause" else None
    result = publish.apply_plan(lib.folder, cfg, c, plan, proceed, clock=lib.clock)
    assert result["published"] == [keys[1 if first_failed else 0]]
    assert [i["code"] for i in result["issues"]] == {
        "pause": [], "stale_source": ["STALE_PLAN"], "first_write_failed": ["TARGET_CONFLICT"]
    }[interruption]
    assert merged.read_bytes() == b"web" and subtitle.exists() and not result["replaced"]
    assert ledger.active_versions(lib.folder, web["id"])[keys[0 if first_failed else 1]]["tier"] == "web"
    if first_failed:
        assert conflict.read_bytes() == b"unrelated"
        conflict.unlink()
    elif interruption == "stale_source":
        Path(assets[1]["path"]).write_bytes(b"two")
    _, result, after, _ = _run(lib, c, assets)
    assert not result["issues"] and not after["issues"]
    assert [Path(r["destination"]).read_bytes() for r in after["rows"]] == [b"one", b"two"]
    assert not merged.exists() and not subtitle.exists()
    if web["id"] != c["id"]:
        assert {r["item"] for r in _replace_rows(lib) if r["collection"] == web["id"]} == set(keys)
    _, again, _, _ = _run(lib, c, assets)
    assert not again["issues"] and not again["written"] and not again["replaced"]


def test_merged_bd_can_take_over_the_shared_web_path(lib, merged_web):
    c, _, merged, subtitle = merged_web
    assets = _bd(lib, "GroupA", "S01E01-E02", b"both", "bd")
    _, result, after, _ = _run(lib, c, assets)
    assert not result["issues"] and result["published"] == ["S01E01", "S01E02"]
    assert merged.read_bytes() == b"both" and not subtitle.exists()
    assert [(r["tier"], r["destination"]) for r in after["rows"]] == [("bdrip", str(merged))] * 2


def test_a_second_registration_of_one_episode_cannot_release_a_shared_file(lib, merged_web):
    from backend.media.adoption import adopt

    web, _, merged, subtitle = merged_web
    partial = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    adopt(lib.folder, lib._config_for(partial), partial, [
        {"key": "S01E01", "path": merged, "tier": "web"}
    ])
    with lib.store.tx() as run:
        run("UPDATE collections SET state='deleted' WHERE id=?", (partial["id"],))
    single = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False, "pack": "bd"})
    first = _bd(lib, "GroupA", "S01E01", b"one", "bd")
    _, result, _, _ = _run(lib, single, first)
    assert not result["issues"] and not result["replaced"]
    assert merged.read_bytes() == b"web" and subtitle.exists()
    full = lib.create(WORK, "aired", _targets("S01E01", "S01E02"), {"preview": False, "pack": "bd"})
    _, result, _, _ = _run(lib, full, first + _bd(lib, "GroupA", "S01E02", b"two", "bd"))
    assert not result["issues"] and not merged.exists() and not subtitle.exists()
    assert not ledger.active_versions(lib.folder, web["id"])
    assert not ledger.active_versions(lib.folder, partial["id"])


def test_unmarked_file_never_deletes_an_installed_bd(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    plan, _, _, _ = _run(lib, c, _bd(lib, "GroupA", "S01E01", b"A", "tr_a"))
    dest = Path(plan["rows"][0]["destination"])
    plain = _file(lib, "Hoshi Archive - S01E01.mkv", b"plain", "tr_x", "unknown", "Hoshi Archive")
    plan, result, _, _ = _run(lib, c, [plain])
    # 看不出片源的新文件不会继承旧版的 BD 身份去删除已入库的 BD。
    assert "replaces" not in plan["rows"][0]
    assert not result["replaced"]
    assert dest.read_bytes() == b"A"


def _web_then_bd_plan(lib, name_suffix=".mkv"):
    web = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    name = "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    web_assets = [
        _file(lib, name + name_suffix, b"web", "tr_web", "web", name),
        _file(lib, name + ".chs.ass", ASS, "tr_web", "web", name),
    ]
    web_plan, _, _, _ = _run(lib, web, web_assets)
    bd = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False, "pack": "bd"})
    bd_assets = _bd(lib, "VCB-Studio", "S01E01", b"bd", "tr_bd")
    return web, web_plan, bd, bd_assets


def test_failed_publish_puts_the_old_files_back(lib, monkeypatch):
    web, web_plan, bd, bd_assets = _web_then_bd_plan(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    old_files = {p: p.read_bytes() for p in dest.parent.iterdir()}
    real_write = publish._write

    def failing(data_dir, config, root, src, dst, expected, mode):
        if Path(dst).suffix == ".mkv":
            raise OSError(28, "No space left on device")
        return real_write(data_dir, config, root, src, dst, expected, mode)

    monkeypatch.setattr(publish, "_write", failing)
    _, result, _, _ = _run(lib, bd, bd_assets)
    assert [i["code"] for i in result["issues"]] == ["NO_SPACE"]
    assert not result["replaced"]
    # 新版没写成：同路径的旧正片放回原处，旧字幕和台账都不变。
    assert {p: p.read_bytes() for p in dest.parent.iterdir()} == old_files
    with operations_db(lib.folder) as db:
        assert db.execute(
            "SELECT state FROM episode_versions WHERE collection=?", (web["id"],)
        ).fetchone()[0] == "installed"
        assert db.execute("SELECT phase FROM replace_jobs").fetchone()[0] == "restored"
    assert not _replace_rows(lib)

    monkeypatch.setattr(publish, "_write", real_write)
    _, result, _, _ = _run(lib, bd, bd_assets)
    assert not result["issues"] and result["replaced"]
    assert dest.read_bytes() == b"bd"
    assert _videos(dest.parent) == [dest.name]


def test_finish_job_os_error_is_reported_and_nothing_counts_as_replaced(lib, monkeypatch):
    _, _, bd, bd_assets = _web_then_bd_plan(lib)

    def broken(*_a, **_k):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(replace, "finish_job", broken)
    _, result, _, _ = _run(lib, bd, bd_assets)
    assert result["published"] == ["S01E01"]
    assert result["replaced"] == []
    assert result["issues"] == [
        {"key": "S01E01", "code": "WRITE_FAILED", "message": f"替换旧版本时无法处理旧文件 ({errno.EIO})"}
    ]


def test_unexpected_error_still_puts_old_files_back_before_propagating(lib, monkeypatch):
    _, web_plan, bd, bd_assets = _web_then_bd_plan(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    old_files = {p: p.read_bytes() for p in dest.parent.iterdir()}
    real_write = publish._write

    def crash(data_dir, config, root, src, dst, expected, mode):
        if Path(dst).suffix == ".mkv":
            raise RuntimeError("unexpected")
        return real_write(data_dir, config, root, src, dst, expected, mode)

    monkeypatch.setattr(publish, "_write", crash)
    with pytest.raises(RuntimeError):
        _run(lib, bd, bd_assets)
    assert {p: p.read_bytes() for p in dest.parent.iterdir()} == old_files
    with operations_db(lib.folder) as db:
        assert db.execute("SELECT phase FROM replace_jobs").fetchone()[0] == "restored"


def test_old_version_keeps_its_place_while_the_new_copy_is_made(lib, monkeypatch):
    web, web_plan, bd, bd_assets = _web_then_bd_plan(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    old_files = {p: p.read_bytes() for p in dest.parent.iterdir()}
    bd_assets = _bd(lib, "VCB-Studio", "S01E01", b"bd", "tr_bd", extra=b"OP")
    c = lib.collection(bd["id"])
    cfg = lib._config_for(c)
    # 正片要复制，特典能直接链接，但要等旧版本换下来才放进去。
    link = publish._link
    monkeypatch.setattr(publish, "_link", lambda src, dst, mode: src.name == "NCOP1.mkv" and link(src, dst, mode))
    queue = StagingQueue(lib.folder, cfg, deferred=True)

    def publish_once():
        plan = workflow.build_plan(lib.folder, cfg, c, bd_assets, c["decisions"])
        return publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock, stager=queue.stager(c))

    # 等待、出错和复制期间，同名的旧正片和它的字幕都留在原处。
    copy = publish.copy_to_staging

    def damaged_copy(src, tmp):
        copy(src, tmp)
        st = tmp.stat()
        tmp.write_bytes(b"xx")
        # 文件系统的时间精度可能不足以区分连续两次等长写入。
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))

    monkeypatch.setattr(publish, "copy_to_staging", damaged_copy)
    first = publish_once()["staging"]
    assert first[0] == "S01E01" and first[1].startswith("extra:")
    assert {p: p.read_bytes() for p in dest.parent.iterdir()} == old_files
    assert queue.write()
    assert [i["code"] for i in publish_once()["issues"]] == ["COPY_VERIFY"]
    monkeypatch.setattr(publish, "copy_to_staging", copy)
    queue.run(staging.next_job(lib.folder, 60, {})[0]["id"])
    assert {p: p.read_bytes() for p in old_files} == old_files
    with operations_db(lib.folder) as db:
        assert not db.execute("SELECT * FROM replace_jobs").fetchall()
    # 新文件就绪后只剩改名。
    monkeypatch.setattr(publish, "copy_to_staging", lambda *a: pytest.fail("不应再复制"))
    result = publish_once()
    assert not result["issues"] and result["published"] == ["S01E01"]
    assert [r["key"] for r in result["replaced"]] == ["S01E01"]
    assert dest.read_bytes() == b"bd" and _replace_rows(lib)
    assert (dest.parent / "Other" / "NCOP1.mkv").read_bytes() == b"OP"


def _staged_replacement(lib, subtitle=False, *, large=False):
    _, web_plan, bd, bd_assets = _web_then_bd_plan(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    c = lib.collection(bd["id"])
    cfg = lib._config_for(c)
    if large:
        video = Path(bd_assets[0]["path"])
        video.write_bytes(b"bd" * 32768)
        bd_assets[0]["size"] = video.stat().st_size
    if subtitle:
        data = ASS.replace("你好", "新版") + ("\n;" + " " * 65536 if large else "")
        bd_assets.append(_file(
            lib, Path(bd_assets[0]["relative"]).stem + ".chs.ass", data,
            "tr_bd", "bdrip", bd_assets[0]["release"],
        ))
    plan = workflow.build_plan(lib.folder, cfg, c, bd_assets, c["decisions"])
    ops = [f for f in plan["files"] if f["key"] == "S01E01"]
    video = next(f for f in ops if f["kind"] == "video")
    job = replace.begin_episode(
        lib.folder, cfg, c, "S01E01", video["replaces"], ops=ops,
        tier="bdrip", version_id=video["version_id"],
    )
    assert not dest.exists()
    return bd, bd_assets, dest, cfg, ops, job


def _install_before_crash(lib, cfg, ops, job, kind):
    op = next(f for f in ops if f["kind"] == kind)
    dst = Path(op["destination"])
    publish._write(
        lib.folder, cfg, Path(cfg["tv_root"]), Path(op["source"]), dst, op["stamp"], "copy",
    )
    saved = next(
        Path(s["moved"]) for g in job["plan"]["groups"] for s in g["files"] if s["path"] == str(dst)
    )
    return dst, saved


@pytest.mark.parametrize("after_commit", [False, True], ids=["staged", "deleting"])
def test_recovery_keeps_old_video_when_new_install_changed(lib, monkeypatch, after_commit):
    bd, _, _, cfg, ops, job = _staged_replacement(lib)
    dest, old = _install_before_crash(lib, cfg, ops, job, "video")
    assert dest.read_bytes() == b"bd" and old.read_bytes() == b"web"
    if after_commit:
        def interrupt(*args):
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(replace, "_remove", interrupt)
            with pytest.raises(InterruptedError):
                replace.finish_job(lib.folder, job["id"])
    dest.write_bytes(b"")
    with pytest.raises(MediaError) as conflict:
        replace.recover_jobs(lib.folder, bd["id"])
    assert conflict.value.code == "TARGET_CONFLICT"
    assert dest.read_bytes() == b"" and old.read_bytes() == b"web"
    if not after_commit:
        assert not _replace_rows(lib)
        dest.unlink()
        assert replace.recover_jobs(lib.folder, bd["id"]) == [("restored", [])]
        assert dest.read_bytes() == b"web"


@pytest.mark.parametrize("kind", ["subtitle", "video"])
def test_recovery_rechecks_same_stamp_copy_before_deleting(lib, kind):
    bd, _, _, cfg, ops, job = _staged_replacement(lib, subtitle=kind == "subtitle")
    dest, old = _install_before_crash(lib, cfg, ops, job, kind)
    prior = old.read_bytes()
    st = dest.stat()
    edited = b"x" * st.st_size
    dest.write_bytes(edited)
    os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(MediaError) as conflict:
        replace.recover_jobs(lib.folder, bd["id"])
    assert conflict.value.code == "TARGET_CONFLICT"
    assert dest.read_bytes() == edited and old.read_bytes() == prior


@pytest.mark.parametrize("kind", ["subtitle", "video"])
def test_recovery_rechecks_unsampled_bytes_before_deleting(lib, kind):
    bd, _, _, cfg, ops, job = _staged_replacement(lib, subtitle=kind == "subtitle", large=True)
    dest, old = _install_before_crash(lib, cfg, ops, job, kind)
    prior = old.read_bytes()
    st = dest.stat()
    with dest.open("r+b") as out:
        out.seek(8192)
        out.write(b"edit")
    os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(MediaError) as conflict:
        replace.recover_jobs(lib.folder, bd["id"])
    assert conflict.value.code == "TARGET_CONFLICT"
    assert dest.read_bytes()[8192:8196] == b"edit" and old.read_bytes() == prior


def test_recovery_keeps_edited_subtitle_and_old_copy(lib):
    bd, _, _, cfg, ops, job = _staged_replacement(lib, subtitle=True)
    dest, old = _install_before_crash(lib, cfg, ops, job, "subtitle")
    dest.write_bytes(b"personal subtitle")
    with pytest.raises(MediaError) as conflict:
        replace.recover_jobs(lib.folder, bd["id"])
    assert conflict.value.code == "TARGET_CONFLICT"
    assert dest.read_bytes() == b"personal subtitle" and old.read_bytes() == ASS.encode()
    assert not _replace_rows(lib)


def test_interrupted_replacement_is_undone_then_redone(lib):
    # 模拟进程在旧文件移开之后、新文件写入之前退出。
    bd, bd_assets, dest, cfg, _, _ = _staged_replacement(lib)
    _run(lib, bd, bd_assets)  # Recovery puts the old file back first.
    _, result, _, report = _run(lib, bd, bd_assets)
    assert not result["issues"]
    assert dest.read_bytes() == b"bd"
    assert report["complete"] is True
    staging = Path(cfg["tv_root"]) / ".anime-bd-staging"
    assert not list(staging.glob("replace-*"))
    with operations_db(lib.folder) as db:
        phases = sorted(r[0] for r in db.execute("SELECT phase FROM replace_jobs"))
    assert phases == ["done", "restored"]


def test_old_file_changed_after_preview_keeps_it_and_its_subtitles(lib):
    web, web_plan, bd, bd_assets = _web_then_bd_plan(lib, ".mp4")
    old = Path(web_plan["rows"][0]["destination"])
    c = lib.collection(bd["id"])
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, bd_assets, c["decisions"])
    assert plan["rows"][0]["replaces"]
    with old.open("ab") as stream:
        stream.write(b" edited by hand")
    result = publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock)
    assert result["published"] == ["S01E01"] and not result["replaced"]
    # 被外部改过的旧正片整组保留：字幕不删，台账不改。
    assert old.read_bytes() == b"web edited by hand"
    assert len([p for p in old.parent.iterdir() if p.suffix == ".ass"]) == 1
    with operations_db(lib.folder) as db:
        assert db.execute(
            "SELECT state FROM episode_versions WHERE collection=?", (web["id"],)
        ).fetchone()[0] == "installed"
    assert not _replace_rows(lib)


def test_three_pack_swaps_in_one_collection_leave_one_clean_op(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    packs = [
        _bd(lib, group, "S01E01", group.encode(), "tr_" + group, extra=b"OP-" + group.encode())
        for group in ("A", "B", "C")
    ]
    plan, _, _, _ = _run(lib, c, packs[0])
    other = Path(plan["rows"][0]["destination"]).parent / "Other"
    assets = list(packs[0])
    for group, pack in zip(("B", "C"), packs[1:]):
        # 旧包仍在做种，新包整季替换：旧 OP 不会被写回，新 OP 用干净的原名。
        assets += pack
        _, result, _, _ = _run(lib, c, assets)
        assert not result["issues"], result["issues"]
        assert sorted(p.name for p in other.iterdir()) == ["NCOP1.mkv"]
        assert (other / "NCOP1.mkv").read_bytes() == b"OP-" + group.encode()
    _, again, _, report = _run(lib, c, assets)
    assert not again["replaced"] and not again["issues"]
    assert sorted(p.name for p in other.iterdir()) == ["NCOP1.mkv"]
    assert (other / "NCOP1.mkv").read_bytes() == b"OP-C"
    assert report["complete"] is True


def test_web_v2_revision_never_removes_extras(lib):
    from backend.media.core import stamp, token
    from backend.media.publish import _path_key
    from backend.media.replace import doomed_extras

    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False}, kind="tracking")
    extra = Path(lib._config_for(c)["tv_root"]) / "Hoshi Archive" / "S01" / "Other" / "NCOP1.mkv"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"op")
    report = {
        "extras": [
            {
                "relative": "NCOP1.mkv",
                "type": "extra",
                "transfer_id": "tr_v1",
                "extra_season": 1,
                "destination": str(extra),
                "source": "/dl/v1/NCOP1.mkv",
                "published": True,
            }
        ]
    }
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"]))
    with operations_db(lib.folder) as db:
        db.execute(
            "INSERT INTO writes VALUES(?,?,?,'done')",
            (_path_key(extra), "/dl/v1/NCOP1.mkv", token(stamp(extra))),
        )
        for transfer, tier, version in (("tr_v1", "web", "v1"), ("tr_v2", "web", "v2")):
            ledger.record_installed_version(
                db, c["id"], "S01E01", source=f"/dl/{version}.mkv", dest="/tv/e1.mkv",
                tier=tier, transfer_id=transfer, version_id="ver:" + version,
            )
    # 同组 WEB v2 洗集：v1 的特典保留。
    assert doomed_extras(lib.folder, c["id"], set()) == (set(), [])
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, c["id"], "S01E01", source="/dl/bd.mkv", dest="/tv/e1.mkv",
            tier="bdrip", transfer_id="tr_bd", version_id="ver:bd",
        )
    # 换成 BD 之后，v1 发行包在这一季的特典才会清理。
    assert doomed_extras(lib.folder, c["id"], set()) == (
        {str(extra)}, [(c["id"], "tr_v1", 1)]
    )


def test_sidecar_names_belong_only_to_their_own_video():
    from backend.media.replace import is_sidecar_name

    assert is_sidecar_name("NCOP", "NCOP.zh.ass")
    assert is_sidecar_name("NCOP", "NCOP.chi.forced.srt")
    assert is_sidecar_name("S01E01 - Hoshi", "S01E01 - Hoshi.1a2b3c4d.zh.sdh.ass")
    assert not is_sidecar_name("NCOP", "NCOP.alt.zh.ass")
    assert not is_sidecar_name("NCOP", "NCOP.alt.mkv")
    assert not is_sidecar_name("NCOP", "NCOP2.zh.ass")


def test_replaced_collection_still_installs_a_later_download(lib):
    web, _, bd, bd_assets = _web_then_bd_plan(lib)
    _run(lib, bd, bd_assets)
    name = "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    web_assets = [_file(lib, name + ".mkv", b"web", "tr_web", "web", name)]
    _, _, after, _ = _run(lib, web, web_assets)
    assert after["rows"][0]["status"] == "replaced"
    # 之后往旧片单里又下了一个 BD：照常参与选版并入库，不被「已换成 BD」吞掉。
    later = _bd(lib, "GroupZ", "S01E01", b"Z", "tr_z")
    _, result, after, _ = _run(lib, web, web_assets + later)
    assert result["published"] == ["S01E01"] and result["replaced"]
    assert after["rows"][0]["status"] == "published"
    assert Path(after["rows"][0]["destination"]).read_bytes() == b"Z"
    assert _replace_rows(lib) == [{"collection": bd["id"], "item": "S01E01"}]


def _outside(path, data=b"old"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _old_name(key):
    return f"{key}-Hoshi Archive 2023 {key}-[1080p][BDRIP][AV1.OPUS].mkv"


def _season_layout(lib, keys, extras=True):
    c = lib.create(WORK, "aired", _targets(*keys), {"preview": False})
    assets = [a for key in keys for a in _bd(lib, "VCB-Studio", key, f"bd-{key}".encode(), "tr_bd")]
    if extras:
        assets.append(_file(lib, "SPs/NCOP1.mkv", b"new-op", "tr_bd", "bdrip", "[VCB-Studio] Hoshi Archive"))
    c = lib.collection(c["id"])
    plan = workflow.build_plan(lib.folder, lib._config_for(c), c, assets, c["decisions"])
    season = Path(plan["rows"][0]["destination"]).parent
    return c, assets, season, season.parent


def test_bd_clears_outside_old_files_and_that_seasons_outside_extras(lib):
    keys = ("S01E01", "S01E02", "S01E03")
    c, assets, season, show = _season_layout(lib, keys)
    old = [_outside(season / _old_name(k)) for k in keys]
    old_sub = _outside(season / (Path(_old_name("S01E01")).stem + ".chs.ass"))
    gone = [
        _outside(show / "Other" / "S01-NCOP.mkv"),
        _outside(show / "Other" / "S01-EP02 Non Credit Insert Song.mkv"),
        _outside(season / "Other" / "Menu old.mkv"),
    ]
    kept = [
        _outside(show / "Other" / "S02-NCED.mkv"),
        _outside(show / "Other" / "Bonus.mkv"),
        _outside(show / "S02" / _old_name("S02E01")),
        _outside(season / "Hoshi Archive Notes.txt"),
    ]
    plan, result, after, report = _run(lib, c, assets)
    assert not result["issues"], result["issues"]
    assert [r["key"] for r in result["replaced"]][:3] == list(keys)
    # 外部放入的同集旧正片、它的字幕，以及这一季的外部特典都已清除。
    assert not any(p.exists() for p in [*old, old_sub, *gone])
    # 其他季、没有标明季的根目录特典和非视频文件都还在。
    assert all(p.exists() for p in kept)
    assert _videos(season) == sorted(Path(r["destination"]).name for r in plan["rows"])
    assert (season / "Other" / "NCOP1.mkv").read_bytes() == b"new-op"
    assert report["complete"] is True
    assert "extra_cleanup" not in after and "outside_extras" not in after
    [activity] = lib.store.all(
        "SELECT detail FROM audit WHERE action='replaced' AND collection_id=?", (c["id"],)
    )
    assert activity["detail"].startswith("已用 BD 版替换 3 集外部放入的版本")


def test_bd_already_in_place_clears_outside_old_files_later(lib):
    keys = ("S01E01", "S01E02")
    c, assets, season, show = _season_layout(lib, keys, extras=False)
    _run(lib, c, assets)
    # 下载已清理后才发现库里还有外部旧版：下一轮照样清掉。
    old = [_outside(season / _old_name(k)) for k in keys]
    op = _outside(show / "Other" / "S01-NCOP.mkv")
    _, result, after, report = _run(lib, c, [])
    assert not result["issues"], result["issues"]
    assert not any(p.exists() for p in [*old, op])
    assert all(Path(r["destination"]).read_bytes() == f"bd-{r['key']}".encode() for r in after["rows"])
    assert report["complete"] is True


def test_preview_counts_renamed_replacements_and_lets_old_extras_stay(lib, monkeypatch):
    keys = ("S01E01", "S01E02")
    c, assets, season, show = _season_layout(lib, keys)
    old = [_outside(season / _old_name(k)) for k in keys]
    old_sub = _outside(season / (Path(_old_name("S01E01")).stem + ".chs.ass"))
    op = _outside(show / "Other" / "S01-NCOP1.mkv", b"old-op")
    digest = _outside(show / "Other" / "S01-Digest 1.mkv", b"old-digest")
    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": assets})

    plan = lib.preview(c["id"])
    assert not plan["swaps"]
    found = plan["summary"]
    counts = {k: found[k] for k in ("added", "replaced", "kept", "conflicts", "extras_added")}
    assert counts == {"added": 0, "replaced": 2, "kept": 0, "conflicts": 0, "extras_added": 1}
    assert [r["old"][0]["path"] for r in found["replacements"]] == [str(p) for p in old]
    assert found["replacements"][0]["old_subtitles"] == [old_sub.name]
    assert (found["removed_files"], found["removed_subtitles"]) == (5, 1)
    assert found["removed_bytes"] == sum(p.stat().st_size for p in [*old, old_sub, op, digest])
    # 新发行包里有对应的片头，没有总集篇：移除后就没有了，要单独标出来。
    extras = {Path(x["path"]): (x["unique"], x["kept"]) for x in found["old_extras"]}
    assert extras == {op: (False, False), digest: (True, False)}

    lib.decide(c["id"], "keep_extras", {"files": [str(digest)]})
    with pytest.raises(HTTPException) as stale:
        lib.apply(plan["id"], plan["plan_version"])
    assert stale.value.status_code == 409
    plan = lib.preview(c["id"])
    extras = {Path(x["path"]): x["kept"] for x in plan["summary"]["old_extras"]}
    assert extras == {op: False, digest: True} and plan["summary"]["removed_files"] == 4

    # 确认以后旧特典换过内容：确认作废，照旧计划执行也不会删掉没见过的文件。
    approval.confirm(lib.folder, c["id"], plan)
    assert approval.check(lib.folder, c["id"], plan) == "active"
    op.write_bytes(b"another opening")
    assert approval.check(lib.folder, c["id"], lib.preview(c["id"])) == "stale"
    c = lib.collection(c["id"])
    result = publish.apply_plan(lib.folder, lib._config_for(c), c, plan, clock=lib.clock)
    assert not result["issues"] and result["published"] == list(keys)
    assert not any(p.exists() for p in [*old, old_sub])
    assert (op.read_bytes(), digest.read_bytes()) == (b"another opening", b"old-digest")


def test_partial_bd_keeps_the_rest_of_the_outside_season(lib):
    c, assets, season, show = _season_layout(lib, ("S01E01",), extras=False)
    old = {k: _outside(season / _old_name(k)) for k in ("S01E01", "S01E02", "S01E03")}
    op = _outside(show / "Other" / "S01-NCOP.mkv")
    plan, result, _, _ = _run(lib, c, assets)
    assert not result["issues"]
    assert "outside_extras" not in plan
    # 只换了第 1 集：其余外部旧集还在，所以这一季的外部特典也保留。
    assert not old["S01E01"].exists()
    assert old["S01E02"].exists() and old["S01E03"].exists() and op.exists()


def test_outside_file_on_the_new_name_is_replaced_not_a_conflict(lib):
    c, assets, season, _ = _season_layout(lib, ("S01E01",), extras=False)
    c = lib.collection(c["id"])
    plan = workflow.build_plan(lib.folder, lib._config_for(c), c, assets, c["decisions"])
    dest = Path(plan["rows"][0]["destination"])
    _outside(dest, b"hand-placed")
    _, result, _, _ = _run(lib, c, assets)
    assert not result["issues"], result["issues"]
    assert dest.read_bytes() == b"bd-S01E01"
    assert _videos(season) == [dest.name]
    assert not list((Path(lib._config_for(c)["tv_root"]) / ".anime-bd-staging").glob("replace-*"))


KOMADA = {
    "provider": "tmdb", "kind": "movie", "source_id": "1119211", "year": 2023,
    "title": "欢迎来到驹田蒸馏所", "original_title": "駒田蒸留所へようこそ",
    "english_title": "Komada – A Whisky Family",
    "aliases": ["Komada Jouryuusho e Youkoso", "Komada Jouryuujo e Youkoso"],
}
KOMADA_WEB = "[Nekomoe kissaten][Komada Jouryuujo e Youkoso][Movie][1080p][JPSC][v2].mp4"


def _komada(lib):
    c = lib.create(KOMADA, "aired", [{"key": "movie", "title": KOMADA["title"]}], {"preview": False})
    release = "[喵萌奶茶屋&VCB-Studio] 欢迎来到驹田蒸馏所 / Komada Jouryuujo e Youkoso 10-bit 1080p HEVC BDRip [MOVIE Fin]"
    name = "[Nekomoe kissaten&VCB-Studio] Komada Jouryuujo e Youkoso [Ma10p_1080p][x265_flac].mkv"
    bd = [_file(lib, name, b"bd", "tr_bd", "bdrip", release)]
    plan = workflow.build_plan(lib.folder, lib._config_for(c), c, bd, c["decisions"])
    return c, bd, Path(plan["rows"][0]["destination"]).parent


@pytest.mark.parametrize("later", [False, True])
def test_a_movie_bd_clears_the_old_file_another_tool_left_in_its_folder(lib, later):
    c, bd, folder = _komada(lib)
    if later:
        _run(lib, c, bd)  # 早就入库、下载也清理了的 BD：之后照样补清。
        bd = []
    old = _outside(folder / KOMADA_WEB)
    old_sub = _outside(folder / (Path(KOMADA_WEB).stem + ".zh.ass"))
    kept = [
        _outside(folder / name)
        for name in (
            "Other/[Nekomoe kissaten][Komada Jouryuujo e Youkoso][Tokuten].mkv",  # 新版里没有的旧特典
            "[Group][Komada Jouryuujo e Youkoso][PV][1080p].mkv",
            "[Group][Komada Jouryuujo e Youkoso][Movie 2][1080p].mkv",
            "[Group][Komada Jouryuujo e Youkoso][Director's Cut].mkv",
            "[Group][Komada Jouryuujo e Youkoso][part1].mkv",
            "Komada Jouryuujo e Youkoso - cd2.mkv",
            "Komada Jouryuujo e Youkoso (2015).mkv",
            "Another Film [1080p].mkv",
        )
    ]
    beside = _outside(folder.parent / KOMADA_WEB)  # 直接放在媒体库根目录里的不动
    plan, result, _, report = _run(lib, c, bd)
    assert not result["issues"], result["issues"]
    assert not old.exists() and not old_sub.exists()
    assert all(p.exists() for p in [*kept, beside])
    assert Path(plan["rows"][0]["destination"]).read_bytes() == b"bd"
    assert report["complete"] is True
    [activity] = lib.store.all(
        "SELECT detail FROM audit WHERE action='replaced' AND collection_id=?", (c["id"],)
    )
    assert activity["detail"] == "已用 BD 版替换外部放入的版本，删除 2 个旧文件"


LOVELIVE = {
    "provider": "tmdb", "kind": "movie", "source_id": "1154800", "year": 2025,
    "title": "LoveLive! 虹咲学园学园偶像同好会 完结篇 第2章",
    "english_title": "Love Live! Nijigasaki High School Idol Club Final Chapter Part 2",
    "aliases": ["Love Live! Nijigasaki Gakuen School Idol Doukoukai: Kanketsu-hen 2"],
}
LOVELIVE_OLD = "[Love Live! Nijigasaki Gakuen School Idol Doukoukai Kanketsuhen]"


@pytest.mark.parametrize("adopted, subtitled", [(False, True), (True, False), (True, True)])
def test_only_the_new_release_of_a_movie_stays(lib, adopted, subtitled):
    """虹咲 完结篇 第2章：新 Remux 入库后，旧 BDRip 的正片、字幕和特典都清掉，新版里没有的也清。"""
    from backend.media.adoption import adopt

    c = lib.create(LOVELIVE, "aired", [{"key": "movie", "title": "movie"}], {"preview": False})
    release = "[12GaugeShotgun] Love Live! Nijigasaki High School Idol Club Final Chapter Part 2 (2025) (BD Remux 1080p)"
    new = [
        _file(lib, release + ".mkv", b"remux", "tr_bd", "remux", release),
        _file(lib, "SPs/New Trailer.mkv", b"new reel", "tr_bd", "remux", release),
    ]
    if subtitled:
        new.append(_file(lib, release + ".chs.ass", ASS, "tr_bd", "remux", release))
    cfg = lib._config_for(c)
    folder = Path(workflow.build_plan(lib.folder, cfg, c, new, {})["rows"][0]["destination"]).parent
    head = folder / (LOVELIVE_OLD + "[02(Main Ver.)][BDRIP][1080P][H264_FLACx2]")
    old = _outside(Path(str(head) + ".mkv"))
    old_sub = _outside(Path(str(head) + ".zh.ass"))
    gone = [
        _outside(folder / (LOVELIVE_OLD + "[PV][BDRIP].mkv")),
        _outside(folder / "Other" / (LOVELIVE_OLD + "[Vol.02][Tokuten BD][SP01][Yu Sanpo].mkv")),
        _outside(folder / "Other/Subs/Yu Sanpo.zh.ass"),
        _outside(folder / "Trailers/Trailer 1.mp4"),
    ]
    kept = [_outside(folder / "Fonts.7z"), _outside(folder / "Other/readme.txt")]
    upper = _outside(folder.parent / "Other/别的电影的特典.mkv")
    if adopted:
        entry = {"key": "movie", "path": old, "tier": "bdrip", "release_group": ""}
        adopt(lib.folder, cfg, c, [entry])
    plan, result, after, report = _run(lib, c, new)
    assert not result["issues"], result["issues"]
    dest = Path(plan["rows"][0]["destination"])
    assert dest.read_bytes() == b"remux" and _videos(folder) == [dest.name]
    assert adopted or not old.exists()
    # 登记过的旧版被换掉时新文件沿用原名，旧字幕会接着给它用：新版自己有字幕才删旧的。
    if adopted and not subtitled:
        assert old_sub.read_bytes() == b"old"
    elif adopted:
        assert old_sub.read_text(encoding="utf-8") == ASS  # 同一个文件名，换成了新版的字幕
    else:
        assert not old_sub.exists()
    assert [p.name for p in gone if p.exists()] == []
    assert (folder / "Other/New Trailer.mkv").read_bytes() == b"new reel"
    assert all(p.exists() for p in [*kept, upper])
    assert not (folder / "Trailers").exists() and not (folder / "Other/Subs").exists()
    assert "outside_extras" not in after and report["complete"] is True


@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_a_file_registered_by_a_deleted_collection_as_well_is_replaced_once(lib, kind):
    """片单删掉重建后又从 Plex 登记了同一个文件：两条记录，文件只有一个。"""
    from backend.media.adoption import adopt

    work = KOMADA if kind == "movie" else WORK
    targets = [{"key": "movie", "title": "movie"}] if kind == "movie" else _targets("S01E01")
    key = targets[0]["key"]
    first = lib.create(work, "aired", targets, {"preview": False, "again": False})
    cfg = lib._config_for(first)
    folder = Path(cfg["movie_root"]) / "旧文件夹" if kind == "movie" else Path(cfg["tv_root"]) / "Old" / "S01"
    old = _outside(folder / ("Film [WEB-DL].mkv" if kind == "movie" else "Show - S01E01 [WEB-DL].mkv"))
    entry = {"key": key, "path": old, "tier": "web", "release_group": ""}
    adopt(lib.folder, cfg, first, [entry])
    with lib.store.tx() as run:
        run("UPDATE collections SET state='deleted' WHERE id=?", (first["id"],))
    second = lib.create(work, "aired", targets, {"preview": False})
    adopt(lib.folder, cfg, second, [entry])
    name = "Komada Jouryuujo e Youkoso [BDRip].mkv" if kind == "movie" else "Hoshi Archive - S01E01 [BDRip].mkv"
    bd = [_file(lib, name, b"bd", "tr_bd", "bdrip", name)]
    _, result, after, _ = _run(lib, second, bd)
    assert not result["issues"], result["issues"]
    assert result["published"] == [key] and after["rows"][0]["status"] == "published"
    assert old.read_bytes() == b"bd" and _videos(folder) == [old.name]
    assert not list(Path(lib._config_for(second)["movie_root" if kind == "movie" else "tv_root"]).glob(".anime-bd-staging/replace-*"))


def test_old_files_go_back_at_once_when_moving_them_aside_fails(lib, monkeypatch):
    from backend.media import replace
    from backend.media.adoption import adopt

    c = lib.create(LOVELIVE, "aired", [{"key": "movie", "title": "movie"}], {"preview": False})
    cfg = lib._config_for(c)
    old = _outside(Path(cfg["movie_root"]) / "旧文件夹" / "Film [WEB-DL].mkv")
    old_sub = _outside(old.with_name("Film [WEB-DL].zh.ass"))
    adopt(lib.folder, cfg, c, [{"key": "movie", "path": old, "tier": "web", "release_group": ""}])
    release = "[Group] Love Live! Nijigasaki High School Idol Club Final Chapter Part 2 (2025) [BDRip]"
    bd = [
        _file(lib, release + ".mkv", b"bd", "tr_bd", "bdrip", release),
        _file(lib, release + ".chs.ass", ASS, "tr_bd", "bdrip", release),
    ]
    real, moves = replace.os.replace, []

    def stumble(src, dst):
        if "replace-" in str(dst):
            moves.append(src)
            if len(moves) == 2:
                raise OSError(5, "I/O error")
        return real(src, dst)

    monkeypatch.setattr(replace.os, "replace", stumble)
    _, result, _, _ = _run(lib, c, bd)
    assert len(moves) == 2 and [i["code"] for i in result["issues"]] == ["WRITE_FAILED"]
    assert old.read_bytes() == b"old" and old_sub.read_bytes() == b"old"
    # 放回去的旧文件仍算登记过的，下一轮照常替换。
    _, result, _, report = _run(lib, c, bd)
    assert not result["issues"] and report["complete"] is True
    assert old.read_bytes() == b"bd" and old_sub.read_text(encoding="utf-8") == ASS


def _with_plex_files(lib, monkeypatch, paths):
    original = lib.collection
    monkeypatch.setattr(
        lib, "collection", lambda cid: {**original(cid), "plex_files": [str(p) for p in paths]}
    )


def test_a_movie_bd_goes_into_the_folder_plex_has_the_old_version_in(lib, monkeypatch):
    c, bd, unused = _komada(lib)
    root = unused.parent
    old = _outside(root / "驹田蒸馏所 WEB" / KOMADA_WEB)
    reel = _outside(old.parent / "Other/PV.mkv")
    fonts = _outside(old.parent / "Fonts.7z")
    spare = _outside(root / "驹田蒸馏所 备份" / KOMADA_WEB)  # 第二份旧版：清掉，文件夹也不留
    kept = [
        _outside(root / KOMADA_WEB),  # 直接放在媒体库根目录
        _outside(root / "认错的条目" / "Another Film [1080p].mkv"),
        _outside(lib.folder / "elsewhere" / KOMADA_WEB),  # 不在片单的媒体库里
    ]
    _with_plex_files(lib, monkeypatch, [*kept, old, spare, root / "没有了" / KOMADA_WEB])
    plan, result, _, report = _run(lib, c, bd)
    assert not result["issues"] and report["complete"] is True
    assert Path(plan["rows"][0]["destination"]).parent == old.parent
    assert _videos(old.parent) == [KOMADA["title"] + ".mkv"]
    assert fonts.exists() and not reel.exists() and not spare.parent.exists()
    assert not unused.exists() and all(p.exists() for p in kept)


def test_a_show_goes_into_the_folder_plex_has_it_in(lib, monkeypatch):
    c = lib.create(WORK, "aired", _targets("S02E01"), {"preview": False})
    tv = Path(lib._config_for(c)["tv_root"])
    first = _outside(tv / "HOSHI ARCHIVE" / "Season 1" / "Hoshi Archive S01E01.mkv")
    deep = _outside(tv / "分类" / "动画" / "Hoshi" / "S01" / "Hoshi Archive S01E01.mkv")
    _with_plex_files(lib, monkeypatch, [deep, first])
    plan, _, _, _ = _run(lib, c, _bd(lib, "VCB-Studio", "S02E01", b"bd", "tr_bd"))
    assert Path(plan["rows"][0]["destination"]).parent == tv / "HOSHI ARCHIVE" / "S02"
    assert first.exists() and deep.exists()


def test_plex_folders_of_another_work_or_chapter_are_not_used(lib):
    from backend.media.naming import show_naming

    c = lib.collection(lib.create(LOVELIVE, "aired", [{"key": "movie"}], {"preview": False})["id"])
    cfg = lib._config_for(c)
    root = Path(cfg["movie_root"]).resolve()
    name = "[Group] Love Live! Nijigasaki High School Idol Club Final Chapter Part {}.mkv"

    def folder(*paths):
        files = [str(_outside(root / p)) for p in paths]
        return show_naming(lib.folder, cfg, {**c, "plex_files": files}, root).folder

    assert folder() == folder("直接放在根目录.mkv") == LOVELIVE["title"]
    assert folder("第一章/" + name.format(1)) == LOVELIVE["title"]
    # 文件名说不出是哪部时听 Plex 的；有写明是这一章的就用那个。
    assert folder("虹咲/main.mkv") == "虹咲"
    assert folder("虹咲/main.mkv", "虹咲/b.mkv", "合集/第二章/" + name.format(2)) == str(Path("合集/第二章"))
    other = lib.create(KOMADA, "aired", [{"key": "movie"}], {"preview": False})
    with operations_db(lib.folder) as db:
        db.execute(
            "INSERT INTO published VALUES(?,?,?,?)",
            (other["id"], "movie", "x", str(root / "虹咲" / "驹田.mkv")),
        )
    assert folder("虹咲/main.mkv") == LOVELIVE["title"]


def test_reunite_uses_identical_movie_target_with_its_own_timestamp(lib, monkeypatch):
    from backend.media import naming, relocation

    c, bd, second = _komada(lib)
    old = _outside(second.parent / "驹田蒸馏所 WEB" / KOMADA_WEB)
    _outside(old.with_name("Fonts.7z"))
    _with_plex_files(lib, monkeypatch, [old])
    with monkeypatch.context() as before:
        before.setattr(naming, "_plex_folder", lambda *a: None)
        _run(lib, c, bd)
    c = lib.collection(c["id"])
    film = second / (KOMADA["title"] + ".mkv")
    twin = _outside(old.with_name(film.name), film.read_bytes())
    os.utime(twin, (1234567, 1234567))
    before = stamp(twin)
    lib._reunite_film(c, lib._config_for(c))
    assert relocation.pending(lib.folder, c["id"]) is None
    assert not film.exists() and stamp(twin) == before and twin.read_bytes() == b"bd"
    with operations_db(lib.folder) as db:
        assert publish.owns_file(db, twin)
        assert db.execute("SELECT dest FROM published WHERE collection=?", (c["id"],)).fetchone()[0] == str(twin)


def test_a_movie_published_into_a_second_folder_moves_back(lib, monkeypatch):
    """GBC 前篇：BD 曾另开了文件夹，老文件夹里只剩字体包。搬回去，台账和回执一起改。"""
    from backend.media import naming, relocation, retirement

    c, bd, second = _komada(lib)
    bd.append(_file(lib, "SPs/New Trailer.mkv", b"reel", "tr_bd", "bdrip", bd[0]["release"]))
    bd.append(_file(lib, Path(bd[0]["relative"]).stem + ".chs.ass", ASS, "tr_bd", "bdrip", bd[0]["release"]))
    old = _outside(second.parent / "驹田蒸馏所 WEB" / KOMADA_WEB)
    _outside(old.with_name("Fonts.7z"))
    _with_plex_files(lib, monkeypatch, [old])
    with monkeypatch.context() as before:  # 上一版的做法
        before.setattr(naming, "_plex_folder", lambda *a: None)
        _, _, after, report = _run(lib, c, bd)
    assert (second / (second.name + ".mkv")).exists() and [p.name for p in old.parent.iterdir()] == ["Fonts.7z"]
    c = lib.collection(c["id"])
    config = lib._config_for(c)
    proof = retirement._proof(lib.folder, c, after, bd, "tr_bd")
    retirement._receipt(lib.folder, c["id"], "source-proof:tr_bd", proof, "done")

    lib._reunite_film(c, config)
    title = KOMADA["title"]
    assert not second.exists()
    assert sorted(p.name for p in old.parent.iterdir()) == sorted(
        ["Fonts.7z", "Other", title + ".mkv", title + ".zh.ass"]
    )
    assert (old.parent / "Other/New Trailer.mkv").read_bytes() == b"reel"
    assert relocation.pending(lib.folder, c["id"]) is None
    assert relocation.former_folder(lib.folder, c) is None
    # 下载源清理之后再检查：仍是完成的，什么都不用重新入库。
    for asset in bd:
        Path(asset["path"]).unlink()
    _, result, after, report = _run(lib, c, [])
    assert not result["written"] and not result["issues"] and report["complete"] is True
    assert after["rows"][0]["destination"] == str(old.parent / (title + ".mkv"))
    assert after["rows"][0]["subtitle_satisfied"]
    report["transfers"] = [{"id": "tr_bd", "status": "retired"}]
    retirement.restore_report(lib.folder, c["id"], report)
    assert [x["published"] for x in report["extras"]] == [True] and report["complete"] is True
    [note] = lib.store.all("SELECT detail FROM audit WHERE action='relocated'")
    assert note["detail"] == "已搬回原来的文件夹「驹田蒸馏所 WEB」"


@pytest.mark.parametrize("known", ["former", "plex", "nowhere"])
def test_a_movie_moved_by_hand_is_followed(lib, monkeypatch, known):
    """GBC 前篇：用户自己把正片、字幕和花絮搬回了老文件夹。"""
    from backend.media import naming, relocation, retirement

    c, bd, second = _komada(lib)
    bd.append(_file(lib, "SPs/New Trailer.mkv", b"reel", "tr_bd", "bdrip", bd[0]["release"]))
    bd.append(_file(lib, Path(bd[0]["relative"]).stem + ".chs.ass", ASS, "tr_bd", "bdrip", bd[0]["release"]))
    home = second.parent / "驹田蒸馏所 WEB"
    if known == "former":
        _outside(home / "Fonts.7z")
        _with_plex_files(lib, monkeypatch, [_outside(home / KOMADA_WEB)])
    with monkeypatch.context() as before:
        before.setattr(naming, "_plex_folder", lambda *a: None)
        _, _, after, _ = _run(lib, c, bd)
    c, config = lib.collection(c["id"]), lib._config_for(c)
    proof = retirement._proof(lib.folder, c, after, bd, "tr_bd")
    retirement._receipt(lib.folder, c["id"], "source-proof:tr_bd", proof, "done")
    for asset in bd:
        Path(asset["path"]).unlink()
    title = KOMADA["title"]
    (home / "Other").mkdir(parents=True, exist_ok=True)
    for name in (title + ".mkv", title + ".zh.ass", "Other/New Trailer.mkv"):
        (second / name).rename(home / name)
    shutil.rmtree(second)
    monkeypatch.setattr(lib, "_plex_files", lambda c: [str(home / (title + ".mkv"))] if known == "plex" else [])
    before = sorted(p.name for p in home.rglob("*"))

    lib._follow_film(c, config)
    assert relocation.former_folder(lib.folder, c) is None  # 已经在老文件夹，或者文件没找到
    lib._reunite_film(c, config)
    _, result, after, report = _run(lib, c, [])
    assert sorted(p.name for p in home.rglob("*")) == before and not second.exists()
    notes = [r["detail"] for r in lib.store.all("SELECT detail FROM audit WHERE action='relocated'")]
    if known == "nowhere":
        assert notes == [] and not after["rows"][0]["published"]
        return
    assert notes == ["文件已被移到「驹田蒸馏所 WEB」，片单跟着更新"]
    assert not result["written"] and not result["issues"] and report["complete"] is True
    assert after["rows"][0]["destination"] == str(home / (title + ".mkv"))
    assert after["rows"][0]["subtitle_satisfied"]
    report["transfers"] = [{"id": "tr_bd", "status": "retired"}]
    retirement.restore_report(lib.folder, c["id"], report)
    assert [x["published"] for x in report["extras"]] == [True]
    lib._follow_film(c, config)  # 记录已经对上，不再重复
    assert len(lib.store.all("SELECT 1 FROM audit WHERE action='relocated'")) == 1


def test_another_file_of_the_same_name_is_not_taken_for_the_moved_film(lib, monkeypatch):
    c, bd, second = _komada(lib)
    _run(lib, c, bd)
    film = second / (second.name + ".mkv")
    copy = _outside(second.parent / "别处" / film.name, b"another film")
    film.unlink()
    monkeypatch.setattr(lib, "_plex_files", lambda c: [str(copy)])
    c = lib.collection(c["id"])
    lib._follow_film(c, lib._config_for(c))
    assert lib.store.all("SELECT 1 FROM audit WHERE action='relocated'") == []


def _publish(lib, c, assets):
    c = lib.collection(c["id"])
    batch = {"assets": assets, "transfers": [{"id": "tr_bd", "status": "ready"}]}
    config = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, config, c, assets, c["decisions"])
    return lib._publish_ready(c, config, batch, plan, [])


@pytest.mark.parametrize("name, subtitled", [(KOMADA_WEB, False), ("Film [Web-DL].mkv", True)])
def test_a_movie_bd_does_not_keep_the_name_of_the_web_version(lib, subtitled, name):
    """GBC 后篇：登记过的 WEB 版换成 BD 后，文件名还写着 [Web-DL]，看着像没换。"""
    from backend.media.adoption import adopt

    c, bd, _ = _komada(lib)
    if subtitled:
        bd.append(_file(lib, Path(bd[0]["relative"]).stem + ".chs.ass", ASS, "tr_bd", "bdrip", "BDRip"))
    cfg, title = lib._config_for(c), KOMADA["title"]
    folder = Path(cfg["movie_root"]) / "老文件夹"
    old = _outside(folder / name)
    _outside(old.with_suffix(".zh.ass"))
    other = [_outside(folder / (old.stem + " 2.mkv.txt")), _outside(folder / "Fonts.7z")]
    adopt(lib.folder, cfg, c, [{"key": "movie", "path": old, "tier": "web", "release_group": ""}])
    report, done = _publish(lib, c, bd)
    assert done and not report["issues"], report["issues"]
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [title + ".mkv", title + ".zh.ass", *(p.name for p in other)]
    )
    assert (folder / (title + ".mkv")).read_bytes() == b"bd"
    # 新版自己没有字幕时，旧字幕跟着改名，照样能用。
    assert (folder / (title + ".zh.ass")).read_text(encoding="utf-8") == (ASS if subtitled else "old")
    assert report["rows"][0]["destination"] == str(folder / (title + ".mkv"))
    # 下载源清理后再检查，不会再改名，也不用重新入库。
    for asset in bd:
        Path(asset["path"]).unlink()
    before = sorted(p.name for p in folder.iterdir())
    c = lib.collection(c["id"])
    lib._rename_film(c, cfg)
    report, done = _publish(lib, c, [])
    assert done and sorted(p.name for p in folder.iterdir()) == before
    notes = [r["detail"] for r in lib.store.all("SELECT detail FROM audit WHERE action='relocated'")]
    assert notes == [f"已改用新文件名「{title}.mkv」"]


def test_movies_that_were_not_replaced_keep_their_names(lib, monkeypatch):
    from backend.media import relocation
    from backend.media.adoption import adopt

    c, bd, _ = _komada(lib)
    cfg = lib._config_for(c)
    old = _outside(Path(cfg["movie_root"]) / "老文件夹" / "Film [Web-DL].mkv")
    adopt(lib.folder, cfg, c, [{"key": "movie", "path": old, "tier": "web", "release_group": ""}])
    assert relocation.inherited_name(lib.folder, cfg, lib.collection(c["id"])) is None
    # 要用的名字已经被另一个剪辑版本占着：BD 照常入库，名字先不动。
    taken = _outside(old.with_name(KOMADA["title"] + ".mkv"), b"another cut")
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "900.0" if Path(path) == taken else "1440.0"},
        },
    )
    report, done = _publish(lib, c, bd)
    assert done and not report["issues"], report["issues"]
    assert old.read_bytes() == b"bd" and taken.read_bytes() == b"another cut"
    assert relocation.pending(lib.folder, c["id"]) is None


def test_a_movie_stays_where_it_is_when_the_old_folder_cannot_take_it(lib, monkeypatch):
    from backend.media import naming

    c, bd, second = _komada(lib)
    old = _outside(second.parent / "驹田蒸馏所 WEB" / KOMADA_WEB)
    _outside(old.with_name("Fonts.7z"))
    _with_plex_files(lib, monkeypatch, [old])
    with monkeypatch.context() as before:
        before.setattr(naming, "_plex_folder", lambda *a: None)
        _run(lib, c, bd)
    other = _outside(old.with_name(KOMADA["title"] + ".mkv"), b"another file")
    c = lib.collection(c["id"])
    lib._reunite_film(c, lib._config_for(c))
    assert other.read_bytes() == b"another file"
    assert (second / (second.name + ".mkv")).read_bytes() == b"bd"


@pytest.mark.parametrize("seconds", ["1600.0", None])
def test_a_movie_file_of_another_length_is_another_cut(lib, monkeypatch, seconds):
    c, bd, folder = _komada(lib)
    old = _outside(folder / KOMADA_WEB)

    def probe(path, cfg, require_video=True):
        if Path(path).name == KOMADA_WEB and seconds is None:
            raise workflow.MediaError("PROBE_FAILED", "读不出来")
        length = seconds if Path(path).name == KOMADA_WEB else "1440.0"
        return {"streams": [{"codec_type": "video"}], "format": {"duration": length}}

    monkeypatch.setattr(workflow, "probe", probe)
    _, result, _, report = _run(lib, c, bd)
    assert result["published"] == ["movie"] and old.exists()
    assert report["complete"] is True


def test_only_files_of_the_same_chapter_are_old_versions():
    from backend.media.replace import external_keys

    second = {
        "targets": [{"key": "movie"}],
        "work": {
            "kind": "movie", "year": 2025,
            "title": "LoveLive! 虹咲学园学园偶像同好会 完结篇 第2章",
            "english_title": "Love Live! Nijigasaki High School Idol Club Final Chapter Part 2",
        },
    }
    head = "[Group] Love Live! Nijigasaki High School Idol Club Final Chapter Part "
    assert external_keys(head + "2 (2025) [WEB-DL].mkv", second, "") == ["movie"]
    for name in (
        head + "1 (2024) [BDRip].mkv",
        head + "2 Ver.3 (2025) [BDRip].mkv",
        # 章号只写成 [02]，名字里也没有「第 2 章」：认不准就不删。
        "[Love Live! Nijigasaki Gakuen School Idol Doukoukai Kanketsuhen][02(Main Ver.)][BDRIP].mkv",
    ):
        assert external_keys(name, second, "") == [], name
    assert external_keys(LOVELIVE_OLD + "[02(Main Ver.)][BDRIP].mkv", {**second, "work": LOVELIVE}, "") == ["movie"]
    # 写着同一章的别名，不因为另一个更长的别名以它开头就被当成系列名。
    cry = {
        "kind": "movie", "year": 2025, "title": "少女乐队的呐喊总集篇：嘿，未来",
        "original_title": "劇場版総集編 ガールズバンドクライ 【後編】 なぁ、未来。",
        "aliases": ["Girls Band Cry The Movie Part 2", "Girls Band Cry The Movie Part 2: Hey, Our Future"],
    }
    web = "[Nameless Fansub] Girls Band Cry The Movie Part {} Naa, Mirai. [Web-DL][1080p].mkv"
    assert external_keys(web.format(2), {**second, "work": cry}, "") == ["movie"]
    assert external_keys(web.format(1), {**second, "work": cry}, "") == []
    for chapter in ("[01]", "[03][1080P]", "[02][03]", "[02(Ver.3)]", ""):
        assert external_keys(LOVELIVE_OLD + chapter + "[BDRIP].mkv", {**second, "work": LOVELIVE}, "") == []


def test_outside_name_parsing_is_strict():
    from backend.media.replace import external_keys

    c = {"work": WORK, "targets": _targets("S01E01", "S01E02", "S01E05")}
    assert external_keys(_old_name("S01E01"), c, "S01") == ["S01E01"]
    assert external_keys("[Sakurato] Hoshi Archive [05][1080p].mkv", c, "S01") == ["S01E05"]
    assert external_keys("S01E01-S01E02 - Hoshi Archive.mkv", c, "S01") == [
        "S01E01",
        "S01E02",
    ]
    assert external_keys("S01E01.5 - Recap.mkv", c, "S01") == []
    assert external_keys("S01E01 vs S01E02.mkv", c, "S01") == []
    assert external_keys("S01-NCOP.mkv", c, "S01") == []
    assert external_keys("Hoshi Archive Special.mkv", c, "S01") == []


def test_vcb_ma10p_without_literal_bdrip_replaces_moozzi2_outside_files_and_extras(lib):
    planetarian = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "66754",
        "title": "星之梦",
        "original_title": "planetarian～ちいさなほしのゆめ～",
        "english_title": "planetarian: The Reverie of a Little Planet",
        "aliases": ["Planetarian Chiisana Hoshi no Yume"],
        "year": 2016,
    }
    lib.configure({"tv_folder_format": "title"})
    c = lib.create(planetarian, "aired", _targets("S01E01", "S01E02"), {"preview": False})
    show = Path(lib._config_for(c)["tv_root"]) / "星之梦"
    s1, s2, root_other = show / "S01", show / "S02", show / "Other"

    old_files = []
    for n, ep_tag in ((1, "01"), (2, "02 END")):
        stem = f"S01E0{n}-[Moozzi2] Planetarian Chiisana Hoshi no Yume - {ep_tag} (BD 1920x1080 x.264-10Bit Flac)"
        old_files.append(_outside(s1 / (stem + ".mkv"), f"moozzi2-{n}".encode()))
        old_files.append(_outside(s1 / (stem + ".zh.ass"), ASS.encode()))
    s1_root_extra = _outside(
        root_other / "S01-[Moozzi2] Planetarian Chiisana Hoshi no Yume [SP00] Menu (BD 1920x1080 x.264-10Bit Flac).mkv",
        b"old-menu",
    )
    recap = _outside(s1 / "S01E01.5 - Recap.mkv", b"recap")
    recap_sub = _outside(s1 / "S01E01.5.zh.ass", ASS.encode())
    s2_old = _outside(s2 / "S02E01-[Moozzi2] Planetarian - 01 (BD 1920x1080).mkv", b"s2")

    # VCB-Studio 常见种子/文件名不含字面 BDRip，仅含压制组、Ma10p_1080p 与 x265_flac。
    release = "[VCB-Studio] planetarian ~The Reverie of a Little Planet~ [Ma10p_1080p]"
    assets = []
    for n in (1, 2):
        base = f"[VCB-Studio] planetarian ~The Reverie of a Little Planet~ [0{n}][Ma10p_1080p][x265_flac]"
        assets.append(_file(lib, base + ".mkv", f"vcb-{n}".encode(), "tr_vcb", "unknown", release))
        assets.append(_file(lib, base + ".sc.ass", ASS, "tr_vcb", "unknown", release))
    assets.append(
        _file(
            lib,
            "SPs/[VCB-Studio] planetarian ~The Reverie of a Little Planet~ [Menu][Ma10p_1080p][x265_flac].mkv",
            b"vcb-menu",
            "tr_vcb",
            "unknown",
            release,
        )
    )

    _, result, after, report = _run(lib, c, assets)
    assert not result["issues"], result["issues"]
    assert result["published"] == ["S01E01", "S01E02"]
    assert [r["key"] for r in result["replaced"]] == ["S01E01", "S01E02", "extras"]
    assert not any(p.exists() for p in [*old_files, s1_root_extra])
    assert sorted(p.name for p in s1.iterdir() if p.is_file()) == [
        "S01E01 - 星之梦 (2016).mkv",
        "S01E01 - 星之梦 (2016).zh.ass",
        "S01E01.5 - Recap.mkv",
        "S01E01.5.zh.ass",
        "S01E02 - 星之梦 (2016).mkv",
        "S01E02 - 星之梦 (2016).zh.ass",
    ]
    assert (s1 / "S01E01 - 星之梦 (2016).mkv").read_bytes() == b"vcb-1"
    assert (
        s1 / "Other" / "[VCB-Studio] planetarian ~The Reverie of a Little Planet~ [Menu][Ma10p_1080p][x265_flac].mkv"
    ).read_bytes() == b"vcb-menu"
    assert recap.read_bytes() == b"recap" and recap_sub.is_file()
    assert s2_old.read_bytes() == b"s2"
    assert report["complete"] is True
    assert "outside_extras" not in after


def test_retired_bd_recorded_as_unknown_tier_recovers_from_source_and_cleans_outside(lib):
    lib.configure({"tv_folder_format": "title"})
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    release = "[VCB-Studio] Hoshi Archive [Ma10p_1080p]"
    assets = [
        _file(
            lib,
            "[VCB-Studio] Hoshi Archive [01][Ma10p_1080p][x265_flac].mkv",
            b"vcb-1",
            "tr_vcb",
            "unknown",
            release,
        )
    ]
    plan, _, _, _ = _run(lib, c, assets)
    season = Path(plan["rows"][0]["destination"]).parent

    # 模拟此前旧版本入库时将 episode_versions.tier 错记为 unknown、且下载源已清理的状态。
    with operations_db(lib.folder) as db:
        db.execute(
            "UPDATE episode_versions SET tier='unknown' WHERE collection=?", (c["id"],)
        )
    old_mkv = _outside(season / "S01E01-[Moozzi2] Hoshi Archive - 01 (BD 1920x1080).mkv")
    old_sub = _outside(
        season / "S01E01-[Moozzi2] Hoshi Archive - 01 (BD 1920x1080).zh.ass", ASS.encode()
    )
    old_menu = _outside(season.parent / "Other" / "S01-[Moozzi2] Hoshi Archive [SP00] Menu.mkv")

    _, result, after, report = _run(lib, c, [])
    assert not result["issues"], result["issues"]
    assert not old_mkv.exists() and not old_sub.exists() and not old_menu.exists()
    assert after["rows"][0]["tier"] == "bdrip"
    assert report["complete"] is True


def test_unmarked_bd_detected_from_lossless_audio_stream_clears_outside_old_files(
    lib, monkeypatch
):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [
                {"codec_type": "video", "codec_name": "hevc"},
                {"codec_type": "audio", "codec_name": "flac"},
            ],
            "format": {"duration": "1440.0"},
        },
    )
    lib.configure({"tv_folder_format": "title"})
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    s1 = Path(lib._config_for(c)["tv_root"]) / "Hoshi Archive" / "S01"
    old_same = _outside(s1 / "S01E01 - Hoshi Archive (2023).mkv", b"old-same")
    old_other = _outside(s1 / "S01E01-[Moozzi2] Hoshi Archive - 01.mkv", b"old-other")

    # 发行名写明 DVDRip 的识别为 dvd，FLAC 音轨也不能让它顶替旧文件。
    dvd = _file(lib, "Hoshi Archive - S01E01 (DVDRip FLAC).mkv", b"dvd", "tr_d", "unknown", "Hoshi Archive")
    cur = lib.collection(c["id"])
    plan = workflow.build_plan(lib.folder, lib._config_for(cur), cur, [dvd], cur["decisions"])
    assert plan["rows"][0]["tier"] == "dvd" and not plan["rows"][0].get("replaces")

    plain_flac = _file(lib, "Hoshi Archive - S01E01.mkv", b"new-flac", "tr_x", "unknown", "Hoshi Archive")
    _, result, after, report = _run(lib, c, [plain_flac])
    assert not result["issues"], result["issues"]
    assert result["replaced"] and not old_other.exists()
    assert old_same.read_bytes() == b"new-flac"
    assert after["rows"][0]["tier"] == "bdrip"
    assert report["complete"] is True


def test_outside_alias_season_dir_and_modified_after_preview_safeguard(lib):
    lib.configure({"tv_folder_format": "title"})
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    show = Path(lib._config_for(c)["tv_root"]) / "Hoshi Archive"
    alias = show / "Season 1"
    old_mkv = _outside(alias / "S01E01-[Moozzi2] Hoshi Archive - 01.mkv", b"old")
    old_sub = _outside(alias / "S01E01-[Moozzi2] Hoshi Archive - 01.zh.ass", ASS.encode())

    assets = _bd(lib, "VCB-Studio", "S01E01", b"bd-1", "tr_bd")
    cur = lib.collection(c["id"])
    cfg = lib._config_for(cur)
    plan = workflow.build_plan(lib.folder, cfg, cur, assets, cur["decisions"])
    assert plan["rows"][0]["replaces"]
    # 预览之后外部旧文件被改动：整组保留不删。
    with old_mkv.open("ab") as stream:
        stream.write(b" edited")
    result = publish.apply_plan(lib.folder, cfg, cur, plan, clock=lib.clock)
    assert not result["replaced"]
    assert old_mkv.read_bytes() == b"old edited" and old_sub.is_file()

    # 下一次刷新时旧文件未再变化，则正常清掉别名季目录里的旧文件。
    _, result, _, report = _run(lib, c, assets)
    assert not result["issues"]
    assert result["replaced"] and not old_mkv.exists() and not old_sub.exists()
    assert (show / "S01" / "S01E01 - Hoshi Archive (2023).mkv").read_bytes() == b"bd-1"
    assert report["complete"] is True
