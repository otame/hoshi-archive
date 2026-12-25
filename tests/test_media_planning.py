"""文件识别、冲突处理与媒体入库计划。"""

import json
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from media_fixtures import ASS, WORK, _run, _targets, media_library  # noqa: F401
from media_fixtures import _file as media_file
from media_fixtures import _run as run_media

from backend.media import publish, retirement, source_files, workflow
from backend.media.core import MediaError, transfer_continuations
from backend.media.plan_summary import summarize
from backend.media.release_assets import association

SHOW = {"kind": "tv", "title": "Show"}


def _collection(*episodes, season=1, order="aired", specials=False):
    targets = [{"season": season, "episode": n} for n in episodes]
    if specials:
        targets.append({"season": 0, "episode": 1})
    return {"work": SHOW, "order": order, "targets": targets}


@pytest.fixture
def downloads(tmp_path):
    root = tmp_path / "dl"
    root.mkdir()

    def member(relative, data=b"release member", transfer="pack", **extra):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {"transfer_id": transfer, "relative": relative, "path": str(path), **extra}

    member.root = root
    return member


def _entries(downloads, collection, assets, decisions=None):
    found, issues, extras = source_files.source_entries(
        downloads.root.parent,
        {"download_root": str(downloads.root)},
        collection,
        assets,
        decisions or {},
        {f"S{t['season']:02d}E{t['episode']:02d}" for t in collection["targets"]},
    )
    summary = {
        key: [(item["relative"], item["keys"], item["reason"]) for item in items]
        for key, items in found.items()
    }
    return summary, issues, extras


def test_file_outside_the_download_roots_is_reported(downloads, tmp_path):
    outside = tmp_path / "elsewhere" / "Show - 01.mkv"
    outside.parent.mkdir()
    outside.write_bytes(b"x")
    asset = {"transfer_id": "pack", "relative": "Show - 01.mkv", "path": str(outside)}
    found, issues, _ = _entries(downloads, _collection(1), [asset])
    assert found == {}
    assert issues == [
        {
            "code": "PATH_ESCAPE",
            "message": "文件位于已配置的目录之外",
            "relative": "Show - 01.mkv",
        }
    ]


def test_partial_download_lists_the_ready_episode_once(downloads):
    ready = downloads("Show - 01.mkv")
    missing = downloads("Show - 04.mkv")
    Path(missing["path"]).unlink()
    waiting = [downloads("Show - 02.mkv", complete=False), downloads("Show - 03.mkv", size=999), missing]
    assets = [ready, {**ready, "transfer_id": "other"}, *waiting]
    found, issues, _ = _entries(downloads, _collection(1, 2, 3, 4), assets)
    assert found == {"S01E01": [("Show - 01.mkv", ["S01E01"], "selected_season")]}
    assert issues == [
        {"code": "FILE_UNAVAILABLE", "message": "等待下载文件就绪", "relative": item["relative"]}
        for item in waiting
    ]


def test_episode_links_resolve_a_missing_number_but_never_override_a_conflict(downloads):
    link = {"link_role": "episode", "link_target_keys": ["S01E03"], "episode_offset": 2}
    assets = [
        downloads("Show.mkv", release="Show [1080p]", **link),
        downloads("Show - 05.mkv", release="Show - 01 [1080p]", **link),
        downloads("Show.m4v", release="Show - 01 [1080p]", **link),
    ]
    found, issues, _ = _entries(downloads, _collection(1, 2, 3), assets)
    assert found == {"S01E03": [("Show.m4v", ["S01E03"], "episode_offset")]}
    assert [(i["asset_id"], i["code"], i["suggested"]) for i in issues] == [
        ("pack:Show.mkv", "MAPPING_REQUIRED", []),
        ("pack:Show - 05.mkv", "MAPPING_CONFLICT", []),
    ]


def test_fixed_season_link_takes_the_s2_video_and_its_subtitle(downloads):
    link = {"link_role": "episode", "link_target_keys": ["S01E03"], "release": "Show S2 - 01"}
    c = _collection(1, 2, 3)
    names = ("Show S2 - 01.mkv", "subs/Show S2 - 01 chs.ass")
    plain = [downloads(name, **link, episode_offset=2) for name in names]
    found, issues, _ = _entries(downloads, c, plain)
    assert found == {} and [i["code"] for i in issues] == ["MAPPING_CONFLICT"]

    fixed = [{**asset, "season_fixed": True} for asset in plain]
    found, issues, _ = _entries(downloads, c, fixed)
    assert found == {"S01E03": [(names[0], ["S01E03"], "episode_offset")]} and issues == []
    video = Path(fixed[0]["path"])
    assert association(
        names[1], [(video, "S01E03", names[0])], c, release=link["release"],
        continuations=transfer_continuations(fixed, c)["pack"],
    ) == video


def test_dvd_order_needs_a_dvd_marked_release(downloads):
    plain = downloads("Show - 01.mkv")
    marked = downloads("Show - 02 DVD order.mkv")
    tagged = downloads("Show - 03.mkv", order="dvd")
    found, issues, _ = _entries(
        downloads, _collection(1, 2, 3, order="dvd"), [plain, marked, tagged]
    )
    assert sorted(found) == ["S01E02", "S01E03"]
    assert [(i["code"], i["relative"]) for i in issues] == [
        ("MAPPING_REQUIRED", "Show - 01.mkv")
    ]


def test_only_leftover_unnumbered_sp_members_of_the_complete_pack_become_extras(downloads):
    c = _collection(1, specials=True)
    assets = [
        downloads("Specials/After the show.mkv"),
        downloads("SPs/Another story.mkv", transfer="other"),
        downloads("SPs/[01].mkv"),
        downloads("SPs/[12.5 Recap].mkv"),
        downloads("Unknown.mkv"),
        downloads("Show S01E01 OVA.mkv"),
        downloads("Show S00E01.mkv"),
    ]
    found, issues, extras = _entries(downloads, c, assets)
    assert set(found) == {"S00E01"}
    assert extras == [
        {"relative": "Specials/After the show.mkv", "type": "extra", "transfer_id": "pack"}
    ]
    assert {i["relative"] for i in issues} == {a["relative"] for a in assets[1:-1]}
    ova = next(i for i in issues if i["relative"] == "Show S01E01 OVA.mkv")
    assert ova["code"] == "MAPPING_REQUIRED" and ova["suggested"] == []


@pytest.mark.parametrize("specials", [[], ["SP01.mkv", "Show S00E01.mkv"]])
def test_unmatched_sp_member_stays_visible_if_special_is_missing_or_duplicated(downloads, specials):
    unlisted = downloads("SPs/Unlisted.mkv")
    assets = [unlisted, *(downloads(name) for name in specials)]
    _, issues, extras = _entries(downloads, _collection(1, specials=True), assets)
    assert [(i["code"], i["relative"]) for i in issues] == [
        ("MAPPING_REQUIRED", unlisted["relative"])
    ]
    assert not extras


def test_keys_outside_the_collection(downloads):
    single = downloads("Show - 05.mkv")
    double = downloads("Show S01E01-E02.mkv")
    manual = downloads("Show NCOP.mkv")
    found, issues, _ = _entries(
        downloads,
        _collection(1),
        [single, double, manual],
        {"mappings": {"Show NCOP.mkv": ["S01E09"]}},
    )
    assert found == {}
    # Nothing of this download is in the collection, which has to be said.
    silent = issues.pop()
    assert (silent["code"], silent["relative"]) == ("PACK_OUTSIDE", "Show - 05.mkv")
    assert "1 个视频认成了 S01E05" in silent["message"]
    assert issues == [
        {
            "code": "TARGET_OUTSIDE",
            "message": "选择范围中含有未收藏的集",
            "relative": rel,
            "asset_id": "pack:" + rel,
        }
        for rel in ("Show S01E01-E02.mkv", "Show NCOP.mkv")
    ]
    # A pack usually holds more episodes than were selected.
    found, issues, _ = _entries(downloads, _collection(1), [single, downloads("Show - 01.mkv")])
    assert list(found) == ["S01E01"] and issues == []


def test_non_video_members_become_extras_with_their_issues(downloads):
    disc = downloads("BDMV/index.bdmv")
    archive = downloads("Fonts.zip", data=b"not a zip archive")
    collection = {**_collection(1), "id": 7}
    found, issues, extras = _entries(downloads, collection, [disc, archive])
    assert found == {}
    assert extras == [
        {"relative": "BDMV/index.bdmv", "type": "disc", "transfer_id": "pack"},
        {"relative": "Fonts.zip", "type": "fonts", "transfer_id": "pack"},
    ]
    # The archive's own import issues pass through unchanged.
    assert issues == [
        {"code": "DISC_UNSUPPORTED", "message": "原盘待处理", "relative": "BDMV/index.bdmv"},
        {"code": "SUBTITLE_INVALID", "message": "字幕压缩包无效或所需的解包组件不可用"},
    ]


def _file(lib, relative, data, transfer, tier="web"):
    return media_file(lib, relative, data, transfer, tier, Path(relative).stem)


def _plan(lib, c, assets, decisions=None):
    c = lib.collection(c["id"])
    return workflow.build_plan(
        lib.folder, lib._config_for(c), c, assets, c["decisions"] if decisions is None else decisions
    )


def _publish(lib, c, assets):
    c = lib.collection(c["id"])
    plan = _plan(lib, c, assets)
    result = publish.apply_plan(lib.folder, lib._config_for(c), c, plan, clock=lib.clock)
    assert not result["issues"], result
    return plan


def _row(plan, key="S01E01"):
    return next(r for r in plan["rows"] if r["key"] == key)


@pytest.mark.integration
def test_two_files_for_one_episode_conflict(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    a = _file(lib, "[A] Hoshi Archive - 01 [1080p].mkv", b"a", "tr_a")
    b = _file(lib, "[B] Hoshi Archive - 01 [1080p].mkv", b"b", "tr_b")
    plan = _plan(lib, c, [a, b])
    row = _row(plan)
    assert (row["status"], row["downloaded"], row["published"]) == (
        "mapping_conflict",
        True,
        False,
    )
    assert row["covering_transfers"] == ["tr_a", "tr_b"]
    assert row["source"] is None and row["destination"] is None
    assert row["issues"] == [
        {
            "code": "MAPPING_CONFLICT",
            "message": "多个文件对应同一集，请确认或忽略其中一个",
            "key": "S01E01",
            "assets": [
                {
                    "relative": a["relative"],
                    "asset_id": "tr_a:" + a["relative"],
                    "duration_seconds": 1440.0,
                },
                {
                    "relative": b["relative"],
                    "asset_id": "tr_b:" + b["relative"],
                    "duration_seconds": 1440.0,
                },
            ],
        }
    ]
    assert plan["issues"] == row["issues"]
    assert plan["files"] == [] and plan["progress"]["downloaded"] == 1

    # 选定 A 入库也不能擅自决定 B 和 D 哪个应当替换它。
    _publish(lib, c, [a])
    d = _file(lib, "[D] Hoshi Archive - 01 [1080p].mkv", b"d", "tr_d")
    row = _row(_plan(lib, c, [b, d]))
    assert row["status"] == "mapping_conflict"
    assert [item["asset_id"] for item in row["issues"][0]["assets"]] == [
        "tr_b:" + b["relative"], "tr_d:" + d["relative"],
    ]


@pytest.mark.integration
def test_leftover_sp_keeps_its_external_audio(lib):
    c = lib.create(WORK, "aired", _targets("S00E01"), {"preview": False})
    special = _file(lib, "Hoshi Archive S00E01.mkv", b"episode", "tr")
    reel = _file(lib, "SPs/Behind the scenes.mkv", b"reel", "tr")
    audio = _file(lib, "SPs/Audio/Behind the scenes.jpn.mka", b"audio", "tr")
    plan = _plan(lib, c, [reel, audio, special])
    [extra] = [item for item in plan["extras"] if item["type"] == "extra"]
    assert extra["relative"] == reel["relative"]
    assert extra["external_audio"] == [audio["relative"]]


@pytest.mark.integration
def test_conflicting_destinations_only_probe_unmarked_files(lib, monkeypatch):
    c = lib.create(WORK, "aired", _targets("S01E01", "S01E02", "S01E03"), {"preview": False})
    unknown = _file(lib, "Hoshi Archive - 01.mkv", b"a", "tr", tier="unknown")
    broken = _file(lib, "Hoshi Archive - 02.mkv", b"b", "tr", tier="unknown")
    web = _file(lib, "Hoshi Archive - 03 [WEB-DL].mkv", b"c", "web")
    assets = [unknown, broken, web]
    for row in _plan(lib, c, assets)["rows"]:
        dest = Path(row["destination"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"someone else's file")

    probed = []

    def probe(path, cfg, require_video=True):
        name = Path(path).name
        probed.append(name)
        raise MediaError("PROBE_UNAVAILABLE" if name == unknown["relative"] else "PROBE_FAILED", "探测失败")

    monkeypatch.setattr(workflow, "probe", probe)
    plan = _plan(lib, c, assets)
    assert sorted(probed) == sorted([unknown["relative"], broken["relative"]])
    assert [r["status"] for r in plan["rows"]] == ["target_conflict", "probe_failed", "target_conflict"]
    assert [(i["key"], i["code"], i["message"]) for i in plan["issues"]] == [
        ("S01E01", "TARGET_CONFLICT", "目标文件已存在且内容不同"),
        ("S01E02", "PROBE_FAILED", "探测失败"),
        ("S01E03", "TARGET_CONFLICT", "目标文件已存在且内容不同"),
    ]


@pytest.mark.integration
def test_only_unchanged_mkv_reuses_tracks_and_external_segment_check(lib, monkeypatch):
    from backend.media import matroska

    c = lib.create(WORK, "aired", _targets("S01E01"), {})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    streams = [
        {"codec_type": "video"},
        {"codec_type": "subtitle", "index": 1, "tags": {"language": "zh-Hant"}},
    ]
    monkeypatch.setattr(workflow, "probe", lambda *a: {"streams": streams, "format": {"duration": "60"}})
    _, _, _, report = _run(lib, c, [ep])
    assert _row(report)["published"] and _row(report)["subtitle"]["id"] == "track:1"
    sub = _file(lib, "Hoshi Archive - 01.chs.ass", ASS, "tr")
    with monkeypatch.context() as patch:
        patch.setattr(workflow, "probe", lambda *a: pytest.fail("未变化的视频不再探测"))
        patch.setattr(matroska, "external_segments", lambda *a: pytest.fail("不再扫 MKV"))
        patch.setattr(matroska, "subtitle_languages", lambda *a: pytest.fail("不再读轨道"))
        row = _row(_plan(lib, c, [ep, sub]))
    assert row["duration_seconds"] == "60"
    assert row["subtitle"]["source"] == "sidecar"
    assert row["candidates"][0] == _row(report)["subtitle"]

    path = Path(ep["path"])
    replacement = path.with_suffix(".tmp")
    replacement.write_bytes(b"ep")
    st = path.stat()
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    replacement.replace(path)
    monkeypatch.setattr(matroska, "external_segments", lambda path, identity: ("u1", "u2"))
    with monkeypatch.context() as patch:  # 只有备选章节版本缺片段：照常可用，依赖仍然列出。
        patch.setattr(matroska, "alternate_segments", lambda path, identity: ("u1", "u2"))
        row = _row(_plan(lib, c, [ep, sub]))
        assert row["subtitle_satisfied"] and not row["issues"]
        assert [d["optional"] for d in row["dependencies"]] == [True, True]
    plan = _plan(lib, c, [ep, sub])
    row = _row(plan)
    assert row["status"] == "external_segments"
    assert row["dependencies"] == [
        {"kind": "matroska_segment", "uid": "u1"},
        {"kind": "matroska_segment", "uid": "u2"},
    ]
    assert row["issues"] == [
        {
            "code": "EXTERNAL_SEGMENTS",
            "message": "该 MKV 引用了外部片段，需保留原包结构并人工核对",
            "key": "S01E01",
        }
    ]
    assert plan["files"] == []


@pytest.mark.integration
def test_mkv_that_changes_during_probe_cannot_be_published(lib, monkeypatch):
    c = lib.create(WORK, "aired", _targets("S01E01"), {})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    probe = workflow.probe

    def changing(path, cfg):
        media = probe(path, cfg)
        Path(path).write_bytes(b"new content")
        return media

    monkeypatch.setattr(workflow, "probe", changing)
    plan = _plan(lib, c, [ep])
    assert _row(plan)["status"] == "source_changed"
    assert not plan["files"]


@pytest.mark.integration
def test_subtitle_replacement_requires_ownership_and_explicit_choice(lib, monkeypatch):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    sub = _file(lib, "Hoshi Archive - 01.chs.ass", ASS, "tr")
    plan = _plan(lib, c, [ep, sub])
    [side] = [f for f in plan["files"] if f["kind"] == "subtitle"]
    target = Path(side["destination"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ASS.replace("你好", "再见"), encoding="utf-8")
    decisions = {"subtitles": {"S01E01": _row(plan)["subtitle"]["id"]}}
    foreign = _plan(lib, c, [ep, sub], decisions=decisions)
    assert _row(foreign)["issues"] == [
        {"code": "TARGET_CONFLICT", "message": "媒体库已有其他版本的同名字幕", "key": "S01E01"}
    ]
    assert foreign["files"] == []

    monkeypatch.setattr(workflow, "subtitle_owned", lambda data_dir, side: True)
    assert _row(_plan(lib, c, [ep, sub], decisions={}))["status"] == "target_conflict"
    chosen = _plan(lib, c, [ep, sub], decisions=decisions)
    row = _row(chosen)
    assert (row["status"], row["subtitle_published"]) == ("ready", False)
    [side] = [f for f in chosen["files"] if f["kind"] == "subtitle"]
    assert side["replace_owned"] is True


@pytest.mark.integration
def test_same_name_subtitles_are_kept_or_replaced_episode_by_episode(lib):
    keys = ["S01E01", "S01E02"]
    c = lib.create(WORK, "aired", _targets(*keys), {"preview": False})
    assets = [
        _file(lib, f"Hoshi Archive - {key[-2:]}{suffix}", data, "tr")
        for key in keys
        for suffix, data in ((".mkv", key.encode()), (".chs.ass", ASS))
    ]
    sides = {
        f["key"]: Path(f["destination"]) for f in _plan(lib, c, assets)["files"] if f["kind"] == "subtitle"
    }
    sides["S01E01"].parent.mkdir(parents=True)
    sides["S01E01"].write_bytes(b"")
    other = ASS.replace("你好", "再见")
    sides["S01E02"].write_text(other, encoding="utf-8")

    _, result, plan, _ = run_media(lib, c, assets)
    assert not result["published"]
    conflicts = {r["key"]: r["subtitle_conflicts"][0] for r in plan["rows"]}
    empty, differs = (conflicts[key] for key in keys)
    assert empty["existing"]["size"] == 0 and empty["existing"]["problem"] == "文件是空的"
    assert differs["existing"]["preview"] == ["再见"] and differs["incoming"]["preview"] == ["你好"]
    assert differs["incoming"]["language"] == "zh-Hans" and not differs["keep_blocked"]

    def settle(action, conflict):
        pick = {k: conflict[k] for k in ("source_identity", "existing_identity")}
        return lib.decide(c["id"], action, {"conflicts": [pick]})

    with pytest.raises(HTTPException) as unusable:
        settle("keep_subtitle", empty)
    assert unusable.value.status_code == 409 and sides["S01E01"].read_bytes() == b""
    settle("replace_subtitle", empty)
    settle("keep_subtitle", differs)
    _, result, plan, _ = run_media(lib, c, assets)
    assert not result["issues"] and result["published"] == keys
    assert all(r["subtitle_published"] and not r["issues"] for r in plan["rows"])
    assert sides["S01E01"].read_text(encoding="utf-8") == ASS
    assert sides["S01E02"].read_text(encoding="utf-8") == other
    assert {p.suffix for p in sides["S01E01"].parent.iterdir()} == {".mkv", ".ass"}

    # 选过以后文件又变了：原来的选择作废，要重新决定。
    sides["S01E02"].write_text(ASS.replace("你好", "第三份"), encoding="utf-8")
    row = _row(_plan(lib, c, assets), "S01E02")
    assert (row["subtitle_satisfied"], row["subtitle_published"]) == (True, False)
    _, _, plan, _ = run_media(lib, c, assets)
    [again] = _row(plan, "S01E02")["subtitle_conflicts"]
    sides["S01E02"].write_text(other, encoding="utf-8")
    with pytest.raises(HTTPException) as stale:
        settle("replace_subtitle", again)
    assert stale.value.status_code == 409


@pytest.mark.integration
def test_corrected_subtitle_language_renames_the_unlabelled_file(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    assets = [
        _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr"),
        _file(lib, "Hoshi Archive - 01.full.ass", ASS, "tr"),
    ]
    _, _, plan, _ = run_media(lib, c, assets)
    [candidate] = _row(plan)["candidates"]
    assert candidate["language"] == "und" and not _row(plan)["subtitle_satisfied"]
    choice = {"key": "S01E01", "candidate_id": candidate["id"]}
    lib.decide(c["id"], "subtitle", choice)
    _, _, plan, _ = run_media(lib, c, assets)
    folder = Path(_row(plan)["destination"]).parent
    assert [p.name.split(".", 1)[1] for p in folder.glob("*.ass")] == ["und.ass"]

    lib.decide(c["id"], "subtitle", {**choice, "language": "zh-Hant"})
    _, result, plan, _ = run_media(lib, c, assets)
    assert not result["issues"] and _row(plan)["subtitle"]["language_source"] == "user"
    [side] = folder.glob("*.ass")
    assert ".und." not in side.name and side.read_text(encoding="utf-8") == ASS


@pytest.mark.integration
def test_confirmed_hard_subtitle_follows_the_file_until_it_is_replaced(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    episode = _file(lib, "Hoshi Archive - 01.mkv", b"burned-in", "tr", tier="bdrip")
    _, _, plan, _ = run_media(lib, c, [episode])
    before = _row(plan)
    assert before["published"] and not before["subtitle_satisfied"]
    c = lib.decide(c["id"], "hard_sub", {"key": "S01E01", "source_identity": before["source_identity"]})

    # 清理下载源以后，计划改看成品：路径和标识都变了，还是当时确认的那个视频。
    Path(episode["path"]).unlink()
    _, _, plan, _ = run_media(lib, c, [])
    row = _row(plan)
    assert row["source_identity"] != before["source_identity"]
    assert (row["subtitle_satisfied"], row["waived"], plan["progress"]["subtitled"]) == (True, False, 1)
    # 0.9.1 以前的确认没有记下文件，硬链接入库的照样认得出。
    legacy = {k: v for k, v in c["decisions"].items() if k != "hardsub_files"}
    assert legacy != c["decisions"] and _row(_plan(lib, c, [], legacy))["subtitle_satisfied"]

    dest = Path(row["destination"])
    dest.unlink()
    dest.write_bytes(b"no subtitle")
    for decisions in (None, legacy):
        assert not _row(_plan(lib, c, [], decisions))["subtitle_satisfied"]


@pytest.mark.integration
def test_partial_bd_upgrade_keeps_the_other_episodes_video_and_subtitle(lib, monkeypatch):
    keys = ["S01E01", "S01E02"]
    c = lib.create(WORK, "aired", _targets(*keys), {"preview": False})
    batch, results = {}, []
    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: batch)
    monkeypatch.setattr("backend.media.apply_plan",
                        lambda *a, **k: results.append(publish.apply_plan(*a, **k)) or results[-1])

    def install(*assets):
        batch["assets"] = list(assets)
        plan = lib.preview(c["id"])
        assert lib.apply(plan["id"], plan["plan_version"])["scheduled"]
        with lib.store.tx() as run:
            run("UPDATE collections SET lease='test',lease_until=? WHERE id=?", (lib.now() + 120, c["id"]))
        lib.refresh(c["id"], "test")
        result = results[-1]
        assert not result["issues"] and result["published"] == keys
        return plan, result

    name = "Hoshi Archive S01E01-E02"
    plan, _ = install(
        _file(lib, name + ".mkv", b"web", "web"),
        _file(lib, name + ".chs.ass", ASS, "web"),
    )
    merged = Path(_row(plan)["destination"])
    assert [row["mapping"] for row in plan["rows"]] == ["explicit", "explicit"]
    assert {Path(f["destination"]).name for f in plan["files"] if f["kind"] == "video"} == {
        "S01E01-E02 - Hoshi Archive (2023).mkv"
    }
    assert _row(plan, "S01E02")["destination"] == str(merged)
    [subtitle] = merged.parent.glob("*.ass")

    # A separate order for just episode one must leave this collection's pair intact.
    first = _file(lib, "Hoshi Archive S01E01 [BDRip].mkv", b"bd1", "bd1", "bdrip")
    single = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False, "pack": "bd"})
    batch["assets"] = [first]
    row = _row(lib.preview(single["id"]))
    assert row["status"] == "ready" and "replaces" not in row

    plan, result = install(first)
    assert merged.read_bytes() == b"web" and subtitle.is_file()
    assert "replaces" not in _row(plan) and not result["replaced"]
    assert Path(_row(plan)["destination"]).read_bytes() == b"bd1"

    # Only the second episode still needs the merged file. Once upgraded it can go.
    plan, result = install(_file(lib, "Hoshi Archive S01E02 [BDRip].mkv", b"bd2", "bd2", "bdrip"))
    assert [r["key"] for r in result["replaced"]] == ["S01E02"]
    videos = [Path(r["destination"]) for r in plan["rows"]]
    assert [video.read_bytes() for video in videos] == [b"bd1", b"bd2"]
    assert videos[1].name == videos[0].name.replace("S01E01", "S01E02")
    assert set(merged.parent.glob("*.mkv")) == set(videos)
    assert not merged.exists() and not subtitle.exists()


@pytest.mark.integration
def test_changed_content_at_a_published_extra_conflicts(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    op = _file(lib, "Hoshi Archive NCOP.mkv", b"op", "tr")
    [info] = _publish(lib, c, [ep, op])["extras"]
    target = Path(info["destination"])
    target.unlink()
    target.write_bytes(b"other")
    plan = _plan(lib, c, [ep, op])
    assert plan["issues"] == [
        {
            "code": "TARGET_CONFLICT",
            "message": "附属文件的目标位置已有其他内容",
            "relative": "Hoshi Archive NCOP.mkv",
        }
    ]
    [info] = plan["extras"]
    assert (info["destination"], info["published"], info["extra_season"]) == (
        str(target),
        False,
        1,
    )
    assert [f["kind"] for f in plan["files"]] == ["video"]


@pytest.mark.integration
def test_loose_subtitle_is_renamed_when_its_name_is_taken(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    notes = _file(lib, "Notes/Random.ass", ASS, "tr")
    [info] = _plan(lib, c, [ep, notes])["extras"]
    first = Path(info["destination"])
    assert first.parent.name == "Subtitles"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text("other", encoding="utf-8")
    plan = _plan(lib, c, [ep, notes])
    [info] = plan["extras"]
    second = Path(info["destination"])
    assert second.parent == first.parent and second != first and second.suffix == ".ass"
    assert first.read_text(encoding="utf-8") == "other"
    assert plan["issues"] == [] and info["published"] is False


@pytest.mark.integration
def test_extra_published_in_two_other_seasons_conflicts(lib):
    from backend.media.subtitles import database

    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    op = _file(lib, "Hoshi Archive NCOP.mkv", b"op", "tr")
    [info] = _plan(lib, c, [ep, op])["extras"]
    show = Path(info["destination"]).parent.parent.parent
    source = Path(op["path"]).resolve()
    with database(lib.folder) as db:
        for season in ("S02", "S03"):
            dest = show / season / "Other" / "Hoshi Archive NCOP.mkv"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"op")
            db.execute(
                "INSERT INTO writes VALUES(?,?,?,'done')",
                (publish._path_key(dest), str(source), "identity"),
            )
    plan = _plan(lib, c, [ep, op])
    assert plan["issues"] == [
        {
            "code": "TARGET_CONFLICT",
            "message": "该附属文件已有多个入库位置，请核对媒体库",
            "relative": "Hoshi Archive NCOP.mkv",
        }
    ]


# ---- 跨季故事篇目合集按篇名预排（纯虚构 2 季 52 集 9 篇目） ----

_ARC_WORK = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "990801",
    "title": "星海编年史",
    "romanized_titles": ["Starlight Chronicle"],
    "year": 2024,
}

# 季序与文件夹编号故意不一致：
# S01（24 集）= 文件夹 02/06/09/07（4+4+4+12）；
# S02（28 集）= 文件夹 01/03/04/05/08（14+4+4+4+2）。
_ARC_SPEC = [
    ("Storyline 02 銀白之谷", "银白之谷", 1, 1, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 06 绯红钟楼", "绯红钟楼", 1, 5, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 09 翡翠星港", "翡翠星港", 1, 9, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 07 晨曦要塞", "晨曦要塞", 1, 13, [f"第{n}话" for n in range(1, 13)]),
    ("Storyline 01 苍穹迷宫", "苍穹迷宫", 2, 1, [f"第{n}话" for n in range(1, 15)]),
    ("Storyline 03 琥珀航路", "琥珀航路", 2, 15, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 04 霜月前哨", "霜月前哨", 2, 19, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 05 暮光舰桥", "暮光舰桥", 2, 23, ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"]),
    ("Storyline 08 终末星图", "终末星图", 2, 27, ["前篇", "后篇"]),
]


def _arc_targets():
    rows = []
    for _, arc, season, start, parts in _ARC_SPEC:
        for offset, suffix in enumerate(parts):
            ep = start + offset
            rows.append(
                {
                    "key": f"S{season:02d}E{ep:02d}",
                    "season": season,
                    "episode": ep,
                    "title": f"{arc} {suffix}",
                }
            )
    rows.sort(key=lambda t: (t["season"], t["episode"]))
    return rows


def _arc_pack_assets(
    lib,
    *,
    skip_video=(),
    extra_folders=(),
    sub_renames=None,
    transfer="arcpack",
):
    """Build fictional 52-video + 52-subtitle multi-arc pack assets."""
    sub_renames = sub_renames or {}
    release = "[Orbit] Starlight Chronicle [BDRip 1080p]"
    assets = []
    specs = [(folder, len(parts)) for folder, _, _, _, parts in _ARC_SPEC] + list(extra_folders)
    for folder, count in specs:
        for idx in range(1, count + 1):
            if (folder, idx) not in skip_video:
                vrel = f"{folder}/[Orbit] Starlight Chronicle - {idx:02d} [1080p].mkv"
                assets.append(
                    {**_file(lib, vrel, f"v-{folder}-{idx}".encode(), transfer, "bdrip"), "release": release}
                )
            srel = sub_renames.get(
                (folder, idx),
                f"Subs/{folder}/{idx:02d}.chs.ass",
            )
            assets.append(
                {**_file(lib, srel, ASS, transfer, "bdrip"), "release": release}
            )
    return assets


def test_arc_episode_title_anchoring_maps_without_folder_arc_prefix():
    from backend.media.arc_mapping import plan_transfer_arcs

    targets = [
        {"key": "S01E01", "season": 1, "episode": 1, "title": "霜雪初降"},
        {"key": "S01E02", "season": 1, "episode": 2, "title": "迷雾深处"},
        {"key": "S02E01", "season": 2, "episode": 1, "title": "断裂之桥"},
        {"key": "S02E02", "season": 2, "episode": 2, "title": "黎明归途"},
    ]
    collection = {"work": _ARC_WORK, "order": "aired", "targets": targets}
    videos = [
        {"asset_id": "tr:Arc A/01 断裂之桥.mkv", "relative": "Arc A/01 断裂之桥.mkv"},
        {"asset_id": "tr:Arc A/02 黎明归途.mkv", "relative": "Arc A/02 黎明归途.mkv"},
        {"asset_id": "tr:Arc B/01 霜雪初降.mkv", "relative": "Arc B/01 霜雪初降.mkv"},
        {"asset_id": "tr:Arc B/02 迷雾深处.mkv", "relative": "Arc B/02 迷雾深处.mkv"},
    ]
    plan = plan_transfer_arcs(videos, collection)
    assert plan.active
    assert plan.video_mappings == {
        "tr:Arc A/01 断裂之桥.mkv": (["S02E01"], "arc_title"),
        "tr:Arc A/02 黎明归途.mkv": (["S02E02"], "arc_title"),
        "tr:Arc B/01 霜雪初降.mkv": (["S01E01"], "arc_title"),
        "tr:Arc B/02 迷雾深处.mkv": (["S01E02"], "arc_title"),
    }
    assert not plan.paused_videos


@pytest.mark.integration
def test_cross_season_arc_pack_premaps_52_videos_and_subtitles(lib, monkeypatch):
    from backend.transfers.season_pack import manifest_status

    targets = _arc_targets()
    c = lib.create(_ARC_WORK, "aired", targets, {"preview": True, "season_pack": True})
    assets = _arc_pack_assets(lib)
    video_paths = [a["relative"] for a in assets if a["relative"].endswith(".mkv")]
    assert manifest_status(video_paths, c, transfer_id="arcpack") == "season"

    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": assets})
    plan = lib.preview(c["id"])
    assert not plan["issues"]
    summary = plan["summary"]
    assert summary["added"] == 52 and summary["paused"] == 0
    assert summary["seasons"] == [
        {"season": 1, "total": 24, "videos": 24, "subtitles": 24, "paused": 0},
        {"season": 2, "total": 28, "videos": 28, "subtitles": 28, "paused": 0},
    ]
    assert len(summary["arc_mappings"]) == 9
    assert all(a["status"] == "matched" and a["videos"] == a["expected"] == a["subtitles"] for a in summary["arc_mappings"])
    videos = {f["key"]: f["source"] for f in plan["files"] if f["kind"] == "video"}
    subs = {f["key"]: f["source"] for f in plan["files"] if f["kind"] == "subtitle"}
    assert len(videos) == 52 and len(subs) == 52
    assert "Storyline 02 銀白之谷" in videos["S01E01"] and "Storyline 02 銀白之谷" in subs["S01E01"]
    assert "Storyline 01 苍穹迷宫" in videos["S02E01"] and "Storyline 01 苍穹迷宫" in subs["S02E01"]
    assert "Storyline 08 终末星图" in videos["S02E28"] and "Storyline 08 终末星图" in subs["S02E28"]
    assert lib.apply(plan["id"], plan["plan_version"])["scheduled"] is True


@pytest.mark.integration
def test_arc_missing_episode_pauses_only_that_arc_and_allows_manual_override(lib, monkeypatch):
    from backend.transfers.season_pack import manifest_status

    c = lib.create(_ARC_WORK, "aired", _arc_targets(), {"preview": True, "season_pack": True})
    missing_folder = "Storyline 02 銀白之谷"
    assets = _arc_pack_assets(lib, skip_video=[(missing_folder, 3)])
    video_paths = [a["relative"] for a in assets if a["relative"].endswith(".mkv")]
    assert manifest_status(video_paths, c, transfer_id="arcpack") == "review"

    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": assets})
    plan = lib.preview(c["id"])
    summary = plan["summary"]
    assert summary["seasons"] == [
        {"season": 1, "total": 24, "videos": 20, "subtitles": 20, "paused": 4},
        {"season": 2, "total": 28, "videos": 28, "subtitles": 28, "paused": 0},
    ]
    assert summary["paused"] == 4
    by_dir = {a["directory"]: a for a in summary["arc_mappings"]}
    assert by_dir[missing_folder]["status"] == "paused"
    assert by_dir[missing_folder]["reason"] == "missing_episodes"
    assert by_dir[missing_folder]["paused_keys"] == ["S01E01", "S01E02", "S01E03", "S01E04"]
    assert all(a["status"] == "matched" for d, a in by_dir.items() if d != missing_folder)
    assert len([f for f in plan["files"] if f["kind"] == "video"]) == 48
    assert len([f for f in plan["files"] if f["kind"] == "subtitle"]) == 48

    # 手动确认缺集篇目中已存在的 3 集后，旧计划版本失效（409），新预览恢复这 3 集且不丢其余 48 集。
    with lib.store.tx() as run:
        run(
            "UPDATE collections SET report=? WHERE id=?",
            (__import__("json").dumps({"videos": plan["videos"], "rows": plan["rows"]}, ensure_ascii=False), c["id"]),
        )
    present = {
        f"arcpack:{missing_folder}/[Orbit] Starlight Chronicle - {idx:02d} [1080p].mkv": [f"S01E{idx:02d}"]
        for idx in (1, 2, 4)
    }
    lib.decide(c["id"], "resequence", {"mappings": present})
    with pytest.raises(HTTPException) as stale:
        lib.apply(plan["id"], plan["plan_version"])
    assert stale.value.status_code == 409
    updated = lib.preview(c["id"])
    assert len([f for f in updated["files"] if f["kind"] == "video"]) == 51
    assert len([f for f in updated["files"] if f["kind"] == "subtitle"]) == 51
    assert not updated["issues"]


@pytest.mark.integration
def test_arc_duplicate_target_occupation_pauses_only_conflicting_entries(lib, monkeypatch):
    c = lib.create(_ARC_WORK, "aired", _arc_targets(), {"preview": True, "season_pack": True})
    dup_folder = "Storyline 10 银白之谷"
    assets = _arc_pack_assets(lib, extra_folders=[(dup_folder, 4)])
    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": assets})

    plan = lib.preview(c["id"])
    summary = plan["summary"]
    assert summary["seasons"] == [
        {"season": 1, "total": 24, "videos": 20, "subtitles": 20, "paused": 4},
        {"season": 2, "total": 28, "videos": 28, "subtitles": 28, "paused": 0},
    ]
    rows = {r["key"]: r for r in plan["rows"]}
    for k in ("S01E01", "S01E02", "S01E03", "S01E04"):
        assert rows[k]["status"] == "mapping_conflict"
    assert len([f for f in plan["files"] if f["kind"] == "video"]) == 48
    assert len([f for f in plan["files"] if f["kind"] == "subtitle"]) == 48
    paused_arcs = [a for a in summary["arc_mappings"] if a["status"] == "paused"]
    assert {a["directory"] for a in paused_arcs} == {"Storyline 02 銀白之谷", dup_folder}
    assert all(a["reason"] == "duplicate_target" for a in paused_arcs)

    # 忽略重复目录后恢复全部 52 集就绪。
    ignore = {
        f"arcpack:{dup_folder}/[Orbit] Starlight Chronicle - {idx:02d} [1080p].mkv": []
        for idx in range(1, 5)
    }
    clean = _plan(lib, c, assets, {"mappings": ignore})
    assert len([f for f in clean["files"] if f["kind"] == "video"]) == 52
    assert len([f for f in clean["files"] if f["kind"] == "subtitle"]) == 52
    assert not clean["issues"]


@pytest.mark.integration
def test_arc_subtitle_title_conflict_pauses_only_that_episode_until_confirmed(lib, monkeypatch):
    c = lib.create(_ARC_WORK, "aired", _arc_targets(), {"preview": True, "season_pack": True})
    conflict_folder = "Storyline 02 銀白之谷"
    bad_sub = f"Subs/{conflict_folder}/02 绯红钟楼.chs.ass"
    assets = _arc_pack_assets(lib, sub_renames={(conflict_folder, 2): bad_sub})
    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": assets})

    plan = lib.preview(c["id"])
    summary = plan["summary"]
    assert summary["seasons"] == [
        {"season": 1, "total": 24, "videos": 23, "subtitles": 23, "paused": 1},
        {"season": 2, "total": 28, "videos": 28, "subtitles": 28, "paused": 0},
    ]
    rows = {r["key"]: r for r in plan["rows"]}
    assert rows["S01E02"]["status"] == "subtitle_title_conflict"
    assert rows["S01E02"]["issues"][0]["code"] == "SUBTITLE_TITLE_CONFLICT"
    assert rows["S01E02"]["candidates"][0]["title_conflict"]
    assert all(rows[k]["status"] == "ready" for k in rows if k != "S01E02")
    assert len([f for f in plan["files"] if f["kind"] == "video"]) == 51
    assert len([f for f in plan["files"] if f["kind"] == "subtitle"]) == 51
    paused_arcs = [a for a in summary["arc_mappings"] if a["status"] == "paused"]
    assert len(paused_arcs) == 1 and paused_arcs[0]["paused_keys"] == ["S01E02"]
    assert paused_arcs[0]["reason"] == "subtitle_title_conflict"

    # 人工核对并指定该字幕后，旧预览版本返回 409，新预览恢复 52/52。
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (__import__("json").dumps({"rows": plan["rows"]}, ensure_ascii=False), c["id"]))
    cand_id = rows["S01E02"]["candidates"][0]["id"]
    lib.decide(c["id"], "subtitle", {"key": "S01E02", "candidate_id": cand_id})
    with pytest.raises(HTTPException) as stale:
        lib.apply(plan["id"], plan["plan_version"])
    assert stale.value.status_code == 409
    resolved = lib.preview(c["id"])
    assert resolved["summary"]["paused"] == 0
    assert len([f for f in resolved["files"] if f["kind"] == "video"]) == 52
    assert len([f for f in resolved["files"] if f["kind"] == "subtitle"]) == 52


def test_subtitle_title_conflict_needs_a_comparable_title():
    """集号后的平台名、压制标记和另一种文字的集标题都不能证明字幕放错集；同种文字的别集标题仍要拦下。"""
    from backend.media.arc_mapping import subtitle_title_conflict

    targets = [
        {"key": "S01E01", "season": 1, "episode": 1, "title": "银白之谷"},
        {"key": "S01E02", "season": 1, "episode": 2, "title": "The Crimson Tower"},
    ]

    def check(label, target):
        return subtitle_title_conflict(label, target, targets, work=_ARC_WORK, video_name="S01-星海编年史.mkv")

    chinese, english = targets
    assert not check("sc/Starlight Chronicle - 01.Netflix.zh-Hans.srt", chinese)
    assert not check("Starlight Chronicle S01E01 BDRip.VOSTFR.LINE-SC.ass", chinese)
    assert not check("Starlight Chronicle 第01話「しろがねの谷へ」.ass", chinese)
    assert not check("sc/Starlight Chronicle - 02.Netflix.zh-Hans.srt", english)

    assert "标题不符" in check("Starlight Chronicle - 01 翡翠星港.zh-Hans.srt", chinese)
    assert "标题不符" in check("Starlight Chronicle - 02 Emerald Harbor.zh-Hans.srt", english)
    assert "The Crimson Tower" in check("Starlight Chronicle - 01 The Crimson Tower.srt", chinese)


@pytest.mark.integration
def test_automatic_extras_can_be_left_out_or_filed_as_an_episode(lib):
    c = lib.create(WORK, "aired", _targets("S01E01", "S01E02", "S00E01"), {"preview": False})
    root = "Hoshi Archive S01 [BDRip]/"
    episodes = [
        _file(lib, f"{root}Hoshi Archive - {n:02d}.mkv", f"episode {n}".encode(), "tr", "bdrip")
        for n in (1, 2)
    ]
    comics = [
        _file(lib, f"{root}Manga/Hoshi Archive [{n:02d}].mkv", f"comic {n}".encode(), "tr", "bdrip")
        for n in (1, 2)
    ]
    subtitle = _file(lib, f"{root}Manga/Hoshi Archive [02].sc.ass", ASS, "tr", "bdrip")
    recap = _file(lib, f"{root}SPs/Hoshi Archive Recap Digest PV.mkv", b"recap", "tr", "bdrip")
    assets = [*episodes, *comics, subtitle, recap]

    # 漫画短片同样编 01、02，正片照常对上，不报冲突；每个附加视频都列得出来。
    plan = _plan(lib, c, assets)
    assert not plan["issues"]
    assert [_row(plan, f"S01E0{n}")["relative"] for n in (1, 2)] == [a["relative"] for a in episodes]
    found = {v["relative"]: v for v in plan["videos"] if v.get("bonus")}
    assert {r: (v["bonus"], v["mapping"], v["keys"]) for r, v in found.items()} == {
        comics[0]["relative"]: ("comic", "extra", []),
        comics[1]["relative"]: ("comic", "extra", []),
        recap["relative"]: ("recap", "extra", []),
    }
    listed = {x["relative"]: x for x in summarize(plan, lib._config_for(c))["extras"]}
    assert all(x["kept"] and x["destination"] for x in listed.values())
    assert len(listed[comics[1]["relative"]]["subtitles"]) == 1

    report, _ = lib._record(lib.collection(c["id"]), {"transfers": []}, plan, [])
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"]))

    # 忽略一个只少那一个和它的字幕；另一个改成特别篇；其余不变。
    ident = {rel: v["asset_id"] for rel, v in found.items()}
    lib.decide(
        c["id"],
        "resequence",
        {"mappings": {ident[comics[1]["relative"]]: [], ident[recap["relative"]]: ["S00E01"]}},
    )
    plan, result, after, _ = _run(lib, c, assets)
    assert not result["issues"] and sorted(result["published"]) == ["S00E01", "S01E01", "S01E02"]
    home = Path(_row(after, "S01E01")["destination"]).parent
    assert [p.read_bytes() for p in (home / "Other").rglob("*") if p.is_file()] == [b"comic 1"]
    assert Path(_row(after, "S00E01")["destination"]).read_bytes() == b"recap"
    listed = {x["relative"]: x["kept"] for x in summarize(after, lib._config_for(c))["extras"]}
    assert listed == {comics[0]["relative"]: True, comics[1]["relative"]: False}
    # 忽略的文件没有入库，不能当作已核验的下载源去清理。
    proof = retirement._proof(lib.folder, lib.collection(c["id"]), after, assets, "tr")
    kept = {a["path"] for a in assets} - set(proof["covered"])
    assert kept == {comics[1]["path"], subtitle["path"]}


def _with_tracks(monkeypatch, *tracks):
    streams = [
        {"codec_type": "video"},
        *(
            {
                "codec_type": "subtitle", "index": n, "codec_name": codec,
                "tags": {"language": "chi", "title": title},
            }
            for n, (title, codec) in enumerate(tracks, 1)
        ),
    ]
    monkeypatch.setattr(
        workflow, "probe", lambda *a: {"streams": streams, "format": {"duration": "1440"}}
    )


@pytest.mark.integration
def test_same_subtitle_in_several_places_is_one_choice_with_its_confirmed_language(lib):
    from backend.media.subtitles import import_subtitles, pool

    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    assets = [
        _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr"),
        _file(lib, "Hoshi Archive - 01.full.ass", ASS, "tr"),
    ]
    shifted = ASS.replace("0:00:01.00", "0:00:01.90")
    for text in (ASS, shifted):
        import_subtitles(lib.folder, c, "S01E01.ass", text.encode())
    row = _row(_plan(lib, c, assets))
    [known] = [o for o in row["candidates"] if o["source"] == "sidecar"]
    # 同一份内容的下载文件和上传记录归在一起，时间轴不同的另列。
    [repeat] = [o for o in row["candidates"] if o.get("same_as")]
    assert len(row["candidates"]) == 3 and {repeat["id"], repeat["same_as"]} > {known["id"]}
    lead = next(o for o in row["candidates"] if o["id"] == repeat["same_as"])
    assert {copy["kind"] for copy in lead["copies"]} == {"download", "record"}

    lib.decide(
        c["id"], "subtitle", {"key": "S01E01", "candidate_id": repeat["id"], "language": "zh-Hant"}
    )
    _, result, plan, _ = run_media(lib, c, assets)
    assert not result["issues"]
    row = _row(plan)
    assert row["subtitle"]["id"] == repeat["id"]
    assert {copy["kind"] for copy in row["subtitle"]["copies"]} == {"library", "download", "record"}
    # 另一处的同一份沿用这次确认的语言，不再作为没认出语言的冒出来；时间轴不同的仍待确认。
    language = {o["id"]: (o["language"], o.get("language_source")) for o in row["candidates"]}
    assert sorted(language.values()) == [
        ("und", None), ("zh-Hant", "inherited"), ("zh-Hant", "user"),
    ]
    records = len(pool(lib.folder, c))
    run_media(lib, c, assets)
    assert len(pool(lib.folder, c)) == records
    folder = Path(row["destination"]).parent
    [written] = folder.rglob("*.ass")
    # 从另一个来源又导入了同一份内容：选哪一份都是已经写好的这个文件，不会一直等写入。
    for label in ("另一个来源.S01E01.ass", "第三个来源.S01E01.ass"):
        import_subtitles(lib.folder, c, label, ASS.encode())
    twin = next(i for i in pool(lib.folder, c) if i["label"].startswith("另一个来源"))
    lib.decide(
        c["id"], "subtitle", {"key": "S01E01", "candidate_id": twin["id"], "language": "zh-Hant"}
    )
    for given in (assets, []):  # 下载源清理以后按成品复扫，结果一样。
        _, _, plan, _ = run_media(lib, c, given)
        row = _row(plan)
        assert row["subtitle"]["id"] == twin["id"] and row["subtitle_published"]
        assert not any(o["label"].startswith("subtitles/") for o in row["candidates"])
    # 没标语言的一份写成了 .und；改写成中文、收走旧件以后，复扫沿用中文，旧件不再出现。
    unsaid = next(i for i in pool(lib.folder, c) if i["sha256"] != twin["sha256"])
    lib.decide(c["id"], "subtitle", {"key": "S01E01", "candidate_id": unsaid["id"]})
    run_media(lib, c, assets)
    [und] = folder.rglob("*.und.ass")
    written.write_bytes(und.read_bytes())
    und.unlink()
    _, _, plan, _ = run_media(lib, c, assets)
    assert _row(plan)["subtitle"]["language"] == "zh" and _row(plan)["subtitle_published"]
    assert not list(folder.rglob("*.und.ass"))


@pytest.mark.integration
def test_written_subtitle_goes_by_its_library_name(lib):
    """片库写好的字幕只显示成品名，复扫不拿来源原名核对集标题，简繁仍从原名认出。"""
    from backend.media.subtitles import import_subtitles, pool

    targets = [{**t, "title": "银白之谷"} for t in _targets("S01E01")]
    c = lib.create(WORK, "aired", targets, {"preview": False})
    video = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    original = "Hoshi Archive - 01.翡翠星港.zh-Hans.ass"
    import_subtitles(lib.folder, c, original, ASS.encode())
    [item] = pool(lib.folder, c)
    lib.decide(c["id"], "subtitle", {"key": "S01E01", "candidate_id": item["id"]})
    _, result, _, _ = run_media(lib, c, [video])
    assert not result["issues"]

    # 自动补的字幕没有逐集选用记录；下载源清理以后按成品复扫。
    row = _row(_plan(lib, c, [], decisions={}))
    [written] = [o for o in row["candidates"] if o["source"] == "sidecar"]
    [on_disk] = Path(row["destination"]).parent.rglob("*.ass")
    assert written["label"] == on_disk.name != original and written["language"] == "zh-Hans"
    assert {"kind": "library", "label": on_disk.name, "path": str(on_disk)} in row["subtitle"]["copies"]
    assert written["trusted"] and not written.get("title_conflict") and "written" not in written
    assert row["status"] == "published" and not row["issues"]


@pytest.mark.integration
def test_subtitles_for_other_dubs_stay_apart_and_no_default_is_called_a_choice(lib, monkeypatch):
    names = ("简体（日语配音）", "简体（普通话配音）", "繁体（日语配音）", "繁体（香港 TVB）")
    _with_tracks(monkeypatch, *((name, "ass") for name in names), ("未命名", "hdmv_pgs_subtitle"))
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    video = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    _, _, plan, _ = run_media(lib, c, [video])
    row = _row(plan)
    listed = [(o["label"], o["language"], o.get("dub"), o.get("region"), o["bitmap"]) for o in row["candidates"]]
    assert listed == [
        (names[0], "zh-Hans", None, None, False),
        (names[1], "zh-Hans", "普通话", None, False),
        (names[2], "zh-Hant", None, None, False),
        (names[3], "zh-Hant", None, "香港 TVB", False),
        ("未命名", "zh", None, None, True),
    ]
    lib.decide(c["id"], "subtitle", {"key": "S01E01", "candidate_id": "track:2"})
    _, _, plan, _ = run_media(lib, c, [video])
    assert _row(plan)["subtitle"]["id"] == "track:2" and not _row(plan).get("subtitle_open")

    # 两份外挂都是繁中、对应不同地区：先选一份只是默认；换成另一份时，前一份不算旧版。
    _with_tracks(monkeypatch)
    c = lib.create(WORK, "aired", _targets("S01E02"), {"preview": False})
    video = _file(lib, "Hoshi Archive - 02.mkv", b"ep2", "tr2")
    sides = [
        _file(lib, f"Hoshi Archive - 02.{name}.ass", ASS.replace("你好", name), "tr2")
        for name in ("繁体 香港TVB", "繁体 台湾")
    ]
    _, result, plan, _ = run_media(lib, c, [video, *sides])
    row = _row(plan, "S01E02")
    assert not result["issues"] and row["subtitle_open"]
    other = next(o for o in row["candidates"] if o["id"] != row["subtitle"]["id"])
    lib.decide(c["id"], "subtitle", {"key": "S01E02", "candidate_id": other["id"]})
    _, result, plan, _ = run_media(lib, c, [video, *sides])
    row = _row(plan, "S01E02")
    assert not result["issues"] and row["subtitle"]["id"] == other["id"]
    assert not row.get("subtitle_open") and not row.get("subtitle_replaces")
    written = {p.read_text("utf-8") for p in Path(row["destination"]).parent.rglob("*.ass")}
    assert written == {Path(a["path"]).read_text("utf-8") for a in sides}

    # 只有认不出用途和语言的图形字幕：是等确认，不是没找到。
    _with_tracks(monkeypatch, *((f"字幕 {n}", "hdmv_pgs_subtitle") for n in range(6)))
    c = lib.create(WORK, "aired", _targets("S01E03", "S01E04"), {"preview": False})
    plan = _plan(lib, c, [_file(lib, "Hoshi Archive - 03.mkv", b"ep3", "tr3")])
    assert _row(plan, "S01E03")["subtitle_pending"] and len(_row(plan, "S01E03")["candidates"]) == 6
    assert not _row(plan, "S01E04").get("subtitle_pending")


@pytest.mark.integration
def test_lines_after_the_video_wait_for_a_look_instead_of_counting_as_missing(lib):
    from backend.subtitle_autofill import missing_rows

    def episode(late, style="zhengwen"):
        lines = [(25 * i, f"港口的灯又亮了，这是第{i}句") for i in range(1, 57)]
        lines += [(1452 + 3 * i, text) for i, text in enumerate(late)]
        return "[Script Info]\n[Events]\nFormat: Start, End, Style, Text\n" + "".join(
            f"Dialogue: 0:{t // 60:02}:{t % 60:02}.00,0:{t // 60:02}:{t % 60:02}.90,{style},{text}\n"
            for t, text in lines
        )

    c = lib.create(WORK, "aired", _targets("S01E01", "S01E02"), {"preview": False})
    promo = ["下回 星港的来客", "星港文库 好评贩售中", "书籍第三卷", "敬请期待", "感谢观看"]
    chat = ["你怎么还在这里", "我在等你", "走吧", "嗯", "一起回去"]
    assets = []
    for n, late in enumerate((promo, chat), 1):
        assets.append(_file(lib, f"Hoshi Archive - 0{n}.mkv", f"ep{n}".encode(), "tr"))
        assets.append(_file(lib, f"Hoshi Archive - 0{n}.zh.ass", episode(late), "tr"))
    original = Path(assets[3]["path"]).read_bytes()
    _, _, plan, _ = run_media(lib, c, assets)
    # 出版宣传和下回预告：正片字幕直接可用。
    assert _row(plan, "S01E01")["subtitle_satisfied"]
    # 分不清是不是对白：给出时间范围等人看，但不算没有字幕，也不去另找一份。
    row = _row(plan, "S01E02")
    assert not row["subtitle_satisfied"] and row["subtitle_pending"]
    review = row["subtitle_review"]
    assert "24:12" in review["reason"] and "5 条" in review["reason"]
    assert missing_rows({"report": {"rows": [{**row, "source": "x"}]}}) == []
    lib.decide(c["id"], "subtitle", {"key": "S01E02", "candidate_id": review["id"]})
    _, result, plan, _ = run_media(lib, c, assets)
    row = _row(plan, "S01E02")
    assert not result["issues"] and row["subtitle_satisfied"] and "subtitle_review" not in row
    [written] = Path(row["destination"]).parent.glob("*S01E02*.ass")
    assert written.read_bytes() == original


@pytest.mark.integration
def test_subtitles_wait_for_their_video_and_sidecars_can_be_left_out(lib, monkeypatch):
    _with_tracks(monkeypatch, ("简体中文", "ass"), ("繁體中文", "ass"))
    c = lib.create(WORK, "aired", _targets("S01E01", "S01E02"), {"preview": False})
    stems = ("Hoshi Archive - The Departure", "Hoshi Archive - The Return")
    videos = [_file(lib, f"{stem}.mkv", stem.encode(), "tr") for stem in stems]
    subtitles = [
        _file(lib, f"Subs/{stem}.{tag}.ass", ASS.replace("你好", stem + tag), "tr")
        for stem in stems for tag in ("sc", "tc")
    ]
    assets = [*videos, *subtitles]

    def summary(plan):
        return summarize(plan, lib._config_for(c))

    def assign(*pairs):
        for stem, key in pairs:
            lib.decide(c["id"], "map", {"relative": f"{stem}.mkv", "keys": [key]})

    plan = _plan(lib, c, assets)
    assert len(summary(plan)["held_subtitles"]) == 4 and not plan["files"]
    assign((stems[0], "S01E01"))
    plan = _plan(lib, c, assets)
    held = summary(plan)["held_subtitles"]
    assert [(h["video"], h["reason"]) for h in held] == [(f"{stems[1]}.mkv", "waiting")] * 2
    assert not any("Other" in Path(f["destination"]).parts for f in plan["files"])
    assign((stems[1], "S01E02"))
    plan = _plan(lib, c, assets)
    found = summary(plan)
    assert not found["held_subtitles"] and not found["sidecars_skipped"]
    assert [(s["key"], s["language"], s["embedded"]) for s in found["sidecars"]] == [
        (key, *pair)
        for key in ("S01E01", "S01E02")
        for pair in (("zh-Hans", "简体中文"), ("zh-Hant", "繁體中文"))
    ]
    kinds = [f["kind"] for f in plan["files"]]
    assert (kinds.count("video"), kinds.count("subtitle")) == (2, 4)

    lib.decide(c["id"], "skip_sidecars", {})
    plan = _plan(lib, c, assets)
    assert summary(plan)["sidecars_skipped"] and len(summary(plan)["sidecars"]) == 4
    # 只留内封：不附带外挂，也不当成没人认领的字幕放进 Other。
    assert [f["kind"] for f in plan["files"]] == ["video", "video"]
    assert all(r["subtitle"]["source"] == "embedded" for r in plan["rows"])
    lib.decide(c["id"], "attach_sidecars", {})
    assert len(_plan(lib, c, assets)["files"]) == 6


@pytest.mark.integration
def test_unattached_subtitle_candidates_deduplicate_across_episodes_without_merging_different_content(
    lib, monkeypatch
):
    """H76：跨多集重复出现的未分集字幕候选只存入共享池一次，不合并同名不同内容，且支持按需读取预览正文。"""

    from backend.media.subtitles import import_subtitles
    from backend.media.workflow import expand_candidate

    _with_tracks(monkeypatch)
    keys = [f"S01E{n:02d}" for n in range(1, 7)]
    c = lib.create(WORK, "aired", _targets(*keys), {"preview": True})
    videos = [_file(lib, f"Hoshi Archive - {n:02d}.mkv", f"ep{n}".encode(), "tr") for n in range(1, 7)]
    # 导入多份未绑定集号的字幕候选 + 两份同文件名但不同内容的版本。
    for idx in range(1, 6):
        import_subtitles(
            lib.folder,
            c,
            f"Unattached_Pack_{idx}.chs.ass",
            ASS.replace("你好", f"未分集对白-{idx}").encode("utf-8"),
            source="vcb",
            metadata={"attribution": "VCB-Studio"},
        )
    import_subtitles(
        lib.folder,
        c,
        "SameName.chs.ass",
        ASS.replace("你好", "版本一正文").encode("utf-8"),
        source="vcb",
    )
    import_subtitles(
        lib.folder,
        c,
        "SameName.chs.ass",
        ASS.replace("你好", "版本二不同正文").encode("utf-8"),
        source="vcb",
    )

    plan = _plan(lib, c, videos)
    pool_map = plan.get("subtitle_candidates") or {}
    # 7 份未分集候选在共享池里各存一份；同名不同内容的两个版本必须保持独立条目，绝不误合并。
    assert len(pool_map) == 7
    same_name_entries = [v for v in pool_map.values() if v.get("label") == "SameName.chs.ass"]
    assert len(same_name_entries) == 2
    assert len({v["sha256"] for v in same_name_entries}) == 2
    # 每一集保留完整引用顺序，行内仅含 ref + 单集差异，不再重复完整 label/attribution/preview。
    for row in plan["rows"]:
        refs = [cand for cand in row["candidates"] if cand.get("ref")]
        assert len(refs) == 7
        for ref in refs:
            assert "label" not in ref and "preview" not in ref
            expanded = expand_candidate(ref, pool_map)
            assert expanded["label"] and expanded["sha256"]

    # 按需预览接口返回真实对白行。
    any_cid = next(iter(pool_map))
    from backend.media.subtitles import candidate_preview

    prev = candidate_preview(lib.folder, {**c, "report": {"rows": plan["rows"], "subtitle_candidates": pool_map}}, any_cid)
    assert prev and prev["id"] == any_cid and prev["preview"]
