"""正片、特典、整季卷号和字幕识别。"""

import time
from pathlib import Path

import pytest

from backend import bd_structure
from backend.bd_structure import mask_titles
from backend.media import core, pack_review, release_assets, subtitles
from backend.media.core import classify, source_keys
from backend.transfers import season_pack, torrents


def order(title, season, count, aliases=(), **extra):
    return {
        "policy": {"season_pack": True},
        "order": "aired",
        "work": {
            "title": title,
            "original_title": title,
            "kind": "tv",
            "provider": "tmdb",
            "source_id": "1",
            "aliases": list(aliases),
            **extra,
        },
        "targets": [
            {"key": f"S{season:02}E{n:02}", "season": season, "episode": n}
            for n in range(1, count + 1)
        ],
    }


@pytest.mark.parametrize(
    "collection, pattern",
    [
        (order("Overlord", 4, 2), "Overlord.IV.{:02}.mkv"),
        (order("地下城", 4, 2, ["DanMachi"]), "[G] DanMachi IV - {:02} [BD].mkv"),
        (
            order("亚人酱", 1, 2, ["Interviews with Monster Girls"]),
            "[G] Interviews with Monster Girls - {:02} [BD 1080p].mkv",
        ),
        (order("86", 1, 2, ["Eighty Six"]), "[DBD-Raws][86][{:02}][1080P][BDRip].mkv"),
        (order("Show", 1, 2), "Show.S01E{:02}.A.Preview.of.Summer.1080p.BluRay.mkv"),
        (order("Show", 1, 2), "Show - {:02} - Trailer Park.mkv"),
        (order("Hellsing OVA", 1, 2), "[G] Hellsing OVA [{:02}].mkv"),
    ],
)
def test_episodes_are_not_mistaken_for_extras(collection, pattern):
    paths = [pattern.format(t["episode"]) for t in collection["targets"]]
    assert season_pack.manifest_status(paths, collection) == "season"
    for path, target in zip(paths, collection["targets"]):
        assert core.classify_in(collection, path) == "video"
        assert source_keys(path, collection)[0] == [target["key"]]


@pytest.mark.integration
def test_ova_series_needs_one_confirmation_and_then_maps():
    assert classify("Show OVA [01].mkv", None, {"title": "Show"}) == "extra"
    c = order("Hellsing Ultimate", 1, 2, ["Hellsing"])
    paths = ["[G] Hellsing Ultimate OVA [01].mkv", "[G] Hellsing Ultimate OVA [02].mkv"]
    assert season_pack.manifest_status(paths, c) == "review"
    with pytest.raises(torrents.TransferError):
        season_pack.require_manifest(paths, c)
    season_pack.require_manifest(paths, c, True)
    assert season_pack.needs_specials(paths, c)
    confirmed = {**c, "specials_as_episodes": True}
    assert [core.classify_in(confirmed, p) for p in paths] == ["video", "video"]
    assert pack_review._review_reason("Hellsing.zip", "Hellsing OVA 01.chs.ass", confirmed) == ""
    assert season_pack.manifest_status(paths[:1], c) == "incompatible"


@pytest.mark.integration
def test_manual_assignment_unblocks_an_unrecognized_pack():
    c = order("Show", 1, 2)
    paths = ["Pack/Alpha.mkv", "Pack/S01E02 NCOP.mkv"]
    assert season_pack.manifest_status(paths, c) != "season"
    c["decisions"] = {
        "mappings": {"Pack/Alpha.mkv": ["S01E01"], "t:Pack/S01E02 NCOP.mkv": ["S01E02"]}
    }
    assert season_pack.manifest_status(paths, c) == "season"
    assert season_pack.manifest_status(paths, c, transfer_id="t") == "season"
    assert season_pack.manifest_status(paths, c, transfer_id="t2") != "season"


@pytest.mark.parametrize(
    "title",
    [
        "[G][Title][BD][Vol.1-6 Fin][1080p]",
        "[G] Title 第1-6卷 BDRip",
        "Title BD-BOX 1-2 [BDRip 1080p]",
        "[G] Title BD Remux Vol.01-Vol.06",
    ],
)
def test_volume_ranges_are_not_episode_ranges(title):
    assert season_pack.status(title, order("Title", 1, 12)) != "incompatible"


def test_season_pack_distinguishes_episode_ranges_from_volume_numbers():
    c = order("Title", 1, 12)
    assert season_pack.status("[G] Title Vol.1-3 [01-06] BDRip", c) == "incompatible"
    assert season_pack.status("[G] Title Vol.1-6 [01-12] BDRip", c) == "season"
    assert season_pack.status("[G] Title [EP 01 - EP 12] [1080p]", c) == "season"
    assert season_pack.status("[G] Title [4x3] Complete [BDRip]", c) == "season"
    assert season_pack.status("[G] Title - 01 [1080p]", c) == "incompatible"
    assert season_pack.status("[G] Show Vol.1-6 - 01 [1080p]", c) == "incompatible"


def test_episode_titles_and_numbered_extras_are_distinguished():
    assert bd_structure.number("1十") == 10
    assert bd_structure.number("2十3") == 23

    t0 = time.monotonic()
    assert bd_structure._extra_directory.fullmatch("extra" + "1" * 35 + "!") is None
    assert (time.monotonic() - t0) < 0.5

    assert not bd_structure.bonus_material("Overlord IV - 01.mkv", 4, {"title": "Overlord"})
    assert classify("Overlord [IV - 01].mkv", 4, {"title": "Overlord"}) == "extra"
    assert classify("IV - 01.mkv", 4, {"title": "Overlord"}) == "extra"

    show = {"title": "Show"}
    assert classify("Show S01E01 - Opening (Clean).mkv", 1, show) == "extra"
    assert classify("Show S01E01 - Preview of Next Episode.mkv", 1, show) == "extra"
    assert classify("Show S01E01 - Interview with the Cast.mkv", 1, show) == "extra"
    assert not bd_structure.bonus_material("Show S01E01 - The Interview.mkv", 1, show)
    assert not bd_structure.bonus_material("Show S01E01 - The Ending.mkv", 1, show)
    assert not bd_structure.bonus_material("[G] Show [01] - The Interview.mkv", 1, show)


def test_subtitles_language_and_utf16_decoding():
    assert subtitles.language("Walpurgisnacht.eng.srt") == "en"
    assert subtitles.language("CHS_CHT/01.cht.ass") == "zh-Hant"
    assert subtitles.language("CHS/01.ass") == "zh-Hans"
    assert subtitles.language("ze") == "zh"

    for enc in ("utf-16-le", "utf-16-be"):
        blob = "1\n00:00:01,000 --> 00:00:03,000\n你好世界\n".encode(enc)
        info = subtitles.inspect_text("01.chs.srt", blob)
        assert info["language"] == "zh-Hans"
        assert info["end"] == 3.0


def test_release_assets_manual_extra_override_and_isolation():
    col = {
        "work": {"kind": "tv", "title": "Show"},
        "targets": [{"season": 1, "episode": 1, "key": "S01E01"}],
        "policy": {"season_pack": True},
        "order": "aired",
    }
    main = Path("Main/01.mkv")
    sp = Path("SPs/01.mkv")
    # Regular main episode must NOT be claimed by SPs/01.chs.srt
    assert release_assets.association("SPs/01.chs.srt", [(main, "S01E01", "Main/01.mkv")], col) is None
    # Manually overridden extra-named video DOES receive its companion subtitle
    assert (
        release_assets.association("SPs/01.chs.srt", [(sp, "S01E01", "SPs/01.mkv")], col)
        == sp
    )


def test_words_of_the_title_are_not_subtitle_labels():
    names = ("Vivy -Fluorite Eye's Song-",)
    label = "[G] Vivy Fluorite Eye's Song [01].sc.ass"
    assert subtitles.purpose(label, names) == "unknown"
    assert subtitles.purpose("[G] Vivy Fluorite Eye's Song [01].songs.ass", names) == "partial"
    for plain in ("[G] Assignment [01].ass", "Designated S01E01.ass", "Resigned.srt"):
        assert subtitles.purpose(plain) == "unknown"
    for partial in ("01.signs.ass", "01_songs.ass", "Signs & Songs", "01.Forced.srt", "招牌.ass"):
        assert subtitles.purpose(partial) == "partial"
    masked = mask_titles(label, names)
    assert len(masked) == len(label) and "Song" not in masked


def test_truncated_filename_cannot_end_in_a_dot_or_space():
    long_name = "a" * 169 + " . " + "b" * 20
    cleaned = core.clean_segment(long_name)
    assert not cleaned.endswith((".", " "))
