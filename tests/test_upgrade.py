"""自动洗版：WEB 扫到 BD 就换成 BD，BD 换成指定压制组。"""

import hashlib
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.clock import ManualClock
from backend.media import ledger, publish, workflow
from backend.settings import defaults, validated
from backend.transfers import demo, service
from backend.transfers.sources import make_item
from backend.transfers.store import db as transfer_db
from backend.upgrade import rules
from backend.upgrade import scanner as scanner_mod

# 虚构作品。名字里带撇号和冒号，用来核对英文名的各种写法。
CARAVAN = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "900301",
    "title": "星屑旅团",
    "original_title": "星屑の旅団",
    "english_title": "Stardust Caravan: Beyond the Traveler's Road",
    "romanized_titles": ["Hoshikuzu no Ryodan"],
    "year": 2023,
}


def _season(work, season, count, year=2023):
    return {
        "work": work,
        "policy": {"season_pack": work["kind"] == "tv"},
        "targets": [
            {
                "key": f"S{season:02d}E{i:02d}",
                "season": season,
                "episode": i,
                "date": f"{year}-10-01",
            }
            for i in range(1, count + 1)
        ],
    }


def _item(title, seeders=5, digest_seed=None, published=None):
    infohash = hashlib.sha1((digest_seed or title).encode()).hexdigest()
    return make_item(
        "nyaa",
        title,
        "/view/1",
        "magnet:?xt=urn:btih:" + infohash,
        infohash,
        1,
        seeders,
        published,
    )


@pytest.fixture(autouse=True)
def _probe(monkeypatch):
    import shutil

    if not shutil.which("ffprobe"):
        fake = lambda path, cfg, require_video=True: {  # noqa: E731
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        }
        monkeypatch.setattr(workflow, "probe", fake)
        monkeypatch.setattr(publish, "probe", fake, raising=False)


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------


def test_groups_are_canonical_ordered_and_required_when_a_rule_needs_them(tmp_path):
    assert rules.parse_groups("vcb studio， Moozzi2、自家压制\nVCB-Studio") == [
        "VCB-Studio",
        "Moozzi2",
        "自家压制",
    ]
    config = defaults(tmp_path, "demo")
    assert (config["upgrade_web"], config["upgrade_bd"], config["upgrade_groups"]) == (
        "off",
        False,
        "",
    )
    saved = validated(config, {"upgrade_bd": True, "upgrade_groups": "mozzi2, vcb-studio"})
    assert saved["upgrade_groups"] == "Moozzi2, VCB-Studio"
    for patch in ({"upgrade_bd": True}, {"upgrade_web": "groups"}, {"upgrade_web": "bd"}):
        with pytest.raises(HTTPException):
            validated(config, patch)
    assert validated(config, {"upgrade_web": "any"})["upgrade_web"] == "any"


# ---------------------------------------------------------------------------
# 要不要洗
# ---------------------------------------------------------------------------


def test_wanted_follows_the_two_rules():
    web = {"S01E01": "web", "S01E02": "web"}
    bd = {"S01E01": "bd", "S01E02": "bd"}
    none = {}
    off = {"upgrade_web": "off", "upgrade_bd": False, "upgrade_groups": ""}
    assert rules.wanted(off, web, none)[0] is None

    any_bd = {**off, "upgrade_web": "any", "upgrade_groups": "VCB-Studio"}
    want, _ = rules.wanted(any_bd, web, none)
    assert want == {"rule": "web", "accept": None, "prefer": ["VCB-Studio"]}
    # 有一集还是 WEB 就算 WEB。
    assert rules.wanted(any_bd, {**bd, "S01E02": "web"}, none)[0]["rule"] == "web"
    # 已经是 BD：没开「BD 换指定组」就不动。
    assert rules.wanted(any_bd, bd, none)[0] is None

    only = {**off, "upgrade_web": "groups", "upgrade_groups": "VCB-Studio, Moozzi2"}
    assert rules.wanted(only, web, none)[0]["accept"] == ["VCB-Studio", "Moozzi2"]

    regroup = {**off, "upgrade_bd": True, "upgrade_groups": "VCB-Studio, Moozzi2, Snow-Raws"}
    key = rules.group_keys
    # 不在名单里的组：换成名单里任意一个。
    groups = {k: set(key(["Orbit"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == [
        "VCB-Studio",
        "Moozzi2",
        "Snow-Raws",
    ]
    # 在名单第二位：只换成排在它前面的。
    groups = {k: set(key(["Moozzi2"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == ["VCB-Studio"]
    # 已经是首选，或者其中一集落后，按最落后的那一集算。
    groups = {k: set(key(["VCB-Studio"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0] is None
    groups["S01E02"] = set(key(["Snow-Raws"]))
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == ["VCB-Studio", "Moozzi2"]
    # 认不出片源的不动。
    assert rules.wanted(regroup, {"S01E01": "unknown"}, none)[0] is None

    # 一部分已经是首选组的 BD、还剩一集 WEB：新的整季包会把 BD 那几集一起换掉，
    # 所以只能是同组或更靠前的组，不管 WEB 那条规则怎么设。
    mixed = {**bd, "S01E02": "web"}
    vcb = {"S01E01": set(key(["VCB-Studio"])), "S01E02": set()}
    listed = {**off, "upgrade_groups": "VCB-Studio, Moozzi2"}
    for mode in ("any", "groups"):
        want, _ = rules.wanted({**listed, "upgrade_web": mode}, mixed, vcb)
        assert want["rule"] == "web" and want["accept"] == ["VCB-Studio"]
    # 已有的 BD 不是名单里的组：「任意压制组」照旧。
    orbit = {"S01E01": set(key(["Orbit"])), "S01E02": set()}
    assert rules.wanted({**listed, "upgrade_web": "any"}, mixed, orbit)[0]["accept"] is None


# ---------------------------------------------------------------------------
# 挑哪一个发行包
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]",
        "[VCB-Studio] Hoshikuzu no Ryodan / 星屑旅团 / 星屑の旅団 10-bit 1080p HEVC BDRip [Fin]",
        "[Moozzi2] Hoshikuzu no Ryodan [ x265-10Bit Ver. ] - TV + SP",
        "[DBD-Raws][星屑旅团/Hoshikuzu no Ryodan/星屑の旅団][01-28TV全集][1080P][BDRip][HEVC-10bit][FLAC][MKV]",
        "Stardust.Caravan.Beyond.the.Travelers.Road.S01.1080p.BluRay.x265-Group",
        "[Judas] Hoshikuzu no Ryodan (Stardust Caravan: Beyond the Traveler's Road) (Season 1) [BD 1080p][HEVC x265 10bit] (Batch)",
        "[EMBER] Hoshikuzu no Ryodan (2023-2024) (Season 1) [BDRip] [1080p Dual Audio HEVC 10 bits DDP]",
        "[ANK-Raws] 星屑の旅団 (BDrip 1920x1080 HEVC-YUV420P10 FLAC)",
    ],
)
def test_first_season_packs_of_the_work_are_accepted(title):
    assert rules.reject_reason(_item(title), _season(CARAVAN, 1, 28)) is None


@pytest.mark.parametrize(
    "title, reason",
    [
        # 多出一截名字的是另一部作品或续作。
        ("[Group] Hoshikuzu no Ryodan Gaiden [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Hoshikuzu no Ryodan 2 [01-28] [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Another Show [01-28] [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Hoshikuzu no Ryodan 2nd Season [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Hoshikuzu no Ryodan S1-S2 [BDRip 1080p]", "标题里的季或集数需要人工核对"),
        ("[Group] Hoshikuzu no Ryodan [01-12] [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Hoshikuzu no Ryodan (2011) [BDRip 1080p]", "标题里的年份和播出年份对不上"),
        ("[Group] Hoshikuzu no Ryodan [WEB-DL 1080p]", "不是 BDRip 或 BD Remux"),
        ("[Group] Hoshikuzu no Ryodan [BDMV]", "不是 BDRip 或 BD Remux"),
        ("[SubsPlease] Hoshikuzu no Ryodan [01-28] (1080p)", "不是 BDRip 或 BD Remux"),
        ("[Group] Hoshikuzu no Ryodan [BDRip 720p]", "分辨率低于 1080p"),
        # 只有特典的包；特典要跟在正片后面（「TV + SP」）才算整季。
        ("[Group] Hoshikuzu no Ryodan OVA [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Hoshikuzu no Ryodan SPs [BDRip 1080p]", "标题和作品名对不上"),
        # 集数比这一季多：可能是同名的另一部。
        ("[Group] Hoshikuzu no Ryodan [01-30] [BDRip 1080p]", "标题里的集数比这一季多"),
        ("[Group] 星屑旅团 全30话 [BDRip 1080p]", "标题里的集数比这一季多"),
    ],
)
def test_wrong_or_doubtful_packs_are_rejected(title, reason):
    assert rules.reject_reason(_item(title), _season(CARAVAN, 1, 28)) == reason


def test_later_seasons_must_be_named_in_the_title():
    second = _season(CARAVAN, 2, 12, year=2026)
    assert (
        rules.reject_reason(_item("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]"), second)
        == "标题没有写明是第几季"
    )
    for title in (
        "[VCB-Studio] Hoshikuzu no Ryodan S2 [Ma10p_1080p]",
        "[Group] Hoshikuzu no Ryodan 2nd Season [BDRip 1080p]",
        "[Group] 星屑旅团第二季 [BDRip 1080p]",
    ):
        assert rules.reject_reason(_item(title), second) is None, title


def test_episode_counts_are_checked_against_the_whole_season():
    # 片单只选了前 14 集，整季有 28 集：标 [01-28] 的整季包没有问题。
    first_half = {**_season(CARAVAN, 1, 28), "targets": _season(CARAVAN, 1, 14)["targets"]}
    pack = _item("[Group] Hoshikuzu no Ryodan [01-28] [BDRip 1080p]")
    assert rules.reject_reason(pack, first_half, season_size=28) is None
    # 不知道整季有几集时按片单的集数算，宁可不下。
    assert rules.reject_reason(pack, first_half) == "标题里的集数比这一季多"
    assert rules.reject_reason(pack, first_half, season_size=26) == "标题里的集数比这一季多"


def test_a_namesake_needs_the_year_in_the_title():
    older = {"source_id": "900302", "title": "星屑旅团", "original_title": "星屑の旅団"}
    other = {"source_id": "900303", "title": "星屑旅团外传"}
    assert rules.namesake(CARAVAN, older)
    assert not rules.namesake(CARAVAN, other)
    assert not rules.namesake(CARAVAN, CARAVAN)

    season = _season(CARAVAN, 1, 28)
    plain = _item("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]")
    assert rules.reject_reason(plain, season) is None
    assert rules.reject_reason(plain, season, require_year=True) == "有同名作品，标题里没写年份"
    dated = _item("[VCB-Studio] Hoshikuzu no Ryodan (2023) [Ma10p_1080p]")
    assert rules.reject_reason(dated, season, require_year=True) is None


def test_dead_torrents_tried_ones_and_other_groups_are_skipped():
    season = _season(CARAVAN, 1, 28)
    vcb = _item("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]")
    assert rules.reject_reason(_item(vcb["title"], seeders=0), season) == "没有做种"
    assert rules.reject_reason(vcb, season, skip={vcb["id"]}) == "已经试过"
    assert rules.reject_reason(vcb, season, accept=["Moozzi2"]) == "不是指定压制组"
    assert rules.reject_reason(vcb, season, accept=["vcb studio"]) is None


def test_a_number_in_the_work_title_is_not_a_year_and_slash_titles_match():
    mecha = {"kind": "tv", "title": "机甲2087", "original_title": "机甲2087", "year": 2024}
    assert (
        rules.reject_reason(_item("[Group] 机甲2087 [01-12] [BDRip 1080p]"), _season(mecha, 1, 12, 2024))
        is None
    )
    rune = {"kind": "tv", "title": "Rune/blue sky", "year": 2006}
    assert rules.names_work("[Group] Rune/blue sky [BDRip 1080p]", rune)
    assert not rules.names_work("[Group] Rune/Zero [BDRip 1080p]", rune)


def test_movies_reject_series_packs_of_the_same_name():
    movie = {"kind": "movie", "title": "星轨档案 剧场版", "aliases": ["Hoshi Kiroku Movie"], "year": 2025}
    scope = {"work": movie, "policy": {"season_pack": False}, "targets": [{"key": "movie"}]}
    assert rules.reject_reason(_item("[Orbit] Hoshi Kiroku Movie [BDRip 1080p]"), scope) is None
    assert (
        rules.reject_reason(_item("[Orbit] Hoshi Kiroku Movie [01-12] [BDRip 1080p]"), scope)
        == "标题像是剧集而不是电影"
    )
    assert (
        rules.reject_reason(_item("[Orbit] Hoshi Kiroku [BDRip 1080p]"), scope)
        == "标题和作品名对不上"
    )


def test_a_movie_alias_that_is_only_the_series_name_does_not_match():
    # 元数据站给电影记了不带副标题的系列名做别名；只写系列名的整季包是 TV 版。
    movie = {
        "kind": "movie",
        "title": "星轨档案 余晖",
        "original_title": "星軌アーカイブ Regards",
        "english_title": "Orbit Archive: Regards",
        "aliases": ["星軌アーカイブ", "Orbit Archive"],
        "year": 2025,
    }
    scope = {"work": movie, "policy": {"season_pack": False}, "targets": [{"key": "movie"}]}
    series = _item("[VCB-Studio] Orbit Archive / 星軌アーカイブ 10-bit 1080p HEVC BDRip [Fin]")
    assert rules.reject_reason(series, scope) == "标题和作品名对不上"
    for title in (
        "[VCB-Studio] Orbit Archive Regards / 星軌アーカイブ Regards 10-bit 1080p HEVC BDRip",
        "[Group] 星軌アーカイブ Regards [BDRip 1080p]",
    ):
        assert rules.reject_reason(_item(title), scope) is None, title
    # 别名后面只多了「The Movie」时，它还是这部电影的叫法。
    plain = {**movie, "original_title": "Orbit Archive The Movie", "english_title": None,
             "title": "星轨档案 剧场版", "aliases": ["Orbit Archive"]}
    scope = {**scope, "work": plain}
    assert rules.reject_reason(_item("[Group] Orbit Archive [BDRip 1080p]"), scope) is None


def _aired(work, episodes):
    """片单只选了这几集，``episodes`` 是 ``{集号: 播出日期}``。"""
    return {
        "work": work,
        "policy": {"season_pack": True},
        "targets": [
            {"key": f"S01E{ep:02d}", "season": 1, "episode": ep, "date": day}
            for ep, day in episodes.items()
        ],
    }


def test_a_later_part_of_a_season_needs_episode_numbers_in_the_title():
    # 元数据站把隔了两年的续作记成 S01E29–E38。发行组说的「S1」是前半段 1–28 集，
    # 重新发布（发布时间比播出晚）或者不知道发布时间，内容都还是那些集。
    later_part = _aired(CARAVAN, {29: "2026-01-16", 38: "2026-03-27"})
    unnumbered = "标题没写集数，分不清是不是这一段"
    for title, published in (
        ("[VCB-Studio] Hoshikuzu no Ryodan / 星屑旅团 10-bit 1080p HEVC BDRip [S1 Fin]", None),
        (
            "[VCB-Studio] Hoshikuzu no Ryodan / 星屑旅团 10-bit 1080p HEVC BDRip [S1 Reseed Fin]",
            "2026-10-01T12:00:00+08:00",
        ),
        ("[Group] Hoshikuzu no Ryodan S1 Complete [BDRip 1080p]", "2026-10-01T00:00:00+00:00"),
        ("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]", "2026-10-01T00:00:00+00:00"),
    ):
        item = _item(title, published=published)
        assert rules.reject_reason(item, later_part, season_size=38) == unnumbered, title
    # 写明了集号的包照常可用。
    numbered = _item(
        "[7³ACG] 星屑旅团/Hoshikuzu no Ryodan S01 | 29-38 [简繁字幕] BDrip 1080p x265 OPUS 2.0",
        published="2026-10-01T00:00:00+00:00",
    )
    assert rules.reject_reason(numbered, later_part, season_size=38) is None
    # 从第 1 集开始的片单，没写集数的整季包还是能用（是否覆盖整季下载后再核对文件清单）。
    from_start = _aired(CARAVAN, {1: "2023-10-01", 28: "2024-03-22"})
    plain = _item("[VCB-Studio] Hoshikuzu no Ryodan [S1 Fin]", published="2024-09-01T00:00:00+00:00")
    assert rules.reject_reason(plain, from_start, season_size=28) is None


def test_a_season_aired_in_two_parts_needs_episode_numbers_in_the_title():
    # 片单 1–25 集，第 12、13 集之间隔了三个多月。只写「S01」「[Fin]」的包常常是前一段
    # 出 BD 时的，只有 1–12 集；发布时间晚于播出也一样（重新发布）。
    days = {ep: (date(2026, 1, 11) + timedelta(weeks=ep - 1)).isoformat() for ep in range(1, 13)}
    days |= {ep: (date(2026, 7, 5) + timedelta(weeks=ep - 13)).isoformat() for ep in range(13, 26)}
    first = {"season": 1, "index": 1, "first": 1, "last": 12, "label": None}
    second = {"season": 1, "index": 2, "first": 13, "last": 25, "label": 2}
    whole = {**_aired(CARAVAN, days), "parts": [first, second]}
    split = "片单分两段播出，标题没写集数，分不清两段是不是都有"
    for title in (
        "Hoshikuzu.no.Ryodan.S01.1080p.BluRay.Opus.2.0.x265-Group",
        "[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p] [S1 Fin]",
        "[Group] Hoshikuzu no Ryodan [BDRip 1080p]",
    ):
        item = _item(title, published="2026-12-01T00:00:00+00:00")
        assert rules.reject_reason(item, whole, season_size=25) == split, title
    numbered = _item(
        "[Group] Hoshikuzu no Ryodan S01 [01-25] [BDRip 1080p]",
        published="2026-12-01T00:00:00+00:00",
    )
    assert rules.reject_reason(numbered, whole, season_size=25) is None
    # 只选了前一段的片单，「S01」的包照常可用。
    early = {**_aired(CARAVAN, {ep: days[ep] for ep in range(1, 13)}), "parts": [first]}
    plain = _item(
        "Hoshikuzu.no.Ryodan.S01.1080p.BluRay.Opus.2.0.x265-Group",
        published="2026-06-01T00:00:00+00:00",
    )
    assert rules.reject_reason(plain, early, season_size=25) is None


# release_seasons.parts 给这一季切出的后一段：发行组把它叫作第二季。
LATER_PART = {"season": 1, "index": 2, "first": 29, "last": 38, "label": 2}


def _merged(first=29, parts=(LATER_PART,)):
    """元数据站把两年后的续作记成 S01E29–E38；片单从 ``first`` 集选到 38 集。"""

    def aired(ep):
        start, base = (date(2023, 10, 6), 1) if ep < 29 else (date(2026, 1, 16), 29)
        return (start + timedelta(weeks=ep - base)).isoformat()

    days = {ep: aired(ep) for ep in range(first, 39)}
    return {**_aired(CARAVAN, days), "parts": list(parts)}


@pytest.mark.parametrize(
    "title",
    [
        "[喵萌奶茶屋&VCB-Studio] 星屑旅团 第二季 / Hoshikuzu no Ryodan Season 2 / 星屑の旅団 第2期 "
        "10-bit 1080p HEVC BDRip [Fin]",
        "[VCB-Studio] Hoshikuzu no Ryodan S2 [Ma10p_1080p]",
        "[Group] Hoshikuzu no Ryodan S2 [01-10][BDRip 1080p]",
        "[Group] Hoshikuzu no Ryodan 2nd Season [29-38][BDRip 1080p]",
    ],
)
def test_a_later_season_pack_covers_the_part_merged_into_the_season(title):
    # 发行组把这一段叫作第二季。标题写「S2」「第二季」的包正是片单要的 29–38 集。
    item = _item(title, published="2026-09-01T00:00:00+00:00")
    assert rules.reject_reason(item, _merged(), season_size=38) is None


def test_later_season_packs_must_name_exactly_the_selected_part():
    published = "2026-09-01T00:00:00+00:00"
    s2 = _item("[VCB-Studio] Hoshikuzu no Ryodan S2 [Ma10p_1080p]", published=published)
    # 元数据站连不上、没切出几段时，「S2」说的是哪几集分不清，照旧不要。
    assert rules.reject_reason(s2, _merged(parts=()), season_size=38) == "没有覆盖整季"
    # 片单是整季 1–38 集：第二季的包只换得了其中一段。
    whole = _merged(
        first=1,
        parts=({"season": 1, "index": 1, "first": 1, "last": 28, "label": None}, LATER_PART),
    )
    assert rules.reject_reason(s2, whole, season_size=38) == "只覆盖片单里的其中一段"
    for title, reason in (
        ("[Group] Hoshikuzu no Ryodan S3 [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Hoshikuzu no Ryodan S2 [01-12][BDRip 1080p]", "没有覆盖整季"),
        ("[VCB-Studio] Hoshikuzu no Ryodan [S1-S2 Fin]", "标题里的季或集数需要人工核对"),
        ("[VCB-Studio] Hoshikuzu no Ryodan [S1 Reseed Fin]", "标题没写集数，分不清是不是这一段"),
    ):
        item = _item(title, published=published)
        assert rules.reject_reason(item, _merged(), season_size=38) == reason, title


def test_the_preferred_group_wins_with_its_later_season_pack():
    published = "2026-09-01T00:00:00+00:00"
    items = [
        _item(
            "[7³ACG] 星屑旅团/Hoshikuzu no Ryodan S01 | 29-38 [简繁字幕] BDrip 1080p x265 OPUS 2.0",
            seeders=9,
            published=published,
        ),
        _item("[VCB-Studio] Hoshikuzu no Ryodan S2 [Ma10p_1080p]", seeders=2, published=published),
    ]
    best = rules.pick(items, _merged(), prefer=["VCB-Studio"], season_size=38)
    assert [i["groups"][0] for i in best] == ["VCB-Studio", "73ACG"]
    only = rules.pick(items, _merged(), accept=["VCB-Studio"], prefer=["VCB-Studio"])
    assert [i["groups"] for i in only] == [["VCB-Studio"]]


def test_packs_published_before_the_last_selected_episode_aired_are_rejected():
    early = "发布时片单里最后一集还没播出"
    # 两段播出的一季：只覆盖第一段的包发布时第二段已开播，但最后一集还没播。
    two_cours = _aired(
        CARAVAN, {1: "2026-01-11", 12: "2026-03-29", 13: "2026-07-05", 25: "2026-10-04"}
    )
    cour_one = "Stardust.Caravan.Beyond.the.Travelers.Road.S01.1080p.BluRay.x265-Group"
    assert (
        rules.reject_reason(_item(cour_one, published="2026-07-18T04:54:37+00:00"), two_cours)
        == early
    )

    # 电影的别名正好是同名 TV 动画的名字：只写系列名的 TV 版 BD 包认不成这部电影，
    # 写了电影名、却在上映前发布的包按发布时间挡掉。
    movie = {
        "kind": "movie",
        "title": "星轨档案 Regards",
        "aliases": ["星轨档案"],
        "date": "2020-02-14",
        "year": 2020,
    }
    scope = {
        "work": movie,
        "policy": {"season_pack": False},
        "targets": [{"key": "movie", "date": "2020-02-14"}],
    }
    series = "[VCB-Studio] Hoshi Kiroku / 星轨档案 10-bit 1080p HEVC BDRip [Fin]"
    assert rules.reject_reason(_item(series), scope) == "标题和作品名对不上"
    named = "[Group] 星轨档案 Regards [BDRip 1080p]"
    assert rules.reject_reason(_item(named), scope) is None
    assert (
        rules.reject_reason(_item(named, published="2019-07-09T05:17:39+00:00"), scope)
        == early
    )
    # 片单里没有日期时，退到作品的首播日。
    undated = {**scope, "targets": [{"key": "movie"}]}
    assert (
        rules.reject_reason(_item(named, published="2019-07-09T05:17:39+00:00"), undated)
        == early
    )


def test_publish_dates_allow_for_time_zones_and_missing_data():
    season = _aired(CARAVAN, {1: "2026-01-11", 12: "2026-03-29"})
    pack = "[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]"
    # 发布站记 UTC，首播地已经是第二天：差一两天不算早。
    assert rules.reject_reason(_item(pack, published="2026-03-27T20:00:00+00:00"), season) is None
    assert (
        rules.reject_reason(_item(pack, published="2026-03-26T00:00:00+00:00"), season)
        == "发布时片单里最后一集还没播出"
    )
    # 不知道发布时间或播出日期时不判断，交给其余规则。
    assert rules.reject_reason(_item(pack), season) is None
    assert rules.reject_reason(_item(pack, published="not a date"), season) is None
    undated = {**season, "targets": [{**t, "date": None} for t in season["targets"]]}
    assert (
        rules.reject_reason(_item(pack, published="2001-01-01T00:00:00+00:00"), undated)
        is None
    )


def test_pick_puts_the_preferred_group_first():
    season = _season(CARAVAN, 1, 28)
    items = [
        _item("[Moozzi2] Hoshikuzu no Ryodan [ x265-10Bit Ver. ] - TV + SP", seeders=90),
        _item("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]", seeders=3),
        _item("[Group] Hoshikuzu no Ryodan [WEB-DL 1080p]", seeders=500),
    ]
    best = rules.pick(items, season, prefer=["VCB-Studio", "Moozzi2"])
    assert [i["groups"][0] for i in best] == ["VCB-Studio", "Moozzi2"]
    # 没有偏好时看做种数。
    assert rules.pick(items, season)[0]["groups"] == ["Moozzi2"]


def _ranked(*items, **kwargs):
    """排好的候选各是哪个组（标题开头方括号里的组名）。"""
    found = rules.pick(list(items), _season(CARAVAN, 1, 12), **kwargs)
    return [i["title"][1 : i["title"].index("]")] for i in found]


def test_a_pack_almost_nobody_seeds_sinks_below_a_well_seeded_one():
    # 标题写清「S01 | 01-12」能核对整季，但只有 2 个做种；另一个组的包要人工核对，有 91 个。
    exact = {
        **_item("[7³ACG] 星屑旅团/Hoshikuzu no Ryodan S01 | 01-12 [BDrip 1080p HEVC]", 2),
        "pack_status": "season",
    }
    vague = {
        **_item("[YURASUKA] Hoshikuzu no Ryodan [BDRip 1080p HEVC FLAC]", 91),
        "pack_status": "review",
    }
    assert _ranked(exact, vague) == ["YURASUKA", "7³ACG"]
    # 做种少的只是排到后面，没有被剔除：前面的提交不了时还能试。
    assert len(rules.pick([exact, vague], _season(CARAVAN, 1, 12))) == 2

    # 差距没那么大时，还是标题能核对整季的在前。
    assert _ranked({**exact, "seeders": rules.FEW_SEEDERS}, vague) == ["7³ACG", "YURASUKA"]
    assert _ranked(exact, {**vague, "seeders": rules.WELL_SEEDED - 1}) == ["7³ACG", "YURASUKA"]
    # 做种数不知道的不算做种少。
    assert _ranked({**exact, "seeders": None}, vague) == ["7³ACG", "YURASUKA"]


def test_the_wanted_resolution_comes_before_how_many_seed_it():
    # 设置要 2160p：只有 3 个做种的 2160p 包排在 20 个做种的 1080p 包前面（分辨率优先）。
    # 真的下不动，48 小时后「卡住换下一个」会换成做种更多的 1080p 包。
    uhd = {**_item("[7³ACG] Hoshikuzu no Ryodan S01 | 01-12 [BDrip 2160p HEVC]", 3),
           "pack_status": "season"}
    fhd = {**_item("[YURASUKA] Hoshikuzu no Ryodan S01 [01-12] [BDRip 1080p HEVC]", 20),
           "pack_status": "season"}
    want_uhd = {"release_resolution": "2160p"}
    assert uhd["resolution"] == "2160p" and fhd["resolution"] == "1080p"
    assert _ranked(fhd, uhd, config=want_uhd) == ["7³ACG", "YURASUKA"]
    # 没要求分辨率时照旧：做种少的沉到做种充足的后面。
    assert _ranked(uhd, fhd) == ["YURASUKA", "7³ACG"]
    # 分辨率相同的候选之间，做种少的照旧排到做种充足的后面。
    healthy_uhd = {**_item("[Ironclad] Hoshikuzu no Ryodan [BDRip 2160p HEVC]", 58),
                   "pack_status": "review"}
    assert _ranked(fhd, uhd, healthy_uhd, config=want_uhd) == ["Ironclad", "7³ACG", "YURASUKA"]
    # 做种充足的只有别的分辨率时，不拿它来压 2160p 的包：2160p 之间还是先比标题能不能核对整季。
    vague_uhd = {**_item("[Moozzi2] Hoshikuzu no Ryodan [BDRip 2160p HEVC]", 8),
                 "pack_status": "review"}
    assert _ranked(fhd, vague_uhd, uhd, config=want_uhd) == ["7³ACG", "Moozzi2", "YURASUKA"]


def test_the_named_group_still_comes_first_however_few_seed_it():
    named = {**_item("[VCB-Studio] Hoshikuzu no Ryodan [Ma10p_1080p]", 2), "pack_status": "season"}
    other = {**_item("[YURASUKA] Hoshikuzu no Ryodan [BDRip 1080p]", 91), "pack_status": "season"}
    assert _ranked(other, named, prefer=["VCB-Studio"]) == ["VCB-Studio", "YURASUKA"]
    # 同一档里才比：名单外的组之间，做种少的排到后面。
    few = {**_item("[7³ACG] Hoshikuzu no Ryodan S01 | 01-12 [BDrip 1080p]", 1), "pack_status": "season"}
    assert _ranked(few, other, named, prefer=["VCB-Studio"]) == ["VCB-Studio", "YURASUKA", "7³ACG"]


# ---------------------------------------------------------------------------
# 整条链路（演示模式）
# ---------------------------------------------------------------------------


def _app(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock)
    return app, TestClient(app), clock


def _web_season(client, keys):
    """追更下载一季 WEB 并入库，然后取消订阅（相当于已完结）。"""
    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": keys,
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "rules": {"skip_batches": True},
        },
    )
    assert res.status_code == 200, res.text
    cid = res.json()["collection"]["id"]
    done = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "fin",
            "episode": len(keys),
            "poll": True,
            "run_worker": True,
        },
    )
    assert done.status_code == 200, done.text
    assert done.json()["collection"]["progress"]["published"] == len(keys)
    return cid


def _drain(library, rounds=6):
    for _ in range(rounds):
        library._work_once()


@pytest.mark.parametrize("separate_tracking_root", [False, True])
def test_web_season_is_replaced_by_a_bd_pack_once_tracking_ends(
    tmp_path, monkeypatch, separate_tracking_root
):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    # 演示的追番作品第一季只有 6 集，演示片源的包却一律写 [01-12]：这里按 12 集算，
    # 否则会因为「标题里的集数比这一季多」被拒。
    monkeypatch.setattr(scan, "_season_size", lambda collection, config: 12)
    if separate_tracking_root:
        # 追番目录和剧集库分开：BD 进剧集库的新片单，追番目录里的 WEB 被清掉。
        bangumi = tmp_path / "Bangumi"
        bangumi.mkdir()
        saved = client.put("/api/settings", json={"tracking_root": str(bangumi)})
        assert saved.status_code == 200, saved.text
    keys = [f"S01E{i:02d}" for i in range(1, 7)]
    cid = _web_season(client, keys)
    assert client.get(f"/api/collections/{cid}").json()["source_tier"] == "web"

    # 没开洗版：什么都不做。
    assert scan.run_once() == []
    assert client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["enabled"] is False

    assert client.put("/api/settings", json={"upgrade_web": "any"}).status_code == 200
    # 还在追更的不洗。
    waiting = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert waiting["rule"] is None and "追更" in waiting["text"]
    assert not any(r.get("searched") for r in scan.run_once())

    assert client.delete(f"/api/collections/{cid}/subscription").status_code == 200
    clock.advance(scanner_mod.IDLE_INTERVAL + 1)
    assert client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["rule"] == "web"
    hit = [r for r in scan.run_once() if r.get("submitted")]
    assert len(hit) == 1 and hit[0]["collection_id"] == cid
    assert "BDRip" in hit[0]["title"]
    busy = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert busy["state"] == "submitted" and busy["busy"] is True

    # 下载没入库之前再扫也不会重复下。
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("submitted") for r in scan.run_once(limit=5))

    _drain(library)
    target = hit[0]["target_collection"]
    bd = client.get(f"/api/collections/{target}").json()
    assert bd["source_tier"] == "bd"
    assert bd["progress"]["published"] == len(keys)
    versions = ledger.active_versions(library.folder, target)
    assert {v["tier"] for v in versions.values()} == {"bdrip"}
    for version in versions.values():
        assert Path(version["dest"]).is_file()
    assert (target != cid) is separate_tracking_root
    labels = [e["label"] for e in client.get("/api/activity").json()["items"]]
    assert "洗版命中新版本" in labels
    if separate_tracking_root:
        old = client.get(f"/api/collections/{cid}").json()
        assert all(r.get("replaced") for r in old["report"]["rows"])
        assert not ledger.active_versions(library.folder, cid)
        assert "BD 替换旧版本" in labels
        assert not [p for p in bangumi.rglob("*") if p.suffix in {".mkv", ".mp4"}]
    # 旧的 WEB 文件已经不在媒体库里。
    folder = Path(next(iter(versions.values()))["dest"]).parent
    assert sorted(p.suffix for p in folder.iterdir() if p.suffix in {".mkv", ".mp4"}) == [
        ".mkv"
    ] * len(keys)

    done = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert done["busy"] is False and done["rule"] is None
    assert done["state"] == "done" and done["text"].startswith("已换成")

    # 已经是 BD，之后不再找。
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("searched") for r in scan.run_once(limit=5))


def _with_group_pack(monkeypatch, group, year=None, seeders=7, title=None):
    """演示片源里多放一个指定组的 BD 整季包；``year`` 给了就写进标题。

    ``title``：换一种标题写法，``{group}`` ``{name}`` 会填进去。
    """
    real = demo.search
    pattern = title or "[{group}] {name} S{season:02d} [01-12] [BDRip 1080p HEVC 10bit]"

    def search(collection, source, query, page):
        rows, more = real(collection, source, query, page)
        if rows and page == 0:
            season = collection["targets"][0]["season"]
            name = collection["work"]["title"] + (f" ({year})" if year else "")
            title = pattern.format(group=group, name=name, season=season)
            infohash = hashlib.sha1(title.encode()).hexdigest()
            row = make_item(
                source,
                title,
                "/view/424242" if source == "nyaa" else "/topics/view/424242.html",
                "magnet:?xt=urn:btih:" + infohash + "&dn=" + quote(title),
                infohash,
                30 * 1024**3,
                seeders,
                demo.release_date(collection),
            )
            row["_recipe"], row["_season"] = "full", season
            rows.append(row)
        return rows, more

    monkeypatch.setattr(demo, "search", search)

    # 演示文件都是同一份样片；另一个组的压制字节必然不同，这里也让它不同。
    produce = demo.materialize
    mark = b"\xec" + bytes([0x80 | len(group)]) + group.encode("ascii")

    def materialize(data_dir, row, collection):
        files = produce(data_dir, row, collection)
        if row["title"].startswith(f"[{group}]"):
            for entry in files:
                path = Path(entry["path"])
                if path.suffix == ".mkv" and not path.read_bytes().endswith(mark):
                    path.write_bytes(path.read_bytes() + mark)
                    entry["size"] = path.stat().st_size
        return files

    monkeypatch.setattr(demo, "materialize", materialize)


def _bd_season(client, library):
    """手动下载一季 Orbit 组的 BD 并入库。"""
    keys = [f"S01E{i:02d}" for i in range(1, 13)]
    found = client.post(
        "/api/work-searches",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "sources": ["nyaa"],
            "keys": keys,
        },
    ).json()
    chosen = next(i for i in found["items"] if i["type"] == "bdrip")
    accepted = client.post(
        f"/api/work-searches/{found['id']}/download",
        json={"release_id": chosen["id"], "origin_id": chosen["origins"][0]["id"]},
    )
    assert accepted.status_code == 202, accepted.text
    cid = accepted.json()["collection_id"]
    _drain(library)
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] == 12
    return cid


def test_bd_is_replaced_by_the_named_group_and_then_left_alone(tmp_path, monkeypatch):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    before = ledger.active_versions(library.folder, cid)
    assert {v["release_group"] for v in before.values()} == {"Orbit"}

    saved = client.put(
        "/api/settings", json={"upgrade_bd": True, "upgrade_groups": "vcb-studio"}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["upgrade_groups"] == "VCB-Studio"
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["rule"] == "group" and info["accept"] == ["VCB-Studio"]

    # 演示目录里有一部同名的「星轨档案」（2001 年）。VCB 的包没写年份，分不清是哪一部，
    # 不下；也不会把已有的 Orbit 包再下一遍。
    _with_group_pack(monkeypatch, "VCB-Studio")
    first = scan.run_once()
    assert [r["searched"] for r in first] == [True] and not first[0]["submitted"]
    assert "还没有找到" in client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["text"]

    _with_group_pack(monkeypatch, "VCB-Studio", year=2023)
    # 没到下次检查时间不会重搜；点「立即检查」可以提前。
    assert scan.run_once() == []
    assert client.post(f"/api/collections/{cid}/upgrade/check").status_code == 202
    hit = scan.run_once()
    assert hit[0]["submitted"] and hit[0]["title"].startswith("[VCB-Studio] 星轨档案 (2023)")
    assert hit[0]["target_collection"] == cid
    _drain(library)

    after = ledger.active_versions(library.folder, cid)
    assert set(after) == set(before)
    assert {v["release_group"] for v in after.values()} == {"VCB-Studio"}
    assert {v["transfer_id"] for v in after.values()} == {hit[0]["transfer_id"]}
    for version in after.values():
        assert Path(version["dest"]).is_file()
    final = client.get(f"/api/collections/{cid}").json()
    assert final["progress"]["published"] == 12
    assert final["upgrade_watch"]["rule"] is None
    assert final["upgrade_watch"]["state"] == "done"

    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("searched") for r in scan.run_once(limit=5))


def test_one_collection_can_opt_out_and_overview_counts(tmp_path, monkeypatch):
    app, client, _ = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    _with_group_pack(monkeypatch, "VCB-Studio", year=2023)
    assert client.post("/api/upgrade/scan").status_code == 409
    client.put("/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio"})
    overview = client.get("/api/upgrade").json()
    assert overview["enabled"] and overview["waiting"] == 1 and overview["downloading"] == 0

    off = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": True})
    assert off.status_code == 200 and off.json()["disabled"] is True
    assert scan.run_once() == []
    assert client.get("/api/upgrade").json()["waiting"] == 0

    on = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": False})
    assert on.json()["rule"] == "group"
    assert client.post("/api/upgrade/scan").status_code == 202
    assert scan.run_once()[0]["submitted"]
    assert client.get("/api/upgrade").json()["downloading"] == 1


def _upgrade_to_vcb(client, library, monkeypatch, groups="VCB-Studio"):
    """已有一季 Orbit 的 BD，开「BD 换成指定压制组」，片源里有写了年份的 VCB 包。"""
    cid = _bd_season(client, library)
    _with_group_pack(monkeypatch, "VCB-Studio", year=2023)
    saved = client.put("/api/settings", json={"upgrade_bd": True, "upgrade_groups": groups})
    assert saved.status_code == 200, saved.text
    return cid


def _set_status(library, tid, status, message=""):
    with transfer_db(library.folder, "demo") as conn:
        conn.execute(
            "UPDATE transfers SET status=?, message=? WHERE id=?", (status, message, tid)
        )


def test_a_stuck_upgrade_download_waits_for_the_user_instead_of_doubling(
    tmp_path, monkeypatch
):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch, "VCB-Studio, Moozzi2")
    _with_group_pack(monkeypatch, "Moozzi2", year=2023)
    hit = scan.run_once()[0]
    assert hit["submitted"] and hit["title"].startswith("[VCB-Studio]")
    tid = hit["transfer_id"]

    # 下载器里报错：等人处理，不会因此再下一个 Moozzi2 的整季包。
    _set_status(library, tid, "blocked", "请检查下载器中的任务状态")
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("submitted") for r in scan.run_once(limit=5))
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["busy"] and info["attention"] and "需要你处理" in info["text"]
    assert client.get("/api/upgrade").json()["attention"] == 1

    # 文件清单对不上整季、停下来等人核对：同样等着，而且不占洗版下载的名额。
    _set_status(library, tid, "paused_remote", "已在下载器暂停")
    with transfer_db(library.folder, "demo") as conn:
        conn.execute("INSERT INTO season_metadata_holds VALUES(?)", (tid,))
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["attention"] and "核对文件" in info["text"]
    overview = client.get("/api/upgrade").json()
    assert (overview["downloading"], overview["attention"]) == (0, 1)
    assert scan._active_count(scan.config()) == 0
    assert not any(r.get("submitted") for r in scan.run_once(limit=5))


def test_a_removed_upgrade_download_is_settled_and_its_pack_not_picked_again(
    tmp_path, monkeypatch
):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch)
    hit = scan.run_once()[0]
    assert hit["submitted"]

    # 用户在片单里把下错的包移除了：不再算「洗版下载进行中」。
    gone = client.delete(
        f"/api/collections/{hit['target_collection']}/transfers/{hit['transfer_id']}"
    )
    assert gone.status_code == 200, gone.text
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert not info["busy"] and "已经移除" in info["text"]
    assert client.get("/api/upgrade").json()["downloading"] == 0

    # 下次检查照样搜，但不会再挑这个包。
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    again = scan.run_once(limit=5)
    assert [r["searched"] for r in again] == [True]
    assert not any(r.get("submitted") for r in again)


def test_a_partly_installed_upgrade_is_left_for_the_user(tmp_path, monkeypatch):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch)
    hit = scan.run_once()[0]
    assert hit["submitted"]
    _drain(library)

    # 假设第 12 集没能入库：新包只换上了 11 集。
    real = scanner_mod.active_versions

    def missing_last(root, owner):
        found = real(root, owner)
        found.pop("S01E12", None)
        return found

    monkeypatch.setattr(scanner_mod, "active_versions", missing_last)
    _set_status(library, hit["transfer_id"], "ready")
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["busy"] and "11/12" in info["text"]

    # 任务结束了还差一集：不再自动下整季包，等人处理后点「立即检查」。
    _set_status(library, hit["transfer_id"], "retired")
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("searched") for r in scan.run_once(limit=5))
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["state"] == "partial" and info["attention"] and "11/12" in info["text"]
    assert scan._watch(cid)["state"] == "partial"
    assert client.post(f"/api/collections/{cid}/upgrade/check").status_code == 202
    assert scan._watch(cid)["state"] == "queued"


def test_opting_out_during_the_search_cancels_the_download(tmp_path, monkeypatch):
    app, client, _ = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch)
    real = scan._search

    def search_then_opt_out(context, config):
        found = real(context, config)
        off = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": True})
        assert off.status_code == 200
        return found

    monkeypatch.setattr(scan, "_search", search_then_opt_out)
    result = scan.check(cid)
    assert result["searched"] and not result["submitted"]
    titles = [t["title"] for t in service.list_transfers(library.folder, scan.config(), cid)]
    assert not [t for t in titles if t.startswith("[VCB-Studio]")]
    watch = scan._watch(cid)
    assert watch["disabled"] and watch["message"] == "自动洗版已关闭"


def test_the_download_limit_is_explained_and_the_thread_is_in_health(tmp_path, monkeypatch):
    app, client, _ = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    assert client.get("/api/health").json()["upgrade_scanner"] == "disabled"
    cid = _upgrade_to_vcb(client, library, monkeypatch)
    monkeypatch.setattr(scanner_mod, "MAX_ACTIVE", 0)
    result = scan.run_once()
    assert result[0]["searched"] is False and "排队" in result[0]["reason"]
    assert "排队" in client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["text"]


def test_the_scanner_searches_and_downloads_with_the_parts_of_a_merged_season(
    tmp_path, monkeypatch
):
    # 元数据站：前 6 集 2024 年播，两年后的 4 集记成同一季的 E07–E10。
    from backend import release_seasons
    from backend.catalog import fixtures

    def weekly(first, count, start):
        day = date.fromisoformat(start)
        return [
            {
                "key": f"S01E{first + i:02d}",
                "season": 1,
                "episode": first + i,
                "date": (day + timedelta(weeks=i)).isoformat(),
                "provider_episode_id": f"S01E{first + i:02d}",
                "title": f"S01E{first + i:02d}",
            }
            for i in range(count)
        ]

    episodes = weekly(1, 6, "2024-01-05") + weekly(7, 4, "2026-01-09")
    monkeypatch.setattr(fixtures, "targets", lambda work, order="aired": episodes)
    release_seasons._failed.clear()
    app, client, _ = _app(tmp_path)
    scan = app.state.upgrade_scanner
    made = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [e["key"] for e in episodes],
        },
    )
    assert made.status_code == 200, made.text
    # 只有后一段的片单（比如追番建的）：接口只让选整季，这里直接建。
    whole = made.json()
    later_only = [t for t in whole["targets"] if t["episode"] >= 7]
    cid = app.state.library.create(whole["work"], "aired", later_only, whole["policy"])["id"]
    saved = client.put("/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio"})
    assert saved.status_code == 200, saved.text

    want = {"rule": "group", "accept": ["VCB-Studio"], "prefer": ["VCB-Studio"]}
    monkeypatch.setattr(
        scan,
        "assess",
        lambda collection, config=None, watch=None: {
            "want": want,
            "reason": "",
            "settled": None,
            "known": set(),
        },
    )
    monkeypatch.setattr(scan, "_has_namesake", lambda work, config: False)
    published = "2026-06-01T00:00:00+00:00"
    found = [
        _item("[7³ACG] 星轨档案 S01 | 07-10 [简繁字幕] BDrip 1080p x265", 20, published=published),
        _item("[VCB-Studio] 星轨档案 S2 [Ma10p_1080p]", 3, published=published),
    ]
    searched, submitted = [], []

    def search(context, config):
        searched.append(context)
        return found, False

    def submit(collection, selection, context, item, config):
        submitted.append((item, context))
        return {"id": cid}, {"id": "upgrade-transfer"}

    monkeypatch.setattr(scan, "_search", search)
    monkeypatch.setattr(scan, "_submit", submit)

    result = scan.check(cid)
    later = [{"season": 1, "index": 2, "first": 7, "last": 10, "label": 2}]
    # 搜索按「S2」「第二季」多搜一遍，下载后按这一段对集：都要拿到切好的几段。
    assert searched[0]["parts"] == later
    assert result["submitted"] and result["title"] == "[VCB-Studio] 星轨档案 S2 [Ma10p_1080p]"
    assert submitted[0][1]["parts"] == later


# ---------------------------------------------------------------------------
# 卡住的洗版下载换下一个
# ---------------------------------------------------------------------------

HOUR = 3600
GIB = 1024**3


class _Remote:
    """qB 里的一个任务：测试里手动推进它的进度和活动时长。"""

    def __init__(self, size=20 * GIB):
        self.size, self.done, self.active, self.state = size, 2 * GIB, 0, "stalledDL"
        self.reads = []

    def run(self, hours, gained=0):
        self.active += int(hours * HOUR)
        self.done += gained

    def read(self, config, row):
        self.reads.append(row["id"])
        return {
            "hash": load_hashes(row)[0],
            "state": self.state,
            "progress": self.done / self.size,
            "size": self.size,
            "amount_left": self.size - self.done,
            "time_active": self.active,
        }


def load_hashes(row):
    from backend.transfers.store import load

    return load(row["hashes"])


def _stuck_upgrade(tmp_path, monkeypatch, better=60):
    """Orbit 的 BD 换成 VCB：洗版提交了 VCB 的包，下载器里它在下；Moozzi2 的包有 ``better`` 个做种。"""
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch, "VCB-Studio, Moozzi2")
    _with_group_pack(monkeypatch, "Moozzi2", year=2023, seeders=better)
    hit = scan.run_once()[0]
    assert hit["submitted"] and hit["title"].startswith("[VCB-Studio]")
    _set_status(library, hit["transfer_id"], "downloading", "正在下载")
    remote = _Remote()
    monkeypatch.setattr(scan, "_torrent", remote.read)
    return app, client, clock, cid, hit, remote


def _titles(library, scan, cid):
    return [t["title"] for t in service.list_transfers(library.folder, scan.config(), cid)]


def test_a_stuck_upgrade_download_is_swapped_for_the_next_pack(tmp_path, monkeypatch):
    app, client, clock, cid, hit, remote = _stuck_upgrade(tmp_path, monkeypatch)
    library, scan = app.state.library, app.state.upgrade_scanner
    tid = hit["transfer_id"]

    # 第一次看：记下进度，从现在起计时。
    assert not scan.check(cid).get("submitted")
    assert scan._watch(cid)["progress_mark"]["completed"] == 2 * GIB
    # 在 qB 里排队等别的任务：不算它下不动。（qB 本来就不给排队的任务计活动时长，
    # 这里故意让时长涨上去，看排队时也不会换；之后再退回去。）
    remote.state = "queuedDL"
    remote.run(100)
    assert not scan.check(cid).get("searched")
    remote.state = "stalledDL"
    remote.active -= 100 * HOUR
    # 两天里涨了 5 GiB：照这个速度五天多就能下完，不换，从现在起重新计时。
    remote.run(48, gained=5 * GIB)
    assert not scan.check(cid).get("submitted")
    assert scan._watch(cid)["progress_mark"]["completed"] == 7 * GIB
    # 之后 47 小时一点没涨：还不到 48 小时，不换。
    remote.run(47)
    assert not scan.check(cid).get("submitted")
    assert tid in [t["id"] for t in service.list_transfers(library.folder, scan.config(), cid)]
    # 又涨了一点点（按这个速度要大半年）：到 48 小时就换。
    remote.run(2, gained=100 * 1024**2)
    result = scan.check(cid)
    assert result["submitted"] and result["replaced"] == tid
    assert result["title"].startswith("[Moozzi2]")

    # 卡住的下载删掉了，同一张片单换上了 Moozzi2 的包；VCB 的包记在试过的里，不会再挑。
    titles = _titles(library, scan, cid)
    assert not [t for t in titles if t.startswith("[VCB-Studio]")]
    assert [t for t in titles if t.startswith("[Moozzi2]")]
    watch = scan._watch(cid)
    assert watch["state"] == "submitted" and watch["transfer_id"] == result["transfer_id"]
    assert len(watch["tried"]) == 2

    # 片单上看得到为什么换：状态说明和片单记录里都有。
    _set_status(library, result["transfer_id"], "downloading", "正在下载")
    info = client.get(f"/api/collections/{cid}").json()
    assert info["upgrade_watch"]["busy"]
    assert "换掉了下不动的 [VCB-Studio]" in info["upgrade_watch"]["text"]
    entry = next(e for e in info["history"] if e["action"] == "upgrade_stalled")
    assert entry["label"] == "洗版换掉卡住的下载"
    assert "[VCB-Studio]" in entry["detail"] and "49 小时只从 35.0% 到 35.5%" in entry["detail"]
    assert "换成 [Moozzi2]" in entry["detail"]
    labels = [e["label"] for e in client.get("/api/activity").json()["items"]]
    assert "洗版换掉卡住的下载" in labels

    # 新的包从头计时，不会因为上一个卡住就马上又换。
    remote.__init__()
    assert not scan.check(cid).get("submitted")
    assert scan._watch(cid)["progress_mark"]["transfer"] == result["transfer_id"]


def test_a_stuck_download_is_kept_when_nothing_better_seeds_it(tmp_path, monkeypatch):
    # Moozzi2 的包和卡住的 VCB 包一样只有 7 个做种：换过去多半也一样，接着下这个。
    app, client, clock, cid, hit, remote = _stuck_upgrade(tmp_path, monkeypatch, better=7)
    library, scan = app.state.library, app.state.upgrade_scanner
    scan.check(cid)
    remote.run(49)
    result = scan.check(cid)
    assert result["searched"] and not result.get("submitted")
    assert hit["transfer_id"] in [
        t["id"] for t in service.list_transfers(library.folder, scan.config(), cid)
    ]
    watch = scan._watch(cid)
    assert watch["state"] == "submitted" and watch["transfer_id"] == hit["transfer_id"]
    text = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["text"]
    assert "没有找到做种更多的发行包" in text
    # 重新计时：下一个小时不会又去搜一遍。
    remote.run(1)
    assert not scan.check(cid).get("searched")


def test_stuck_downloads_are_kept_when_the_setting_is_off(tmp_path, monkeypatch):
    app, client, clock, cid, hit, remote = _stuck_upgrade(tmp_path, monkeypatch)
    scan = app.state.upgrade_scanner
    assert client.put("/api/settings", json={"upgrade_stall_hours": "0"}).status_code == 200
    scan.check(cid)
    remote.run(500)
    assert not scan.check(cid).get("submitted")
    assert remote.reads == []
    bad = client.put("/api/settings", json={"upgrade_stall_hours": "5"})
    assert bad.status_code == 422


def test_a_download_started_by_hand_is_never_swapped(tmp_path, monkeypatch):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _upgrade_to_vcb(client, library, monkeypatch, "VCB-Studio, Moozzi2")
    _with_group_pack(monkeypatch, "Moozzi2", year=2023, seeders=60)
    # 用户自己搜到 VCB 的包、手动开始下载。
    found = client.post(
        "/api/work-searches",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "sources": ["nyaa"],
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        },
    ).json()
    vcb = next(i for i in found["items"] if i["title"].startswith("[VCB-Studio]"))
    started = client.post(
        f"/api/work-searches/{found['id']}/download",
        json={"release_id": vcb["id"], "origin_id": vcb["origins"][0]["id"]},
    )
    assert started.status_code == 202, started.text
    assert started.json()["collection_id"] == cid
    mine = next(
        t for t in service.list_transfers(library.folder, scan.config(), cid)
        if t["title"].startswith("[VCB-Studio]")
    )
    _set_status(library, mine["id"], "downloading", "正在下载")
    remote = _Remote()
    monkeypatch.setattr(scan, "_torrent", remote.read)

    for _ in range(4):
        remote.run(49)
        clock.advance(scanner_mod.IDLE_INTERVAL + 1)
        assert not any(r.get("submitted") for r in scan.run_once(limit=5))
    # 洗版没有碰它：不读它在 qB 里的进度，不删，也不另下一个包。
    assert remote.reads == []
    titles = _titles(library, scan, cid)
    assert [t for t in titles if t.startswith("[VCB-Studio]")]
    assert not [t for t in titles if t.startswith("[Moozzi2]")]
    info = client.get(f"/api/collections/{cid}").json()
    assert "已有下载任务" in info["upgrade_watch"]["text"]
    assert not [e for e in info["history"] if e["action"] == "upgrade_stalled"]


def test_a_stuck_upgrade_is_kept_while_a_hand_started_download_runs(tmp_path, monkeypatch):
    # 洗版的下载卡住时，用户又手动开始了一个下载：两个都不动，等人处理。
    app, client, clock, cid, hit, remote = _stuck_upgrade(tmp_path, monkeypatch)
    library, scan = app.state.library, app.state.upgrade_scanner
    found = client.post(
        "/api/work-searches",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "sources": ["nyaa"],
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        },
    ).json()
    moozzi = next(i for i in found["items"] if i["title"].startswith("[Moozzi2]"))
    started = client.post(
        f"/api/work-searches/{found['id']}/download",
        json={"release_id": moozzi["id"], "origin_id": moozzi["origins"][0]["id"]},
    )
    assert started.status_code == 202, started.text
    before = sorted(_titles(library, scan, cid))
    scan.check(cid)
    remote.run(49)
    result = scan.check(cid)
    assert not result.get("submitted") and not result.get("searched")
    assert sorted(_titles(library, scan, cid)) == before
    assert remote.reads == [hit["transfer_id"]] * 2
    text = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["text"]
    assert "现在换不了" in text



def test_only_torrents_this_library_added_are_read_from_qbittorrent(monkeypatch):
    # 真实模式下读 qB：同一个种子要带着这个下载的标签（星轨添加的）才认。
    config = {"mode": "live", "qb_url": "http://qb.local:8080"}
    row = {"client": service.client_key(config), "hashes": '["aa11"]', "tag": "hoshi-t1"}
    torrents = [{"hash": "aa11", "tags": "", "state": "stalledDL", "progress": 0.1}]

    class FakeQB:
        def __init__(self, cfg):
            assert cfg is config

        def torrents(self):
            return torrents

        def files(self, ident):
            assert ident == "aa11"
            return [
                {"name": "Pack\\[01].mkv", "priority": 1},
                {"name": "Pack/SPs/[Menu].mkv", "priority": 0},
                {"name": "Pack/[02].mkv"},
            ]

    monkeypatch.setattr(scanner_mod, "QBittorrent", FakeQB)
    scan = scanner_mod.UpgradeScanner.__new__(scanner_mod.UpgradeScanner)
    assert scan._torrent(config, row) is None
    torrents[0]["tags"] = "anime, hoshi-t1"
    assert scan._torrent(config, row) is torrents[0]
    # 换过下载器、或者是演示模式：不去读。
    assert scan._torrent({**config, "qb_url": "http://other:8080"}, row) is None
    assert scan._torrent({**config, "mode": "demo"}, row) is None
    # 核对文件清单时只看会下载的文件（qB 里优先级 0 的不算）。
    assert scan._files(config, torrents[0]) == ["Pack/[01].mkv", "Pack/[02].mkv"]

    # 进度和轮询记下的同一套读法：已完成字节按剩余量算。
    found = {"hash": "aa11", "state": "metaDL", "progress": 0, "size": -1, "amount_left": 0}
    assert service.remote_progress(found)[0] == "metadata"
    found = {"hash": "aa11", "state": "stalledDL", "progress": 0.25, "size": 400, "amount_left": 300}
    assert service.remote_progress(found) == ("downloading", 100, 400)


# ---------------------------------------------------------------------------
# 标题说不清的整季包：按种子的文件清单核对
# ---------------------------------------------------------------------------

# 两部真实作品。TMDB 都把隔了一年的第二季并成第 1 季的 E13–E24，片单只选了这一段。
DANDADAN = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "240411",
    "title": "胆大党",
    "original_title": "ダンダダン",
    "english_title": "Dan Da Dan",
    "aliases": ["超自然武装当哒当", "DanDaDan", "Dandadan"],
    "year": 2024,
}
SEVENTH_PRINCE = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "213830",
    "title": "转生为第七王子，随心所欲的魔法学习之路",
    "original_title": "転生したら第七王子だったので、気ままに魔術を極めます",
    "english_title": "I Was Reincarnated as the 7th Prince so I Can Take My Time Perfecting My Magical Ability",
    "aliases": ["转生为第七王子", "Tensei shitara Dainana Ouji Datta node, Kimama ni Majutsu wo Kiwamemasu"],
    "romanized_titles": ["Tensei shitara Dainana Ouji"],
    "year": 2024,
}
SECOND_HALF = {"season": 1, "index": 2, "first": 13, "last": 24, "label": 2}
# nyaa 上 VCB 的两个整季包（2026 年 12 月的标题和发布时间）。
DANDADAN_VCB = (
    "[喵萌奶茶屋&VCB-Studio] 超自然武装当哒当 / 胆大党 / Dandadan / ダンダダン "
    "10-bit 1080p HEVC BDRip [S1-S2 Fin]"
)
SEVENTH_PRINCE_VCB = (
    "[VCB-Studio] 转生为第七王子，随心所欲的魔法学习之路 / Tensei shitara Dainana Ouji Datta node, "
    "Kimama ni Majutsu wo Kiwamemasu / 転生したら第七王子だったので、気ままに魔術を極めます "
    "10-bit 1080p HEVC BDRip [Fin]"
)


def _second_half(work, first_aired):
    day = date.fromisoformat(first_aired)
    days = {ep: (day + timedelta(weeks=ep - 13)).isoformat() for ep in range(13, 25)}
    return {**_aired(work, days), "parts": [SECOND_HALF]}


def _vcb_files(root, folders, extras=()):
    """VCB 整季包的文件清单（照 nyaa 上列的写法）：``folders`` 是 ``{目录: (正片文件名, 集号)}``。"""
    files = []
    for folder, (name, episodes) in folders.items():
        for ep in episodes:
            stem = f"{root}/{folder}/{name.format(ep)}"
            files += [stem + ".mkv", stem + ".JPSC.ass"]
    return files + [f"{root}/{path}" for path in extras]


DANDADAN_FILES = _vcb_files(
    "[VCB-Studio] Dandadan",
    {
        "[Nekomoe kissaten&VCB-Studio] Dandadan [Ma10p_1080p]": (
            "[Nekomoe kissaten&VCB-Studio] Dandadan [{:02d}][Ma10p_1080p][x265_flac]",
            range(1, 13),
        ),
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Ma10p_1080p]": (
            "[Nekomoe kissaten&VCB-Studio] Dandadan [{:02d}][Ma10p_1080p][x265_flac_aac]",
            range(13, 25),
        ),
    },
    [
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Ma10p_1080p]/SPs/"
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Menu01][Ma10p_1080p][x265_flac].mkv",
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Ma10p_1080p]/SPs/"
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [NCED][Ma10p_1080p][x265_flac].mkv",
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Ma10p_1080p]/SPs/"
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [PV01][Ma10p_1080p][x265_flac].mkv",
        "[Nekomoe kissaten&VCB-Studio] Dandadan S2 [Ma10p_1080p]/CDs/"
        "[250702] ｢革命道中｣／アイナ・ジ・エンド [24bit_48kHz] (flac)/01. 革命道中.flac",
    ],
)
SEVENTH_PRINCE_FILES = _vcb_files(
    "[VCB-Studio] Tensei shitara Dainana Ouji Datta node, Kimama ni Majutsu wo Kiwamemasu [Ma10p_1080p]",
    {".": ("[VCB-Studio] Tensei shitara Dainana Ouji [{:02d}][Ma10p_1080p][x265_flac]", range(1, 13))},
    [
        "SPs/[VCB-Studio] Tensei shitara Dainana Ouji [Menu01][Ma10p_1080p][x265_flac].mkv",
        "SPs/[VCB-Studio] Tensei shitara Dainana Ouji [AnimeJapan 2024 Stage Greeting][Ma10p_1080p][x265_aac].mkv",
    ],
)


def test_a_vcb_pack_of_both_seasons_is_checked_by_its_files():
    # 胆大党：VCB 的包是第 1、2 季合集，标题只写了 [S1-S2 Fin]。光看标题分不清，
    # 但不再拒掉：挑出来、标着要按文件核对；文件清单里 13–24 集都在，就是要的包。
    scope = _second_half(DANDADAN, "2025-07-04")
    vcb = _item(DANDADAN_VCB, seeders=63, published="2026-06-27T04:12:07+00:00")
    doubt = "标题里的季或集数需要人工核对"
    assert rules.reject_reason(vcb, scope, season_size=24) == doubt
    assert rules.reject_reason(vcb, scope, season_size=24, files=True) is None
    assert rules.file_check(vcb, scope, season_size=24) == doubt
    numbered = _item(
        "[桜都字幕组&7³ACG] 胆大党/ダンダダン/Dan Da Dan S01 | 01-24 [简繁字幕] BDrip 1080p AV1 OPUS 2.0",
        seeders=1,
        published="2026-01-18T19:53:00+08:00",
    )
    best = rules.pick([numbered, vcb], scope, prefer=["VCB-Studio"], season_size=24, files=True)
    assert [i["title"] for i in best] == [DANDADAN_VCB, numbered["title"]]
    assert best[0]["verify_files"] == doubt and not best[1].get("verify_files")
    # 不按文件核对时（手动搜索的老规矩）照旧不要。
    assert [i["title"] for i in rules.pick([numbered, vcb], scope, season_size=24)] == [
        numbered["title"]
    ]
    assert rules.files_cover(DANDADAN_FILES, scope, release=DANDADAN_VCB)
    # 只有第一季的文件：对不上。
    first_season = [f for f in DANDADAN_FILES if " S2 [" not in f]
    assert not rules.files_cover(first_season, scope, release=DANDADAN_VCB)


def test_a_vcb_pack_without_episode_numbers_is_still_checked_but_this_one_is_too_old():
    # 第七王子：VCB 的包标题里没写集数。片单分两段时这种包也按文件核对，不再光看标题就拒；
    # 但这个包 2025 年 2 月就发布了，那时第二段还没播：照旧拒掉。
    scope = _second_half(SEVENTH_PRINCE, "2025-07-10")
    vcb = _item(SEVENTH_PRINCE_VCB, seeders=11, published="2025-02-18T12:03:00+08:00")
    early = "发布时片单里最后一集还没播出"
    assert rules.reject_reason(vcb, scope, season_size=24, files=True) == early
    assert rules.pick([vcb], scope, prefer=["VCB-Studio"], season_size=24, files=True) == []
    # 同样的标题、发布在第二段播完之后：挑出来按文件核对。
    later = _item(SEVENTH_PRINCE_VCB, seeders=11, published="2026-03-01T00:00:00+00:00")
    assert rules.reject_reason(later, scope, season_size=24, files=True) is None
    assert rules.file_check(later, scope, season_size=24) == "标题没写集数，分不清是不是这一段"
    # 它的文件只有 1–12 集：核对时对不上，会被换掉。
    assert not rules.files_cover(SEVENTH_PRINCE_FILES, scope, release=SEVENTH_PRINCE_VCB)


def test_titles_that_name_only_another_season_are_still_rejected_when_files_are_checked():
    scope = _second_half(DANDADAN, "2025-07-04")
    published = "2026-06-27T00:00:00+00:00"
    for title, reason in (
        ("[Group] Dandadan S3 [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Dandadan S2 [01-06][BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Some Other Show S01 [01-24][BDRip 1080p]", "标题和作品名对不上"),
    ):
        item = _item(title, published=published)
        assert rules.reject_reason(item, scope, season_size=24, files=True) == reason, title
    dead = _item(DANDADAN_VCB, seeders=0, published=published)
    assert rules.reject_reason(dead, scope, season_size=24, files=True) is not None


# 演示作品星轨档案：一季 12 集。VCB 的包标题写着 [S1-S2 Fin]，要按文件清单核对。
ORBIT_BOTH = "[{group}] {name} 10-bit 1080p HEVC BDRip [S1-S2 Fin]"


def _orbit_files(episodes):
    return _vcb_files(
        "[VCB-Studio] Hoshi Kiroku",
        {
            "[VCB-Studio] Hoshi Kiroku [Ma10p_1080p]": (
                "[VCB-Studio] Hoshi Kiroku [{:02d}][Ma10p_1080p][x265_flac]",
                episodes,
            )
        },
        ["[VCB-Studio] Hoshi Kiroku [Ma10p_1080p]/SPs/[VCB-Studio] Hoshi Kiroku [Menu01][Ma10p_1080p][x265_flac].mkv"],
    )


def _unverified_upgrade(tmp_path, monkeypatch, files, fallback=True):
    """Orbit 的 BD 换成 VCB：片源里 VCB 的包标题说不清，只有磁力；Moozzi2 的包写得清楚。

    洗版先提交 VCB 的包，下载器拿到种子信息后停下等核对；``files`` 是它的文件清单。
    """
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    _with_group_pack(monkeypatch, "VCB-Studio", year=2023, seeders=60, title=ORBIT_BOTH)
    if fallback:
        _with_group_pack(monkeypatch, "Moozzi2", year=2023, seeders=30)
    saved = client.put(
        "/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio, Moozzi2"}
    )
    assert saved.status_code == 200, saved.text
    hit = scan.run_once()[0]
    assert hit["submitted"] and hit["title"].startswith("[VCB-Studio]") and "S1-S2" in hit["title"]
    assert scan._watch(cid)["progress_mark"] == {"transfer": hit["transfer_id"], "verify": True}
    tid = hit["transfer_id"]
    # 只有磁力：下载器先拿种子信息，拿到前后都停着等核对。
    _set_status(library, tid, "metadata", "等待种子信息")
    with transfer_db(library.folder, "demo") as conn:
        conn.execute("INSERT INTO season_metadata_holds VALUES(?)", (tid,))
    remote = _Remote()
    remote.state = "metaDL"
    listed = []
    monkeypatch.setattr(scan, "_torrent", remote.read)
    monkeypatch.setattr(scan, "_files", lambda config, found: list(listed))
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert "等种子信息" in info["text"] and not info["attention"]
    # 种子信息还没到：没有文件清单，什么都不做。
    assert not scan.check(cid).get("searched")
    assert scan._watch(cid)["progress_mark"]["verify"] is True
    # 种子信息到了：下载器停着等核对，状态说明是扫描器自己在核对，不用人管。
    _set_status(library, tid, "paused_remote", "已在下载器暂停")
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert "核对种子的文件清单" in info["text"] and not info["attention"]
    listed[:] = files
    return app, client, clock, cid, hit, remote


def test_an_unclear_pack_the_scanner_cannot_check_waits_for_the_user(tmp_path, monkeypatch):
    # 换了下载器（或者转到 115、和别的片单共用）：扫描器读不到它的文件清单，
    # 状态不能说在核对，照旧停着等人核对。
    app, client, clock, cid, hit, remote = _unverified_upgrade(
        tmp_path, monkeypatch, _orbit_files(range(1, 7))
    )
    library, scan = app.state.library, app.state.upgrade_scanner
    tid = hit["transfer_id"]
    with transfer_db(library.folder, "demo") as conn:
        conn.execute("UPDATE transfers SET client='elsewhere' WHERE id=?", (tid,))
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["attention"] and "需要你核对文件" in info["text"]
    remote.reads.clear()
    result = scan.check(cid)
    assert not result.get("searched") and not result.get("submitted")
    assert tid in [t["id"] for t in service.list_transfers(library.folder, scan.config(), cid)]
    assert remote.reads == []


def _confirmed(library, tid):
    with transfer_db(library.folder, "demo") as conn:
        row = conn.execute(
            "SELECT confirmed FROM season_pack_links WHERE transfer_id=?", (tid,)
        ).fetchone()
    return bool(row and row[0])


def test_an_unclear_pack_whose_files_cover_the_season_is_confirmed_and_kept(
    tmp_path, monkeypatch
):
    app, client, clock, cid, hit, remote = _unverified_upgrade(
        tmp_path, monkeypatch, _orbit_files(range(1, 13))
    )
    library, scan = app.state.library, app.state.upgrade_scanner
    tid = hit["transfer_id"]
    assert not _confirmed(library, tid)
    # 下载器已经有了文件清单，片单这边还记着在等种子信息；这期间也在计卡没卡住。
    _set_status(library, tid, "metadata", "等待种子信息")
    remote.run(49, gained=10 * GIB)
    result = scan.check(cid)
    assert not result.get("searched") and not result.get("submitted")
    # 12 集都在：替人确认整季，下载器接着下；不再核对第二遍。
    assert _confirmed(library, tid)
    watch = scan._watch(cid)
    assert watch["state"] == "submitted" and watch["transfer_id"] == tid
    assert "verify" not in watch["progress_mark"]
    assert tid in [t["id"] for t in service.list_transfers(library.folder, scan.config(), cid)]


def test_an_unclear_pack_whose_files_miss_episodes_is_swapped_for_the_next_one(
    tmp_path, monkeypatch
):
    app, client, clock, cid, hit, _ = _unverified_upgrade(
        tmp_path, monkeypatch, _orbit_files(range(1, 7))
    )
    library, scan = app.state.library, app.state.upgrade_scanner
    tid = hit["transfer_id"]
    result = scan.check(cid)
    assert result["submitted"] and result["replaced"] == tid
    assert result["title"].startswith("[Moozzi2]")
    titles = _titles(library, scan, cid)
    assert not [t for t in titles if t.startswith("[VCB-Studio]")]
    assert [t for t in titles if t.startswith("[Moozzi2]")]
    watch = scan._watch(cid)
    assert watch["transfer_id"] == result["transfer_id"] and hit["transfer_id"] not in (
        watch["transfer_id"],
    )
    assert len(watch["tried"]) == 2
    # Moozzi2 的标题写得清楚，不用再核对。
    assert "verify" not in watch["progress_mark"]

    _set_status(library, result["transfer_id"], "downloading", "正在下载")
    info = client.get(f"/api/collections/{cid}").json()
    assert "换掉了文件清单对不上的 [VCB-Studio]" in info["upgrade_watch"]["text"]
    entry = next(e for e in info["history"] if e["action"] == "upgrade_mismatch")
    assert entry["label"] == "洗版换掉对不上的发行包"
    assert "文件清单只对得上片单 6/12 集" in entry["detail"]
    assert "换成 [Moozzi2]" in entry["detail"]


def test_an_unclear_pack_whose_files_miss_episodes_is_dropped_when_nothing_else_fits(
    tmp_path, monkeypatch
):
    app, client, clock, cid, hit, _ = _unverified_upgrade(
        tmp_path, monkeypatch, _orbit_files(range(1, 7)), fallback=False
    )
    library, scan = app.state.library, app.state.upgrade_scanner
    result = scan.check(cid)
    assert result["searched"] and not result.get("submitted")
    # 对不上的包留着没用：删掉，记在试过的里，下次不再挑它。
    assert not [t for t in _titles(library, scan, cid) if t.startswith("[VCB-Studio]")]
    watch = scan._watch(cid)
    assert watch["state"] == "idle" and watch["transfer_id"] is None
    assert "已删除" in watch["message"] and "还没有找到其他合适的发行包" in watch["message"]
    assert len(watch["tried"]) == 1
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("submitted") for r in scan.run_once(limit=5))
    history = client.get(f"/api/collections/{cid}").json()["history"]
    assert any(e["action"] == "upgrade_mismatch" for e in history)


@pytest.mark.parametrize("episodes", [range(1, 13), range(1, 7)])
def test_an_unclear_pack_with_a_torrent_file_is_checked_before_it_is_submitted(
    tmp_path, monkeypatch, episodes
):
    # 有种子文件的来源（nyaa 的 .torrent）：提交之前就看得到文件清单。对得上就替人确认
    # 整季再提交，下载器不用停下等核对；对不上就不提交，换下一个。
    import dataclasses

    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    _with_group_pack(monkeypatch, "VCB-Studio", year=2023, seeders=60, title=ORBIT_BOTH)
    _with_group_pack(monkeypatch, "Moozzi2", year=2023, seeders=30)
    saved = client.put(
        "/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio, Moozzi2"}
    )
    assert saved.status_code == 200, saved.text
    videos = tuple(f for f in _orbit_files(episodes) if f.endswith(".mkv"))
    real_prepare, real_submit = service.prepare, service.submit
    sent = []

    def prepare(root, config, collection, body):
        p, *rest = real_prepare(root, config, collection, body)
        if "S1-S2" in rest[2]:
            p = dataclasses.replace(p, raw=b"d4:infoe", video_paths=videos)
        return (p, *rest)

    def submit(root, config, c, body, search_scope=None, prepared=None, **kw):
        sent.append((prepared[3], body["confirm_season_pack"]))
        # 演示下载器只认磁力：交给它之前把假的种子文件去掉。
        prepared = (dataclasses.replace(prepared[0], raw=b""), *prepared[1:])
        return real_submit(root, config, c, body, search_scope, prepared, **kw)

    monkeypatch.setattr(service, "prepare", prepare)
    monkeypatch.setattr(service, "submit", submit)

    hit = scan.run_once()[0]
    watch = scan._watch(cid)
    assert "verify" not in watch["progress_mark"]
    if len(episodes) == 12:
        assert hit["submitted"] and "S1-S2" in hit["title"]
        assert sent == [(hit["title"], True)]
        assert len(watch["tried"]) == 1
    else:
        assert hit["submitted"] and hit["title"].startswith("[Moozzi2]")
        assert sent == [(hit["title"], False)]
        assert len(watch["tried"]) == 2
