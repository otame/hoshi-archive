"""已入库字幕的固定偏移和独立片尾：预览只给建议，确认后才写。"""

import random
import re
import subprocess
from pathlib import Path

import pytest
from test_pack_review import client_and_order
from test_upgrade import _drain

from backend.media.adoption import adopt
from backend.media.core import stamp
from backend.media.subtitle_only import _write_sidecar
from backend.schemas import responses as rs

pytestmark = pytest.mark.integration

LENGTH = 480


def _starts():
    dice = random.Random(7)
    now, found = 6.0, []
    while now < LENGTH - 15:
        found.append(round(now, 2))
        now += dice.uniform(3.0, 8.0)
    return found


STARTS = _starts()


def _srt_clock(seconds):
    millis = round(seconds * 1000)
    return f"{millis // 3600000:02}:{millis // 60000 % 60:02}:{millis // 1000 % 60:02},{millis % 1000:03}"


def _ass_clock(seconds):
    cents = round(seconds * 100)
    return f"{cents // 360000}:{cents // 6000 % 60:02}:{cents // 100 % 60:02}.{cents % 100:02}"


def _line(start, text, end=None, style="Default"):
    end = start + 1.5 if end is None else end
    return f"Dialogue: 0,{_ass_clock(start)},{_ass_clock(end)},{style},,0,0,0,,{text}\r\n"


def _ass(lines):
    head = (
        "[Script Info]\r\nScriptType: v4.00+\r\n[Events]\r\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\r\n"
    )
    return ("\ufeff" + head + "".join(lines)).encode("utf-16-le")


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-nostdin", "-v", "error", *args], check=True, capture_output=True)


def _picture(seconds):
    return ["-f", "lavfi", "-i", f"testsrc2=size=64x36:rate=1:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=8000:duration={seconds}"]


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    folder = tmp_path_factory.mktemp("timing")
    english = folder / "en.srt"
    english.write_text(
        "\n".join(
            f"{i}\n{_srt_clock(s)} --> {_srt_clock(s + 1.2)}\nLine number {i}\n"
            for i, s in enumerate(STARTS, 1)
        ),
        encoding="utf-8",
    )
    path = folder / "film.mkv"
    _ffmpeg(*_picture(LENGTH), "-i", str(english), "-map", "0", "-map", "1", "-map", "2",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt",
            "-metadata:s:s:0", "language=eng", str(path))
    return path


def _placed(tmp_path, film, raw):
    """已入库的一集和片库写在旁边的字幕。"""
    client, lib, c, base = client_and_order(tmp_path)
    root = Path(c["library_root"])
    video = root / "星轨档案 (2023) {tmdb-900001}" / "S01" / "Hoshi Kiroku - S01E01.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(film.read_bytes())
    side = video.with_suffix(".zh.ass")
    _write_sidecar(lib.folder, root, side, raw)
    adopt(lib.folder, lib._config_for(c), c, [{"key": "S01E01", "path": video, "tier": "bdrip"}])
    _drain(lib)
    return client, lib, base.replace("subtitle-packs", "subtitle-timing"), video, side


def test_fixed_offset_is_previewed_by_segment_and_written_only_after_confirmation(tmp_path, film):
    early = [round(s - 2.02, 2) for s in STARTS]
    lines = []
    for i, start in enumerate(early):
        if i % 9 == 4:
            continue  # 中文把这句并进了上一句。
        lines.append(_line(start, f"第{i:03d}句对白，港口的灯又亮了"))
        if i % 11 == 2:  # 同一句的重绘，不能算成好几句。
            lines += [_line(start + 0.04 * n, f"第{i:03d}句对白，港口的灯又亮了") for n in (1, 2, 3)]
    raw = _ass(lines)
    client, lib, address, video, side = _placed(tmp_path, film, raw)
    untouched = stamp(video)

    seen = client.get(address, params={"key": "S01E01"}).json()
    rs.SubtitleTiming.model_validate(seen)
    assert (seen["state"], seen["managed"], seen["writes_to"]) == ("offset", True, side.name)
    assert seen["suggested"] == pytest.approx(2.02, abs=0.05)
    assert [w["segment"] for w in seen["windows"]] == ["head", "middle", "tail"]
    for window in seen["windows"]:
        assert window["offset"] == pytest.approx(2.02, abs=0.05)
        assert window["before"] < window["after"] and window["after"] >= 0.85 * window["samples"]
    sample = seen["samples"][0]
    assert sample["start"] + seen["offset"] == pytest.approx(sample["reference"], abs=0.2)
    frame = client.get(address + "/frame", params={"key": "S01E01", "at": sample["reference"]})
    assert frame.status_code == 200 and frame.content.startswith(b"\xff\xd8")
    assert side.read_bytes() == raw  # 预览不写文件。

    body = {"key": "S01E01", "file": seen["file"], "identity": seen["identity"], "offset": 2.02}
    assert client.post(address, json={**body, "identity": "旧的"}).status_code == 409
    assert client.post(address, json=body).status_code == 200
    _drain(lib)
    moved = side.read_bytes().decode("utf-16")
    assert re.sub(r"\d:\d\d:\d\d\.\d\d", "", moved) == re.sub(
        r"\d:\d\d:\d\d\.\d\d", "", raw.decode("utf-16")
    )
    assert _ass_clock(early[0] + 2.02) in moved
    assert [p.name for p in video.parent.glob("*.ass")] == [side.name]
    assert stamp(video) == untouched
    assert client.get(address, params={"key": "S01E01"}).json()["state"] == "aligned"

    # 后半段另差 3 秒是剪辑不同，不建议整体平移；用户自己的字幕只给结论，不改。
    own = video.with_suffix(".sc.ass")
    cut = _ass([_line(s - (2 if s < LENGTH / 2 else 5), f"第{s}秒的另一版对白") for s in STARTS])
    own.write_bytes(cut)
    other = client.get(address, params={"key": "S01E01", "file": own.name}).json()
    assert (other["state"], other["suggested"], other["managed"]) == ("inconsistent", None, False)
    refused = client.post(address, json={
        "key": "S01E01", "file": own.name, "identity": other["identity"], "offset": 2,
    })
    assert refused.status_code == 409 and refused.json()["detail"] == other["blocked"] != ""
    assert own.read_bytes() == cut


def test_late_cues_are_offered_to_one_separate_ending_at_a_time(tmp_path, film):
    late = [(31.5, "片尾第一句"), (35.25, "片尾第二句"), (40.75, "片尾第三句")]
    main = [_line(s, f"第{i:03d}句对白，港口的灯又亮了") for i, s in enumerate(STARTS)]
    raw = _ass(main + [_line(LENGTH + s, text) for s, text in late])
    client, lib, address, video, side = _placed(tmp_path, film, raw)
    extras = video.parent / "Other"
    extras.mkdir()
    endings = {}
    for name, code in (("Hoshi Kiroku ED Japanese", "jpn"), ("Hoshi Kiroku ED English", "eng")):
        endings[code] = extras / f"{name}.mkv"
        _ffmpeg(*_picture(64), "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                "-metadata:s:a:0", f"language={code}", str(endings[code]))
    before = {p: p.read_bytes() for p in video.parent.rglob("*") if p.is_file()}

    seen = client.get(address, params={"key": "S01E01"}).json()
    rs.SubtitleTiming.model_validate(seen)
    found = {branch["language"]: branch for branch in seen["endings"]}
    # 两种语言的片尾各自接在正片后面，不会首尾相连。
    assert {b["path"] for b in found.values()} == {str(p) for p in endings.values()}
    assert found["ja"]["total"] == pytest.approx(LENGTH + 64, abs=0.5)
    assert found["ja"]["blocked"] == ""
    offset = seen["duration"] - LENGTH
    assert [(c["text"], round(c["start"] + offset, 2)) for c in found["ja"]["cues"]] == [
        (text, start) for start, text in late
    ]
    assert {p: p.read_bytes() for p in video.parent.rglob("*") if p.is_file()} == before

    body = {"key": "S01E01", "file": seen["file"], "identity": seen["identity"]}
    done = client.post(address, json={**body, "ending": str(endings["jpn"])})
    assert done.status_code == 200, done.text
    written = endings["jpn"].with_suffix(".zh.ass")
    text = written.read_bytes().decode("utf-16")
    assert [line.rsplit(",", 1)[1] for line in text.splitlines() if line.startswith("Dialogue")] == [
        text for _, text in late
    ]
    after = {p: p.read_bytes() for p in video.parent.rglob("*") if p.is_file()}
    assert after == {**before, written: written.read_bytes()}
