import subprocess
from pathlib import Path

import pytest

from backend.media.core import MediaError, digest, media_executable, probe
from backend.media.episode_audio import collectible_audio, indexed_audio, mux_episode


def test_release_assignment_and_pending_sidecars(tmp_path):
    collection = {
        "work": {"kind": "tv", "title": "Test Show"},
        "targets": [{"season": 1, "episode": 1}, {"season": 2, "episode": 1}],
    }
    assets, found = [], {}

    def add(name, transfer="pack", key=None, complete=True):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        asset = {
            "path": str(path),
            "relative": name,
            "transfer_id": transfer,
            "complete": complete,
        }
        assets.append(asset)
        if key:
            found.setdefault(key, []).append(
                {"asset": asset, "path": path, "relative": name}
            )
        return path

    first = add("Season 01/01.mkv", key="S01E01")
    second = add("Season 02/01.mkv", key="S02E01")
    japanese = add("Season 01/Audio/01.jpn.dtshd")
    commentary = add("Season 01/01.commentary.mka", complete=False)
    chinese = add("Season 02/01.eac3")
    add("Audio/01.ac3")
    add("Season 02/OST/01.flac")
    add("Season 01/Bonus CD/01.mp3")
    add("Season 01/NCOP01.flac")
    add("Season 01/Another Show S01E01.mka")
    add("Other/Season 02/01.mka", transfer="other pack")
    result = indexed_audio(assets, found, [tmp_path], collection)
    tracks = {Path(r["path"]): r for r in result[first]}
    assert set(tracks) == {japanese, commentary}
    assert tracks[japanese]["stamp"] and tracks[commentary]["error"]
    assert [Path(r["path"]) for r in result[second]] == [chinese]
    assert collectible_audio("Rips/CDs/Disc 1/01.flac")
    assert not collectible_audio("Rips/Disc 1/Audio/01.mka")


def test_combined_episodes_only_accept_matching_combined_audio(tmp_path):
    collection = {
        "work": {"kind": "tv", "title": "Show"},
        "targets": [{"season": 1, "episode": n} for n in (1, 2)],
    }

    def asset(name):
        path = tmp_path / name
        path.write_bytes(b"source")
        return {"path": str(path), "relative": name, "transfer_id": "release"}

    v = asset("Show S01E01-E02.mkv")
    good = asset("Show S01E01-E02.flac")
    wrong = asset("Show S01E02.flac")
    item = {"asset": v, "path": Path(v["path"]), "relative": v["relative"]}
    result = indexed_audio(
        [v, good, wrong], {"S01E01": [item], "S01E02": [item]}, [tmp_path], collection
    )
    assert [r["path"] for r in result[item["path"]]] == [good["path"]]


@pytest.fixture
def ff(tmp_path):
    try:
        exe = media_executable("ffmpeg", {})
        media_executable("ffprobe", {})
    except MediaError:
        pytest.skip("FFmpeg commands are unavailable")

    def run(*args):
        subprocess.run(
            [exe, "-nostdin", "-v", "error", *args], check=True, cwd=tmp_path
        )

    return run


@pytest.fixture
def features(tmp_path, ff):
    (tmp_path / "line.srt").write_text(
        "1\n00:00:00,000 --> 00:00:00,400\nTest\n", encoding="utf8"
    )
    (tmp_path / "credits.txt").write_text("Credits", encoding="utf8")
    (tmp_path / "chapters.txt").write_text(
        ";FFMETADATA1\ntitle=Original Feature\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=400\ntitle=Intro\n",
        encoding="utf8",
    )
    ff(
        "-f",
        "lavfi",
        "-i",
        "color=s=32x32:r=25:d=0.4",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=0.4",
        "-i",
        "line.srt",
        "-f",
        "ffmetadata",
        "-i",
        "chapters.txt",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:s",
        "-map_metadata",
        "3",
        "-map_chapters",
        "3",
        "-metadata:s:a:0",
        "language=jpn",
        "-metadata:s:a:0",
        "title=Japanese original",
        "-metadata:s:s:0",
        "language=chi",
        "-disposition:a:0",
        "default",
        "-disposition:s:0",
        "forced",
        "-attach",
        "credits.txt",
        "-metadata:s:t",
        "mimetype=text/plain",
        "-c:v",
        "mpeg4",
        "-c:a",
        "flac",
        "-c:s",
        "copy",
        "source.mkv",
    )
    ff(
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=0.4",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=5.1:d=0.4",
        "-map",
        "0:a",
        "-map",
        "1:a",
        "-c",
        "flac",
        "-metadata:s:a:1",
        "title=Surround",
        "-metadata:s:a:1",
        "language=eng",
        "-disposition:a:0",
        "default",
        "two.mka",
    )
    return tmp_path / "source.mkv", tmp_path / "two.mka"


def test_real_multitrack_mux_preserves_streams_metadata_and_source(features, tmp_path):
    video, audio = features
    original = [digest(path) for path in features]
    out = tmp_path / "unique-staging.tmp"
    summary = mux_episode(video, [audio], out, {})
    assert summary == {"channels": 6, "track": 3, "added": 2}
    assert original == [digest(path) for path in features]
    info = probe(out, {})
    tracks = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert [
        (s["codec_name"], s["channels"], s["disposition"]["default"]) for s in tracks
    ] == [("flac", 2, 0), ("flac", 2, 0), ("flac", 6, 1)]
    assert tracks[2]["tags"]["title"] == "Surround"
    assert tracks[2]["tags"]["language"] == "eng"
    assert info["format"]["tags"]["title"] == "Original Feature"
    assert info["chapters"][0]["tags"]["title"] == "Intro"
    assert any(
        s["disposition"]["forced"]
        for s in info["streams"]
        if s["codec_type"] == "subtitle"
    )
    assert any(
        s["codec_type"] == "attachment" and s["extradata_hash"] for s in info["streams"]
    )
    before = digest(out)
    with pytest.raises(MediaError):
        mux_episode(video, [audio], out, {})
    assert digest(out) == before


def test_tied_channels_keep_original_and_errors_leave_no_output(features, tmp_path, ff):
    video, _ = features
    ff(
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=0.4",
        "-c:a",
        "ac3",
        "stereo.ac3",
    )
    audio = tmp_path / "stereo.ac3"
    assert mux_episode(video, [audio], tmp_path / "tied.mkv", {})["track"] == 1
    bad = tmp_path / "bad.mka"
    bad.write_bytes(b"Invalid MKA")
    out = tmp_path / "failed.mkv"
    with pytest.raises(MediaError):
        mux_episode(video, [bad], out, {})
    assert not out.exists() and bad.read_bytes() == b"Invalid MKA"


def test_mux_copies_coded_packets_and_keeps_audio_time_offset(features, tmp_path, ff):
    video, audio = features
    ff(
        "-i",
        str(audio),
        "-map",
        "0:a:1",
        "-c",
        "copy",
        "-output_ts_offset",
        "0.125",
        "delayed.mka",
    )
    delayed = tmp_path / "delayed.mka"
    out = tmp_path / "joined.mkv"
    mux_episode(video, [delayed], out, {})
    out_tracks = [s for s in probe(out, {})["streams"] if s["codec_type"] == "audio"]
    assert float(out_tracks[-1]["start_time"]) == pytest.approx(0.125, abs=0.002)

    def coded_hash(path, stream):
        result = subprocess.run(
            [
                media_executable("ffmpeg", {}),
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                stream,
                "-c",
                "copy",
                "-f",
                "hash",
                "-hash",
                "sha256",
                "-",
            ],
            check=True,
            capture_output=True,
        )
        return result.stdout.strip()

    for index in ("0:v:0", "0:a:0", "0:s:0"):
        assert coded_hash(out, index) == coded_hash(video, index)
    assert coded_hash(out, "0:a:1") == coded_hash(delayed, "0:a:0")


def test_verification_failure_discards_partial_mux(features, tmp_path, monkeypatch):
    def reject(*args):
        raise MediaError("AUDIO_MUX_VERIFY_FAILED", "验证失败")

    monkeypatch.setattr("backend.media.episode_audio._validate_output", reject)
    out = tmp_path / "failed.mkv"
    originals = [digest(p) for p in features]
    with pytest.raises(MediaError, match="验证失败"):
        mux_episode(features[0], [features[1]], out, {})
    assert not out.exists()
    assert originals == [digest(p) for p in features]
