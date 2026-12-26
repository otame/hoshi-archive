"""媒体写入、旧版本清理、原子替换与崩溃恢复。"""

import errno
import json
import os
from pathlib import Path

import pytest
from media_fixtures import StagingQueue
from test_media import MOVIE as SAMPLE_MKV
from test_media import library  # noqa: F401
from tracking_fixtures import _demo_config, record_web_v1, revision_files

from backend.clock import ManualClock
from backend.media import ledger, publish, replace, staging, supersede
from backend.media.core import MediaError, stamp, stamp_tokens, token
from backend.media.subtitles import database as operations_db

pytestmark = pytest.mark.integration

SRT_A = "1\n00:00:00,100 --> 00:00:01,600\n第一版。\n".encode()
SRT_B = "1\n00:00:00,100 --> 00:00:01,600\n第二版字幕。\n".encode()
KEY = "S01E01"


@pytest.fixture
def env(library):  # noqa: F811
    data, config, collection, _ = library
    collection["targets"] = [{"key": KEY, "season": 1, "episode": 1, "title": KEY}]
    return data, config, collection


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


def _video(data, config):
    return _download(data, "ep01.mkv", SAMPLE_MKV.read_bytes()), _season(config) / "星轨档案 - S01E01.mkv"


def _video_and_subtitle(data, config):
    video, dst = _video(data, config)
    sub = _download(data, "ep01.chs.srt", SRT_A)
    season = _season(config)
    side = season / "星轨档案 - S01E01.zh.srt"
    return video, sub, dst, side


def test_library_and_download_roots_must_not_contain_each_other(env):
    data, config, collection = env
    for tv_root in (data / "downloads" / "TV", data):
        cfg = {**config, "tv_root": str(tv_root)}
        plan = _plan(cfg, collection, [])
        with pytest.raises(MediaError) as caught:
            publish.apply_plan(data, cfg, collection, plan)
        assert caught.value.code == "ROOT_OVERLAP"
        assert caught.value.message == "媒体库与下载目录不得互相包含"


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


@pytest.mark.parametrize("fault", ["damaged_copy", "source_changed"])
def test_copy_that_differs_from_the_source_is_never_published(env, monkeypatch, fault, buffered_copy):
    data, config, collection = env
    config["publish_mode"] = "copy"
    video, dst = _video(data, config)
    plan = _plan(config, collection, [_op(KEY, "video", video, dst)])
    copyfileobj = publish.shutil.copyfileobj

    def copy(source, out, size):
        copyfileobj(source, out, size)
        if fault == "damaged_copy":
            out.seek(100)
            out.write(b"damaged")
        else:
            # 复制快结束时源文件被原地改写，大小不变。边复制边算的摘要不能再当作它的内容。
            with video.open("r+b") as changed:
                changed.write(b"changed")

    monkeypatch.setattr(publish.shutil, "copyfileobj", copy)
    result = publish.apply_plan(data, config, collection, plan)
    assert not result["published"] and not dst.exists()
    assert [i["code"] for i in result["issues"]] == ["COPY_VERIFY"]
    assert not list(Path(config["tv_root"]).rglob("*.part"))


@pytest.mark.parametrize("file_system", ["exclusive-rename", "hard-links-only", "neither"])
def test_a_rename_never_replaces_a_file_and_leaves_only_the_new_name(
    tmp_path, monkeypatch, file_system
):
    from backend.media import core

    if file_system != "exclusive-rename":  # 例如 NFS：没有「不覆盖改名」，但有硬链接。
        monkeypatch.setattr(core, "_rename_exclusive", lambda *_: errno.ENOSYS)
    if file_system == "neither":  # 例如 SMB、exFAT。

        def no_links(*_args, **_kwargs):
            raise OSError(errno.EPERM, "no hard links here")

        monkeypatch.setattr(os, "link", no_links)
    part, video, taken = tmp_path / "a.part", tmp_path / "a.mkv", tmp_path / "b.mkv"
    part.write_bytes(b"new")
    taken.write_bytes(b"somebody else's")
    with pytest.raises(FileExistsError):
        core.rename_new(part, taken)
    assert (part.read_bytes(), taken.read_bytes()) == (b"new", b"somebody else's")
    core.rename_new(part, video)
    # 暂存名不留在成品旁边：硬链接兜底时也要把它删掉。
    assert video.read_bytes() == b"new" and not part.exists() and video.stat().st_nlink == 1
    # keep：一组文件一起挪时先把新名都建好，旧名留给调用方在全部建好后再删。
    with pytest.raises(FileExistsError):
        core.rename_new(video, taken, keep=True)
    core.rename_new(video, part, keep=True)
    assert part.read_bytes() == b"new" and video.exists() == (file_system != "neither")
    assert taken.read_bytes() == b"somebody else's"


@pytest.mark.parametrize("kernel_copy", ["works", "other-volume", "fails-midway"])
def test_copy_inside_the_kernel_is_used_where_it_works_and_never_leaves_a_partial_file(
    env, monkeypatch, kernel_copy
):
    data, config, collection = env
    config["publish_mode"] = "copy"
    video, dst = _video(data, config)
    plan = _plan(config, collection, [_op(KEY, "video", video, dst)])
    buffered, calls = [], []
    copyfileobj = publish.shutil.copyfileobj

    def copy_file_range(src, out, count):
        calls.append(count)
        if kernel_copy == "other-volume":
            raise OSError(errno.EXDEV, "cross-device")
        if kernel_copy == "fails-midway" and len(calls) == 2:
            raise OSError(errno.EIO, "read error")
        return os.write(out, os.read(src, 1024))

    # Linux 才有这个调用；别的系统上补一个替身，两边测的是同一段逻辑。
    monkeypatch.setattr(os, "copy_file_range", copy_file_range, raising=False)
    monkeypatch.setattr(publish, "_clone", lambda source, out: False)
    monkeypatch.setattr(publish.shutil, "copyfileobj", lambda *a: buffered.append(1) or copyfileobj(*a))
    result = publish.apply_plan(data, config, collection, plan)
    if kernel_copy == "fails-midway":
        # 已经写了一部分才出错：不能回头用缓冲复制接着写，也不能露出半个文件。
        assert not result["published"] and not dst.exists() and not buffered
        assert [i["code"] for i in result["issues"]] == ["WRITE_FAILED"]
        assert not list(Path(config["tv_root"]).rglob("*.part"))
        return
    assert result["published"] == [KEY] and dst.read_bytes() == video.read_bytes()
    assert len(buffered) == (kernel_copy == "other-volume")
    assert len(calls) == (1 if kernel_copy == "other-volume" else -(-video.stat().st_size // 1024) + 1)


@pytest.mark.parametrize("supported", [True, False])
def test_copy_shares_blocks_or_reads_the_source_only_once(env, monkeypatch, supported, buffered_copy):
    fcntl = pytest.importorskip("fcntl")
    data, config, collection = env
    config["publish_mode"] = "copy"
    video, dst = _video(data, config)
    plan = _plan(config, collection, [_op(KEY, "video", video, dst)])
    copied, read = [], []
    copyfileobj, digest = publish.shutil.copyfileobj, publish.digest

    def ioctl(out, request, source):
        assert request == fcntl.FICLONE
        os.write(out, video.read_bytes() if supported else b"partial")
        if not supported:
            raise OSError(errno.EXDEV, "cross-device")

    # 这个请求号只有 Linux 的 fcntl 带着；补上以后，别的系统上也按「文件系统能不能共享数据块」来测。
    monkeypatch.setattr(fcntl, "FICLONE", 0x40049409, raising=False)
    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    monkeypatch.setattr(publish.shutil, "copyfileobj", lambda *a: copied.append(1) or copyfileobj(*a))
    monkeypatch.setattr(publish, "digest", lambda path: read.append(Path(path).suffix) or digest(path))
    for _ in range(2):  # 第二次成品已在位，不能再读。
        res = publish.apply_plan(data, config, collection, plan)
        assert res["published"] == [KEY]
        assert dst.read_bytes() == video.read_bytes()
        # 克隆与普通复制均完成写侧 O(1) 校验并登记，不再二次全量回读暂存副本。
        assert (len(copied), read) == ((0, []) if supported else (1, []))
    # mode=existing 且台账一致时走 O(1) 只读快路径，不再调用 _write 或重写台账。
    existing_plan = _plan(config, collection, [_op(KEY, "video", video, dst, mode="existing")])
    monkeypatch.setattr(publish, "_write", lambda *a, **k: pytest.fail("existing 组不应触发 _write"))
    fast = publish.apply_plan(data, config, collection, existing_plan)
    assert fast["published"] == [KEY] and fast["written"] == [] and fast["recorded"] == []


def test_shared_staged_file_outlives_the_collection_that_gave_up(env):
    data, config, collection = env
    config["publish_mode"] = "copy"
    video, dst = _video(data, config)
    queue = StagingQueue(data, config, deferred=True)
    other = {**collection, "id": "other"}
    plans = {c["id"]: _plan(config, c, [_op(KEY, "video", video, dst)]) for c in (collection, other)}

    def publish_for(c):
        stager = queue.stager(c)
        return publish.apply_plan(data, config, c, plans[c["id"]], stager=stager), stager

    # 两张片单要同一个文件，只写一份。其中一张不要了，另一张照样用得上。
    assert publish_for(collection)[0]["staging"] == publish_for(other)[0]["staging"] == [KEY]
    queue.stager(collection).settle()
    staging.collect(data)
    job = queue.write()
    assert staging.waiting(data, job["id"]) == {"other"} and not queue.write()
    assert {n["collection"] for n in staging.notices(data)} == {"other"}
    staging.delivered(data, staging.notices(data))
    # 又要了：共用已经写好的文件。先入库的用掉它，同时通知另一张来登记。
    ready, stager = publish_for(collection)
    assert ready["published"] == [KEY] and dst.read_bytes() == video.read_bytes()
    assert "other" in {n["collection"] for n in staging.notices(data)}
    assert publish_for(other)[0]["published"] == [KEY]
    assert not staging.waiting(data) and not list(stager_folder(config).glob("*.part"))


def stager_folder(config):
    return Path(config["tv_root"]) / ".anime-bd-staging"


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


def test_stale_replacement_source_is_refused_before_moving_old_files(env):
    data, config, collection = env
    video, dst = _video(data, config)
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


def test_swap_failures_become_issues_per_swap(env, monkeypatch):
    data, config, collection = env
    swaps = [
        {"key": k, "source": "s", "destination": "d", "stamp": [0, 1, 2, 3]}
        for k in ("S01E01", "S01E02", "S01E03", "S01E04")
    ]
    plan = _plan(config, collection, [], swaps=swaps)

    def fake(data_dir, cfg, coll, swap_op, *, clock=None, prepared=None):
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


def test_sweep_errors_in_an_extra_group_and_at_the_end(env, monkeypatch):
    data, config, collection = env
    src = _download(data, "SPs/NCOP1.mkv", SAMPLE_MKV.read_bytes())
    dst = Path(config["tv_root"]).resolve() / "星轨档案" / "Extras" / "NCOP1.mkv"
    plan = _plan(
        config,
        collection,
        [_op("extra:NCOP1", "extra", src, dst)],
        extra_cleanup=[["cX", "tr_a", 1]],
    )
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


def _swap_env(tmp_path, **overrides):
    cfg = _demo_config(tmp_path, rss_v2_enabled=True, **overrides)
    data_dir = tmp_path / "data"
    dst, src_v1, src_v2 = revision_files(data_dir, cfg)
    with operations_db(data_dir) as db:
        ver_id = record_web_v1(db, src_v1, dst, now=1.0)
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
        "staging": Path(cfg["tv_root"]) / ".anime-bd-staging",
    }


def _swap_dirs(staging):
    return sorted(p.name for p in staging.iterdir() if p.name.startswith("swap-")) if staging.exists() else []


def _swap_rows(data_dir):
    with operations_db(data_dir) as db:
        return [dict(r) for r in db.execute("SELECT * FROM swaps ORDER BY created")]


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


def test_staging_verify_failure_removes_swap_dir_without_wal_row(tmp_path, monkeypatch):
    e = _swap_env(tmp_path, publish_mode="copy")
    with e["src_v2"].open("ab") as stream:
        stream.write(bytes(64 * 1024))
    e["op"]["stamp"] = stamp(e["src_v2"])

    def corrupt_middle(src, tmp):
        publish.copy_to_staging(src, tmp)
        st = tmp.stat()
        with tmp.open("r+b") as stream:
            stream.seek(st.st_size // 2)
            stream.write(b"damaged")
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))

    monkeypatch.setattr(supersede, "copy_to_staging", corrupt_middle)
    before = e["dst"].read_bytes()
    with pytest.raises(MediaError) as caught:
        supersede.execute_v2_swap(e["data_dir"], e["cfg"], e["col"], e["op"])
    assert (caught.value.code, caught.value.message) == ("COPY_VERIFY", "洗集暂存文件校验失败")
    assert _swap_dirs(e["staging"]) == []
    assert _swap_rows(e["data_dir"]) == []
    assert e["dst"].read_bytes() == before


@pytest.mark.parametrize("target", ["owns_file", "has_published_sidecars"])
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
        "owns_file": ("SUPERSEDE_UNOWNED", "目标视频非本应用写入或已被外部修改，拒绝覆盖"),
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
