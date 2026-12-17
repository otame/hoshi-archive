"""固定 apply_plan 与 execute_v2_swap 现有行为的特征测试（拆分长函数前补齐未覆盖分支）。

这些测试只描述当前行为，不代表行为一定正确：重构必须让它们原样通过。
"""

import errno
import json
from pathlib import Path

import pytest

from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger, publish, replace, supersede, workflow
from backend.media.core import MediaError, stamp, stamp_tokens, token
from backend.media.subtitles import database as operations_db
from backend.settings import defaults
from backend.transfers.demo import _write_mkv_variant

SAMPLE_MKV = Path(__file__).resolve().parents[1] / "backend" / "media" / "fixtures" / "sample.mkv"
SRT_A = "1\n00:00:00,100 --> 00:00:01,600\n第一版。\n".encode()
SRT_B = "1\n00:00:00,100 --> 00:00:01,600\n第二版字幕。\n".encode()
KEY = "S01E01"


# ---------------------------------------------------------------------------
# apply_plan：手工构造的计划
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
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
        "targets": [{"key": KEY, "season": 1, "episode": 1, "title": KEY}],
    }
    return tmp_path, config, collection


def _season(config):
    return Path(config["tv_root"]).resolve() / "星轨档案" / "Season 01"


def _download(data, name, payload):
    path = data / "downloads" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _op(key, kind, src, dst, **extra):
    src = Path(src)
    return {
        "key": key,
        "kind": kind,
        "source": str(src),
        "destination": str(dst),
        "stamp": stamp(src) if src.exists() else [0, 1, 2, 3],
        **extra,
    }


def _plan(config, collection, files, **extra):
    plan = {
        "collection_id": str(collection["id"]),
        "settings_stamp": publish.settings_stamp(config, collection),
        "decision_stamp": "decisions",
        "files": files,
        **extra,
    }
    plan["plan_version"] = publish.plan_version(plan)
    return plan


def _video_and_subtitle(data, config, subtitle=SRT_A, name="ep01"):
    video = _download(data, f"{name}.mkv", SAMPLE_MKV.read_bytes())
    sub = _download(data, f"{name}.chs.srt", subtitle)
    season = _season(config)
    dst = season / "星轨档案 - S01E01.mkv"
    side = season / "星轨档案 - S01E01.zh.srt"
    return video, sub, dst, side


def test_stale_plan_is_raised_before_anything_is_touched(env):
    data, config, collection = env
    video, _, dst, _ = _video_and_subtitle(data, config)
    good = _plan(config, collection, [_op(KEY, "video", video, dst)])
    for broken in (
        {**good, "collection_id": "other"},
        {**good, "settings_stamp": "other"},
        {**good, "plan_version": "other"},
    ):
        with pytest.raises(MediaError) as caught:
            publish.apply_plan(data, config, collection, broken)
        assert caught.value.code == "STALE_PLAN"
        assert caught.value.message == "计划与当前收藏或设置不一致，请重新预览"
    assert not Path(config["tv_root"]).exists()

    # 没有媒体库目录时，先报目录未设置，再谈计划是否过期。
    with pytest.raises(MediaError) as missing_root:
        publish.apply_plan(data, {**config, "tv_root": ""}, collection, {**good, "collection_id": "x"})
    assert missing_root.value.code == "LIBRARY_ROOT"


def test_library_and_download_roots_must_not_contain_each_other(env):
    data, config, collection = env
    for tv_root in (data / "downloads" / "TV", data):
        cfg = {**config, "tv_root": str(tv_root)}
        plan = _plan(cfg, collection, [])
        with pytest.raises(MediaError) as caught:
            publish.apply_plan(data, cfg, collection, plan)
        assert caught.value.code == "ROOT_OVERLAP"
        assert caught.value.message == "媒体库与下载目录不得互相包含"


def test_empty_plan_returns_empty_result_without_registering_the_library(env):
    data, config, collection = env
    result = publish.apply_plan(data, config, collection, _plan(config, collection, []))
    assert result == {
        "published": [],
        "ancillary": [],
        "written": [],
        "swapped": [],
        "replaced": [],
        "issues": [],
    }
    assert list(result) == ["published", "ancillary", "written", "swapped", "replaced", "issues"]
    assert not Path(config["tv_root"]).exists()


def test_publish_records_video_version_and_clears_replaced_row(env):
    data, config, collection = env
    video, sub, dst, side = _video_and_subtitle(data, config)
    plan = _plan(
        config,
        collection,
        [
            _op(KEY, "video", video, dst, tier="bdrip", revision=1, release_group="Orbit",
                transfer_id="t1", version_id="ver:one"),
            _op(KEY, "subtitle", sub, side),
        ],
    )
    with operations_db(data) as db:
        db.execute(
            "INSERT INTO replaced(collection, item, by_collection, by_version, transfer, tier, dest, source, created) "
            "VALUES('c1', ?, 'x', 'y', 't', 'web', 'd', 's', 0)",
            (KEY,),
        )
    clock = ManualClock(1_800_000_000.0)
    result = publish.apply_plan(data, config, collection, plan, clock=clock)
    assert result == {
        "published": [KEY],
        "ancillary": [],
        "written": [KEY],
        "swapped": [],
        "replaced": [],
        "issues": [],
    }
    assert dst.read_bytes() == SAMPLE_MKV.read_bytes() and side.read_bytes() == SRT_A
    with operations_db(data) as db:
        published = db.execute("SELECT * FROM published").fetchall()
        assert [tuple(r) for r in published] == [("c1", KEY, str(video), str(dst))]
        active = ledger.active_version(db, "c1", KEY)
        assert active["id"] == "ver:one"
        assert (active["tier"], active["revision"], active["release_group"], active["transfer_id"]) == (
            "bdrip", 1, "Orbit", "t1"
        )
        assert active["sidecars"] == [str(side)]
        assert active["source_stamp"] == token(stamp(video))
        assert active["updated"] == 1_800_000_000.0
        assert not db.execute("SELECT 1 FROM replaced").fetchall()


def test_replace_owned_subtitle_is_replaced_only_when_this_app_wrote_it(env):
    data, config, collection = env
    video, sub_a, dst, side = _video_and_subtitle(data, config)
    first = _plan(config, collection, [_op(KEY, "video", video, dst), _op(KEY, "subtitle", sub_a, side)])
    assert publish.apply_plan(data, config, collection, first)["published"] == [KEY]

    sub_b = _download(data, "ep01.v2.chs.srt", SRT_B)
    conflict = {"code": "TARGET_CONFLICT", "message": "目标文件已存在且内容不同", "key": KEY}
    plain = _plan(config, collection, [_op(KEY, "video", video, dst), _op(KEY, "subtitle", sub_b, side)])
    assert publish.apply_plan(data, config, collection, plain)["issues"] == [conflict]
    assert side.read_bytes() == SRT_A

    owned = _plan(
        config,
        collection,
        [_op(KEY, "video", video, dst), _op(KEY, "subtitle", sub_b, side, replace_owned=True)],
    )
    result = publish.apply_plan(data, config, collection, owned)
    assert result["published"] == [KEY] and not result["issues"]
    assert side.read_bytes() == SRT_B
    with operations_db(data) as db:
        row = db.execute("SELECT source, phase FROM writes WHERE dest=?", (publish._path_key(side),)).fetchone()
        assert (row["source"], row["phase"]) == (str(sub_b), "done")

    # 外部写入的同名字幕，即使计划允许替换自己写的字幕，也不会被覆盖。
    foreign = side.with_name("星轨档案 - S01E01.en.srt")
    foreign.write_bytes(b"user file")
    sub_c = _download(data, "ep01.en.srt", SRT_A)
    other = _plan(
        config,
        collection,
        [_op(KEY, "video", video, dst), _op(KEY, "subtitle", sub_c, foreign, replace_owned=True)],
    )
    assert publish.apply_plan(data, config, collection, other)["issues"] == [conflict]
    assert foreign.read_bytes() == b"user file"


def test_file_already_in_library_needs_matching_published_record(env):
    data, config, collection = env
    season = _season(config)
    season.mkdir(parents=True)
    dst = season / "星轨档案 - S01E01.mkv"
    dst.write_bytes(SAMPLE_MKV.read_bytes())
    side = season / "星轨档案 - S01E01.zh.srt"
    side.write_bytes(SRT_A)
    escape = {"code": "PATH_ESCAPE", "message": "文件位于已配置的目录之外", "key": KEY}

    # 没有入库记录：库内文件不能当作来源。
    in_place = _plan(config, collection, [_op(KEY, "video", dst, dst)])
    assert publish.apply_plan(data, config, collection, in_place)["issues"] == [escape]

    # 入库记录在别的目录：同目录字幕的放宽规则不适用。
    with operations_db(data) as db:
        db.execute(
            "INSERT INTO published(collection, target, source, dest) VALUES('c1', ?, 's', ?)",
            (KEY, str(season.parent / "Season 02" / dst.name)),
        )
    sub_only = _plan(config, collection, [_op(KEY, "subtitle", side, side)])
    assert publish.apply_plan(data, config, collection, sub_only)["issues"] == [escape]

    # 入库记录就是这个文件：视频和同目录字幕都可原地沿用，并换用当前的写入身份。
    current, legacy = stamp_tokens(dst)
    with operations_db(data) as db:
        db.execute("UPDATE published SET dest=? WHERE collection='c1'", (str(dst),))
        db.execute(
            "INSERT INTO writes(dest, source, identity, phase) VALUES(?, 's', ?, 'done')",
            (publish._path_key(dst), legacy),
        )
    both = _plan(config, collection, [_op(KEY, "video", dst, dst), _op(KEY, "subtitle", side, side)])
    result = publish.apply_plan(data, config, collection, both)
    assert result["published"] == [KEY] and not result["issues"]
    with operations_db(data) as db:
        assert db.execute(
            "SELECT identity FROM writes WHERE dest=?", (publish._path_key(dst),)
        ).fetchone()[0] == current
        # 原地视频不写新版本台账。
        assert not db.execute("SELECT 1 FROM episode_versions").fetchall()


def test_in_place_video_that_vanished_after_the_checks_is_skipped(env, monkeypatch):
    data, config, collection = env
    season = _season(config)
    season.mkdir(parents=True)
    dst = season / "星轨档案 - S01E01.mkv"
    dst.write_bytes(SAMPLE_MKV.read_bytes())
    with operations_db(data) as db:
        db.execute(
            "INSERT INTO published(collection, target, source, dest) VALUES('c1', ?, 's', ?)",
            (KEY, str(dst)),
        )
    sub = _download(data, "ep01.chs.srt", SRT_A)
    side = season / "星轨档案 - S01E01.zh.srt"
    real_write = publish._write
    order = []

    def write(data_dir, cfg, root, src, target, expected, mode):
        order.append(Path(target).name)
        real_write(data_dir, cfg, root, src, target, expected, mode)
        dst.unlink()

    monkeypatch.setattr(publish, "_write", write)
    plan = _plan(config, collection, [_op(KEY, "video", dst, dst), _op(KEY, "subtitle", sub, side)])
    result = publish.apply_plan(data, config, collection, plan)
    assert order == [side.name]
    assert result["published"] == [KEY] and not result["issues"]
    assert side.read_bytes() == SRT_A and not dst.exists()


def test_write_errors_become_issues_for_the_group(env, monkeypatch):
    data, config, collection = env
    video, sub, dst, side = _video_and_subtitle(data, config)

    for err, code in ((errno.ENOSPC, "NO_SPACE"), (errno.EIO, "WRITE_FAILED")):
        def fail(*_args, _err=err):
            raise OSError(_err, "boom")

        monkeypatch.setattr(publish, "_write", fail)
        plan = _plan(config, collection, [_op(KEY, "video", video, dst)])
        result = publish.apply_plan(data, config, collection, plan)
        assert result["issues"] == [
            {"key": KEY, "code": code, "message": f"无法写入媒体库 ({err})"}
        ]
        assert result["published"] == []


def test_stale_replacement_source_is_refused_before_moving_old_files(env):
    data, config, collection = env
    video, _, dst, _ = _video_and_subtitle(data, config)
    replaces = [{"version": "ver:old", "files": [str(dst)]}]
    stale = {"code": "STALE_PLAN", "message": "源文件已更新或不存在，请重新预览", "key": KEY}

    changed = _op(KEY, "video", video, dst, replaces=replaces)
    changed["stamp"] = [0, 0, 0, 0]
    plan = _plan(config, collection, [changed])
    assert publish.apply_plan(data, config, collection, plan)["issues"] == [stale]

    # BD 已在库内（来源即目标）：不限定在下载目录，但文件必须仍在。
    in_place = _op(KEY, "video", dst, dst, replaces=replaces)
    plan = _plan(config, collection, [in_place])
    assert publish.apply_plan(data, config, collection, plan)["issues"] == [stale]
    with operations_db(data) as db:
        assert not db.execute("SELECT 1 FROM replace_jobs").fetchall()


def test_proceed_is_asked_before_each_group_the_final_sweep_and_each_swap(env, monkeypatch):
    data, config, collection = env
    files = []
    for n in (1, 2):
        sub = _download(data, f"ep0{n}.chs.srt", SRT_A)
        files.append(_op(f"S01E0{n}", "subtitle", sub, _season(config) / f"星轨档案 - S01E0{n}.zh.srt"))
    swaps = [
        {"key": k, "source": "s", "destination": "d", "stamp": [0, 1, 2, 3]}
        for k in ("S01E03", "S01E04")
    ]
    plan = _plan(config, collection, files, swaps=swaps, extra_cleanup=[["cX", "tr", 1]])
    swept, swapped = [], []
    monkeypatch.setattr(replace, "cleanup_extras", lambda *a, **k: swept.append(a) or [])
    monkeypatch.setattr(
        supersede, "execute_v2_swap", lambda *a, **k: swapped.append((a[3]["key"], k))
    )
    answers = iter([True, True, False, True, False])
    asked = []

    def proceed():
        asked.append(1)
        return next(answers)

    clock = ManualClock(1_800_000_000.0)
    result = publish.apply_plan(data, config, collection, plan, proceed, clock=clock)
    assert len(asked) == 5
    assert result["ancillary"] == ["S01E01", "S01E02"]
    assert swept == []
    assert swapped == [("S01E03", {"clock": clock})]
    assert result["swapped"] == ["S01E03"]

    # 第一组前就停下：之后每个阶段仍会再问一次。
    asked.clear()
    answers = iter([False, False, False])
    result = publish.apply_plan(data, config, collection, plan, proceed)
    assert len(asked) == 3
    assert result["ancillary"] == [] and swept == [] and result["swapped"] == []

    asked.clear()
    answers = iter([False, True, False])
    result = publish.apply_plan(data, config, collection, plan, proceed)
    assert len(asked) == 3
    assert len(swept) == 1 and swept[0][2] == [("cX", "tr", 1)]
    assert len(swapped) == 1 and result["swapped"] == []


def test_swap_failures_become_issues_per_swap(env, monkeypatch):
    data, config, collection = env
    swaps = [
        {"key": k, "source": "s", "destination": "d", "stamp": [0, 1, 2, 3]}
        for k in ("S01E01", "S01E02", "S01E03", "S01E04")
    ]
    plan = _plan(config, collection, [], swaps=swaps)

    def fake(data_dir, cfg, coll, swap_op, *, clock=None):
        key = swap_op["key"]
        if key == "S01E01":
            raise MediaError("FILE_BUSY", "目标视频文件正在被占用，稍后将自动重试")
        if key == "S01E02":
            raise OSError(errno.ENOSPC, "full")
        if key == "S01E03":
            raise OSError(errno.EIO, "io")

    monkeypatch.setattr(supersede, "execute_v2_swap", fake)
    result = publish.apply_plan(data, config, collection, plan)
    assert result["swapped"] == ["S01E04"]
    assert result["issues"] == [
        {"code": "FILE_BUSY", "message": "目标视频文件正在被占用，稍后将自动重试", "key": "S01E01"},
        {"key": "S01E02", "code": "NO_SPACE", "message": f"无法替换媒体库文件 ({errno.ENOSPC})"},
        {"key": "S01E03", "code": "WRITE_FAILED", "message": f"无法替换媒体库文件 ({errno.EIO})"},
    ]

    def crash(*_a, **_k):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(supersede, "execute_v2_swap", crash)
    with pytest.raises(RuntimeError):
        publish.apply_plan(data, config, collection, plan)


def _extra_case(data, config, collection):
    src = _download(data, "SPs/NCOP1.mkv", SAMPLE_MKV.read_bytes())
    dst = Path(config["tv_root"]).resolve() / "星轨档案" / "Extras" / "NCOP1.mkv"
    outside = [{"path": "/outside/old.mkv"}]
    plan = _plan(
        config,
        collection,
        [_op("extra:NCOP1", "extra", src, dst)],
        extra_cleanup=[["cY", "tr_b", 1], ["cX", "tr_a", 1]],
        outside_extras=outside,
    )
    return plan, dst, outside


def test_old_extras_are_swept_once_before_the_new_extras(env, monkeypatch):
    data, config, collection = env
    plan, dst, outside = _extra_case(data, config, collection)
    calls = []

    def extras(data_dir, coll, releases, *, tier, now=None):
        calls.append(("inside", releases, tier, now, dst.exists()))
        return ["old/inside.mkv"]

    def outside_extras(data_dir, coll, entries, now=None):
        calls.append(("outside", entries, now, dst.exists()))
        return ["old/outside.mkv"]

    monkeypatch.setattr(replace, "cleanup_extras", extras)
    monkeypatch.setattr(replace, "cleanup_outside_extras", outside_extras)
    clock = ManualClock(1_800_000_000.0)
    result = publish.apply_plan(data, config, collection, plan, clock=clock)
    assert calls == [
        ("inside", [("cX", "tr_a", 1), ("cY", "tr_b", 1)], "bdrip", 1_800_000_000.0, False),
        ("outside", outside, 1_800_000_000.0, False),
    ]
    assert result["ancillary"] == ["extra:NCOP1"] and not result["issues"]
    assert result["replaced"] == [
        {
            "key": "extras",
            "removed": ["old/inside.mkv", "old/outside.mkv"],
            "from": [],
            "collections": ["cX", "cY"],
        }
    ]
    assert dst.exists()


def test_sweep_errors_in_an_extra_group_and_at_the_end(env, monkeypatch):
    data, config, collection = env
    plan, dst, _ = _extra_case(data, config, collection)
    calls = []

    def broken(*_a, **_k):
        calls.append(1)
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(replace, "cleanup_extras", broken)
    result = publish.apply_plan(data, config, collection, plan)
    # 在特典组内失败：记为该组的问题，特典不入库，结尾也不再清理。
    assert calls == [1]
    assert result["issues"] == [
        {"key": "extra:NCOP1", "code": "WRITE_FAILED", "message": f"无法写入媒体库 ({errno.EIO})"}
    ]
    assert result["ancillary"] == [] and not dst.exists()

    # 只剩结尾清理时失败：问题不带 key。
    only_sweep = _plan(config, collection, [], extra_cleanup=[["cX", "tr_a", 1]])
    result = publish.apply_plan(data, config, collection, only_sweep)
    assert result["issues"] == [
        {"code": "WRITE_FAILED", "message": f"无法清理旧版特典 ({errno.EIO})"}
    ]

    # 结尾清理的 MediaError 不会被吞掉。
    def refused(*_a, **_k):
        raise MediaError("LIBRARY_UNMOUNTED", "未挂载")

    monkeypatch.setattr(replace, "cleanup_extras", refused)
    with pytest.raises(MediaError) as caught:
        publish.apply_plan(data, config, collection, only_sweep)
    assert caught.value.code == "LIBRARY_UNMOUNTED"


# ---------------------------------------------------------------------------
# apply_plan：WEB 换 BD 的完整替换流程
# ---------------------------------------------------------------------------

ASS = (
    "[Script Info]\nScriptType: v4.00+\n[Events]\n"
    "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好\n"
)
WORK = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "900001",
    "title": "Hoshi Archive",
    "original_title": "Hoshi Archive",
    "year": 2023,
}


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )
    return Library(tmp_path, "demo", clock=ManualClock(1767225600.0))


def _asset(lib, relative, data, transfer, tier, release):
    path = lib.folder / "downloads" / transfer / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return {
        "path": str(path),
        "relative": relative,
        "size": path.stat().st_size,
        "release": release,
        "transfer_id": transfer,
        "tier": tier,
    }


def _targets(*keys):
    return [
        {"key": k, "season": int(k[1:3]), "episode": int(k[4:6]), "title": k} for k in keys
    ]


def _apply(lib, c, assets):
    c = lib.collection(c["id"])
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    result = publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock)
    lib._note_replaced(c, result)
    after = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    report, _ = lib._record(c, {"transfers": []}, after, [])
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"]))
    return plan, result


def _web_then_bd(lib):
    web = lib.create(WORK, "aired", _targets(KEY), {"preview": False})
    name = "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    web_plan, web_result = _apply(
        lib,
        web,
        [
            _asset(lib, name + ".mkv", b"web", "tr_web", "web", name),
            _asset(lib, name + ".chs.ass", ASS, "tr_web", "web", name),
        ],
    )
    assert web_result["published"] == [KEY]
    bd = lib.create(WORK, "aired", _targets(KEY), {"preview": False, "pack": "bd"})
    release = "[VCB-Studio] Hoshi Archive [BDRip 1080p]"
    bd_assets = [
        _asset(lib, "[VCB-Studio] Hoshi Archive - S01E01 [BDRip].mkv", b"bd", "tr_bd", "bdrip", release)
    ]
    return web, web_plan, bd, bd_assets


def test_finished_replacement_reports_removed_files_and_queues_old_extras(lib, monkeypatch):
    web, web_plan, bd, bd_assets = _web_then_bd(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    old_sidecar = next(p for p in dest.parent.iterdir() if p.suffix == ".ass")
    real_cleanup = replace.cleanup_extras
    releases = []

    def cleanup(data_dir, coll, rel, *, tier, now=None):
        releases.append((rel, tier, now))
        return real_cleanup(data_dir, coll, rel, tier=tier, now=now)

    monkeypatch.setattr(replace, "cleanup_extras", cleanup)
    _, result = _apply(lib, bd, bd_assets)
    assert result["published"] == [KEY] and not result["issues"]
    assert len(result["replaced"]) == 1
    entry = result["replaced"][0]
    # tier：新版本的片源档次，WEB 换 WEB（主字幕组替换备用字幕组）单独记一条日志。
    assert list(entry) == ["key", "removed", "from", "tier", "collections"]
    assert entry["tier"] == "bdrip"
    assert entry["key"] == KEY
    assert entry["from"] == ["web"]
    assert entry["collections"] == [web["id"]]
    assert str(old_sidecar) in entry["removed"]
    assert releases == [([(web["id"], "tr_web", 1)], "bdrip", lib.clock.now())]
    assert dest.read_bytes() == b"bd"


def test_finish_job_os_error_is_reported_and_nothing_counts_as_replaced(lib, monkeypatch):
    _, _, bd, bd_assets = _web_then_bd(lib)

    def broken(*_a, **_k):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(replace, "finish_job", broken)
    _, result = _apply(lib, bd, bd_assets)
    assert result["published"] == [KEY]
    assert result["replaced"] == []
    assert result["issues"] == [
        {"key": KEY, "code": "WRITE_FAILED", "message": f"替换旧版本时无法处理旧文件 ({errno.EIO})"}
    ]


def test_unexpected_error_still_puts_old_files_back_before_propagating(lib, monkeypatch):
    _, web_plan, bd, bd_assets = _web_then_bd(lib)
    dest = Path(web_plan["rows"][0]["destination"])
    old_files = {p: p.read_bytes() for p in dest.parent.iterdir()}
    real_write = publish._write

    def crash(data_dir, config, root, src, dst, expected, mode):
        if Path(dst).suffix == ".mkv":
            raise RuntimeError("unexpected")
        return real_write(data_dir, config, root, src, dst, expected, mode)

    monkeypatch.setattr(publish, "_write", crash)
    with pytest.raises(RuntimeError):
        _apply(lib, bd, bd_assets)
    assert {p: p.read_bytes() for p in dest.parent.iterdir()} == old_files
    with operations_db(lib.folder) as db:
        assert db.execute("SELECT phase FROM replace_jobs").fetchone()[0] == "restored"


# ---------------------------------------------------------------------------
# execute_v2_swap
# ---------------------------------------------------------------------------


def _swap_env(tmp_path, **overrides):
    dl = tmp_path / "downloads"
    tv = tmp_path / "tv"
    for folder in (dl, tv, tmp_path / "movies", tmp_path / "fonts"):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = defaults(tmp_path, "demo")
    cfg.update(
        mode="demo",
        download_root=str(dl),
        tv_root=str(tv),
        movie_root=str(tmp_path / "movies"),
        font_root=str(tmp_path / "fonts"),
        rss_v2_enabled=True,
        **overrides,
    )
    data_dir = tmp_path / "data"
    dl_root = data_dir / "downloads"
    dl_root.mkdir(parents=True)
    dst = tv / "Show" / "Season 01" / "Show - S01E02.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_v1 = dl_root / "ep02_v1.mkv"
    src_v2 = dl_root / "ep02_v2.mkv"
    _write_mkv_variant(SAMPLE_MKV, src_v1, 1)
    _write_mkv_variant(SAMPLE_MKV, dst, 1)
    _write_mkv_variant(SAMPLE_MKV, src_v2, 2)
    with operations_db(data_dir) as db:
        db.execute(
            "INSERT INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
            (publish._path_key(dst), str(src_v1), token(stamp(dst))),
        )
        db.execute(
            "INSERT INTO published(collection, target, source, dest) VALUES('c1','S01E02',?,?)",
            (str(src_v1), str(dst)),
        )
        ver_id = ledger.record_installed_version(
            db, "c1", "S01E02", source=str(src_v1), dest=str(dst),
            tier="web", revision=1, release_group="喵萌奶茶屋", now=1.0,
        )
    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}
    swap_op = {
        "key": "S01E02",
        "source": str(src_v2),
        "destination": str(dst),
        "from_version": ver_id,
        "to_version": "ver:new",
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "transfer_id": "t2",
        "stamp": stamp(src_v2),
    }
    return {
        "cfg": cfg,
        "data_dir": data_dir,
        "dst": dst,
        "src_v2": src_v2,
        "col": col,
        "op": swap_op,
        "ver_id": ver_id,
        "staging": tv / ".anime-bd-staging",
    }


def _swap_dirs(staging):
    return sorted(p.name for p in staging.iterdir() if p.name.startswith("swap-")) if staging.exists() else []


def _swap_rows(data_dir):
    with operations_db(data_dir) as db:
        return [dict(r) for r in db.execute("SELECT * FROM swaps ORDER BY created")]


def test_swap_validation_order_and_messages(tmp_path):
    e = _swap_env(tmp_path)
    run = lambda **changes: supersede.execute_v2_swap(  # noqa: E731
        e["data_dir"], e["cfg"], e["col"], {**e["op"], **changes}
    )
    cases = [
        ({"old_tier": "bdrip", "new_revision": "abc"}, "SUPERSEDE_UNSUPPORTED",
         "当前阶段仅支持 WEB 追更同档位 v2 修订替换"),
        ({"new_revision": 1, "new_group": "别组"}, "SUPERSEDE_REVISION_INVALID",
         "新版本修订号必须高于已入库版本"),
        ({"new_group": "", "stamp": [0, 0, 0, 0]}, "SUPERSEDE_GROUP_MISMATCH",
         "同组 v2 洗集要求字幕组完全一致"),
        ({"stamp": [0, 0, 0, 0]}, "STALE_PLAN", "新版本源文件已变化或不存在，请重新预览"),
        ({"source": str(e["src_v2"].with_name("missing.mkv")), "stamp": None}, "STALE_PLAN",
         "新版本源文件已变化或不存在，请重新预览"),
    ]
    for changes, code, message in cases:
        with pytest.raises(MediaError) as caught:
            run(**changes)
        assert (caught.value.code, caught.value.message) == (code, message)
    with pytest.raises(ValueError):
        run(old_revision="abc")
    assert not e["staging"].exists()
    assert _swap_rows(e["data_dir"]) == []


def test_swap_dir_symlink_is_refused_and_left_alone(tmp_path, monkeypatch):
    e = _swap_env(tmp_path)

    class Fixed:
        hex = "f" * 32

    monkeypatch.setattr(supersede.uuid, "uuid4", lambda: Fixed)
    e["staging"].mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = e["staging"] / ("swap-" + Fixed.hex)
    link.symlink_to(elsewhere, target_is_directory=True)
    before = e["dst"].read_bytes()
    with pytest.raises(MediaError) as caught:
        supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"])
    assert (caught.value.code, caught.value.message) == ("PATH_ESCAPE", "暂存目录包含符号链接")
    assert link.is_symlink() and list(elsewhere.iterdir()) == []
    assert e["dst"].read_bytes() == before
    assert (e["staging"] / ".plexignore").read_text(encoding="utf-8") == "*\n"
    assert _swap_rows(e["data_dir"]) == []


def test_copy_mode_swap_commits_ledger_and_reports_phases(tmp_path):
    e = _swap_env(tmp_path, publish_mode="copy")
    clock = ManualClock(1_900_000_000.0)
    v2_bytes = e["src_v2"].read_bytes()
    phases = []

    def on_phase(phase, swap_id, plan):
        phases.append((phase, swap_id, dict(plan)))
        clock.advance(10)

    op = {**e["op"], "sidecars": ["a.ass"], "subtitle_snapshot": {"satisfied": True}}
    result = supersede.execute_v2_swap(
        e["data_dir"], e["cfg"], e["col"], op, clock=clock, on_phase=on_phase
    )
    swap_id = result["swap_id"]
    assert result == {
        "swap_id": swap_id,
        "key": "S01E02",
        "from_version": e["ver_id"],
        "to_version": "ver:new",
        "revision": 2,
        "destination": str(e["dst"]),
    }
    assert [p[0] for p in phases] == ["staged", "replaced"]
    assert {p[1] for p in phases} == {swap_id}
    plan = phases[0][2]
    assert list(plan) == [
        "key", "from_version", "to_version", "old_tier", "new_tier", "old_revision",
        "new_revision", "old_group", "new_group", "source", "source_stamp", "dest",
        "staged_path", "swap_dir", "expected_new_stamp", "expected_new_identity",
        "expected_new_sha256", "transfer_id", "sidecars", "subtitle_snapshot", "old_identity",
    ]
    assert plan["sidecars"] == ["a.ass"] and plan["subtitle_snapshot"] == {"satisfied": True}
    assert plan["swap_dir"] == str(e["staging"] / f"swap-{swap_id}")
    assert plan["staged_path"] == str(e["staging"] / f"swap-{swap_id}" / e["dst"].name)
    assert e["dst"].read_bytes() == v2_bytes
    # 复制模式：目标不是源文件的硬链接。
    assert e["dst"].stat().st_ino != e["src_v2"].stat().st_ino
    assert _swap_dirs(e["staging"]) == []
    rows = _swap_rows(e["data_dir"])
    assert len(rows) == 1
    row = rows[0]
    assert (row["phase"], row["created"], row["updated"]) == ("committed", 1_900_000_000.0, 1_900_000_020.0)
    assert (row["from_version"], row["to_version"], row["target"]) == (e["ver_id"], "ver:new", "S01E02")
    assert json.loads(row["plan"]) == plan
    with operations_db(e["data_dir"]) as db:
        old = db.execute("SELECT state, updated FROM episode_versions WHERE id=?", (e["ver_id"],)).fetchone()
        assert (old["state"], old["updated"]) == ("superseded", 1_900_000_020.0)
        active = ledger.active_version(db, "c1", "S01E02")
        assert (active["id"], active["revision"], active["source"]) == ("ver:new", 2, str(e["src_v2"]))
        assert active["sidecars"] == ["a.ass"]
        write = db.execute("SELECT source, identity FROM writes WHERE dest=?", (publish._path_key(e["dst"]),)).fetchone()
        assert (write["source"], write["identity"]) == (str(e["src_v2"]), token(stamp(e["dst"])))


def test_swap_without_to_version_or_from_version_key(tmp_path):
    e = _swap_env(tmp_path)
    op = {k: v for k, v in e["op"].items() if k not in {"to_version", "from_version"}}
    op["old_version_id"] = e["ver_id"]
    result = supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], op)
    # 返回值只回显 from_version 字段；WAL 行记录的是回退后的旧版本号。
    assert result["from_version"] is None
    assert result["to_version"].startswith("ver:") and len(result["to_version"]) == 36
    row = _swap_rows(e["data_dir"])[0]
    assert (row["from_version"], row["to_version"]) == (e["ver_id"], result["to_version"])


def test_staging_verify_failure_removes_swap_dir_without_wal_row(tmp_path, monkeypatch):
    e = _swap_env(tmp_path)
    real = supersede.same_content
    monkeypatch.setattr(
        supersede,
        "same_content",
        lambda a, b: False if "swap-" in str(b) else real(a, b),
    )
    before = e["dst"].read_bytes()
    with pytest.raises(MediaError) as caught:
        supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"])
    assert (caught.value.code, caught.value.message) == ("COPY_VERIFY", "洗集暂存文件校验失败")
    assert _swap_dirs(e["staging"]) == []
    assert _swap_rows(e["data_dir"]) == []
    assert e["dst"].read_bytes() == before


@pytest.mark.parametrize("target", ["_video_owned_db", "has_published_sidecars"])
def test_ownership_recheck_before_wal_row_rolls_back_and_cleans(tmp_path, monkeypatch, target):
    e = _swap_env(tmp_path)
    real = getattr(supersede, target)
    calls = []

    def flaky(db, dst, *rest):
        calls.append(1)
        answer = real(db, dst, *rest)
        if len(calls) == 2:
            return not answer
        return answer

    monkeypatch.setattr(supersede, target, flaky)
    with pytest.raises(MediaError) as caught:
        supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"])
    expected = {
        "_video_owned_db": ("SUPERSEDE_UNOWNED", "目标视频非本应用写入或已被外部修改，拒绝覆盖"),
        "has_published_sidecars": (
            "SUPERSEDE_SIDECAR_UNSUPPORTED",
            "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
        ),
    }[target]
    assert (caught.value.code, caught.value.message) == expected
    assert len(calls) == 2
    assert _swap_rows(e["data_dir"]) == []
    assert _swap_dirs(e["staging"]) == []


@pytest.mark.parametrize("change", ["source", "destination", "oserror"])
def test_failure_under_copy_lock_aborts_wal_row_and_purges_staging(tmp_path, monkeypatch, change):
    e = _swap_env(tmp_path)
    clock = ManualClock(1_900_000_000.0)
    before = e["dst"].read_bytes()
    phases = []

    def on_phase(phase, swap_id, plan):
        phases.append(phase)
        clock.advance(5)
        if change == "source":
            with e["src_v2"].open("ab") as out:
                out.write(b"more")
        elif change == "destination":
            with e["dst"].open("ab") as out:
                out.write(b"edit")

    if change == "oserror":
        def broken(*_a, **_k):
            raise OSError(errno.EIO, "io")

        monkeypatch.setattr(supersede, "_atomic_replace_retry", broken)
        with pytest.raises(OSError):
            supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"], clock=clock, on_phase=on_phase)
    else:
        with pytest.raises(MediaError) as caught:
            supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"], clock=clock, on_phase=on_phase)
        expected = {
            "source": ("STALE_PLAN", "新版本源文件已变化，请重新预览"),
            "destination": ("SUPERSEDE_UNOWNED", "目标视频在替换前已被外部修改，拒绝覆盖"),
        }[change]
        assert (caught.value.code, caught.value.message) == expected
    assert phases == ["staged"]
    rows = _swap_rows(e["data_dir"])
    assert [(r["phase"], r["created"], r["updated"]) for r in rows] == [
        ("aborted", 1_900_000_000.0, 1_900_000_005.0)
    ]
    assert _swap_dirs(e["staging"]) == []
    if change != "destination":
        assert e["dst"].read_bytes() == before
    with operations_db(e["data_dir"]) as db:
        assert ledger.active_version(db, "c1", "S01E02")["id"] == e["ver_id"]


def test_crash_after_wal_row_keeps_staging_for_recovery(tmp_path):
    e = _swap_env(tmp_path)

    def crash(phase, *_rest):
        raise RuntimeError(phase)

    with pytest.raises(RuntimeError, match="staged"):
        supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"], on_phase=crash)
    rows = _swap_rows(e["data_dir"])
    assert [r["phase"] for r in rows] == ["staged"]
    plan = json.loads(rows[0]["plan"])
    assert _swap_dirs(e["staging"]) == [Path(plan["swap_dir"]).name]
    assert Path(plan["staged_path"]).is_file()
