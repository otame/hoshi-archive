"""Representative encoder paths through both the qB manifest and library matcher."""

from pathlib import Path

import pytest

from backend.bd_structure import episode_evidence
from backend.media.core import classify, source_keys
from backend.media.release_assets import association
from backend.transfers.season_pack import manifest_status


def order(season=1, episodes=range(1, 13)):
    return {
        "work": {"kind": "tv", "title": "魔王2099", "english_title": "Demon Lord 2099"},
        "targets": [
            {"season": season, "episode": n, "key": f"S{season:02d}E{n:02d}"}
            for n in episodes
        ],
        "policy": {"season_pack": True},
        "order": "aired",
    }


@pytest.mark.parametrize(
    ("folder", "member", "extra"),
    [
        (
            "[VCB-Studio] Demon Lord 2099 [Ma10p_1080p]",
            "[VCB-Studio] Demon Lord 2099 [{:02d}][Ma10p_1080p][x265_flac].mkv",
            "SPs/[VCB-Studio] Demon Lord 2099 [IV01].mkv",
        ),
        (
            "[Moozzi2] Demon Lord 2099 BD-BOX - TV + SP",
            "[Moozzi2] Demon Lord 2099 - {:02d} (BD 1920x1080 x265-10Bit Flac).mkv",
            "EXTRA/[Moozzi2] Demon Lord 2099 [SP00] Menu - 01.mkv",
        ),
        (
            "[AI-Raws] 魔王2099 BDRip",
            "[AI-Raws] 魔王2099 #{:02d} (BD HEVC 1920x1080 FLAC)[528EF22F].mkv",
            "特典/[AI-Raws] 魔王2099 #01 特報.mkv",
        ),
        ("Season 01", "{:02d}.mkv", "NCOP01a.mkv"),
        ("Season 01", "第 {} 話.mkv", "Web Preview 12.mkv"),
    ],
)
def test_encoder_packages_match_exactly_the_selected_episodes(folder, member, extra):
    c = order()
    paths = [f"{folder}/" + member.format(n) for n in range(1, 13)]
    bonus = f"{folder}/{extra}"
    assert manifest_status([*paths, bonus], c) == "season"
    assert all(classify(p) == "video" for p in paths)
    assert [source_keys(p, c)[0] for p in paths] == [[t["key"]] for t in c["targets"]]
    assert classify(bonus) == "extra"
    assert manifest_status([*paths[:-1], bonus], c) == "incompatible"


def test_file_and_nested_season_evidence_beats_outer_pack_title():
    c = order(season=2)
    stem = "S01-S03/Season 02/[VCB-Studio] Demon Lord 2099 [01v2].mkv"
    assert source_keys(stem, c)[0] == ["S02E01"]
    assert source_keys(stem.replace("02/", "03/"), c)[0] == ["S03E01"]
    assert source_keys("S01-S03/[01].mkv", c)[0] == []
    assert source_keys("Season 02/Show S01E01.mkv", c) == ([], "MAPPING_CONFLICT")
    assert source_keys("Season 02/Different show - 01.mkv", c) == (
        [],
        "MAPPING_CONFLICT",
    )
    assert source_keys(
        "Season 02/[VCB-Studio] Unlisted Alias [01].mkv",
        c,
        release="魔王2099 / Unlisted Alias",
    )[0] == ["S02E01"]


@pytest.mark.parametrize(
    "name",
    [
        "[1080].mkv",
        "[11.5].mkv",
        "Vol.02.mkv",
        "S01E01+E03.mkv",
        "[CRC12345].mkv",
        "[01][02].mkv",
        "01.5.mkv",
    ],
)
def test_technical_numbers_and_conflicting_labels_are_never_guessed(name):
    assert not source_keys(name, order())[0]


def test_movie_requires_a_matching_feature_or_recognizable_movie_folder():
    c = {
        "work": {
            "kind": "movie",
            "title": "你的名字",
            "romanized_titles": ["Kimi no Na wa."],
        }
    }
    assert source_keys("[VCB-Studio] Kimi no Na wa. [Ma10p_1080p].mkv", c)[0] == [
        "movie"
    ]
    assert source_keys("你的名字/Feature.mkv", c)[0] == ["movie"]
    assert source_keys("你的名字/Other Film.mkv", c)[0] == []
    assert classify("你的名字/SPs/Feature.mkv") == "extra"


def test_unambiguous_contiguous_features_only():
    assert episode_evidence("S02E01-S02E03.mkv").numbers == (1, 2, 3)
    assert not episode_evidence("S01E12-S02E01.mkv").numbers
    assert source_keys("Season 02/[01-03].mkv", order(2))[0] == [
        "S02E01",
        "S02E02",
        "S02E03",
    ]


def test_numbered_sequel_titles_and_numeric_work_names():
    c = order(1)
    c["work"] = {"kind": "tv", "title": "刀剑神域", "aliases": ["Sword Art Online"]}
    path = "S01-S03/[VCB-Studio] Sword Art Online II [1080p]/[VCB-Studio] Sword Art Online II [01].mkv"
    assert source_keys(path, c)[0] == ["S02E01"]
    second = {**c, "targets": [{"season": 2, "episode": 1, "key": "S02E01"}]}
    assert manifest_status([path], second) == "season"
    assert manifest_status([path], c) == "incompatible"
    assert not source_keys(path.replace("Online II [01]", "Online III [01]"), c)[0]
    assert (
        classify(
            "[Moozzi2] Fate Extra Last Encore - TV + SP/Fate Extra Last Encore - 01.mkv"
        )
        == "video"
    )
    assert classify("[Moozzi2] Film - Movie + Tokuten BD/Film.mkv") == "video"


@pytest.mark.parametrize(
    "member", ["[DBD-Raws][Other Show][01].mkv", "Set/[DBD-Raws][Other Show]/[01].mkv"]
)
def test_bracketed_titles_require_the_work_or_a_bilingual_alias(member):
    c = order(episodes=[1])
    assert source_keys(member, c, release="魔王2099 + Other Show") == (
        [],
        "MAPPING_CONFLICT",
    )
    assert manifest_status([member], c) == "incompatible"
    release = "[Group][魔王2099/Other Show][1080p]"
    assert source_keys(member, c, release=release)[0] == ["S01E01"]
    assert manifest_status([member], c, release=release) == "season"
    assert source_keys("[Group][BDRip][01].mkv", c)[0] == ["S01E01"]


def test_implicit_trailing_number_requires_separate_episode_evidence():
    c = order()
    for false_member in (
        "[Group] Demon Lord 2099 720 (BDRip).mkv",
        "[Group] Vol 01 (BDRip).mkv",
        "[Group] Demon Lord 2099 2024.02.01.mkv",
        "[Group] Demon Lord 2099 S01E01.5.mkv",
    ):
        assert not source_keys(false_member, c)[0]
    c["work"]["title"] = "91 Days"
    assert source_keys("91 Days 01v2 [BDRip].mkv", c)[0] == ["S01E01"]
    assert not source_keys("91 Days [BDRip].mkv", c)[0]
    c["work"].update(title="Date A Live", aliases=["Date A Live II"])
    other_season = "[Group] Date A Live II [01].mkv"
    assert source_keys(other_season, c)[0] == ["S02E01"]
    assert manifest_status([other_season], c) == "incompatible"


def test_descriptive_episode_titles_and_special_reels():
    for label in ("Opening Night", "The Ending"):
        assert classify(f"Blue Sky S01E01 - {label}.mkv") == "video"
    for item in (
        "Extras/Blue Sky S01E01 - Opening Night.mkv",
        "Blue Sky S01E01 - Clean Opening.mkv",
        "Blue Sky S01E01 - NCOP.mkv",
    ):
        assert classify(item) == "extra"


def test_same_named_special_subtitle_never_claims_the_main_episode():
    c = order(episodes=[1])
    main, extra = Path("Main/01.mkv"), Path("SPs/01.mkv")
    videos = [(main, "S01E01", main.as_posix())]
    assert association("SPs/01.chs.srt", videos, c) is None
    videos.append((extra, None, extra.as_posix()))
    assert association("SPs/01.chs.srt", videos, c) == extra
    assert association("Subs/01.chs.srt", videos, c) == main
    c["targets"].append({"season": 0, "episode": 1, "key": "S00E01"})
    videos[1] = (extra, "S00E01", extra.as_posix())
    assert association("SPs/01.chs.srt", videos, c) == extra
