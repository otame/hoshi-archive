import subprocess
from pathlib import Path

import pytest

from backend.media import episode_audio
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


def test_a_bonus_cd_is_album_audio_but_a_release_that_includes_one_is_not():
    """清理会连这些音频一起删：只认真正的特典 CD，不能把正片的外挂音轨当成专辑。"""
    root = "[AI-Raw&ANK-Raws][GIRLS BAND CRY][Movie]/"
    archive = root + "[AI-Raws&ANK-Raws] 劇場版総集編 ガールズバンドクライ 特典CD (flac).rar/"
    for album in (
        archive + "【後編】なぁ、未来。Blu-ray封入特典CD/01 Weather code 76.flac",
        archive + "【前編】青春狂走曲(初回限定版)Blu-ray封入特典CD/【前編】Blu-ray封入特典CD.flac",
        archive + "01.flac",
        root + "Vol.1 特典CD2/01.wav",
        root + "Show Drama CD [FLAC]/01.flac",
        root + "Show Bonus CD/01.mp3",
    ):
        assert collectible_audio(album), album
    for kept in (
        "Show BDBOX 特典CD/S01E01.flac",  # 整个发行包的根目录
        root + "Show BD + 特典CD/S01E01.flac",
        root + "Show BD 附特典CD/S01E01.flac",
        root + "Show BDRip with Bonus CD/S01E01.flac",
        root + "Show 特典CD付きBD/S01E01.flac",
        root + "Show 特典CD/S01E01.mka",  # 外挂音轨的格式
        root + "Show 特典CD/S01E01.jpn.dts",
        root + "Show 特典映像/S01E01.flac",
    ):
        assert not collectible_audio(kept), kept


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


def test_movie_audio_is_scoped_to_the_feature_or_named_extra(tmp_path):
    collection = {
        "work": {"kind": "movie", "title": "Fly"},
        "targets": [{"key": "movie"}],
    }
    assets = []

    def member(relative, transfer="bd"):
        path = tmp_path / transfer / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"media")
        asset = {"path": str(path), "relative": relative, "transfer_id": transfer}
        assets.append(asset)
        return path

    film = member("Fly.mkv")
    item = {"path": film, "asset": assets[0], "relative": "Fly.mkv"}
    bonus = member("Extras/Fly.mkv")
    jp = member("Audio/Fly [Japanese] [DTS-HD MA 5.1].mka")
    en = member("Audio/Fly.en.DELAY -24ms.ac3")
    surround = member("Audio/Japanese 5.1.mka")
    extra = member("Extras/Fly.jpn.flac")
    member("Fly.Theme.mka")
    member("Fly - Credits.flac")
    member("OST/Fly.flac")
    member("Fly.en.ac3", "another-pack")
    result = indexed_audio(assets, {"movie": [item]}, [tmp_path], collection)
    assert {
        video: {Path(a["path"]) for a in tracks} for video, tracks in result.items()
    } == {
        film: {jp, en, surround},
        bonus: {extra},
    }

    # Once a second cut is present, only audio next to a specific cut is unambiguous.
    member("Director's Cut/Fly.mp4")
    local = member("Fly.eng.mka")
    member("Alternate.mkv")
    result = indexed_audio(assets, {"movie": [item]}, [tmp_path], collection)
    assert [Path(a["path"]) for a in result[film]] == [local]


def test_movie_audio_in_extras_follows_the_title_without_group_and_format_labels(tmp_path):
    collection = {
        "work": {"kind": "movie", "title": "银魂：吉原大炎上", "aliases": ["Gintama Yoshiwara in Flames"]},
        "targets": [{"key": "movie"}],
    }
    folder = "[ReinForce] Gintama ~Yoshiwara in Flames~ (BDRip 1920x1080 x264 FLAC)"
    names = [
        f"{folder}/{folder}.mkv",
        f"{folder}/Extra/Gintama ~Yoshiwara in Flames_DTS HD-MA_5.1.mka",
        f"{folder}/Extra/Menu.mkv",
        # Another title, and a title alone that does not say it is a soundtrack of the film.
        f"{folder}/Extra/Gintama Theme_DTS HD-MA_5.1.mka",
        f"{folder}/Extra/Gintama ~Yoshiwara in Flames.mka",
    ]

    def pair(*more):
        assets = []
        for name in (*names, *more):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"media")
            assets.append({"path": str(path), "relative": name, "transfer_id": "bd"})
        film = {"path": tmp_path / names[0], "asset": assets[0], "relative": names[0]}
        found = indexed_audio(assets, {"movie": [film]}, [tmp_path], collection)
        return {v: [a["relative"] for a in tracks] for v, tracks in found.items()}

    assert pair() == {tmp_path / names[0]: [names[1]]}
    # Two cuts of the same title: the soundtrack may belong to either.
    assert pair(f"{folder}/[ReinForce] Gintama ~Yoshiwara in Flames~ (BDRip 720p).mkv") == {}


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


@pytest.mark.integration
@pytest.mark.slow
def test_real_multitrack_mux_preserves_streams_metadata_and_source(features, tmp_path):
    video, audio = features
    original = [digest(path) for path in features]
    out = tmp_path / "unique-staging.tmp"
    summary = mux_episode(video, [audio], out, {})
    assert summary == {"channels": 6, "track": 3, "added": 2}
    assert original == [digest(path) for path in features]
    info = probe(out, {}, include_data_hash=True)
    plain = probe(out, {})
    assert not any(
        s["codec_type"] == "attachment" and s.get("extradata_hash")
        for s in plain["streams"]
    )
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


@pytest.mark.integration
@pytest.mark.slow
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


@pytest.mark.integration
@pytest.mark.slow
def test_highest_channel_internal_default_beats_external_tracks(features, tmp_path, ff):
    video, two_tracks = features
    primary = tmp_path / "original-surround.mkv"
    ff(
        "-i",
        str(video),
        "-i",
        str(two_tracks),
        "-map",
        "0",
        "-map",
        "1:a:1",
        "-c",
        "copy",
        "-disposition:a:0",
        "0",
        "-disposition:a:1",
        "default",
        str(primary),
    )
    stereo = tmp_path / "stereo.ac3"
    ff("-i", str(video), "-map", "0:a:0", "-c:a", "ac3", str(stereo))
    output = tmp_path / "all.mkv"
    assert mux_episode(primary, [stereo, two_tracks], output, {}) == {
        "channels": 6,
        "track": 2,
        "added": 3,
    }
    tracks = [s for s in probe(output, {})["streams"] if s["codec_type"] == "audio"]
    assert [(s["channels"], s["disposition"]["default"]) for s in tracks] == [
        (2, 0),
        (6, 1),
        (2, 0),
        (2, 0),
        (6, 0),
    ]


@pytest.mark.integration
@pytest.mark.slow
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


@pytest.mark.integration
@pytest.mark.slow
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


@pytest.mark.integration
@pytest.mark.parametrize(
    ("mapping", "stem", "season", "episodes"),
    [
        ("offset", "Show S01E01", 1, [13]),
        ("manual", "01", 2, [13]),
        ("manual", "Show S01E01-E02", 1, [13, 14]),
    ],
)
def test_remapped_video_keeps_its_source_companion(
    tmp_path, mapping, stem, season, episodes
):
    from backend.media.source_files import source_entries

    keys = [f"S{season:02}E{n:02}" for n in episodes]
    collection = {
        "work": {"kind": "tv", "title": "Show"},
        "order": "aired",
        "targets": [{"season": season, "episode": n} for n in episodes],
    }

    def member(relative):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"release member")
        return {"transfer_id": "pack", "relative": relative, "path": str(path)}

    video = member(f"Season 01/{stem}.mkv")
    audio_dir = "Season 01" if mapping == "offset" else "Season 01/Audio"
    audio = member(f"{audio_dir}/{stem}.jpn.mka")
    assets = [
        video,
        audio,
        member(f"Season 02/Audio/{stem}.mka"),
        member(f"Show {keys[0]}.mka"),
        member("Season 01/Audio/S01E02.mka"),
    ]
    decisions = {}
    if mapping == "manual":
        decisions["mappings"] = {video["relative"]: keys}
    else:
        video.update(link_role="episode", link_target_keys=keys, episode_offset=12)
        # A shared sidecar cannot choose between two cuts bearing the source number.
        assets.extend([member(f"Other Cut/{stem}.mkv"), member(f"Audio/{stem}.ac3")])
    found, issues, _ = source_entries(
        tmp_path,
        {"download_root": str(tmp_path)},
        collection,
        assets,
        decisions,
        set(keys),
    )
    assert not issues and list(found) == keys
    result = indexed_audio(assets, found, [tmp_path], collection)
    assert [r["relative"] for r in result[Path(video["path"])]] == [audio["relative"]]


def test_episode_audio_delay_preserves_sign_and_separator_variants():
    assert episode_audio._DELAY.search("Show_DELAY_-24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY -24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY-24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY +120 ms.mka")[1] == "+120"
    assert episode_audio._DELAY.search("Show_DELAY_0ms.mka")[1] == "0"
