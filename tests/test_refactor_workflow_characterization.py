"""锁定入库计划（media/workflow.py）现有行为的特征测试，供拆分长函数时比对。

这些测试只记录当前的返回值、问题代码与中文提示，不代表期望的新行为。
"""

from pathlib import Path

import pytest
from media_fixtures import ASS, WORK, _targets, media_library  # noqa: F401
from media_fixtures import _file as media_file

from backend.media import extras as extra_files
from backend.media import publish, source_files, workflow
from backend.media.core import MediaError, token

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


def test_manual_mapping_reassigns_extras_and_ignores_the_original_episode(downloads):
    assets = [downloads("Show NCOP.mkv"), downloads("Show NCED.mkv"), downloads("Show - 01.mkv")]
    mappings = {"pack:Show NCOP.mkv": ["S01E01"], "Show NCED.mkv": "S01E02", "Show - 01.mkv": []}
    found, issues, extras = _entries(downloads, _collection(1, 2), assets, {"mappings": mappings})
    assert found == {
        "S01E01": [("Show NCOP.mkv", ["S01E01"], "manual")],
        "S01E02": [("Show NCED.mkv", ["S01E02"], "manual")],
    }
    assert issues == [] and extras == []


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


def _linked(downloads, relative, release, target="S01E03", offset=2):
    return downloads(
        relative,
        release=release,
        link_role="episode",
        link_target_keys=[target],
        episode_offset=offset,
    )


def test_episode_links_use_release_numbers_and_fall_back_to_file_names(downloads):
    assets = [
        _linked(downloads, "Show.mkv", "Show - 01 [1080p]"),
        _linked(downloads, "Show.m4v", "Show - 01 [1080p]", target="S01E01", offset=0),
        _linked(downloads, "Show - 02.mkv", "Show", target="movie"),
    ]
    found, issues, _ = _entries(downloads, _collection(1, 2, 3), assets)
    assert found == {
        "S01E01": [("Show.m4v", ["S01E01"], "episode_link")],
        "S01E02": [("Show - 02.mkv", ["S01E02"], "selected_season")],
        "S01E03": [("Show.mkv", ["S01E03"], "episode_offset")],
    }
    assert issues == []


def test_episode_link_distinguishes_unknown_and_conflicting_numbers(downloads):
    assets = [
        _linked(downloads, "Show.mkv", "Show [1080p]"),
        _linked(downloads, "Show - 05.mkv", "Show"),
    ]
    found, issues, _ = _entries(downloads, _collection(1, 2, 3), assets)
    assert found == {}
    assert [(i["relative"], i["code"], i["suggested"]) for i in issues] == [
        ("Show.mkv", "MAPPING_REQUIRED", []),
        ("Show - 05.mkv", "MAPPING_CONFLICT", []),
    ]
    assert issues[0]["asset_id"] == "pack:Show.mkv"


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


def test_regular_episode_named_like_an_extra_needs_mapping_with_specials(downloads):
    asset = downloads("Show S01E01 OVA.mkv")
    found, issues, _ = _entries(downloads, _collection(1, specials=True), [asset])
    assert found == {}
    assert [(i["code"], i["suggested"]) for i in issues] == [("MAPPING_REQUIRED", [])]


def test_only_leftover_unnumbered_sp_members_of_the_complete_pack_become_extras(downloads):
    c = _collection(1, specials=True)
    assets = [
        downloads("Specials/After the show.mkv"),
        downloads("SPs/Another story.mkv", transfer="other"),
        downloads("SPs/[01].mkv"),
        downloads("SPs/[12.5 Recap].mkv"),
        downloads("Unknown.mkv"),
        downloads("Show S00E01.mkv"),
    ]
    found, issues, extras = _entries(downloads, c, assets)
    assert set(found) == {"S00E01"}
    assert extras == [
        {"relative": "Specials/After the show.mkv", "type": "extra", "transfer_id": "pack"}
    ]
    assert {i["relative"] for i in issues} == {a["relative"] for a in assets[1:-1]}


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


@pytest.mark.parametrize("error", [MediaError("X", "y"), OSError("gone")])
def test_unreadable_subtitle_archive_is_reported(downloads, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(source_files, "import_subtitles", fail)
    archive = downloads("Subs.7z", data=b"archive")
    collection = {**_collection(1), "id": 7}
    found, issues, extras = _entries(downloads, collection, [archive])
    assert found == {}
    assert extras == [{"relative": "Subs.7z", "type": "auxiliary", "transfer_id": "pack"}]
    assert issues == [
        {"code": "SUBTITLE_ARCHIVE", "message": "同包字幕归档无法读取", "relative": "Subs.7z"}
    ]


# --- build_plan / add_extras --------------------------------------------------------

BD_VIDEO = {
    "streams": [
        {"codec_type": "video", "codec_name": "hevc"},
        {"codec_type": "audio", "codec_name": "flac"},
    ],
    "format": {"duration": "1440.0"},
}


def _file(lib, relative, data, transfer, tier="web"):
    return media_file(lib, relative, data, transfer, tier, Path(relative).stem)


def _plan(lib, c, assets, decisions=None, collection=None, **config):
    c = {**lib.collection(c["id"]), **(collection or {})}
    cfg = {**lib._config_for(c), **config}
    return workflow.build_plan(
        lib.folder, cfg, c, assets, c["decisions"] if decisions is None else decisions
    )


def _publish(lib, c, assets):
    c = lib.collection(c["id"])
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    result = publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock)
    assert not result["issues"], result
    return plan


def _row(plan, key="S01E01"):
    return next(r for r in plan["rows"] if r["key"] == key)


def _video(plan, key="S01E01"):
    return next(f for f in plan["files"] if f["key"] == key and f["kind"] == "video")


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


def test_leftover_sp_keeps_its_external_audio(lib):
    c = lib.create(WORK, "aired", _targets("S00E01"), {"preview": False})
    special = _file(lib, "Hoshi Archive S00E01.mkv", b"episode", "tr")
    reel = _file(lib, "SPs/Behind the scenes.mkv", b"reel", "tr")
    audio = _file(lib, "SPs/Audio/Behind the scenes.jpn.mka", b"audio", "tr")
    plan = _plan(lib, c, [reel, audio, special])
    [extra] = [item for item in plan["extras"] if item["type"] == "extra"]
    assert extra["relative"] == reel["relative"]
    assert extra["external_audio"] == [audio["relative"]]


def test_installed_episode_with_two_other_files_still_conflicts(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    first = _file(lib, "[A] Hoshi Archive - 01 [1080p].mkv", b"a", "tr_a")
    _publish(lib, c, [first])
    b = _file(lib, "[B] Hoshi Archive - 01 [1080p].mkv", b"b", "tr_b")
    d = _file(lib, "[D] Hoshi Archive - 01 [1080p].mkv", b"d", "tr_d")
    row = _row(_plan(lib, c, [b, d]))
    assert row["status"] == "mapping_conflict"
    assert [a["asset_id"] for a in row["issues"][0]["assets"]] == [
        "tr_b:" + b["relative"],
        "tr_d:" + d["relative"],
    ]


def test_specials_as_episodes_flag_maps_an_ova_named_file(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ova = _file(lib, "Hoshi Archive S01E01 OVA.mkv", b"ova", "tr")
    plain = _plan(lib, c, [ova])
    assert _row(plain)["status"] == "missing"
    assert [(e["relative"], e["type"]) for e in plain["extras"]] == [
        ("Hoshi Archive S01E01 OVA.mkv", "extra")
    ]
    flagged = _plan(lib, c, [{**ova, "specials_as_episodes": True}])
    assert _row(flagged)["source"] == str(Path(ova["path"]).resolve())
    assert _row(flagged)["status"] == "ready" and flagged["extras"] == []


def test_unusable_show_naming_falls_back_to_the_configured_naming(lib, monkeypatch):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    expected = _row(_plan(lib, c, [ep]))["destination"]

    def broken(*args, **kwargs):
        raise MediaError("INVALID_NAME", "文件名为空")

    monkeypatch.setattr(workflow, "show_naming", broken)
    plan = _plan(lib, c, [ep])
    assert _row(plan)["destination"] == expected and plan["issues"] == []


def _zip(lib, transfer, relative, members):
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members:
            archive.writestr(name, data)
    return _file(lib, relative, buffer.getvalue(), transfer)


def test_only_bundled_subtitles_from_the_video_transfer_are_offered(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    foreign = _zip(lib, "tr_subs", "Other.zip", [("Hoshi Archive - 01.cht.ass", ASS)])
    subs = _zip(
        lib, "tr", "Subs.zip", [("Hoshi Archive - 01.chs.ass", ASS), ("Notes.chs.ass", ASS)]
    )
    plan = _plan(lib, c, [ep, foreign, subs])
    row = _row(plan)
    assert [(o["source"], o["label"]) for o in row["candidates"]] == [
        ("bundled", "Hoshi Archive - 01.chs.ass")
    ]
    assert row["subtitle"]["label"] == "Hoshi Archive - 01.chs.ass"
    assert {"relative": "Other.zip", "type": "auxiliary", "transfer_id": "tr_subs"} in plan["extras"]
    [loose] = [e for e in plan["extras"] if e["type"] == "subtitle"]
    assert (loose["relative"], loose["extra_season"], loose["published"]) == (
        "Subs.zip/Notes.chs.ass", 1, False
    )
    assert Path(loose["destination"]).parent.name == "Subtitles"
    assert sorted(f["kind"] for f in plan["files"]) == ["extra_subtitle", "subtitle", "video"]


def _episode_mux(lib, dest, source):
    from backend.media.subtitles import database

    with database(lib.folder) as db:
        db.execute(
            "INSERT INTO episode_mux VALUES(?,?,?,?,?,?)",
            (publish._path_key(Path(dest)), str(dest), str(source), "v", "[]", "{}"),
        )


def test_remuxed_episode_without_its_audio_cannot_be_rebuilt(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    dest = Path(_row(_publish(lib, c, [ep]))["destination"])
    _episode_mux(lib, dest, ep["path"])
    dest.unlink()
    row = _row(_plan(lib, c, [ep]))
    assert row["status"] == "audio_file_unavailable"
    assert row["issues"] == [
        {
            "code": "AUDIO_FILE_UNAVAILABLE",
            "message": "需要原有外挂音轨才能重新生成视频",
            "key": "S01E01",
        }
    ]
    assert row["destination"] == str(dest) and row["downloaded"]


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
    assert probed == [unknown["relative"], broken["relative"]]
    assert [r["status"] for r in plan["rows"]] == ["target_conflict", "probe_failed", "target_conflict"]
    assert [(i["key"], i["code"], i["message"]) for i in plan["issues"]] == [
        ("S01E01", "TARGET_CONFLICT", "目标文件已存在且内容不同"),
        ("S01E02", "PROBE_FAILED", "探测失败"),
        ("S01E03", "TARGET_CONFLICT", "目标文件已存在且内容不同"),
    ]


def _web_then_unmarked(lib, monkeypatch, suffix):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    web = _file(lib, "[G] Hoshi Archive - 01 [WEB-DL 1080p].mkv", b"web", "tr_web")
    old = _row(_publish(lib, c, [web]))
    raw = _file(lib, "Hoshi Archive - 01" + suffix, b"raw", "tr_raw", tier="unknown")
    monkeypatch.setattr(workflow, "probe", lambda path, cfg, require_video=True: BD_VIDEO)
    return c, old, raw


def test_bd_found_by_probe_clears_its_own_conflicting_destination(lib, monkeypatch):
    c, old, raw = _web_then_unmarked(lib, monkeypatch, ".mkv")
    plan = _plan(lib, c, [raw])
    row = _row(plan)
    assert row["destination"] == old["destination"]
    assert (row["status"], row["tier"]) == ("ready", "bdrip")
    assert row["version_id"] != old["version_id"]
    assert row["replaces"] == [{"collection": c["id"], "target": "S01E01", "tier": "web"}]
    video = _video(plan)
    assert video["version_id"] == row["version_id"] and video["tier"] == "bdrip"
    assert [r["files"] for r in video["replaces"]] == [[old["destination"]]]
    assert video["mode"] == "hardlink"


def test_bd_found_by_probe_replaces_its_own_version(lib, monkeypatch):
    c, old, raw = _web_then_unmarked(lib, monkeypatch, ".mp4")
    plan = _plan(lib, c, [raw])
    row = _row(plan)
    assert row["destination"] == str(Path(old["destination"]).with_suffix(".mp4"))
    assert (row["status"], row["tier"]) == ("ready", "bdrip")
    assert row["version_id"] != old["version_id"]
    assert row["replaces"] == [{"collection": c["id"], "target": "S01E01", "tier": "web"}]
    assert _video(plan)["version_id"] == row["version_id"]


def test_mkv_with_external_segments_is_held_back(lib, monkeypatch):
    from backend.media import matroska

    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    monkeypatch.setattr(matroska, "external_segments", lambda path, identity: ("u1", "u2"))
    plan = _plan(lib, c, [ep])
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


def _v2_setup(lib):
    c = lib.create(
        WORK, "aired", _targets("S01E01"), {"preview": False}, kind="tracking"
    )
    v1 = _file(lib, "[喵萌奶茶屋] Hoshi Archive - 01 [1080p].mkv", b"v1", "tr_v1")
    old = _row(_publish(lib, c, [v1]))
    v2 = _file(lib, "[喵萌奶茶屋] Hoshi Archive - 01v2 [1080p].mkv", b"v2", "tr_v2")
    return c, old, v2


def test_v2_swap_is_planned_for_the_installed_web_episode(lib):
    c, old, v2 = _v2_setup(lib)
    plan = _plan(lib, c, [v2], collection={"allow_v2_replace": True}, rss_v2_enabled=True)
    row = _row(plan)
    assert (row["status"], row["published"], row["pending_swap"]) == ("ready", True, True)
    assert (row["revision"], row["candidate_revision"]) == (1, 2)
    assert row["version_id"] != old["version_id"]
    assert plan["files"] == []
    [swap] = plan["swaps"]
    assert {k: v for k, v in swap.items() if k not in {"stamp", "source"}} == {
        "key": "S01E01",
        "from_version": old["version_id"],
        "to_version": row["version_id"],
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "destination": old["destination"],
        "transfer_id": "tr_v2",
        "subtitle_snapshot": {"assumption": "hardsub_zh_hans", "satisfied": True},
    }
    # Without the switch the v2 file only conflicts with the installed v1.
    assert _row(_plan(lib, c, [v2]))["status"] == "target_conflict"


def test_v2_swap_with_published_sidecars_is_refused(lib, monkeypatch):
    from backend.media import supersede

    c, _, v2 = _v2_setup(lib)
    monkeypatch.setattr(supersede, "has_published_sidecars", lambda db, dest, vid: True)
    plan = _plan(lib, c, [v2], collection={"allow_v2_replace": True}, rss_v2_enabled=True)
    row = _row(plan)
    assert row["status"] == "supersede_sidecar_unsupported"
    assert row["issues"] == [
        {
            "code": "SUPERSEDE_SIDECAR_UNSUPPORTED",
            "message": "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
            "key": "S01E01",
        }
    ]
    assert plan["swaps"] == [] and "pending_swap" not in row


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


def _fake_replace(dest, sharing):
    return {
        "own": False,
        "source": "/elsewhere/old.mp4",
        "files": [str(dest)],
        "sharing": sharing,
        "collection": "other",
        "target": "S01E01",
        "tier": "web",
        "version": "old-version",
    }


@pytest.mark.parametrize("shared", [False, True])
def test_old_file_holding_more_episodes_than_the_plan_brings_stays(
    lib, monkeypatch, shared
):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    bd = _file(lib, "Hoshi Archive - 01 [BDRip].mkv", b"bd", "tr", tier="bdrip")
    old = lib.folder / "elsewhere.mp4"
    sharing = ["S01E01", "S01E02"] if shared else ["S01E01"]
    calls = []

    def plan_episode(data_dir, collection, key, path, dest, siblings, listings):
        calls.append(("episode", key, Path(path).name, Path(dest).name))
        return [_fake_replace(old, sharing)]

    def plan_outside(data_dir, collection, key, path, dest, listings, root=None):
        calls.append(("outside", key))
        return []

    monkeypatch.setattr(workflow, "plan_episode", plan_episode)
    monkeypatch.setattr(workflow, "plan_outside", plan_outside)
    plan = _plan(lib, c, [bd])
    row, video = _row(plan), _video(plan)
    assert [call[0] for call in calls] == ["episode", "outside"]
    assert row["status"] == "ready"
    if shared:
        assert "replaces" not in row and "replaces" not in video
    else:
        assert row["replaces"] == [{"collection": "other", "target": "S01E01", "tier": "web"}]
        assert video["replaces"] == [_fake_replace(old, sharing)]


@pytest.mark.parametrize(
    ("target", "error", "expected"),
    [
        (
            "other_folder",
            OSError("boom"),
            {"code": "FILE_UNAVAILABLE", "message": "特典目录读取失败"},
        ),
        (
            "other_folder",
            MediaError("X_FAIL", "特典出错"),
            {"code": "X_FAIL", "message": "特典出错"},
        ),
        (
            "_extra_names",
            OSError("boom"),
            {
                "code": "FILE_UNAVAILABLE",
                "message": "附属文件读取失败",
                "relative": "Hoshi Archive NCOP.mkv",
            },
        ),
        (
            "_extra_names",
            MediaError("X_FAIL", "特典出错"),
            {"code": "X_FAIL", "message": "特典出错", "relative": "Hoshi Archive NCOP.mkv"},
        ),
    ],
)
def test_unreadable_extras_folder_is_reported(lib, monkeypatch, target, error, expected):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    extra = _file(lib, "Hoshi Archive NCOP.mkv", b"op", "tr")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(extra_files, target, fail)
    plan = _plan(lib, c, [ep, extra])
    assert plan["issues"] == [expected]
    assert _row(plan)["status"] == "ready"
    assert [f["kind"] for f in plan["files"]] == ["video"]


def _with_extra(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    op = _file(lib, "Hoshi Archive NCOP.mkv", b"op", "tr")
    return c, ep, op


def test_extra_still_downloading_waits(lib):
    c, ep, op = _with_extra(lib)
    op["size"] += 1
    plan = _plan(lib, c, [ep, op])
    assert plan["issues"] == [
        {
            "code": "FILE_UNAVAILABLE",
            "message": "等待下载附属文件就绪",
            "relative": "Hoshi Archive NCOP.mkv",
        }
    ]
    assert plan["extras"] == [
        {"relative": "Hoshi Archive NCOP.mkv", "type": "extra", "transfer_id": "tr"}
    ]


def test_unregistered_file_at_the_extra_name_moves_the_extra_aside(lib):
    c, ep, op = _with_extra(lib)
    [info] = _plan(lib, c, [ep, op])["extras"]
    target = Path(info["destination"])
    assert target.parent.name == "Other" and target.parent.parent.name == "S01"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"other")
    plan = _plan(lib, c, [ep, op])
    [info] = plan["extras"]
    source = Path(op["path"]).resolve()
    aside = f"Hoshi Archive NCOP - S01-{token(str(source))[:10]}.mkv"
    assert info["destination"] == str(target.with_name(aside))
    assert plan["issues"] == [] and info["published"] is False


def test_changed_content_at_a_published_extra_conflicts(lib):
    c, ep, op = _with_extra(lib)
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


def test_loose_subtitle_is_renamed_when_its_name_is_taken(lib):
    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    ep = _file(lib, "Hoshi Archive - 01.mkv", b"ep", "tr")
    notes = _file(lib, "Notes/Random.ass", ASS, "tr")
    [info] = _plan(lib, c, [ep, notes])["extras"]
    first = Path(info["destination"])
    assert first.parent.name == "Subtitles"
    assert first.name == "Random-" + token("Notes/Random")[:8] + ".ass"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text("other", encoding="utf-8")
    plan = _plan(lib, c, [ep, notes])
    [info] = plan["extras"]
    source = Path(notes["path"]).resolve()
    suffix = token(str(source.with_suffix("")))[:10]
    assert info["destination"] == str(first.with_name(f"{first.stem}-{suffix}.ass"))
    assert plan["issues"] == [] and info["published"] is False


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


def test_only_active_unmatched_bundle_members_are_planned(lib):
    from types import SimpleNamespace

    c = lib.create(WORK, "aired", _targets("S01E01"), {"preview": False})
    c = lib.collection(c["id"])

    def member(transfer):
        sub = _file(lib, "unpacked/notes.ass", ASS, transfer)
        return dict(
            id=transfer, label="Notes.ass", bundle_label="Subs.zip",
            path=sub["path"], bundle_transfer=transfer,
        )

    swept, retired, active = member("swept"), member("retired"), member("active")
    ctx = SimpleNamespace(
        data_dir=lib.folder,
        cid=c["id"],
        collection=c,
        roots=[lib.folder / "downloads"],
        root=publish.library_root(lib._config_for(c), c),
        naming=None,
        indexed={},
        audio_index={},
        bundles={None: [swept, retired, active]},
    )
    files, issues, extras = [], [], []
    extra_files.add_extras(
        ctx, [], extras, files, issues, {swept["path"]}, set(), {(c["id"], "retired", 1)}
    )
    assert issues == []
    [extra] = extras
    assert extra["source"] == active["path"] and extra["relative"] == "Subs.zip/Notes.ass"
    assert Path(extra["destination"]).name == "Notes-" + token("Subs.zip/Notes")[:8] + ".ass"
    assert [(f["key"], f["kind"], f["destination"]) for f in files] == [
        ("extra:active", "extra_subtitle", extra["destination"])
    ]
