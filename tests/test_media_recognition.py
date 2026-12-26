"""正片、特典、整季卷号和字幕识别。"""

import time

import pytest

from backend import bd_structure
from backend.bd_structure import mask_titles
from backend.media import core, pack_review, subtitles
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
        (order("地下城", 4, 2, ["DanMachi"]), "[G] DanMachi IV - {:02} [BD].mkv"),
        (
            order("亚人酱", 1, 2, ["Interviews with Monster Girls"]),
            "[G] Interviews with Monster Girls - {:02} [BD 1080p].mkv",
        ),
        (order("86", 1, 2, ["Eighty Six"]), "[DBD-Raws][86][{:02}][1080P][BDRip].mkv"),
        (order("Show", 1, 2), "Show.S01E{:02}.A.Preview.of.Summer.1080p.BluRay.mkv"),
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


def test_volume_ranges_need_review_unless_the_episodes_are_known(subtests):
    c = order("Title", 1, 12)
    with subtests.test("英文卷号"):
        assert season_pack.status("[G][Title][BD][Vol.1-6 Fin][1080p]", c) == "review"
    with subtests.test("中文卷号"):
        assert season_pack.status("[G] Title 第1-6卷 BDRip", c) == "review"
    with subtests.test("套装编号"):
        assert season_pack.status("Title BD-BOX 1-2 [BDRip 1080p]", c) == "review"
    with subtests.test("部分集数"):
        assert season_pack.status("[G] Title Vol.1-3 [01-06] BDRip", c) == "incompatible"
    with subtests.test("完整集数"):
        assert season_pack.status("[G] Title Vol.1-6 [01-12] BDRip", c) == "season"
    with subtests.test("单集"):
        assert season_pack.status("[G] Show Vol.1-6 - 01 [1080p]", c) == "incompatible"


def test_pack_coverage_uses_episode_labels_and_ignores_aspect_ratios():
    c = order("Title", 1, 12)
    assert season_pack.status("[G] Title [EP 01 - EP 12] [1080p]", c) == "season"
    assert season_pack.status("[G] Title [4x3] Complete [BDRip]", c) == "season"
    assert season_pack.status("[G] Title - 01 [1080p]", c) == "incompatible"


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
    assert subtitles.language("[Orbit] 星轨档案 [01].jp.ass") == "ja"
    assert subtitles.language("Subs/JP/[Orbit] 星轨档案 [01].ass") == "ja"
    assert subtitles.language("[Orbit] 星轨档案 [JP BD]/01.ass") == "und"
    assert subtitles.language("[Orbit] 星轨档案 [01].jpsc.ass") == "zh-Hans"
    # 末尾的标记说的是这个文件，比目录和标题里的先算数。
    assert subtitles.language("[Orbit] 星轨档案 [01].GB.ass") == "zh-Hans"
    assert subtitles.language("CHS&CHT/[Orbit] 星轨档案 [01].BIG5.ass") == "zh-Hant"
    assert subtitles.language("01.en-GB.srt") == "en"
    # 日语里也有整行汉字：没有简繁独有的字，不能当成中文。
    lines = ["出発準備完了", "緊急事態", "作戦開始", "全員集合", "了解"]
    assert subtitles.text_language(lines * 5) == "und"
    assert subtitles.text_language(["我们马上出发", "这里没有别的船"] * 10) == "zh-Hans"
    # 名字沿用了视频的「softSub(eng)」，对白是中文：以对白为准。日语标记不改，双语字幕常这样写。
    chinese = "\n".join(
        f"{n}\n00:00:{n:02},000 --> 00:00:{n:02},900\n我们马上出发{n}\n" for n in range(1, 31)
    ).encode()
    for name, expected in (("01.softSub(eng).srt", ("zh-Hans", "content")), ("01.jp.srt", ("ja", None))):
        info = subtitles.inspect_text(name, chinese)
        assert (info["language"], info.get("language_source")) == expected

    for enc in ("utf-16-le", "utf-16-be"):
        blob = "1\n00:00:01,000 --> 00:00:03,000\n你好世界\n".encode(enc)
        info = subtitles.inspect_text("01.chs.srt", blob)
        assert info["language"] == "zh-Hans"
        assert info["end"] == 3.0

    def timed(*ends):
        cues = (f"{n}\n00:{e // 60:02}:{e % 60:02},000 --> 00:{e // 60:02}:{e % 60:02},500\n对白\n"
                for n, e in enumerate(ends))
        return subtitles.inspect_text("01.chs.srt", "\n".join(cues).encode())

    # 24 分钟的一集：只有片尾两条说明超时仍可用，后半集对白都超时就是别的集。
    body = range(30, 1410, 30)
    assert subtitles.overrun(timed(*body, 1419), 1421.0) is None
    assert subtitles.overrun(timed(*body, 1440, 1450), 1421.0) == "tail"
    assert subtitles.overrun(timed(*range(30, 2810, 30)), 1422.0) == "body"
    assert subtitles.overrun(timed(1000, 1440), 1421.0) == "body"

    def advertised(late):
        cues = [(30 * i, f"第{i}句对白") for i in range(1, 47)] + late
        return subtitles.inspect_text("01.chs.srt", "\n".join(
            f"{n}\n00:{t // 60:02}:{t % 60:02},000 --> 00:{t // 60:02}:{t % 60:02},900\n{line}\n"
            for n, (t, line) in enumerate(cues)
        ).encode())

    # 正确的版本在片外加了几条宣传：可以用，并说明片内到哪、片外到哪。普通对白超出就要核对。
    promo = advertised([(1432 + 5 * i, line) for i, line in enumerate(
        ["字幕组招募翻译", "欢迎关注微博", "更多作品请访问网站", "感谢观看"])])
    found = subtitles.coverage(promo, 1421.0)
    assert (found["state"], found["late"], found["inside"], found["to"]) == ("tail", 4, 1380.9, 1447.9)
    other = advertised([(1432 + 5 * i, f"还没说完的第{i}句") for i in range(4)])
    assert subtitles.overrun(other, 1421.0) == "review"

    # 起止时间相同的中文播放时看不到：说明条数和位置，不改正文；0 秒处的备注不算。
    hidden = subtitles.inspect_text("01.chs.ass", (
        "[Events]\nFormat: Start, End, Style, Text\n"
        "Dialogue: 0:00:00.00,0:00:00.00,Default,本字幕仅供学习\n"
        "Dialogue: 0:00:05.00,0:00:06.00,Default,第一句\n"
        "Dialogue: 0:38:47.40,0:38:47.40,Default,这一句看不到\n"
    ).encode())
    assert hidden["unshown"] == {"count": 1, "at": [2327.4]} and hidden["cues"] == 1
    assert "1 条" in subtitles.unshown_text(hidden) and "38:47" in subtitles.unshown_text(hidden)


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
