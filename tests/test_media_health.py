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
