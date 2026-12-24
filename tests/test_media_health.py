"""两级媒体健康检查：轻量检查（容器、元数据与字幕时间轴）和按需抽样解码。"""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import container_check, health
from backend.schemas import responses as rs

ASS_OFFSET = """[Script Info]
ScriptType: v4.00+
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.50,0:00:02.00,Default,,0,0,0,,星港联络台测试对白一
Dialogue: 0,0:00:10.00,0:00:15.00,Default,,0,0,0,,星港联络台超时偏移对白二
"""


@pytest.fixture(scope="module")
def sample_clip(tmp_path_factory):
    """生成一段约 3 秒、大于 128 KiB 的合成 MKV（23.976 fps、2.0 声道），不依赖外部样本。"""
    folder = tmp_path_factory.mktemp("health_media")
    path = folder / "starport_s01e01.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=24000/1001:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-b:v",
            "400k",
            "-g",
            "12",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-metadata:s:a:0",
            "language=jpn",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    assert path.stat().st_size >= 2 * container_check.BLANK
    return path


def _same_size_blank(source: Path, dest: Path) -> Path:
    """保留与完好文件完全相同的字节大小，但把中段写入超过 64 KiB 的全零空白。"""
    raw = bytearray(source.read_bytes())
    mid = len(raw) // 4
    span = container_check.BLANK + 8192
    raw[mid : mid + span] = b"\x00" * span
    dest.write_bytes(bytes(raw))
    assert dest.stat().st_size == source.stat().st_size
    return dest


def test_light_check_flags_same_size_blank_without_decoding_intact(
    sample_clip, tmp_path, monkeypatch
):
    intact = tmp_path / "Starport Chronicles - S01E01.mkv"
    intact.write_bytes(sample_clip.read_bytes())
    blank = _same_size_blank(intact, tmp_path / "Starport Chronicles - S01E02.mkv")

    def forbid_decode(*args, **kwargs):
        raise AssertionError("轻量检查不应调用 ffmpeg 解码视频")

    monkeypatch.setattr(health, "_run_ffmpeg_window", forbid_decode)

    ok = health.check_file(intact, {}, level="light", key="S01E01", roots=[tmp_path])
    rs.MediaCheckItem.model_validate(ok)
    assert ok["check_level"] == "light"
    assert ok["status"] == "ok"
    assert ok["needs_sample"] is False
    assert ok["sampled_windows"] is None
    assert ok["issues"] == {"container": [], "decode": [], "subtitle": []}
    assert ok["metadata"]["fps"] == pytest.approx(23.976, abs=0.01)
    assert ok["metadata"]["audio_channels"] == ["2.0"]
    assert "未解码视频" in ok["summary"]

    bad = health.check_file(blank, {}, level="light", key="S01E02", roots=[tmp_path])
    rs.MediaCheckItem.model_validate(bad)
    assert bad["check_level"] == "light"
    assert bad["status"] == "error"
    assert bad["needs_sample"] is True
    assert any(i["code"] == "DATA_BLANK" for i in bad["issues"]["container"])
    assert bad["issues"]["decode"] == []
    assert bad["issues"]["subtitle"] == []


@pytest.mark.integration
def test_escalated_sampled_decode_checks_three_windows_and_never_claims_full_decode(
    sample_clip, tmp_path, monkeypatch
):
    app = create_app(tmp_path / "state", "demo", start_worker=False)
    try:
        client = TestClient(app)
        lib = app.state.library
        work = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
        created = client.post(
            "/api/collections",
            json={"work_ref": work, "keys": [f"S01E{i:02d}" for i in range(1, 13)]},
        ).json()
        cid = created["id"]
        c = lib.collection(cid)
        lib_dir = Path(c["library_root"]) / "Starport Chronicles" / "S01"
        lib_dir.mkdir(parents=True, exist_ok=True)

        good = lib_dir / "Starport Chronicles - S01E01.mkv"
        good.write_bytes(sample_clip.read_bytes())
        damaged = lib_dir / "Starport Chronicles - S01E02.mkv"
        # 截断后半段并破坏容器结构，触发轻量检查的容器异常。
        damaged.write_bytes(sample_clip.read_bytes()[: len(sample_clip.read_bytes()) // 2])

        report = {
            "rows": [
                {"key": "S01E01", "published": True, "destination": str(good)},
                {"key": "S01E02", "published": True, "destination": str(damaged)},
            ]
        }
        with lib.store.tx() as run:
            from backend.storage import dump

            run("UPDATE collections SET report=? WHERE id=?", (dump(report), cid))

        # 1. 未指定 keys 时的 sampled 请求：只对容器异常文件升级抽样，完好文件停在 light。
        decoded_paths = []
        orig_window = health._run_ffmpeg_window

        def record_window(exe, path, start, duration):
            decoded_paths.append(Path(path).name)
            return orig_window(exe, path, start, duration)

        monkeypatch.setattr(health, "_run_ffmpeg_window", record_window)
        resp = client.post(f"/api/collections/{cid}/media-check", json={"level": "sampled"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        rs.MediaCheckReport.model_validate(data)
        by_key = {item["key"]: item for item in data["items"]}
        assert by_key["S01E01"]["check_level"] == "light"
        assert by_key["S01E02"]["check_level"] == "sampled"
        assert good.name not in decoded_paths
        assert damaged.name in decoded_paths
        assert data["counts"]["light"] == 1 and data["counts"]["sampled"] == 1
        assert "全片解码通过" not in data["summary"]

        # 2. 明确指定完好文件做抽样解码：覆盖片头/中段/片尾三段，且绝不标为全片解码通过。
        single = client.post(
            f"/api/collections/{cid}/media-check",
            json={"level": "sampled", "keys": ["S01E01"]},
        )
        assert single.status_code == 200, single.text
        item = single.json()["items"][0]
        assert item["check_level"] == "sampled"
        assert item["status"] == "ok"
        assert [w["segment"] for w in item["sampled_windows"]] == ["head", "middle", "tail"]
        assert all(w["ok"] and (w["frames"] or 0) > 0 for w in item["sampled_windows"])
        assert "非全片解码" in item["summary"]
        assert "全片解码通过" not in item["summary"]
        assert "完整解码通过" not in item["summary"]

        # 非法检查强度返回 422。
        bad = client.post(f"/api/collections/{cid}/media-check", json={"level": "full"})
        assert bad.status_code == 422
    finally:
        lib.close()


def test_container_decode_and_subtitle_issues_stay_strictly_separated(
    sample_clip, tmp_path, monkeypatch
):
    video = tmp_path / "Starport Chronicles - S01E03.mkv"
    _same_size_blank(sample_clip, video)
    subtitle = tmp_path / "Starport Chronicles - S01E03.zh-Hans.ass"
    subtitle.write_text(ASS_OFFSET, encoding="utf-8")

    def fake_window(exe, path, start, duration):
        if start == 0.0:
            return 0, 24, None
        if start < 1.5:
            return 1, 0, "Invalid NAL unit size"
        return 0, 0, None

    monkeypatch.setattr(health, "_run_ffmpeg_window", fake_window)

    result = health.check_file(video, {}, level="sampled", key="S01E03", roots=[tmp_path])
    rs.MediaCheckItem.model_validate(result)
    container = result["issues"]["container"]
    decode = result["issues"]["decode"]
    sub = result["issues"]["subtitle"]

    assert container and all(i["kind"] == "container" for i in container)
    assert any(i["code"] == "DATA_BLANK" for i in container)
    assert decode and all(i["kind"] == "decode" for i in decode)
    assert {i["code"] for i in decode} == {"DECODE_ERROR", "VIDEO_GAP"}
    assert {i["segment"] for i in decode} == {"middle", "tail"}
    assert sub and all(i["kind"] == "subtitle" for i in sub)
    assert [i["code"] for i in sub] == ["SUBTITLE_OFFSET_BODY"]


def _box(kind, *parts):
    body = b"".join(parts)
    return (8 + len(body)).to_bytes(4, "big") + kind + body


def _mp4(path, container, video, frames=24):
    """只有轨道表的 MP4：容器写 ``container`` 秒，视频轨的样本加起来是 ``video`` 秒。"""
    def number(value):
        return round(value).to_bytes(4, "big")

    header = bytes(12) + number(1000) + number(container * 1000)
    media = bytes(12) + number(1000) + number(video * 1000)
    times = bytes(4) + number(1) + number(video * frames) + number(1000 / frames)
    track = _box(
        b"trak",
        _box(b"mdia", _box(b"mdhd", media), _box(b"hdlr", bytes(8) + b"vide" + bytes(13)),
             _box(b"minf", _box(b"stbl", _box(b"stts", times)))),
    )
    path.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", _box(b"mvhd", header), track)
                     + _box(b"mdat", b"x" * 64))
    return path


def test_conflicting_durations_are_explained_without_calling_the_file_lost(tmp_path, monkeypatch):
    """容器只写十几秒、轨道里却有整集的样本；正常短片和加长的首集不能被误报。"""
    lengths = {
        "S01E01": (2880, 2880, 2880, 24), "S01E02": (17.64, 1429, 20, 24),
        "S01E03": (1420, 1420, 1420, 24), "S01E04": (1421, 1421, 1421, 24),
        "S01E05": (185, 185, 185, 3), "S01E06": (20, 20, 20, 24),
    }
    rows, plex = [], {}
    for key, (container, video, recorded, _) in lengths.items():
        path = _mp4(tmp_path / f"Starport Chronicles - {key}.mp4", container, video)
        rows.append({"key": key, "destination": str(path), "published": True})
        plex[key] = {"seconds": recorded, "path": "/plex/" + path.name}
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    monkeypatch.setattr(health, "library_root", lambda *_: tmp_path)
    monkeypatch.setattr(health, "source_roots", lambda *_: [])
    monkeypatch.setattr(health, "_run_ffmpeg_window", lambda *_: pytest.fail("轻量检查不解码"))
    monkeypatch.setattr(health, "probe", lambda path, *_, **__: {
        "streams": [{"codec_type": "video"}],
        "format": {"duration": str(lengths[Path(path).stem[-6:]][0])},
    })
    # 异常那集的字幕按视频轨的长度算没有超时。
    (tmp_path / "Starport Chronicles - S01E02.zh.ass").write_text(
        ASS_OFFSET.replace("0:00:15.00", "0:23:15.00"), encoding="utf-8")
    collection = {
        "id": 1, "report": {"rows": rows},
        "targets": [{"key": key, "runtime": v[3]} for key, v in lengths.items()],
    }
    report = health.check_collection(tmp_path, {}, collection, plex=plex)
    rs.MediaCheckReport.model_validate(report)
    items = {i["key"]: i for i in report["items"]}
    assert {key: i["durations"]["verdict"] for key, i in items.items()} == {
        "S01E01": "long", "S01E02": "conflict", "S01E03": "ok",
        "S01E04": "ok", "S01E05": "short", "S01E06": "check",
    }
    broken = items["S01E02"]
    assert [(s["source"], s["seconds"], s["samples"]) for s in broken["durations"]["sources"]] == [
        ("plex", 20, None), ("container", 17.64, None), ("video", pytest.approx(1429, abs=30), 34296),
    ]
    assert broken["durations"]["sources"][0]["path"].startswith("/plex/")
    assert "不能据此认定内容缺失" in broken["durations"]["conclusion"]
    assert "只对这一集抽样解码" in broken["durations"]["advice"]
    assert not any(broken["issues"].values()) and not broken["needs_sample"]
    assert {i["key"] for i in report["items"] if i["status"] != "ok"} == {"S01E02", "S01E06"}
    assert report["counts"]["duration"] == 2
    assert all(p.read_bytes() == raw for p, raw in before.items())


def test_promos_past_the_end_are_told_from_a_wrong_episode_and_an_empty_file(tmp_path, monkeypatch):
    """片外有宣传的正确版可以用；时长相符但内容是另一集的、空文件各有各的原因。"""
    def text(episode, *late):
        cues = [(25 * i, f"第{episode}集第{i}句，港口的灯又亮了") for i in range(1, 57)]
        cues += [(1450 + 8 * i, line) for i, line in enumerate(late)]
        return "\n".join(
            f"{n}\n00:{t // 60:02}:{t % 60:02},000 --> 00:{t // 60:02}:{t % 60:02},900\n{line}\n"
            for n, (t, line) in enumerate(cues, 1)
        )

    contents = {
        "S01E01": text(1, "本字幕由星港字幕组制作", "招募翻译", "欢迎关注微博", "蓝光已发售", "感谢观看"),
        "S01E02": text(3),
        "S01E03": text(3),
        "S01E04": "",
    }
    rows = []
    for key, content in contents.items():
        video = tmp_path / f"Starport Chronicles - {key}.mkv"
        video.write_bytes(b"video")
        video.with_suffix(".zh.srt").write_text(content, encoding="utf-8")
        rows.append({"key": key, "destination": str(video), "published": True})
    monkeypatch.setattr(health, "library_root", lambda *_: tmp_path)
    monkeypatch.setattr(health, "source_roots", lambda *_: [])
    monkeypatch.setattr(health.container_check, "check", lambda _: ([], []))
    monkeypatch.setattr(health, "probe", lambda *_, **__: {
        "streams": [{"codec_type": "video"}], "format": {"duration": "1440"},
    })
    report = health.check_collection(tmp_path, {}, {"id": 1, "report": {"rows": rows}})
    found = {
        i["key"]: [(s["code"], s["message"]) for s in i["issues"]["subtitle"]] for i in report["items"]
    }
    assert {key: [code for code, _ in issues] for key, issues in found.items()} == {
        "S01E01": ["SUBTITLE_OFFSET_TAIL"], "S01E02": ["SUBTITLE_REPEATED"],
        "S01E03": ["SUBTITLE_REPEATED"], "S01E04": ["SUBTITLE_INVALID"],
    }
    playable = found["S01E01"][0][1]
    assert "可以播放" in playable and "24:10" in playable and "24:43" in playable
    assert "对白和 S01E03 的相同" in found["S01E02"][0][1]
