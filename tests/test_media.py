import errno
import io
import multiprocessing
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from media_fixtures import StagingQueue

from backend.media import (
    MediaError,
    apply_plan,
    build_plan,
    import_subtitles,
    mux_publish,
    network,
    search_online,
    staging,
)
from backend.media.core import (
    media_executable,
    plex_path,
    probe,
    stamp,
)
from backend.media.subtitle_only import labelled_copy
from backend.media.subtitles import allowed, inspect_text

pytestmark = pytest.mark.integration

MOVIE = Path(__file__).resolve().parents[1] / "backend/media/fixtures/sample.mkv"
SRT = "1\n00:00:00,100 --> 00:00:01,600\n测试对白。\n".encode()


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
    work = {
        "title": "星轨档案",
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "900001",
        "year": 2023,
    }
    collection = {
        "id": "c1",
        "work": work,
        "order": "aired",
        "policy": {},
        "targets": [],
    }

    def video(n, sub=None, *, name=None):
        key = f"S01E{n:02d}"
        path = downloads / (name or f"[Orbit] 星轨档案 - {key} [BD 1080p].mkv")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(MOVIE, path)
        if sub:
            if sub == ".chs.srt":
                sub = ".chs.full.srt"
            path.with_name(path.stem + sub).write_bytes(SRT)
        collection["targets"].append(
            {"key": key, "season": 1, "episode": n, "title": key}
        )
        return {
            "path": str(path),
            "relative": path.relative_to(downloads).as_posix(),
            "release": "Orbit 星轨档案",
            "transfer_id": "torrent",
        }

    return tmp_path, config, collection, video


@pytest.mark.slow
def test_download_probe_subtitle_preview_publish_and_resume(library):
    data, config, coll, video = library
    assets = [
        video(i, ".chs.srt" if i <= 10 else ".en.srt" if i == 11 else ".zh.forced.srt")
        for i in range(1, 13)
    ]
    assert "video" in {
        t["codec_type"] for t in probe(assets[0]["path"], config)["streams"]
    }
    first = build_plan(data, config, coll, assets)
    assert first["progress"] == dict(
        total=12, downloaded=12, subtitled=10, published=0, waived=0
    )
    assert not Path(config["tv_root"]).exists()
    got = search_online(data, config, coll, assets)
    assert [s["key"] for s in got["items"]] == ["S01E11", "S01E12"]
    plan = build_plan(data, config, coll, assets)
    assert len(apply_plan(data, config, coll, plan)["published"]) == 12
    partial = build_plan(data, config, coll, assets)
    assert partial["progress"]["published"] == 12
    assert partial["progress"]["subtitled"] == 11
    added = import_subtitles(data, coll, "verified.chs.srt", SRT)["items"][0]
    d = {"subtitles": {"S01E12": added["id"]}}
    final = build_plan(data, config, coll, assets, d)
    assert not apply_plan(data, config, coll, final)["issues"]
    assert build_plan(data, config, coll, assets, d)["progress"]["published"] == 12
    for file in [f for f in final["files"] if f["kind"] == "video"]:
        assert Path(file["source"]).samefile(file["destination"])
    assert len(list(Path(config["tv_root"]).rglob("*.mkv"))) == 12


def _surround_asset(config, episode, layout="5.1", *, suffix=".mka"):
    path = Path(episode["path"]).with_suffix(suffix)
    subprocess.run(
        [
            media_executable("ffmpeg", config),
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=48000:cl={layout}",
            "-t",
            "4",
            "-c:a",
            "flac",
            str(path),
        ],
        check=True,
    )
    return {
        **episode,
        "relative": str(Path(episode["relative"]).with_suffix(suffix)),
        "path": str(path),
    }


def _video_with_stereo(config, source):
    subprocess.run(
        [
            media_executable("ffmpeg", config),
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(MOVIE),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-shortest",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )


@pytest.mark.slow
def test_bd_movie_publishes_with_external_surround_audio(library):
    data, config, coll, _ = library
    title = coll["work"]["title"]
    coll["work"]["kind"] = "movie"
    coll["targets"] = [{"key": "movie", "title": title}]
    coll["policy"]["pack"] = "bd"
    source = Path(config["download_root"]) / f"{title} [BDRip].mp4"
    _video_with_stereo(config, source)
    movie = {
        "path": str(source),
        "relative": source.name,
        "release": source.stem,
        "transfer_id": "movie-bd",
    }
    audio = _surround_asset(config, movie, suffix=".jpn.mka")
    sources = [movie, audio]
    plan = build_plan(data, config, coll, sources)
    assert plan["rows"][0]["external_audio"] == [audio["relative"]]
    assert apply_plan(data, config, coll, plan)["published"] == ["movie"]
    dest = Path(plan["rows"][0]["destination"])
    assert dest.suffix == ".mkv" and dest.is_relative_to(config["movie_root"])
    tracks = [s for s in probe(dest, config)["streams"] if s["codec_type"] == "audio"]
    assert [(s["channels"], s["disposition"]["default"]) for s in tracks] == [
        (2, 0),
        (6, 1),
    ]
    resume = build_plan(data, config, coll, sources)
    assert resume["progress"]["published"] == 1
    assert resume["rows"][0]["audio_mux"] == {"channels": 6, "track": 2, "added": 1}


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_extra_mux_upgrades_an_owned_copy_and_proves_cleanup(library, suffix):
    from backend.media.retirement import _proof

    data, config, coll, video = library
    feature = video(1)
    coll["library_root"] = config["tv_root"]
    extra_path = Path(config["download_root"]) / ("NCOP01" + suffix)
    _video_with_stereo(config, extra_path)
    extra = {**feature, "relative": extra_path.name, "path": str(extra_path)}
    partial = build_plan(data, config, coll, [feature, {**extra, "complete": False}])
    assert [(i["code"], i["relative"]) for i in partial["issues"]] == [("FILE_UNAVAILABLE", extra_path.name)]
    assert [f["kind"] for f in partial["files"]] == ["video"]
    plain = build_plan(data, config, coll, [feature, extra])
    assert not apply_plan(data, config, coll, plain)["issues"]
    old = Path(next(f["destination"] for f in plain["files"] if f["kind"] == "extra"))
    assert old.samefile(extra_path)

    sound = _surround_asset(config, extra)
    assets = [feature, extra, sound]
    pending = build_plan(
        data, config, coll, [feature, extra, {**sound, "complete": False}]
    )
    assert {i["code"] for i in pending["issues"]} == {"AUDIO_FILE_UNAVAILABLE"}
    assert all(f["kind"] != "extra" for f in pending["files"])
    plan = build_plan(data, config, coll, assets)
    op = next(f for f in plan["files"] if f["kind"] == "extra")
    assert op["mode"] == "mux"
    assert all("audio" not in f for f in plan["files"] if f["kind"] == "video")
    output = old.with_suffix(".mkv")
    if old != output:
        output.write_bytes(b"foreign")
        conflict = apply_plan(data, config, coll, plan)
        assert {i["code"] for i in conflict["issues"]} == {"TARGET_CONFLICT"}
        assert old.samefile(extra_path) and output.read_bytes() == b"foreign"
        output.unlink()
    assert not apply_plan(data, config, coll, plan)["issues"]
    tracks = [s for s in probe(output, config)["streams"] if s["codec_type"] == "audio"]
    assert [(s["channels"], s["disposition"]["default"]) for s in tracks] == [
        (2, 0),
        (6, 1),
    ]
    assert not output.samefile(extra_path) and (old == output or not old.exists())
    signature = stamp(output)
    for remaining in (assets, [feature, extra]):
        resumed = build_plan(data, config, coll, remaining)
        assert not resumed["issues"]
        assert all(f["mode"] == "existing" for f in resumed["files"])
        assert not apply_plan(data, config, coll, resumed)["issues"]
        assert stamp(output) == signature
    proof = _proof(
        data, coll, build_plan(data, config, coll, assets), assets, "torrent"
    )
    assert proof["destinations"][sound["path"]] == [str(output)]
    assert proof["covered"][sound["path"]] == stamp(sound["path"])


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mkv", ".mp4"])
def test_late_audio_replaces_owned_library_copy_and_resumes(
    library, monkeypatch, suffix
):
    data, config, coll, video = library
    entry = video(1, ".chs.srt", name="Pack/S01E01" + suffix)
    source = Path(entry["path"])
    if suffix == ".mp4":
        subprocess.run(
            [
                media_executable("ffmpeg", config),
                "-v",
                "error",
                "-y",
                "-i",
                str(MOVIE),
                "-c:v",
                "mpeg4",
                str(source),
            ],
            check=True,
        )
    source_signature = stamp(source)
    plain = build_plan(data, config, coll, [entry])
    old = Path(plain["rows"][0]["destination"])
    assert not apply_plan(data, config, coll, plain)["issues"]
    assert old.samefile(source)

    audio = _surround_asset(config, entry)
    assets = [entry, audio]
    plan = build_plan(data, config, coll, assets)
    op = next(f for f in plan["files"] if f["kind"] == "video")
    assert op["mode"] == "mux"
    assert (
        plan["required_bytes"]
        == source.stat().st_size + Path(audio["path"]).stat().st_size
    )
    assert plan["progress"]["published"] == 0
    if old.suffix == ".mp4":
        # 用户改过的旧文件不能替换，也不能先白白封装一遍才发现。
        old.unlink()
        old.write_bytes(b"edited")
        queue = StagingQueue(data, config, deferred=True)
        edited = build_plan(data, config, coll, assets)
        result = apply_plan(data, config, coll, edited, stager=queue.stager(coll))
        assert [i["code"] for i in result["issues"]] == ["TARGET_CONFLICT"]
        assert not queue.write() and old.read_bytes() == b"edited"
        old.unlink()
        os.link(source, old)
    assert not apply_plan(data, config, coll, plan)["issues"]
    dest = Path(op["destination"])
    assert dest.suffix == ".mkv" and not dest.samefile(source)
    assert dest.with_suffix(".zh.srt").exists() and (old == dest or not old.exists())
    assert stamp(source) == source_signature
    tracks = [s for s in probe(dest, config)["streams"] if s["codec_type"] == "audio"]
    assert [(s["channels"], s["disposition"]["default"]) for s in tracks] == [(6, 1)]
    published_stamp = stamp(dest)
    with monkeypatch.context() as patch:
        patch.setattr(
            "backend.media.mux_publish.mux_episode",
            lambda *args: pytest.fail("duplicate remux"),
        )
        for inputs in (assets, [entry], [], assets):
            resume = build_plan(data, config, coll, inputs)
            assert resume["rows"][0]["audio_mux"] == {
                "channels": 6,
                "track": 1,
                "added": 1,
            }
            assert resume["progress"]["published"] == 1
            assert all(f["mode"] == "existing" for f in resume["files"])
            assert not apply_plan(data, config, coll, resume)["issues"]
            assert stamp(dest) == published_stamp

    # The same pathname now carries a changed track. Failure must leave the previous
    # playable output intact, including when FFmpeg has already written partial bytes.
    _surround_asset(config, entry, "7.1")
    upgrade = build_plan(data, config, coll, assets)

    def fail_mux(video, audio, part, config):
        part.write_bytes(b"partial")
        raise MediaError("AUDIO_MUX_FAILED", "模拟短写")

    with monkeypatch.context() as patch:
        patch.setattr("backend.media.mux_publish.mux_episode", fail_mux)
        assert (
            apply_plan(data, config, coll, upgrade)["issues"][0]["code"]
            == "AUDIO_MUX_FAILED"
        )
    assert stamp(dest) == published_stamp and stamp(source) == source_signature
    assert not list(Path(config["tv_root"]).rglob("*.mux.part"))
    assert not apply_plan(data, config, coll, upgrade)["issues"]
    assert (
        build_plan(data, config, coll, assets)["rows"][0]["audio_mux"]["channels"] == 8
    )

    # 成品丢失后，只有原视频不能重建已经封入外挂音轨的版本。
    dest.unlink()
    Path(audio["path"]).unlink()
    missing = build_plan(data, config, coll, [entry])
    assert missing["rows"][0]["status"] == "audio_file_unavailable"
    assert [issue["code"] for issue in missing["issues"]] == ["AUDIO_FILE_UNAVAILABLE"]
    assert not missing["files"]


@pytest.mark.slow
def test_audio_stale_manifest_and_foreign_files_are_preserved(library):
    data, config, coll, video = library
    entry = video(1)
    audio = _surround_asset(config, entry)
    incomplete = build_plan(data, config, coll, [entry, {**audio, "complete": False}])
    assert not incomplete["files"]
    assert {i["code"] for i in incomplete["issues"]} == {"AUDIO_FILE_UNAVAILABLE"}
    assets = [entry, audio]
    plan = build_plan(data, config, coll, assets)
    dest = Path(plan["rows"][0]["destination"])
    queue = StagingQueue(data, config, deferred=True)

    def publish_staged(plan):
        stager = queue.stager(coll)
        result = apply_plan(data, config, coll, plan, stager=stager)
        stager.settle()
        staging.collect(data)
        return result

    assert publish_staged(plan)["staging"] == ["S01E01"]
    prepared = Path(staging.load(data, queue.write()["id"])["file"])
    assert prepared.is_file()
    _surround_asset(config, entry, "stereo")
    assert publish_staged(plan)["issues"][0]["code"] == "STALE_PLAN"
    assert not dest.exists()
    current = build_plan(data, config, coll, assets)
    # 写好的成品含有旧音轨，不能给新计划用。
    assert publish_staged(current)["staging"] == ["S01E01"]
    assert not dest.exists() and not prepared.exists()
    # 取用后、改名前又被改动的成品同样不能入库。
    queue.write()
    op = next(f for f in current["files"] if f["kind"] == "video")
    root, roots = Path(config["tv_root"]), [config["download_root"]]
    ready = queue.stager(coll).file("S01E01", op, root, "mux")
    ready.path.write_bytes(b"changed")
    with pytest.raises(MediaError, match="暂存文件已变化"):
        mux_publish.publish_mux(data, config, "c1", root, roots, op, ready)
    assert not dest.exists()
    assert publish_staged(current)["staging"] == ["S01E01"]
    queue.write()
    ready = queue.stager(coll).file("S01E01", op, root, "mux")
    mux_publish.publish_mux(data, config, "c1", root, roots, op, ready)
    assert dest.is_file() and staging.load(data, ready.job) is None
    dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(entry["path"], dest)
    before = stamp(dest)
    assert (
        apply_plan(data, config, coll, current)["issues"][0]["code"]
        == "TARGET_CONFLICT"
    )
    assert (
        build_plan(data, config, coll, assets)["rows"][0]["status"] == "target_conflict"
    )
    assert before == stamp(dest)


@pytest.mark.slow
def test_two_workers_install_only_one_remux(library, monkeypatch):
    data, config, coll, video = library
    episode = video(1)
    assets = [episode, _surround_asset(config, episode)]
    plan = build_plan(data, config, coll, assets)
    started, resume, calls = threading.Event(), threading.Event(), []
    real = mux_publish.mux_episode

    def slower(*args):
        calls.append(1)
        started.set()
        assert resume.wait(10)
        return real(*args)

    monkeypatch.setattr(mux_publish, "mux_episode", slower)
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(apply_plan, data, config, coll, plan)
        try:
            assert started.wait(10)
            other = apply_plan(data, config, coll, plan)
            assert other["issues"][0]["code"] == "MUX_IN_PROGRESS"
        finally:
            resume.set()
        assert not active.result()["issues"]
    assert not apply_plan(data, config, coll, plan)["issues"]
    assert calls == [1]


def _crash_during_audio_install(data, config, coll, plan, old, point):
    from unittest.mock import patch

    real_unlink = Path.unlink

    def interrupted(path, *args, **kwargs):
        if point == "linked" and path.name.startswith("stage-") and path.is_file():
            if Path(plan["rows"][0]["destination"]).exists():
                os._exit(71)
        result = real_unlink(path, *args, **kwargs)
        if point == "retired" and path == old:
            os._exit(71)
        return result

    with patch.object(Path, "unlink", interrupted):
        apply_plan(data, config, coll, plan, stager=StagingQueue(data, config).stager(coll))


@pytest.mark.slow
@pytest.mark.parametrize("point", ["linked", "retired"])
def test_interrupt_after_output_install_recovers_staging_and_old_receipts(
    library, monkeypatch, point
):
    from backend.media.publish import _path_key
    from backend.media.subtitles import database

    data, config, coll, video = library
    config["staging_root"] = str(data / "private-staging")
    source = video(1, name="Pack/S01E01.mp4")
    plain = build_plan(data, config, coll, [source])
    assert not apply_plan(data, config, coll, plain)["issues"]
    old = Path(plain["rows"][0]["destination"])
    assets = [source, _surround_asset(config, source)]
    upgrade = build_plan(data, config, coll, assets)
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_during_audio_install,
        args=(data, config, coll, upgrade, old, point),
    )
    child.start()
    child.join(timeout=20)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 71
    dst = old.with_suffix(".mkv")
    installed = stamp(dst)
    # 成品已经改名到位，重启后只补登记，不再封装，留在暂存目录里的另一个名字也要清掉。
    monkeypatch.setattr(
        "backend.media.mux_publish.mux_episode", lambda *args: pytest.fail("duplicate remux")
    )
    stager = StagingQueue(data, config).stager(coll)
    resumed = apply_plan(data, config, coll, build_plan(data, config, coll, assets), stager=stager)
    assert not resumed["issues"]
    stager.settle()
    assert stamp(dst) == installed and not old.exists()
    assert not list(Path(config["staging_root"]).glob("*.part"))
    with database(data) as db:
        assert not db.execute(
            "SELECT 1 FROM writes WHERE dest=?", (_path_key(old),)
        ).fetchone()
        assert db.execute(
            "SELECT dest FROM published WHERE collection=?", (coll["id"],)
        ).fetchone()[0] == str(dst)


@pytest.mark.parametrize("second_season", [1, 2])
def test_season_extras_keep_their_own_same_named_subtitles(library, second_season):
    data, cfg, collection, video = library
    work = collection["work"]
    special = plex_path(cfg["tv_root"], work, [{"season": 0, "episode": 9}], ".MKV")
    assert special.parts[-2:] == ("S00", "S00E09 - 星轨档案 (2023).mkv")

    def release(season, group):
        key = f"S{season:02}E01"
        order = {
            **collection,
            "id": group,
            "targets": [{"season": season, "episode": 1, "key": key}],
        }
        feature = video(1, name=f"{group}/Season {season:02}/{key}.mkv")
        pack = Path(feature["path"]).parent
        feature["transfer_id"] = key
        assets = [feature]
        for name, contents in (
            ("NCOP.mkv", MOVIE.read_bytes()),
            ("NCOP.chs.srt", SRT + str(season).encode()),
        ):
            path = pack / name
            path.write_bytes(contents)
            assets.append(
                {
                    "relative": f"{pack.name}/{name}",
                    "path": str(path),
                    "transfer_id": key,
                }
            )
        return order, assets, build_plan(data, cfg, order, assets)

    first, _, first_plan = release(1, "one")
    second, second_assets, stale = release(second_season, "two")
    assert not apply_plan(data, cfg, first, first_plan)["issues"]
    # A second worker planned an identical basename before the first worker published.
    problems = {i["code"] for i in apply_plan(data, cfg, second, stale)["issues"]}
    if second_season == 1:
        assert problems == {"TARGET_CONFLICT"}
        Path(second_assets[-1]["path"]).write_bytes(SRT + b"2")
    else:
        assert not problems
    recent = build_plan(data, cfg, second, second_assets)
    assert not recent["issues"]
    assert not apply_plan(data, cfg, second, recent)["issues"]
    paths = [
        Path(next(f["destination"] for f in p["files"] if f["kind"] == "extra"))
        for p in (first_plan, recent)
    ]
    assert paths[0] != paths[1]
    assert paths[0].parent == special.parents[1] / "S01" / "Other"
    assert paths[1].parent == special.parents[1] / f"S{second_season:02}" / "Other"
    assert paths[0].name == "NCOP.mkv"
    if second_season == 1:
        assert paths[1].name.startswith("NCOP - S01-")
    else:
        assert paths[1].name == "NCOP.mkv"
    for season, path in enumerate(paths, 1):
        assert path.with_suffix(".zh.srt").read_bytes() == SRT + str(season).encode()
    again = build_plan(data, cfg, second, second_assets)
    assert all(f["mode"] == "existing" for f in again["files"])


def test_bd_sidecar_languages_extras_and_late_subtitles(library):
    data, cfg, collection, video = library
    root = data / "downloads"
    files = [video(1), video(2)]

    def companion(rel, contents):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(contents)
        files.append({"path": str(f), "relative": rel, "transfer_id": "torrent"})
        return f

    sc = companion("Subs/简体中文/01.srt", SRT)
    tc = companion("Subs/繁體中文/01.srt", SRT.replace(b"1,600", b"1,700"))
    eng = companion("Subs/English/01.srt", SRT.replace(b"1,600", b"1,800"))
    op = companion("SPs/NCOP01.mkv", MOVIE.read_bytes())
    op_sub = companion("SPs/NCOP01.chs.srt", SRT)
    companion("Subs/Season 02/01.chs.srt", SRT)
    plan = build_plan(data, cfg, collection, files)
    assert [r.get("local_simplified") for r in plan["rows"]] == [True, False]
    assert plan["issues"] == []
    assert apply_plan(data, cfg, collection, plan)["issues"] == []
    by_source = {Path(f["source"]): Path(f["destination"]) for f in plan["files"]}
    assert {by_source[src].suffixes[-2] for src in (sc, tc, eng)} == {
        ".zh",
        ".chi",
        ".en",
    }
    assert (
        by_source[op]
        == by_source[Path(files[0]["path"])].parent / "Other" / "NCOP01.mkv"
    )
    assert by_source[op_sub].parent == by_source[op].parent
    assert all(src.read_bytes() == dst.read_bytes() for src, dst in by_source.items())
    assert not [
        f
        for f in build_plan(data, cfg, collection, files)["files"]
        if f["mode"] != "existing"
    ]
    late = companion("Subs/简体中文/02.srt", SRT)
    retry = build_plan(data, cfg, collection, files)
    assert [f["source"] for f in retry["files"] if f["mode"] != "existing"] == [
        str(late)
    ]
    assert all(r["local_simplified"] for r in retry["rows"])
    assert apply_plan(data, cfg, collection, retry)["issues"] == []
    retired = build_plan(data, cfg, collection, [])
    assert all(r["published"] and r["local_simplified"] for r in retired["rows"])
    assert not [f for f in retired["files"] if f["mode"] != "existing"]


def test_sidecar_names_ignore_zero_padding_but_keep_episode_boundaries(library):
    data, cfg, collection, video = library
    assets = [
        video(n, name=f"[Orbit] 星轨档案 - {label}.mkv")
        for n, label in [(1, "01"), (2, "2"), (10, "10")]
    ]
    root = Path(cfg["download_root"])
    for name in ("1.chs", "02.chs", "10.chs", "11", "1.5.chs", "01.5"):
        (root / f"[Orbit] 星轨档案 - {name}.srt").write_bytes(SRT)
    (root / "[orbit] 星轨档案 - 001.srt").write_bytes(SRT)
    plan = build_plan(data, cfg, collection, assets)
    assert [r["local_simplified"] for r in plan["rows"]] == [True, True, True]
    assert {r["key"]: {s["label"] for s in r["candidates"]} for r in plan["rows"]} == {
        "S01E01": {"[Orbit] 星轨档案 - 1.chs.srt", "[orbit] 星轨档案 - 001.srt"},
        "S01E02": {"[Orbit] 星轨档案 - 02.chs.srt"},
        "S01E10": {"[Orbit] 星轨档案 - 10.chs.srt"},
    }


def test_multi_season_pack_routes_each_extra_and_its_subtitles(library):
    data, cfg, c, video = library
    assets = []
    for season in (0, 1, 2):
        key = f"S{season:02d}E01"
        feature = video(1, name=f"Show S00-S02/Season {season:02d}/{key}.mkv")
        c["targets"][-1] = {"key": key, "season": season, "episode": 1}
        assets.append(feature)

    def add(relative, contents):
        path = Path(cfg["download_root"]) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        assets.append(
            {"relative": relative, "path": str(path), "transfer_id": "torrent"}
        )
        return path

    extras = {}
    for season in (0, 1, 2):
        folder = f"Show S00-S02/Season {season:02d}"
        op = add(f"{folder}/Extras/NCOP.mkv", MOVIE.read_bytes())
        sub = add(f"{folder}/Subs/NCOP.en.srt", SRT + str(season).encode())
        extras[season] = op, sub
    series_op = add("Show S00-S02/Extras/Trailer.mkv", MOVIE.read_bytes())
    plan = build_plan(data, cfg, c, assets)
    assert not plan["issues"]
    assert not apply_plan(data, cfg, c, plan)["issues"]
    outputs = {Path(f["source"]): Path(f["destination"]) for f in plan["files"]}
    show = Path(plan["rows"][0]["destination"]).parents[1]
    for season, (op, sub) in extras.items():
        assert outputs[op] == show / f"S{season:02d}" / "Other/NCOP.mkv"
        assert outputs[sub] == outputs[op].with_suffix(".en.srt")
        assert outputs[sub].read_bytes() == sub.read_bytes()
    assert outputs[series_op] == show / "Other/Trailer.mkv"
    assert all("extra_season" in r for r in plan["extras"] if r.get("destination"))
    again = build_plan(data, cfg, c, assets)
    assert all(f["mode"] == "existing" for f in again["files"])
    # Selecting just one season of the same pack does not turn its shared trailer
    # into a season-specific extra.
    partial = {**c, "targets": [t for t in c["targets"] if t["season"] == 1]}
    partial_plan = build_plan(data, cfg, partial, assets)
    assert next(
        item["destination"]
        for item in partial_plan["extras"]
        if item["relative"].endswith("Extras/Trailer.mkv")
    ) == str(outputs[series_op])
    # Another order sees these same source paths without the original season folders.
    # Neither an inferred season nor a missing one should produce an additional copy.
    original_op = extras[2][0]
    simplified = [a for a in assets if Path(a["path"]) in (series_op, original_op)]
    simplified = [
        {**a, "relative": "Extras/" + Path(a["path"]).name} for a in simplified
    ]
    repeated = build_plan(data, cfg, partial, [assets[1], *simplified])
    retained = {
        Path(f["source"]): Path(f["destination"])
        for f in repeated["files"]
        if f["kind"] == "extra"
    }
    assert retained == {
        series_op: outputs[series_op],
        original_op: outputs[original_op],
    }
    assert {r["extra_season"] for r in repeated["extras"] if r.get("destination")} == {
        None,
        2,
    }


def test_second_cour_folder_publishes_into_the_long_season(library):
    """A 24-episode provider season from a pack split into "S1" and "S2" folders.

    The "S2" folder restarts at 01. The other ways of numbering the second cour are
    checked without publishing in test_bd_structure.py.
    """
    label = "{local:02d}"
    data, cfg, c, video = library
    c["work"].update(
        title="古见同学有交流障碍症",
        original_title="古見さんは、コミュ症です。",
        romanized_titles=["Komi-san wa, Komyushou desu."],
    )
    group = "[Nekomoe kissaten&VCB-Studio]"
    release = (
        "[喵萌奶茶屋&VCB-Studio] 古见同学有交流障碍 / Komi-san wa, Komyushou Desu. / "
        "古見さんは、コミュ症です。 10-bit 1080p HEVC BDRip [S1-2 Fin]"
    )
    root = Path(cfg["download_root"])
    assets, labels = [], {}

    def folder(season):
        return f"Komi-san/{group} Komi-san wa, Komyushou Desu. S{season} [Ma10p_1080p]"

    for n in range(1, 25):
        season = 1 if n <= 12 else 2
        tag = f"{n:02d}" if season == 1 else label.format(local=n - 12, total=n)
        stem = f"{group} Komi-san S{season} [{tag}][Ma10p_1080p][x265_flac]"
        labels[f"S01E{n:02d}"] = stem
        episode = video(n, name=f"{folder(season)}/{stem}.mkv")
        subtitle = root / folder(season) / f"{stem}.jpsc.ass"
        subtitle.write_bytes(SRT)
        assets += [
            {**episode, "release": release},
            {
                "path": str(subtitle),
                "relative": f"{folder(season)}/{subtitle.name}",
                "release": release,
                "transfer_id": "torrent",
            },
        ]
    bonus = {}
    for season in (1, 2):
        relative = f"{folder(season)}/SPs/{group} Komi-san S{season} [NCOP][Ma10p_1080p][x265_flac].mkv"
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MOVIE.read_bytes())
        bonus[season] = path
        assets.append(
            {
                "path": str(path),
                "relative": relative,
                "release": release,
                "transfer_id": "torrent",
            }
        )
    plan = build_plan(data, cfg, c, assets)
    assert not plan["issues"]
    assert all(not r["issues"] for r in plan["rows"])
    sources = {
        Path(f["destination"]).name.split(" ")[0]: Path(f["source"]).stem
        for f in plan["files"]
        if f["kind"] == "video"
    }
    assert sources == labels
    # Each "S2" subtitle sits beside its episode, not loose under Other.
    assert not [f for f in plan["files"] if f["kind"] == "extra_subtitle"]
    beside = {
        Path(f["source"]).name: Path(f["destination"]).name
        for f in plan["files"]
        if f["kind"] == "subtitle"
    }
    assert len(beside) == 24
    assert beside[labels["S01E13"] + ".jpsc.ass"].startswith("S01E13")
    # The bonus reels of both folders belong to season one.
    extras = {
        Path(f["source"]): Path(f["destination"])
        for f in plan["files"]
        if f["kind"] == "extra"
    }
    season_one = Path(plan["rows"][0]["destination"]).parent
    assert {extras[bonus[s]].parent for s in (1, 2)} == {season_one / "Other"}
    assert not apply_plan(data, cfg, c, plan)["issues"]
    assert len(list((Path(cfg["tv_root"])).rglob("S01E*.mkv"))) == 24


def test_later_season_pack_publishes_onto_the_merged_numbers(library):
    """The provider counts a sequel as S01E07–E10; its own pack counts from 01 again."""
    data, cfg, c, video = library
    # test_release_seasons.py covers both S2 and 第二季. Check publication with
    # the season only in the release and folder, not in the sidecar's name.
    release = "[Orbit] 星轨档案 第二季 [BDRip 1080p]"
    c["work"]["romanized_titles"] = ["Hoshi Kiroku"]
    c["targets"] += [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"S01E{n:02d}"}
        for n in range(1, 7)
    ]
    parts = [
        {"season": 1, "index": 1, "first": 1, "last": 6, "label": None},
        {"season": 1, "index": 2, "first": 7, "last": 10, "label": 2},
    ]
    root = Path(cfg["download_root"])
    assets, stems = [], {}
    for n in range(7, 11):
        stem = f"[Orbit] Hoshi Kiroku - {n - 6:02d} [1080p]"
        stems[f"S01E{n:02d}"] = stem
        episode = video(n, name=f"Hoshi Kiroku S2/{stem}.mkv")
        subtitle = root / "Hoshi Kiroku S2" / f"{stem}.sc.ass"
        subtitle.write_bytes(SRT)
        assets += [
            {**episode, "release": release},
            {
                "path": str(subtitle),
                "relative": f"Hoshi Kiroku S2/{subtitle.name}",
                "release": release,
                "transfer_id": "torrent",
            },
        ]

    def placed(plan, kind):
        return {
            Path(f["destination"]).name.split(" ")[0]: Path(f["source"]).name
            for f in plan["files"]
            if f["kind"] == kind
        }

    # Without the parts saved at submit, a "season two" file is nobody's episode 01.
    assert not placed(build_plan(data, cfg, c, assets), "video").keys() & set(stems)
    plan = build_plan(data, cfg, c, [{**a, "parts": parts} for a in assets])
    assert placed(plan, "video") == {k: v + ".mkv" for k, v in stems.items()}
    assert placed(plan, "subtitle") == {k: v + ".sc.ass" for k, v in stems.items()}
    assert not [f for f in plan["files"] if f["kind"].startswith("extra")]
    apply_plan(data, cfg, c, plan)
    published = sorted(p.name[:6] for p in Path(cfg["tv_root"]).rglob("S01E*.mkv"))
    assert published == sorted(stems)


def test_bundled_subtitles_keep_languages_and_unassigned_files(library):
    data, cfg, c, video = library
    feature = video(1)
    archive = data / "downloads" / "字幕.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("SC/01.srt", SRT)
        z.writestr("TC/01.srt", SRT)
        z.writestr("English/different.srt", SRT)
    unrelated = archive.with_name("Other.zip")
    with zipfile.ZipFile(unrelated, "w") as z:
        z.writestr("01.en.srt", SRT)
    assets = [
        feature,
        {"path": str(archive), "relative": archive.name, "transfer_id": "torrent"},
        {"path": str(unrelated), "relative": unrelated.name, "transfer_id": "unrelated"},
    ]
    plan = build_plan(data, cfg, c, assets)
    row = plan["rows"][0]
    assert row["local_simplified"]
    assert {item["label"] for item in row["candidates"]} == {"SC/01.srt", "TC/01.srt"}
    assert apply_plan(data, cfg, c, plan)["issues"] == []
    dst = Path(plan["rows"][0]["destination"])
    assert (
        dst.with_suffix(".zh.srt").read_bytes()
        == dst.with_suffix(".chi.srt").read_bytes()
        == SRT
    )
    assert len(list((dst.parent / "Other" / "Subtitles").glob("different-*.srt"))) == 1


def test_embedded_coverage():
    from backend.media.workflow import _embedded

    tracks = _embedded(
        [
            {
                "codec_type": "subtitle",
                "index": 1,
                "tags": {"language": "zho", "title": "简中完整对白"},
                "codec_name": "hdmv_pgs_subtitle",
            },
            {
                "codec_type": "subtitle",
                "index": 2,
                "tags": {"language": "zh", "title": "简中对白"},
                "disposition": {"forced": 1},
            },
            {"codec_type": "subtitle", "index": 3, "tags": {"language": "und"}},
            {
                "codec_type": "subtitle",
                "index": 4,
                "tags": {"language": "eng", "title": "Full"},
            },
        ]
    )
    assert [allowed(t, {}) for t in tracks] == [True, False, False, False]
    assert not allowed(tracks[0], {"text_only": True})
    assert not allowed(
        {"language": "zh", "purpose": "dialogue"}, {"strict_simplified": True}
    )
    assert inspect_text("unknown.chs.srt", SRT)["purpose"] == "unknown"
    assert inspect_text("known.chs.full.srt", SRT)["purpose"] == "dialogue"


def test_embedded_script_comes_from_the_ietf_tag():
    from backend.media.workflow import _embedded

    def lang(**tags):
        [track] = _embedded([{"codec_type": "subtitle", "index": 2, "tags": tags}])
        return track["language"], track["purpose"]

    assert lang(language="chi", language_ietf="zh-Hant") == ("zh-Hant", "dialogue")
    assert lang(language="chi") == ("zh", "unknown")
    # A bare "Chinese" title takes the script from the tag; a named language stays.
    assert lang(title="中文", language_ietf="zh-Hans") == ("zh-Hans", "dialogue")
    assert lang(title="English", language_ietf="zh-Hans")[0] == "en"
    assert lang(title="繁體", language_ietf="zh-Hans")[0] == "zh-Hant"
    assert lang(language="und") == ("und", "unknown")


def _ebml(data):
    """(id, payload) of the EBML elements in `data`."""
    pos = 0
    while pos < len(data):
        n = 9 - data[pos].bit_length()
        element, pos = data[pos : pos + n], pos + n
        m = 9 - data[pos].bit_length()
        size = int.from_bytes(data[pos : pos + m], "big") ^ (1 << 7 * m)
        pos += m
        yield element, data[pos : pos + size]
        pos += size


def _element(element, payload):
    return element + (len(payload) | 1 << 56).to_bytes(8, "big") + payload


def test_mkv_retries_temporary_read_error_and_finds_ordered_chapters_at_the_end(tmp_path, monkeypatch):
    from backend.media import matroska

    path = tmp_path / "ordered.mkv"
    uid = bytes(range(16))
    chapters = _element(bytes.fromhex("6e67"), uid)
    for element in ("b6", "45b9", "1043a770"):
        chapters = _element(bytes.fromhex(element), chapters)
    # 另一个章节版本引用别的片段，但它不是默认版。
    other = bytes(range(16, 32))
    spare = _element(bytes.fromhex("45db"), b"\0") + _element(
        b"\xb6", _element(bytes.fromhex("6e67"), other)
    )
    main = _element(bytes.fromhex("45db"), b"\1") + _element(b"\xb6", b"")
    editions = _element(
        bytes.fromhex("1043a770"),
        _element(bytes.fromhex("45b9"), spare) + _element(bytes.fromhex("45b9"), main),
    )
    cluster = _element(bytes.fromhex("1f43b675"), b"payload" * 2048)
    # An unknown-sized cluster ends at the next segment-level element.
    last = bytes.fromhex("1f43b675ff") + _element(b"\xa3", b"block")
    path.write_bytes(
        _element(bytes.fromhex("1a45dfa3"), b"")
        + _element(bytes.fromhex("18538067"), cluster + last + chapters)
    )
    signature = tuple(stamp(path))

    def unavailable(*args, **kwargs):
        raise OSError("temporary")

    with monkeypatch.context() as patch:
        patch.setattr(matroska, "open", unavailable, raising=False)
        with pytest.raises(OSError):
            matroska.external_segments(str(path), signature)
    assert matroska.external_segments(str(path), signature) == (uid.hex(),)
    assert matroska.alternate_segments(str(path), signature) == ()
    two = tmp_path / "two-editions.mkv"
    two.write_bytes(
        _element(bytes.fromhex("1a45dfa3"), b"")
        + _element(bytes.fromhex("18538067"), cluster + editions)
    )
    signature = tuple(stamp(two))
    assert matroska.external_segments(str(two), signature) == (other.hex(),)
    assert matroska.alternate_segments(str(two), signature) == (other.hex(),)

    # 带有效 SeekHead 时直接跳到末尾 Chapters，不顺序遍历海量 Cluster；SeekHead 损坏时回退顺序扫描。
    def _seek(target_id, pos):
        id_bytes = target_id.to_bytes((target_id.bit_length() + 7) // 8, "big")
        pos_bytes = pos.to_bytes(4, "big")
        return _element(
            bytes.fromhex("4dbb"),
            _element(bytes.fromhex("53ab"), id_bytes) + _element(bytes.fromhex("53ac"), pos_bytes),
        )

    many_clusters = cluster * 8
    placeholder = _element(bytes.fromhex("114d9b74"), _seek(0x1043A770, 0))
    chapters_offset = len(placeholder) + len(many_clusters)
    real_seek = _element(bytes.fromhex("114d9b74"), _seek(0x1043A770, chapters_offset))
    assert len(real_seek) == len(placeholder)
    indexed = tmp_path / "seekhead.mkv"
    indexed.write_bytes(
        _element(bytes.fromhex("1a45dfa3"), b"")
        + _element(bytes.fromhex("18538067"), real_seek + many_clusters + chapters)
    )
    seeks = []
    real_open = open

    class _CountingFile:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._f.__exit__(*a)

        def read(self, n=-1):
            return self._f.read(n)

        def tell(self):
            return self._f.tell()

        def seek(self, pos, whence=0):
            seeks.append(pos)
            return self._f.seek(pos, whence)

    with monkeypatch.context() as patch:
        patch.setattr(matroska, "open", lambda *a, **k: _CountingFile(real_open(*a, **k)), raising=False)
        assert matroska.external_segments(str(indexed), tuple(stamp(indexed))) == (uid.hex(),)
    # 8 个 Cluster 若顺序扫描需额外跳 8+ 次，SeekHead 应直接定位。
    assert len(seeks) < 12

    broken = tmp_path / "broken-seekhead.mkv"
    bad_seek = _element(bytes.fromhex("114d9b74"), _seek(0x1043A770, chapters_offset + 5))
    broken.write_bytes(
        _element(bytes.fromhex("1a45dfa3"), b"")
        + _element(bytes.fromhex("18538067"), bad_seek + many_clusters + chapters)
    )
    assert matroska.external_segments(str(broken), tuple(stamp(broken))) == (uid.hex(),)

    # 第一项已经读到了 Chapters，随后 Cues 越界，回退时仍须重新读到外部依赖。
    bad_cues = _seek(0x1C53BB6B, 0xFFFFFFFF)
    mixed = _element(
        bytes.fromhex("114d9b74"), _seek(0x1043A770, chapters_offset + len(bad_cues)) + bad_cues
    )
    broken.write_bytes(
        _element(bytes.fromhex("1a45dfa3"), b"")
        + _element(bytes.fromhex("18538067"), mixed + many_clusters + chapters)
    )
    assert matroska.external_segments(str(broken), tuple(stamp(broken))) == (uid.hex(),)


def test_silent_subtitle_sampler_is_stopped_and_retry_caches_only_success(library, monkeypatch):
    from backend.media import core, subtitles

    data, cfg, _, video = library
    path = video(1)["path"]
    popen = subprocess.Popen
    children = []
    scripts = iter(["import time; time.sleep(5)", f"import sys; sys.stdout.buffer.write({SRT!r})"])

    def sample(command, **kwargs):
        proc = popen([sys.executable, "-c", next(scripts)], **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", sample)
    with core.persistent_probe_cache(data):
        # 同一轨首次读取时进程静默，必须被终止，且不能把这次非零退出当作空字幕缓存。
        with monkeypatch.context() as patch:
            patch.setattr(subtitles, "SAMPLE_TIMEOUT", 0.1)
            assert subtitles.sample_tracks(path, [1], 120, cfg) == {}
        [child] = children
        assert child.returncode is not None and child.returncode != 0
        assert subtitles.sample_tracks(path, [1], 120, cfg) == {1: ["测试对白。"]}
        subtitles._sampled_tracks.cache_clear()
        assert subtitles.sample_tracks(path, [1], 120, cfg) == {1: ["测试对白。"]}
        assert len(children) == 2


def _mkvmerge_subtitles(config, path, scripts):
    """An MKV whose untitled SRT tracks say "chi" in the old Language field and the
    script only in LanguageBCP47, as mkvmerge writes them (7³ACG's 地。 BDRip)."""
    subs = []
    for i, _ in enumerate(scripts):
        sub = path.with_name(f"track{i}.srt")
        sub.write_bytes(SRT)
        subs.append(sub)
    built = path.with_name("muxed.mkv")
    subprocess.run(
        [
            media_executable("ffmpeg", config),
            *("-nostdin", "-v", "error", "-y", "-i", str(MOVIE)),
            *(arg for sub in subs for arg in ("-i", str(sub))),
            *("-map", "0"),
            *(arg for i in range(len(subs)) for arg in ("-map", str(i + 1))),
            *("-c", "copy", "-c:s", "srt", "-metadata:s:s", "language=chi"),
            str(built),
        ],
        check=True,
    )
    [(ebml_id, header), (segment_id, segment)] = _ebml(built.read_bytes())
    tags, children = iter(scripts), []
    for element, payload in _ebml(segment):
        # Seek and cue positions would point past the longer track header.
        if element in {b"\x11\x4d\x9b\x74", b"\xec", b"\x1c\x53\xbb\x6b"}:
            continue
        if element == b"\x16\x54\xae\x6b":
            entries = []
            for child, entry in _ebml(payload):
                if child != b"\xae":
                    continue  # CRC-32 of the old header
                if (b"\x83", b"\x11") in _ebml(entry):
                    entry += _element(b"\x22\xb5\x9d", next(tags).encode())
                entries.append(_element(child, entry))
            payload = b"".join(entries)
        children.append(_element(element, payload))
    path.write_bytes(
        _element(ebml_id, header) + _element(segment_id, b"".join(children))
    )
    built.unlink()


def test_mkvmerge_script_tags_satisfy_untitled_embedded_tracks(library):
    data, config, coll, video = library
    episode = video(1)
    _mkvmerge_subtitles(config, Path(episode["path"]), ["zh-Hans", "zh-Hant"])
    streams = probe(episode["path"], config)["streams"]
    assert [s["tags"].get("language") for s in streams[1:]] == ["chi", "chi"]
    row = build_plan(data, config, coll, [episode])["rows"][0]
    assert [(c["id"], c["language"], c["purpose"]) for c in row["candidates"]] == [
        ("track:1", "zh-Hans", "dialogue"),
        ("track:2", "zh-Hant", "dialogue"),
    ]
    assert row["subtitle_satisfied"] and row["subtitle"]["id"] == "track:1"
    assert row["local_simplified"]
    coll["policy"] = {"strict_simplified": True}
    assert build_plan(data, config, coll, [episode])["rows"][0]["subtitle_satisfied"]


def test_track_header_that_does_not_line_up_is_ignored(library, monkeypatch):
    from backend.media import matroska

    data, config, coll, video = library
    episode = video(1)
    _mkvmerge_subtitles(config, Path(episode["path"]), ["zh-Hans", "zh-Hant"])
    for tracks in [(("chi", "zh-Hans"),), (("eng", "zh-Hans"), ("chi", "zh-Hant"))]:
        monkeypatch.setattr(matroska, "subtitle_languages", lambda p, s, t=tracks: t)
        row = build_plan(data, config, coll, [episode])["rows"][0]
        assert {c["language"] for c in row["candidates"]} == {"zh"}
        assert not row["subtitle_satisfied"]


def test_untitled_chinese_tracks_are_told_apart_by_their_dialogue(library, tmp_path):
    data, config, coll, video = library
    episode = video(1)
    texts = {"hans": "这个问题我们还没说过几句话", "hant": "這個問題我們還沒說過幾句話"}
    tracks = []
    for name, text in texts.items():
        cues = (
            f"{n}\n00:00:00,{n * 10:03} --> 00:00:00,{n * 10 + 9:03}\n{text}{n}\n" for n in range(1, 31)
        )
        tracks.append(tmp_path / f"{name}.srt")
        tracks[-1].write_text("\n".join(cues), encoding="utf-8")
    output = tmp_path / "muxed.mkv"
    subprocess.run(
        [
            media_executable("ffmpeg", config), "-nostdin", "-v", "error", "-i", episode["path"],
            *(arg for t in tracks for arg in ("-i", str(t))),
            "-map", "0:v:0", "-map", "1:0", "-map", "2:0", "-c", "copy", "-c:s", "srt",
            "-metadata:s:s:0", "language=chi", "-metadata:s:s:1", "language=und", str(output),
        ],
        check=True,
    )
    os.replace(output, episode["path"])
    row = build_plan(data, config, coll, [episode])["rows"][0]
    # 封装没写语言的那条，对白认得出来，但播放器不会显示成中文，要提醒。
    assert "player_note" not in row["candidates"][0]
    assert "内封轨 2" in row["candidates"][1]["player_note"]
    # 可以另存成带中文标记的外挂，视频不改动。
    before = Path(episode["path"]).read_bytes()
    dest, raw = labelled_copy(episode["path"], row["candidates"][1], Path(row["destination"]), config)
    assert dest.name == Path(row["destination"]).stem + ".zh.srt"
    assert raw.decode("utf-8").count(texts["hant"]) == 30
    assert Path(episode["path"]).read_bytes() == before
    assert [(t["language"], t["purpose"], t["language_source"]) for t in row["candidates"]] == [
        ("zh-Hans", "dialogue", "content"), ("zh-Hant", "dialogue", "content"),
    ]
    assert row["candidates"][1]["preview"][0] == texts["hant"] + "1"
    assert row["subtitle"]["id"] == "track:1"
    # 手动选过的那条不会因为识别出简体而换掉。
    chosen = {"subtitles": {"S01E01": "track:2"}}
    assert build_plan(data, config, coll, [episode], chosen)["rows"][0]["subtitle"]["id"] == "track:2"


def test_hardsubs_bound_to_inspected_edition(library):
    data, cfg, c, video = library
    a = video(1)
    initial = build_plan(data, cfg, c, [a])["rows"][0]
    d = {"hardsubs": {"S01E01": initial["source_identity"]}}
    assert build_plan(data, cfg, c, [a], d)["rows"][0]["subtitle_satisfied"]
    newer = {**a, "transfer_id": "different-release"}
    assert not build_plan(data, cfg, c, [newer], d)["rows"][0]["subtitle_satisfied"]
    assert not build_plan(data, cfg, c, [a], {"hardsubs": ["S01E01"]})["rows"][0][
        "subtitle_satisfied"
    ]


def test_online_subtitles_stay_with_the_video_that_was_queried(library):
    from backend.media.ledger import record_installed_version
    from backend.media.subtitles import database

    data, cfg, c, video = library
    episode = video(11)
    assert search_online(data, cfg, c, [episode])["items"]
    row, = build_plan(data, cfg, c, [episode])["rows"]
    assert row["subtitle_satisfied"]
    other = {**episode, "transfer_id": "different-release"}
    replaced, = build_plan(data, cfg, c, [other])["rows"]
    assert not replaced["subtitle_satisfied"] and not replaced["candidates"]
    with database(data) as db:
        record_installed_version(
            db, c["id"], row["key"], source=row["source"], dest=row["destination"],
            tier="bdrip", version_id="ver:new",
        )
    version, = build_plan(data, cfg, c, [episode])["rows"]
    assert version["version_id"] != row["version_id"]
    assert version["source_identity"] == row["source_identity"]
    assert not version["subtitle_satisfied"] and not version["candidates"]


@pytest.fixture
def online_episode(library, monkeypatch):
    from backend.clock import ManualClock
    from backend.library import Library

    data, cfg, c, video = library
    episode = video(11)
    lib = Library(data, "live", clock=ManualClock())
    lib.default.update({**cfg, "mode": "live", "opensubtitles_key": "example"})
    monkeypatch.setattr(
        "backend.transfers.service.load_assets",
        lambda *_: {"assets": [episode], "transfers": [], "issues": []},
    )
    cid = lib.create(c["work"], c["order"], c["targets"], {"preview": True})["id"]
    assert lib._work_once()
    assert lib.collection(cid)["progress"]["downloaded"] == 1
    return lib, cid, Path(episode["path"])


def test_online_query_discards_replaced_video_before_charging(online_episode, monkeypatch):
    from backend.media.subtitles import pool

    lib, cid, path = online_episode
    before, = lib.collection(cid)["report"]["rows"]

    def candidates(*args):
        path.write_bytes(MOVIE.read_bytes() + b"\xec\x81x")
        return [dict(id="os:1", key="S01E11", trusted=True, language="zh-Hans", purpose="dialogue")]

    monkeypatch.setattr(network, "_os_candidates", candidates)
    monkeypatch.setattr(network, "_os_download", lambda *_: pytest.fail("换版后不得扣费"))
    assert lib.online._step() == 0
    assert not pool(lib.folder, lib.collection(cid))
    assert lib._work_once()
    after, = lib.collection(cid)["report"]["rows"]
    assert after["source_identity"] != before["source_identity"]
    assert not after["subtitle_satisfied"] and not after["candidates"]


def test_online_quota_retry_updates_issues_via_media_worker(online_episode, monkeypatch):
    from types import SimpleNamespace

    lib, cid, _ = online_episode
    queries = []

    def candidates(_config, _collection, row, _target):
        queries.append(row["key"])
        if len(queries) == 1:
            limited = MediaError("SUBTITLE_QUOTA", "请稍后重试")
            limited.delay = 900
            raise limited
        return []

    monkeypatch.setattr(network, "time", SimpleNamespace(time=lib.now))
    monkeypatch.setattr(network, "_os_candidates", candidates)
    with monkeypatch.context() as lookup:
        lookup.setattr("backend.media.workflow.build_plan", lambda *_: pytest.fail("不能重新规划"))
        assert lib.online._step() == 0
    assert not lib.collection(cid)["report"]["issues"]
    assert lib._work_once()
    issue, = lib.collection(cid)["report"]["issues"]
    assert (issue["key"], issue["code"]) == ("S01E11", "SUBTITLE_QUOTA")
    lib.clock.advance(899)
    assert lib.online._step() > 0
    lib.clock.advance(1)
    assert lib.online._step() == 0
    assert queries == ["S01E11", "S01E11"]
    assert lib._work_once()
    assert not lib.collection(cid)["report"]["issues"]


def test_weak_timing_wrong_episode_and_waiver(library):
    data, cfg, c, video = library
    a = video(12)
    wrong = import_subtitles(data, c, "S01E06.chs.srt", SRT)["items"][0]
    bad = import_subtitles(
        data, c, "S01E12.chs.srt", SRT.replace(b"01,600", b"59,600")
    )["items"][0]
    assert not build_plan(data, cfg, c, [a], {"subtitles": {"S01E12": wrong["id"]}})[
        "rows"
    ][0]["subtitle_satisfied"]
    assert not build_plan(data, cfg, c, [a], {"subtitles": {"S01E12": bad["id"]}})[
        "rows"
    ][0]["subtitle_satisfied"]
    imp = search_online(data, cfg, c, [a])
    assert not imp["items"][0]["trusted"]
    p = build_plan(data, cfg, c, [a], {"waivers": ["S01E12"]})
    assert p["progress"]["waived"] == 1 and not p["progress"]["subtitled"]
    assert apply_plan(data, cfg, c, p)["published"] == ["S01E12"]


def test_zip_7z_and_forum_import(library, monkeypatch):
    import py7zr

    data, cfg, c, video = library
    a = video(1)
    for filename in ["../escape.srt", "C:/outside.srt", "a/../../evil.srt", "a.zip"]:
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as z:
            z.writestr(filename, SRT)
        assert (
            import_subtitles(data, c, "test.zip", raw.getvalue())["issues"][0]["code"]
            == "ARCHIVE_UNSAFE"
        )
    raw = io.BytesIO()
    with py7zr.SevenZipFile(raw, "w") as z:
        z.writestr(SRT, "[Orbit] 星轨档案 - S01E01 [BD 1080p].chs.full.srt")
    files = {
        "forum-37-1.html": '<a class="s xst" href="thread-1-1-1.html">星轨档案 BD</a>'.encode(),
        "thread-1-1-1.html": '<h1 id="thread_subject">适配 Orbit 版</h1><a href="attachment.php?id=2">全季.7z</a>'.encode(),
        "attachment.php?id=2": raw.getvalue(),
    }

    def read(url, *args):
        return files[url.rsplit("/", 1)[-1]]

    monkeypatch.setattr(network, "_read", read)
    post = network.search_forum(data, c)["items"][0]
    result = network.import_forum(data, c, post["url"])
    assert result["items"] and not result["issues"]
    assert result["items"][0]["post"].endswith("thread-1-1-1.html")
    assert build_plan(data, cfg, c, [a])["rows"][0]["subtitle_satisfied"]


def test_discuz_rotates_attachment_links(library, monkeypatch):
    import base64
    from urllib.parse import quote

    data, _, c, _ = library
    post = "https://bbs.acgrip.com/thread-88-1-1.html"

    def link(identifier, generation):
        aid = quote(
            base64.b64encode(f"{identifier}|test-{generation}".encode()).decode(),
            safe="",
        )
        return f"https://bbs.acgrip.com/forum.php?mod=attachment&aid={aid}"

    reads = []
    generation = 0

    def read(address, *args):
        nonlocal generation
        if address == post:
            generation += 1
            return (
                f'<h1 id="thread_subject">适配 Orbit 版</h1><a href="{link(12, generation)}">S01E01.chs.full.srt</a>'
            ).encode()
        assert address == link(12, generation), (
            "must use the fresh link on the verified post"
        )
        reads.append(address)
        return SRT

    monkeypatch.setattr(network, "_read", read)
    stale = network._forum_post(post)["items"][0]["url"]
    answer = network.fetch_forum(data, c, post, stale)
    assert len(answer["items"]) == 1 and not answer["issues"] and reads == [link(12, 2)]
    assert (
        network.fetch_forum(data, c, post, link(13, 1))["issues"][0]["code"]
        == "FORUM_ATTACHMENT"
    )
    assert (
        network.fetch_forum(data, c, post, "https://elsewhere.invalid/file")["issues"][
            0
        ]["code"]
        == "SUBTITLE_HOST"
    )
    before = generation
    second = network.import_forum(data, {**c, "id": "second"}, post)
    assert (
        len(second["items"]) == 1 and not second["issues"] and generation == before + 1
    )
    assert len(reads) == 2


def test_unseasoned_forum_subtitle_scopes_candidate_without_assuming_sync(library):
    data, cfg, c, video = library
    assets = [video(1), video(2)]
    item = import_subtitles(data, c, "[Group] 星轨档案 [01].JPSC.srt", SRT, "vcb")[
        "items"
    ][0]
    assert item["language"] == "zh-Hans" and item["episode_hint"] == 1
    first, second = build_plan(data, cfg, c, assets)["rows"]
    assert [opt["id"] for opt in first["candidates"]] == [item["id"]]
    assert not first["subtitle_satisfied"] and not second["candidates"]


def test_copy_fallback_conflict_and_preserve(library, monkeypatch):
    data, cfg, c, video = library
    a = video(1, ".chs.srt")
    plan = build_plan(data, cfg, c, [a])
    real = os.link

    def exdev(src, dst):
        if Path(src).is_relative_to(data / "downloads"):
            raise OSError(errno.EXDEV, "test")
        return real(src, dst)

    monkeypatch.setattr(os, "link", exdev)
    strict = {**cfg, "publish_mode": "hardlink"}
    p = build_plan(data, strict, c, [a])
    assert apply_plan(data, strict, c, p)["issues"][0]["code"] == "HARDLINK_UNAVAILABLE"
    assert apply_plan(data, cfg, c, plan)["published"] == ["S01E01"]
    dest = Path(plan["rows"][0]["destination"])
    assert not dest.samefile(a["path"]) and dest.read_bytes() == MOVIE.read_bytes()
    dest.write_bytes(b"x" * dest.stat().st_size)
    assert (
        build_plan(data, cfg, c, [a])["rows"][0]["issues"][0]["code"]
        == "TARGET_CONFLICT"
    )
    assert Path(a["path"]).read_bytes() == MOVIE.read_bytes()


def test_stale_and_recovery(library, monkeypatch, buffered_copy):
    from backend.media import publish

    data, cfg, c, video = library
    a = video(1, ".chs.srt")
    cfg["publish_mode"] = "copy"
    p = build_plan(data, cfg, c, [a])
    dest = Path(p["rows"][0]["destination"])
    with pytest.raises(MediaError) as wrong_collection:
        apply_plan(data, cfg, {**c, "id": "other"}, p)
    assert wrong_collection.value.code == "STALE_PLAN"
    with pytest.raises(MediaError) as changed_settings:
        apply_plan(data, {**cfg, "publish_mode": "auto"}, c, p)
    assert changed_settings.value.code == "STALE_PLAN"
    with pytest.raises(MediaError) as invalid_plan:
        apply_plan(data, cfg, c, {**p, "plan_version": "invalid"})
    assert invalid_plan.value.code == "STALE_PLAN" and not dest.exists()
    raw = publish._write

    def stop_at_video(data_dir, config, root, src, dst, expected, mode):
        if src.suffix == ".mkv":
            raise OSError(errno.EIO, "interrupted")
        return raw(data_dir, config, root, src, dst, expected, mode)

    monkeypatch.setattr(publish, "_write", stop_at_video)
    assert apply_plan(data, cfg, c, p)["issues"][0]["code"] == "WRITE_FAILED"
    assert not dest.exists() and dest.with_suffix(".zh.srt").exists()
    monkeypatch.setattr(publish, "_write", raw)
    assert apply_plan(data, cfg, c, p)["published"]
    Path(a["path"]).write_bytes(b"changed")
    assert apply_plan(data, cfg, c, p)["issues"][0]["code"] == "STALE_PLAN"


def test_unknown_download_result_is_not_charged_twice(library):
    data, _, c, _ = library
    calls = []

    def lost():
        calls.append(1)
        raise network.requests.Timeout()

    for expected in ("SUBTITLE_NETWORK", "SUBTITLE_REQUEST_PENDING"):
        with pytest.raises(MediaError) as err:
            network._once(data, c, "paid:123", lost, charge=True)
        assert err.value.code == expected
    assert len(calls) == 1


def test_partial_copy_is_not_visible(library, monkeypatch, buffered_copy):
    from backend.media import publish

    data, cfg, c, video = library
    a = video(1)
    cfg["publish_mode"] = "copy"
    d = {"waivers": ["S01E01"]}
    p = build_plan(data, cfg, c, [a], d)
    raw = shutil.copyfileobj

    def interrupt(src, out, size):
        out.write(src.read(16))
        raise OSError(errno.EIO, "test interruption")

    monkeypatch.setattr(publish.shutil, "copyfileobj", interrupt)
    assert apply_plan(data, cfg, c, p)["issues"][0]["code"] == "WRITE_FAILED"
    assert not Path(p["rows"][0]["destination"]).exists()
    monkeypatch.setattr(publish.shutil, "copyfileobj", raw)
    assert apply_plan(data, cfg, c, p)["published"] == ["S01E01"]
    # Simulate a crash after link/rename, before recording the owning collection.
    from backend.media.subtitles import database

    with database(data) as db:
        db.execute("DELETE FROM published")
    assert apply_plan(data, cfg, c, p)["published"] == ["S01E01"]
    assert len(list(Path(cfg["tv_root"]).rglob("*.mkv"))) == 1


def test_same_plex_work_order_conflict(library):
    data, cfg, c, video = library
    a = video(3, ".chs.srt")
    assert apply_plan(data, cfg, c, build_plan(data, cfg, c, [a]))["published"]
    dvd = {
        **c,
        "id": "second",
        "order": "dvd",
        "work": {
            **c["work"],
            "provider": "tvdb",
            "source_id": "810001",
            "external_ids": {"tmdb": "900001"},
        },
    }
    plan = build_plan(data, cfg, dvd, [a], {"mappings": {a["relative"]: ["S01E03"]}})
    assert plan["issues"][0]["code"] == "ORDER_CONFLICT" and plan["files"] == []


def test_quota_and_auth_are_distinct(library, monkeypatch):
    data, cfg, c, video = library
    cfg["opensubtitles_key"] = "example"

    class Reply:
        status_code = 429
        headers = {"Retry-After": "720"}

    session = SimpleNamespace(request=lambda *a, **k: Reply())
    monkeypatch.setattr(network, "_os_session", lambda no_env, proxy: session)
    with pytest.raises(MediaError) as limited:
        network._os_json("GET", "subtitles", cfg)
    assert limited.value.code == "SUBTITLE_QUOTA" and limited.value.delay == 720
    Reply.status_code = 401
    with pytest.raises(MediaError) as auth:
        network._os_json("GET", "subtitles", cfg)
    assert auth.value.code == "SUBTITLE_AUTH"


def test_persistent_probe_cache_reuses_across_memory_clear_and_hardlinks(library, monkeypatch):
    from backend.media import core as media_core

    data, cfg, _, video = library
    a = video(1)
    src = Path(a["path"])
    linked = src.with_name("hardlink_ep01" + src.suffix)
    os.link(src, linked)

    calls = []
    real_run = media_core.subprocess.run

    def counting_run(*args, **kwargs):
        calls.append(args[0])
        return real_run(*args, **kwargs)

    media_core._cached_probe.cache_clear()
    monkeypatch.setattr(media_core.subprocess, "run", counting_run)
    with media_core.persistent_probe_cache(data):
        first = media_core.probe(src, cfg)
        # Hardlink shares the exact same inode -> hits memory LRU with zero extra ffprobe.
        second = media_core.probe(linked, cfg)
        assert second == first and len(calls) == 1
        # Clearing memory LRU falls back to operations.sqlite3 probe_cache -> still 0 extra ffprobe.
        media_core._cached_probe.cache_clear()
        third = media_core.probe(src, cfg)
        assert third == first and len(calls) == 1
