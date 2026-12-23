"""文件识别、冲突处理与媒体入库计划。"""

import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from media_fixtures import ASS, WORK, _run, _targets, media_library  # noqa: F401
from media_fixtures import _file as media_file
from media_fixtures import _run as run_media

from backend.media import publish, source_files, workflow
from backend.media.core import MediaError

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
    assert issues == [
        {
            "code": "TARGET_OUTSIDE",
            "message": "选择范围中含有未收藏的集",
            "relative": rel,
            "asset_id": "pack:" + rel,
        }
        for rel in ("Show S01E01-E02.mkv", "Show NCOP.mkv")
    ]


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
                {"relative": a["relative"], "asset_id": "tr_a:" + a["relative"]},
                {"relative": b["relative"], "asset_id": "tr_b:" + b["relative"]},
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
