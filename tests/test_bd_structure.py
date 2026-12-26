"""Representative encoder paths through both the qB manifest and library matcher."""

from pathlib import Path

import pytest

from backend.bd_structure import bonus_kind, episode_evidence, season_fragments, seasons_in
from backend.media.core import classify, season_continuations, source_keys
from backend.media.release_assets import association, extra_season
from backend.transfers.season_pack import manifest_status


def test_gallery_video_needs_both_labels_and_no_explicit_episode():
    assert classify("图集/[Show][Images][1080P].mkv", 0) == "extra"
    assert classify("图集/[Show][Images][S00E01].mkv", 0) == "video"
    assert classify("Images/Show [01].mkv", 0) == "video"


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


def test_numbered_bonus_does_not_fill_a_missing_episode():
    c = order(episodes=[1, 2])
    paths = ["Season 01/01.mkv", "Season 01/第 2 話.mkv"]
    bonus = "Season 01/Web Preview 02.mkv"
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
        "S01E01+E03.mkv",
        "[CRC12345].mkv",
        "[01][02].mkv",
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
    # 「予告」出现在集名的词首或词尾，都不能把正片识别成预告片。
    assert classify("作品名 - 05 殺人予告.mkv") == "video"
    assert classify("作品名 - 05 予告された未来.mkv") == "video"
    for item in (
        "Extras/Blue Sky S01E01 - Opening Night.mkv",
        "Blue Sky S01E01 - Clean Opening.mkv",
        "Blue Sky S01E01 - NCOP.mkv",
    ):
        assert classify(item) == "extra"

    # 漫画短片和正片一样编 01、02，菜单和无字幕片尾也常带数字，都不能占正片的集号。
    work = {"kind": "tv", "title": "星轨档案", "original_title": "Hoshi Kiroku"}
    for item, kind in (
        ("[Orbit] 星轨档案 [Manga]/[Orbit] Hoshi Kiroku Manga [01][1080p].mkv", "comic"),
        ("Season 1/漫画/01.mkv", "comic"),
        ("SPs/Hoshi Kiroku Motion Comic 02.mkv", "comic"),
        ("星轨档案 菜单 01.mkv", "menu"),
        ("星轨档案 无字幕片尾 02.mkv", "credits"),
    ):
        assert classify(item, 1, work) == "extra", item
        assert bonus_kind(item, work) == kind, item
    for item in (
        "[Manga-Raws] Hoshi Kiroku - 01 [1080p].mkv",
        "Hoshi Kiroku S01E05 - The Manga Artist.mkv",
        "星轨档案 S01 [BDRip][TV+Manga+Scans]/Hoshi Kiroku [01].mkv",
    ):
        assert classify(item, 1, work) == "video", item
    # 作品名自己带「漫画」时，漫画二字不是证据。
    assert classify("漫画家日记 - 03.mkv", 1, {"kind": "tv", "title": "漫画家日记"}) == "video"


def test_same_named_special_subtitle_never_claims_the_main_episode():
    c = order(episodes=[1])
    main, extra = Path("Main/01.mkv"), Path("SPs/01.mkv")
    videos = [(main, "S01E01", main.as_posix())]
    assert association("SPs/01.chs.srt", videos, c) is None
    # An explicit assignment of the special to a main episode keeps its own sidecar.
    assert association("SPs/01.chs.srt", [(extra, "S01E01", extra.as_posix())], c) == extra
    videos.append((extra, None, extra.as_posix()))
    assert association("SPs/01.chs.srt", videos, c) == extra
    assert association("Subs/01.chs.srt", videos, c) == main
    c["targets"].append({"season": 0, "episode": 1, "key": "S00E01"})
    videos[1] = (extra, "S00E01", extra.as_posix())
    assert association("SPs/01.chs.srt", videos, c) == extra


KOMI = "[Nekomoe kissaten&VCB-Studio]"
KOMI_RELEASE = (
    "[喵萌奶茶屋&VCB-Studio] 古见同学有交流障碍 / Komi-san wa, Komyushou Desu. / "
    "古見さんは、コミュ症です。 10-bit 1080p HEVC BDRip [S1-2 Fin]"
)


# How "S2" can number episodes 13-24 of one 24-episode season.
SECOND_COUR = {
    "running": [f"{n + 12:02d}" for n in range(1, 13)],
    "restart": [f"{n:02d}" for n in range(1, 13)],
    "local(running)": [f"{n:02d}({n + 12:02d})" for n in range(1, 13)],
}


def komi_pack(second=SECOND_COUR["running"], first=None, labelled=True):
    """The S1-2 BD pack, with each folder's own bonus reels."""
    first = first or [f"{n:02d}" for n in range(1, 13)]
    paths = []
    for season, labels in ((1, first), (2, second)):
        tag = f"S{season} " if labelled or season > 1 else ""
        folder = (
            f"[VCB-Studio] Komi-san/{KOMI} Komi-san wa, Komyushou Desu. "
            f"{tag}[Ma10p_1080p]"
        )
        paths += [
            f"{folder}/{KOMI} Komi-san {tag}[{label}][Ma10p_1080p][x265_flac].mkv"
            for label in labels
        ]
        paths += [
            f"{folder}/SPs/{KOMI} Komi-san {tag}[{name}][Ma10p_1080p][x265_flac].mkv"
            for name in ("Menu01", "NCOP", "NCED", "PV01")
        ]
    return paths


def komi_order(episodes=24):
    return {
        "work": {
            "kind": "tv",
            "title": "古见同学有交流障碍症",
            "original_title": "古見さんは、コミュ症です。",
            "english_title": "Komi Can't Communicate",
            "romanized_titles": ["Komi-san wa, Komyushou desu."],
        },
        "targets": [
            {"season": 1, "episode": n, "key": f"S01E{n:02d}"}
            for n in range(1, episodes + 1)
        ],
        "policy": {"season_pack": True},
        "order": "aired",
    }


def test_running_number_pairs_name_the_season_episode_either_way_round():
    for label in ("[01(13)]", "[13(01)]"):
        evidence = episode_evidence(f"[Group] Show S2 {label}[1080p].mkv")
        assert (evidence.season, evidence.numbers, evidence.running) == (2, (1,), (13,))
    assert episode_evidence("[Group] Show [09(57)-10].mkv").numbers == ()
    # 双编号也常见于无方括号的「- 01(73)」「01(73)」「S04E01(73)」；年份「(2024)」不能算累计集号。
    for name in (
        "[SubGroup] Slime Tale S04 - 01(73) [1080p].mkv",
        "[SubGroup] Slime Tale S04 - 73(01) [1080p].mkv",
        "[SubGroup] Slime Tale S04 01(73) [1080p].mkv",
        "[SubGroup] Slime Tale S04E01(73) [1080p].mkv",
    ):
        ev = episode_evidence(name)
        assert (ev.season, ev.numbers, ev.running) == (4, (1,), (73,)), name
    ev_year = episode_evidence("[SubGroup] Slime Tale S04 - 01 (2024) [1080p].mkv")
    assert (ev_year.season, ev_year.numbers, ev_year.running) == (4, (1,), ())


# The restarted numbering is also exercised by the full publication in test_media.py.
@pytest.mark.parametrize("style", ["running", "local(running)"])
def test_second_cour_labelled_as_a_season_joins_the_long_season(style):
    c, paths = komi_order(), komi_pack(SECOND_COUR[style])
    videos = [p for p in paths if "/SPs/" not in p]
    assert manifest_status(paths, c, release=KOMI_RELEASE) == "season"
    continued = season_continuations(paths, c, KOMI_RELEASE)
    assert continued == {2: (1, 0 if style == "running" else 12)}
    assert [
        source_keys(p, c, release=KOMI_RELEASE, continuations=continued)[0]
        for p in videos
    ] == [[t["key"]] for t in c["targets"]]

    # A subtitle labelled "S2" follows its video into season one.
    video = Path(videos[12])
    named = [(Path(p), f"S01E{i:02d}", p) for i, p in enumerate(videos, 1)]
    subtitle = video.with_suffix(".jpsc.ass").as_posix()
    assert association(subtitle, named, c, release=KOMI_RELEASE) is None
    assert (
        association(subtitle, named, c, release=KOMI_RELEASE, continuations=continued)
        == video
    )
    # So does the bonus material of its folder.
    second_op = next(p for p in paths if " S2 [NCOP]" in p)
    assert extra_season(c, second_op, KOMI_RELEASE) is None
    assert extra_season(c, second_op, KOMI_RELEASE, continuations=continued) == 1


def test_short_file_title_needs_the_folder_that_spells_out_the_full_one():
    c, video = komi_order(), komi_pack()[0]
    assert source_keys(video, c, release=KOMI_RELEASE)[0] == ["S01E01"]
    assert source_keys(Path(video).name, c, release=KOMI_RELEASE) == (
        [],
        "MAPPING_CONFLICT",
    )
    elsewhere = video.replace("Komi-san wa, Komyushou Desu.", "Kaguya-sama")
    assert source_keys(elsewhere, c, release=KOMI_RELEASE) == ([], "MAPPING_CONFLICT")


def test_unlabelled_first_season_opens_the_long_season():
    c = komi_order()
    paths = komi_pack(SECOND_COUR["restart"], labelled=False)
    assert manifest_status(paths, c, release=KOMI_RELEASE) == "season"
    continued = season_continuations(paths, c, KOMI_RELEASE)
    assert continued == {2: (1, 12)}
    first, second = paths[0], paths[16]
    # Without the pack's own layout, "[S1-2 Fin]" leaves an unlabelled file undecided.
    assert source_keys(first, c, release=KOMI_RELEASE)[0] == []
    assert [
        source_keys(p, c, release=KOMI_RELEASE, continuations=continued)[0]
        for p in (first, second)
    ] == [["S01E01"], ["S01E13"]]


def test_later_season_joins_only_when_its_numbers_fit_straight_on():
    c = komi_order()
    for second in (
        # Skipped, repeated or shifted numbers.
        [f"{n:02d}" for n in range(14, 26)],
        [f"{n:02d}" for n in range(12, 24)],
        [f"{n:02d}" for n in range(2, 14)],
        # Running numbers that contradict where season one ends.
        [f"{n:02d}({n + 13:02d})" for n in range(1, 13)],
        [f"{n:02d}({n + 12 + (n == 5):02d})" for n in range(1, 13)],
    ):
        paths = komi_pack(second)
        assert season_continuations(paths, c, KOMI_RELEASE) == {}, second
        assert manifest_status(paths, c, release=KOMI_RELEASE) == "incompatible"
    # Season one lacks its last episode, so "S2 [01(13)]" cannot follow on from 11.
    gap = komi_pack(SECOND_COUR["local(running)"], first=[f"{n:02d}" for n in range(1, 12)])
    assert season_continuations(gap, c, KOMI_RELEASE) == {}
    # A twelve-episode provider season never reaches a thirteenth episode.
    twelve = komi_order(12)
    for second in SECOND_COUR.values():
        assert season_continuations(komi_pack(second), twelve, KOMI_RELEASE) == {}
        assert manifest_status(komi_pack(second), twelve, release=KOMI_RELEASE) == "season"
    # Without season one's files, "S2" proves nothing about season one.
    second_only = [p for p in komi_pack() if " S2 " in p]
    assert season_continuations(second_only, c, KOMI_RELEASE) == {}
    assert manifest_status(second_only, c, release=KOMI_RELEASE) == "incompatible"


YABAI = "[Nekomoe kissaten&VCB-Studio] Boku no Kokoro no Yabai Yatsu"
YABAI_RELEASE = (
    "[喵萌奶茶屋&VCB-Studio] 我内心的糟糕念头 / 我心里危险的东西 / "
    "Boku no Kokoro no Yabai Yatsu / 僕の心のヤバイやつ 10-bit 1080p HEVC BDRip [S1-2 Fin]"
)


def yabai_pack(labels=None):
    """Two broadcast seasons numbered straight through in one folder, no season labels."""
    labels = labels or [f"{n:02d}" for n in range(1, 26)]
    folder = f"{YABAI} [Ma10p_1080p]"
    return [
        f"{folder}/{YABAI} [{label}][Ma10p_1080p][x265_flac].mkv" for label in labels
    ] + [
        f"{folder}/{YABAI} [Twi-Yaba][Ma10p_1080p][x265_flac].mkv",
        f"{folder}/SPs/{YABAI} [NCOP01][Ma10p_1080p][x265_flac].mkv",
        f"{folder}/SPs/{YABAI} [Event01][Ma10p_1080p][x265_aac].mkv",
        f"{folder}/SPs/{YABAI} [Event02][Ma10p_1080p][x265_aac].mkv",
        f"{folder}/SPs/{YABAI} [S1 Compilation][Ma10p_1080p][x265_flac].mkv",
        f"{folder}/SPs/{YABAI} [S1 Recap in 4min.][Ma10p_1080p][x265_flac].mkv",
        f"{folder}/SPs/{YABAI} [Yamada ASMR][Ma10p_1080p][x265_flac].mkv",
        f"{folder}/SPs/{YABAI} [S2 Announcement][Ma10p_1080p][x265_flac].mkv",
    ]


def yabai_order(episodes=25, specials=()):
    return {
        "work": {
            "kind": "tv",
            "title": "我心里危险的东西",
            "original_title": "僕の心のヤバイやつ",
            "english_title": "The Dangers in My Heart",
            "aliases": ["Boku no Kokoro no Yabai Yatsu", "BokuYaba"],
        },
        "targets": [
            {"season": 0, "episode": n, "key": f"S00E{n:02d}"} for n in specials
        ]
        + [
            {"season": 1, "episode": n, "key": f"S01E{n:02d}"}
            for n in range(1, episodes + 1)
        ],
        "policy": {"season_pack": True},
        "order": "aired",
    }


def test_release_title_range_over_one_provider_season_numbers_straight_through():
    # TMDB lists both broadcast seasons as one season of 25 episodes.
    c, paths = yabai_order(), yabai_pack()
    videos = paths[:25]
    assert source_keys(videos[0], c, release=YABAI_RELEASE) == ([], "MAPPING_CONFLICT")
    continued = season_continuations(paths, c, YABAI_RELEASE)
    assert continued == {2: (1, 0)}
    assert [
        source_keys(p, c, release=YABAI_RELEASE, continuations=continued)
        for p in videos
    ] == [([t["key"]], "selected_season") for t in c["targets"]]
    assert manifest_status(paths, c, release=YABAI_RELEASE) == "season"

    # The pack's subtitles follow their videos.
    named = [(Path(p), f"S01E{i:02d}", p) for i, p in enumerate(videos, 1)]
    subtitle = Path(videos[14]).with_suffix(".JPSC.ass").as_posix()
    assert (
        association(subtitle, named, c, release=YABAI_RELEASE, continuations=continued)
        == Path(videos[14])
    )
    # Bonus reels stay bonus reels, and an "S2" one belongs to the merged season.
    announcement = paths[-1]
    assert classify(announcement, None, c["work"]) == "extra"
    assert extra_season(c, announcement, YABAI_RELEASE, continuations=continued) == 1


def test_release_title_range_needs_one_unbroken_run_within_the_season():
    c = yabai_order()
    restart = [f"{n:02d}" for n in range(1, 13)] + [f"{n:02d}" for n in range(1, 14)]
    gap = [f"{n:02d}" for n in range(1, 13)] + [f"{n:02d}" for n in range(14, 27)]
    for labels in (restart, gap, [f"{n:02d}({n:02d})" for n in range(1, 26)]):
        paths = yabai_pack(labels)
        assert season_continuations(paths, c, YABAI_RELEASE) == {}, labels
        assert source_keys(paths[0], c, release=YABAI_RELEASE)[1] == "MAPPING_CONFLICT"
    # A provider that splits the seasons: season one never reaches episode 13.
    assert season_continuations(yabai_pack(), yabai_order(12), YABAI_RELEASE) == {}
    # The release must start at the selected season.
    later = YABAI_RELEASE.replace("S1-2", "S2-3")
    assert season_continuations(yabai_pack(), c, later) == {}
    # One labelled season in the title is no range, and the default season applies.
    single = YABAI_RELEASE.replace("S1-2", "S1")
    assert season_continuations(yabai_pack(), c, single) == {}
    assert source_keys(yabai_pack()[0], c, release=single)[0] == ["S01E01"]


def test_release_title_calls_the_end_of_the_season_a_season_of_its_own():
    # TMDB lists both broadcast seasons as one season of 25 episodes; 13–25 were selected.
    c = order(1, range(13, 26))
    c["work"] = {
        "kind": "tv",
        "title": "婚戒物语",
        "original_title": "結婚指輪物語",
        "aliases": ["Kekkon Yubiwa Monogatari II", "Kekkon Yubiwa Monogatari"],
    }
    folder = "[H-Enc] Kekkon Yubiwa Monogatari II (BDRip 1080p HEVC FLAC)"
    release = "[H-Enc] 婚戒物语 第二季 / Kekkon Yubiwa Monogatari II (BDRip 1080p HEVC FLAC)"

    def pack(numbers):
        return [f"{folder}/Kekkon Yubiwa Monogatari II - {n:02d}.mkv" for n in numbers]

    part = {"season": 1, "index": 2, "label": 2, "first": 13, "last": 25}
    paths = pack(range(13, 26))
    # With the part saved with the download, and for downloads that have none.
    for scope in ({**c, "parts": [part]}, c):
        continued = season_continuations(paths, scope, release)
        assert continued == {2: (1, 0)}
        assert [
            source_keys(p, scope, release=release, continuations=continued)[0] for p in paths
        ] == [[t["key"]] for t in c["targets"]]
    # A second season of its own: it restarts, holds other episodes than those selected,
    # or the provider has a season two, whose number no part carries.
    assert season_continuations(pack(range(1, 14)), c, release) == {}
    assert season_continuations(pack(range(13, 25)), c, release) == {}
    assert season_continuations(paths, order(1, range(1, 26)) | {"work": c["work"]}, release) == {}
    assert season_continuations(paths, {**c, "parts": [{**part, "label": None}]}, release) == {}


def test_sp_folder_still_allows_an_exact_special_title():
    c = yabai_order(specials=(1,))
    c["targets"][0]["title"] = "The Event"
    assert source_keys(f"SPs/{YABAI} [The Event].mkv", c) == (["S00E01"], "special_title")


def test_specials_beside_one_season_leave_unlabelled_episodes_in_that_season():
    c = yabai_order(specials=(1, 2))
    folder = f"{YABAI} [Ma10p_1080p]"
    keys = {
        name: source_keys(f"{folder}/{YABAI} [{name}][Ma10p_1080p].mkv", c)
        for name in ("01", "25", "SP01", "OVA 02", "OVA", "Twi-Yaba")
    }
    assert keys == {
        "01": (["S01E01"], "selected_season"),
        "25": (["S01E25"], "selected_season"),
        "SP01": (["S00E01"], "selected_season"),
        "OVA 02": (["S00E02"], "selected_season"),
        "OVA": ([], "MAPPING_REQUIRED"),
        "Twi-Yaba": ([], "MAPPING_REQUIRED"),
    }
    # A number inside a bonus folder never falls back to the regular season.
    assert source_keys(f"{folder}/SPs/{YABAI} [01][Ma10p_1080p].mkv", c) == (
        [],
        "MAPPING_REQUIRED",
    )
    # With two regular seasons the season stays undecided.
    two = yabai_order(specials=(1,))
    two["targets"].append({"season": 2, "episode": 1, "key": "S02E01"})
    assert source_keys(f"{folder}/{YABAI} [01][Ma10p_1080p].mkv", two) == (
        [],
        "MAPPING_REQUIRED",
    )
    # Specials alone still number as specials.
    only = {**c, "targets": [t for t in c["targets"] if t["season"] == 0]}
    assert source_keys(f"{folder}/{YABAI} [SP01][Ma10p_1080p].mkv", only)[0] == [
        "S00E01"
    ]


def test_season_dash_and_ordinal_season_do_not_corrupt_episode_numbers():
    # 「S2 - 03」和「3rd Season - 01..12」中的连字符是集号分隔，不能误读成跨季范围或第 1 季。
    for ep in range(1, 13):
        s2_ev = episode_evidence(f"[SubGroup] Star Runner S2 - {ep:02d} [1080p].mkv")
        assert (s2_ev.season, s2_ev.numbers) == (2, (ep,)), ep
        s3_ev = episode_evidence(f"[SubGroup] Vending Bot 3rd Season - {ep:02d} [1080p].mkv")
        assert (s3_ev.season, s3_ev.numbers) == (3, (ep,)), ep
    assert season_fragments("[SubGroup] Star Runner S1 - 03 [1080p]") == ({1}, ["S1"])
    assert season_fragments("[SubGroup] Vending Bot 3rd Season - 04 [1080p]") == ({3}, ["3rd Season"])
    # 真正的跨季范围仍照常解析。
    assert seasons_in("[Group] Show S1-S3 [BDRip]") == {1, 2, 3}
    assert seasons_in("[Group] Show S01-02 [BDRip]") == {1, 2}
    assert seasons_in("[Group] Show Seasons 1-3 [BDRip]") == {1, 2, 3}


def test_numeric_fraction_and_year_in_work_title_do_not_split_episodes():
    work = {
        "kind": "tv",
        "title": "Koma 1/2",
        "original_title": "コマ½",
        "english_title": "Koma 1/2",
        "aliases": ["Koma 1/2 (2024)"],
    }
    for title in (
        "[SubGroup] Koma 1/2 (2024) - 25 [1080p].mkv",
        "[SubGroup] Koma ½ (2024) - 25 [1080p].mkv",
        "[SubGroup] Koma 1／2 (2024) - 25 [1080p].mkv",
        "[SubGroup] [Koma 1/2 (2024)][25][1080p].mkv",
        "[SubGroup] Koma 1/2 (2024) 25 [1080p].mkv",
    ):
        ev = episode_evidence(title, default_season=1, work=work)
        assert (ev.season, ev.numbers) == (1, (25,)), title
    # 真实目录里的数字文件夹不被当成分数吞掉。
    ev_dir = episode_evidence("Season 1/01.mkv", work={"kind": "tv", "title": "Other"})
    assert (ev_dir.season, ev_dir.numbers) == (1, (1,))
