"""追番集数识别、过滤、偏移与提交规则。"""


import pytest

from backend.bd_structure import episode_evidence
from backend.tracking import rules
from backend.tracking import service as tracking_service
from backend.transfers.season_pack import require_single_episode
from backend.transfers.torrents import TransferError


@pytest.mark.parametrize(
    "title,exp_ep,exp_rev,exp_decimal",
    [
        ("[桜都字幕组] 潮汐电台 / Shiosai Radio [04v3][1080p][简体内嵌].mp4", 4, 3, False),
        ("[千夏字幕组][潮汐电台][第11话v2][1080p_HEVC][简繁内封].mkv", 11, 2, False),
        ("[VCB-Studio] Show [SP01][Recap][Ma10p_1080p].mkv", 1, 1, False),
        # Pure decimal episodes & unnumbered recaps MUST be flagged as DECIMAL_OR_RECAP.
        ("[喵萌奶茶屋] 潮汐电台 [12.5][1080p][简中内嵌].mp4", None, 1, True),
        ("[ANi] 潮汐电台 S01E07.5 [1080p WEB-DL].mp4", None, 1, True),
        ("[桜都字幕组] 潮汐电台 第12.5话 [1080p].mp4", None, 1, True),
        ("[SubsPlease] Shiosai Radio - Recap (1080p).mkv", None, 1, True),
    ],
)
def test_episode_parser_web_fansub_revision_decimal_and_recap(title, exp_ep, exp_rev, exp_decimal):
    ev = episode_evidence(title)
    assert ev.is_decimal_or_recap is exp_decimal
    if exp_decimal:
        assert ev.reason == "DECIMAL_OR_RECAP"
        assert ev.numbers == ()
    else:
        assert ev.numbers == (exp_ep,)
        assert ev.revision == exp_rev


def test_running_episode_number_in_parentheses_maps_to_the_season_episode():
    col = {
        "id": "c1",
        "work": {"kind": "tv", "title": "药屋少女的呢喃", "original_title": "薬屋のひとりごと"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S03E{n:02d}", "season": 3, "episode": n} for n in range(1, 25)],
    }
    item = {
        "guid": "g1",
        "title": "【豌豆字幕组】[药屋少女的呢喃（药师少女的独语）/ Kusuriya no Hitorigoto S3]【09v2（57）】[简体][1080P][MP4]",
        "infohash": "1" * 40,
        "group": "豌豆字幕组",
    }
    evidence = episode_evidence(item["title"])
    assert not evidence.is_decimal_or_recap
    assert (evidence.numbers, evidence.running, evidence.revision) == ((9,), (57,), 2)
    result = rules.evaluate_item(item, {"rules": {}}, col)
    assert result["verdict"] == "submit"
    assert result["parsed"]["target_key"] == "S03E09"
    assert result["parsed"]["revision"] == 2


def test_skip_specials_toggle_controls_recap_while_blocking_decimals():
    col = {
        "id": "c1",
        "work": {"kind": "tv", "title": "潮汐电台"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(1, 13)],
    }
    recap_ep = {
        "guid": "g1",
        "title": "[喵萌奶茶屋] 潮汐电台 - 06 总集篇 [1080p][简中内嵌].mp4",
        "infohash": "1" * 40,
        "group": "喵萌奶茶屋",
    }
    decimal_ep = {
        "guid": "g2",
        "title": "[LoliHouse] 潮汐电台 - 07.5 [1080p].mkv",
        "infohash": "2" * 40,
        "group": "LoliHouse",
    }
    # skip_specials=True skips integer-numbered recap AND decimal episode.
    assert rules.evaluate_item(recap_ep, {"rules": {}, "skip_specials": True}, col)["verdict"] == "skipped_special"
    assert rules.evaluate_item(decimal_ep, {"rules": {}, "skip_specials": True}, col)["verdict"] == "skipped_special"
    # skip_specials=False ALLOWS integer-numbered recap (maps cleanly to S01E06) while STILL blocking 07.5!
    res_allow = rules.evaluate_item(recap_ep, {"rules": {}, "skip_specials": False}, col)
    assert res_allow["verdict"] == "submit"
    assert res_allow["parsed"]["target_key"] == "S01E06"
    assert rules.evaluate_item(decimal_ep, {"rules": {}, "skip_specials": False}, col)["verdict"] == "skipped_special"


def test_rule_engine_verdicts_offsets_bd_protection_and_v2():
    collection = {
        "id": "c1",
        "target_mode": "dynamic",
        "targets": [
            {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"Ep {n}"}
            for n in range(1, 13)
        ],
    }
    sub = {
        "rules": {
            "include_regex": "1080p",
            "exclude_regex": "CHT|BIG5",
            "resolution": "1080p",
            "release_group": "",
            "skip_batches": True,
        },
        "episode_offset": 0,
        "start_episode": 1,
        "skip_specials": True,
        "allow_v2_replace": True,
    }

    def item(title, h="1" * 40, group="喵萌奶茶屋"):
        return {"guid": title, "title": title, "infohash": h, "group": group, "groups": [group]}

    # Global exclude
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [720p]"), sub, collection, global_exclude="720p|招募")
    assert r["verdict"] == "skipped_regex"

    # Sub exclude & include
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [1080p][CHT]"), sub, collection)
    assert r["verdict"] == "skipped_regex"
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [480p]"), sub, collection)
    assert r["verdict"] == "skipped_regex"

    # 批处理中无效的全局规则可忽略，订阅规则报错按排除、包含的顺序返回。
    candidates = [item("番名 - 01 [1080p][CHT]"), item("番名 - 02 [1080p]")]
    invalid = {"rules": {"exclude_regex": "CHT", "include_regex": "("}}
    results = rules.evaluate_batch(candidates, invalid, collection, global_exclude="[")
    assert [(d["verdict"], d["reason"]) for d in results] == [
        ("skipped_regex", "命中订阅排除规则"),
        ("skipped_regex", "订阅包含正则无效"),
    ]
    invalid["rules"]["exclude_regex"] = "["
    results = rules.evaluate_batch(candidates, invalid, collection, global_exclude="CHT")
    assert [(d["verdict"], d["reason"]) for d in results] == [
        ("skipped_regex", "命中全局排除规则"),
        ("skipped_regex", "订阅排除正则无效"),
    ]

    # Batch skip
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 [01-12 合集][1080p]"), sub, collection)
    assert r["verdict"] == "skipped_batch"

    # Duplicate infohash
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [1080p]", h="b" * 40), sub, collection, seen_hashes={"b" * 40})
    assert r["verdict"] == "skipped_duplicate"

    # Positive offset (+12): split-cour Part 2 raw Ep 01 -> S01E13
    part2_col = {
        "id": "c2",
        "target_mode": "frozen",
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(13, 25)],
    }
    sub_pos = {**sub, "episode_offset": 12, "start_episode": 13}
    # 声道和帧率的小数不能让第 01 集被判成小数集或参与集号偏移。
    title = "[ANi] 潮汐电台 - 01 [1080P][WEB-DL][5.1][2.0][29.97].mp4"
    evidence = episode_evidence(title)
    assert evidence.is_decimal_or_recap is False
    assert evidence.numbers == (1,) and evidence.revision == 1
    r = rules.evaluate_item(item(title, group="ANi"), sub_pos, part2_col)
    assert r["verdict"] == "submit"
    assert r["parsed"]["raw_episode"] == 1
    assert r["parsed"]["revision"] == 1
    assert r["parsed"]["mapped_episode"] == 13
    assert r["parsed"]["target_key"] == "S01E13"

    # Negative offset (-12): raw Ep 13 -> S01E01
    sub_neg = {**sub, "episode_offset": -12, "start_episode": 1}
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 13 [1080p]"), sub_neg, collection)
    assert r["verdict"] == "submit"
    assert r["parsed"]["mapped_episode"] == 1
    assert r["parsed"]["target_key"] == "S01E01"

    # Frozen target scope blocks out-of-scope episode
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 25 [1080p]"), sub_pos, part2_col)
    assert r["verdict"] == "skipped_out_of_scope"

    # NEVER downgrade installed BDRip/Remux
    bd_installed = {"S01E02": {"tier": "bdrip", "revision": 1, "release_group": "VCB-Studio"}}
    r = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=bd_installed,
        allow_global_v2=True,
    )
    assert r["verdict"] == "skipped_already_bd"

    # WEB v1 installed: v2 requires BOTH allow_global_v2 AND allow_v2_replace AND same group
    web_installed = {"S01E02": {"tier": "web", "revision": 1, "release_group": "喵萌奶茶屋"}}
    r_disabled = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=False,
    )
    assert r_disabled["verdict"] == "skipped_v2_disabled"

    r_same = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_same["verdict"] == "submit_v2"

    r_diff_group = rules.evaluate_item(
        item("[LoliHouse] 番名 - 02v2 [1080p]", group="LoliHouse"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_diff_group["verdict"] == "skipped_v2_disabled"

    r_same_rev = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_same_rev["verdict"] == "skipped_lower_rev"


def test_season_or_part_number_before_a_spaced_dash_is_not_an_episode_range():
    col = {
        "id": "c1",
        "work": {"kind": "tv", "title": "潮汐电台", "original_title": "Tide Radio"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S02E{n:02d}", "season": 2, "episode": n} for n in range(1, 25)],
    }

    def decide(label, offset=0):
        title = f"[LoliHouse] 潮汐电台 第二季 第2部分 / Tide Radio {label} [WebRip 1080p HEVC-10bit AAC]"
        return rules.evaluate_item({"guid": title, "title": title}, {"rules": {}, "episode_offset": offset}, col)

    # 字幕组按总集数接着编号：第一季 27 集，第 50 集是第二季第 23 集。
    hit = decide("Season 2 - 50", offset=-27)
    assert (hit["verdict"], hit["parsed"]["target_key"]) == ("submit", "S02E23")
    # 前后两个标记的数字也不能连成「2–14」。
    hit = decide("Season 2 Part 2 - 14")
    assert (hit["verdict"], hit["parsed"]["target_key"]) == ("submit", "S02E14")
    # 季号后面真写了范围的仍是合集。
    for label in ("Season 2 - 01-12", "Season 1-2"):
        assert decide(label)["verdict"] == "skipped_batch"


def test_fixed_season_outranks_the_season_a_fansub_wrote():
    """元数据站只有一季，字幕组标成 S2：按指定的季号匹配和核对文件，特别篇不受影响。"""
    col = {
        "work": {"kind": "tv", "title": "青之箱", "english_title": "Blue Box"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(1, 37)],
    }
    title = "[LoliHouse] 青箱 第二季 / Ao no Hako S2 / Blue Box S2 - {} [WebRip 1080p]"

    def key(name, season, offset=0):
        sub = {"rules": {"season": season}, "episode_offset": offset, "skip_specials": False}
        item = {"guid": "g", "title": name}
        return rules.evaluate_item(item, sub, col)["parsed"]["target_key"]

    assert key(title.format(32), None) == "S02E32"
    assert key(title.format(32), 1) == "S01E32"
    assert key(title.format("07"), 1, 25) == "S01E32"
    assert key("[LoliHouse] Blue Box S00E01 [1080p]", 1) == "S00E01"

    video = ["[LoliHouse] Blue Box S2 - 32 [WebRip 1080p].mkv"]
    with pytest.raises(TransferError):
        require_single_episode(video, col, "S01E32", release=title.format(32))
    fixed = {**col, "season_fixed": True}
    assert require_single_episode(video, fixed, "S01E32", release=title.format(32)) == video[0]
    with pytest.raises(TransferError):  # 集号仍要对得上。
        require_single_episode(video, fixed, "S01E31", release=title.format(32))


def test_require_single_episode_and_suggest_offset():
    # Split-cour offset suggestion
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": n} for n in range(13, 25)]
    ) == 12
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": n} for n in range(1, 13)]
    ) == 0
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": 13}, {"season": 2, "episode": 1}]
    ) == 0

    col = {
        "work": {"kind": "tv", "title": "潮汐电台"},
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(13, 25)],
    }
    # Single episode with offset +12 matches S01E13 cleanly.
    matched = require_single_episode(
        ["[喵萌奶茶屋][潮汐电台][01][1080p][WEB-DL].mkv"],
        col,
        "S01E13",
        episode_offset=12,
    )
    assert matched == "[喵萌奶茶屋][潮汐电台][01][1080p][WEB-DL].mkv"

    # Multi-episode torrent MUST be rejected by require_single_episode.
    with pytest.raises(TransferError) as exc:
        require_single_episode(
            [
                "[喵萌奶茶屋][潮汐电台][01][1080p].mkv",
                "[喵萌奶茶屋][潮汐电台][02][1080p].mkv",
            ],
            col,
            "S01E13",
            episode_offset=12,
        )
    assert exc.value.code == "NOT_SINGLE_EPISODE"
