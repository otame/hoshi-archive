"""元数据站把续作并进同一季时，单独的续作发行包（「S2 [01-10]」）也能核对、对集。"""

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from test_manifest_coverage import torrent

from backend import release_seasons
from backend.app import create_app
from backend.catalog import fixtures
from backend.media.core import season_continuations, source_keys, transfer_continuations
from backend.transfers import search, season_pack, service
from backend.transfers.store import db, load

REF = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
WORK = {"kind": "tv", "provider": "tmdb", "source_id": "1", "title": "Show"}


def season(number, first, count, start):
    """一段每周一集的集表，从 ``start`` 那天播起。"""
    day = date.fromisoformat(start)
    return [
        {
            "key": f"S{number:02d}E{first + i:02d}",
            "season": number,
            "episode": first + i,
            "date": (day + timedelta(days=7 * i)).isoformat(),
        }
        for i in range(count)
    ]


# 第一季 28 集连播，两年后的 10 集被元数据站记成同一季的 E29–E38。
MERGED = season(1, 1, 28, "2023-09-29") + season(1, 29, 10, "2026-01-16")
PARTS = [
    {"season": 1, "index": 1, "first": 1, "last": 28, "label": None},
    {"season": 1, "index": 2, "first": 29, "last": 38, "label": 2},
]
# 第三季分两次放出，元数据站上另有第一、二季：两段都没有「第几季」的叫法。
HALVES = [
    {"season": 3, "index": 1, "first": 1, "last": 12, "label": None},
    {"season": 3, "index": 2, "first": 13, "last": 24, "label": None},
]


def merged(parts=PARTS):
    return {
        "work": WORK,
        "policy": {"season_pack": True},
        "targets": [{"season": 1, "episode": t["episode"]} for t in MERGED],
        "parts": parts,
    }


def halves():
    return {
        "work": WORK,
        "policy": {"season_pack": True},
        "targets": [{"season": 3, "episode": n} for n in range(1, 25)],
        "parts": HALVES,
    }


def test_a_season_is_cut_where_it_went_off_air():
    assert release_seasons.stretches(MERGED) == [(1, 28), (29, 38)]
    # 停播三周不算，隔一个季度的分割放送算。
    rested = season(1, 1, 6, "2024-01-05") + season(1, 7, 6, "2024-03-01")
    assert release_seasons.stretches(rested) == [(1, 12)]
    split = season(1, 1, 12, "2024-01-05") + season(1, 13, 12, "2024-07-05")
    assert release_seasons.stretches(split) == [(1, 12), (13, 24)]
    # 有一集没有播出日期就不切。
    undated = [{**e, "date": ""} if e["episode"] == 30 else e for e in MERGED]
    assert release_seasons.stretches(undated) == [(1, 38)]


def test_later_parts_are_called_seasons_only_when_the_provider_has_no_such_season():
    collection = {"work": WORK, "targets": MERGED}
    assert release_seasons.parts(collection, MERGED) == PARTS
    # 站上另有第二季：「S2」说的是它，不是这一季的后半。
    two_seasons = MERGED + season(2, 1, 12, "2027-01-08")
    assert [p["label"] for p in release_seasons.parts(collection, two_seasons)] == [
        None,
        None,
    ]
    # 没拿到站上的集表：仍然分段，但不给叫法。
    assert [p["label"] for p in release_seasons.parts(collection)] == [None, None]
    # 特别篇不算正片季。
    specials = MERGED + season(0, 1, 2, "2024-06-01")
    assert release_seasons.parts(collection, specials) == PARTS
    # 没有间隔的一季不分段；选的不是第一季时分段但不给叫法。
    assert release_seasons.parts({"work": WORK, "targets": MERGED[:28]}, MERGED[:28]) == []
    third = season(3, 1, 12, "2024-12-05") + season(3, 13, 12, "2026-03-07")
    assert release_seasons.parts({"work": WORK, "targets": third}, third) == HALVES
    # 片单只选了后半时，只给出选中的那一段。
    assert release_seasons.parts({"work": WORK, "targets": MERGED[28:]}, MERGED) == [
        PARTS[1]
    ]
    assert release_seasons.parts({"work": {"kind": "movie"}, "targets": MERGED}) == []


@pytest.mark.parametrize(
    "title, expected",
    [
        ("[VCB-Studio] Show S2 [Ma10p_1080p]", ("review", "part")),
        ("Show 2nd Season [BDRip 1080p]", ("review", "part")),
        ("Show 第二季 [BDRip]", ("review", "part")),
        ("Show S2 [01-10] [BDRip]", ("season", "part")),
        ("Show S02 [29-38] [BDRip]", ("season", "part")),
        ("Show 第二季 全10話", ("season", "part")),
        ("Show S2 Complete [BDRip]", ("season", "part")),
        ("Show [29-38] [BDRip]", ("season", "part")),
        ("Show S01 [01-28] [BDRip]", ("season", "part")),
        # 整季的判断不变。
        ("Show S01 [01-38] [BDRip]", ("season", "episodes")),
        ("Show [BDRip 1080p]", ("review", "vague")),
        ("Show S1-S2 [BDRip]", ("review", "ambiguous")),
        # 集数对不上、站上没有的季、单集，都不收。
        ("Show S2 [01-12] [BDRip]", ("incompatible", "season")),
        ("Show 第二季 全12話", ("incompatible", "season")),
        ("Show S3 [01-10] [BDRip]", ("incompatible", "season")),
        ("Show S2 - 05 [1080p]", ("incompatible", "season")),
        # 「S2 - 02」会被读成季号范围，仍要认出它是单集。
        ("[G] Show S2 - 02 [1080p][E742BEDA].mkv", ("incompatible", "season")),
        ("[G] Show S2 - 02 (TBS 1920x1080 x265 AAC).mkv", ("incompatible", "season")),
        ("[G] Show S2 - 02v2", ("incompatible", "season")),
        ("[G] Show S2 - 01-10 [1080p] [AMZN].mkv", ("review", "part")),
        ("[G] Show S2 - 01~10 [1080p] [NF].mkv", ("review", "part")),
        ("[G] Show - Season 2 (WEB 1080p HEVC EAC-3 Dual Audio)", ("review", "part")),
        ("[G] My Show S2 - BD (1080p) (HDR) [Dual Audio]", ("review", "part")),
        # 单卷 BD 和整季一样先收下，提交时按文件清单核对。
        ("[G] Show S2 Vol.3 [BD 1920x1080 x264 FLAC]", ("review", "part")),
        ("Show [01-10] [BDRip]", ("incompatible", "episodes")),
        ("Show 全10話", ("incompatible", "episodes")),
    ],
)
def test_title_of_a_later_season_covers_its_part(title, expected):
    assert season_pack.title_evidence(title, merged()) == expected
    part = season_pack.title_part(title, merged())
    assert (part is not None) == (expected[1] == "part")


@pytest.mark.parametrize(
    "title, expected",
    [
        ("[云光字幕组] 动物狂想曲 最终季 Part.2 BEASTARS Final Season [合集]", "review"),
        ("Show S03 Part 2 [BDRip]", "review"),
        ("Show 2nd Cour [01-12]", "season"),
        ("Show 第2クール 全12話", "season"),
        ("Show Part 2 [13-24]", "season"),
        ("Show S03 [13-24]", "season"),
        ("Show S03 [01-12]", "season"),
        # 点名的那一段和集号对不上、没有这一段、别的季：都不收。
        ("Show Part 2 [01-10]", "incompatible"),
        ("Show Part 3 [01-12]", "incompatible"),
        ("Show Part 1+2 [01-12]", "incompatible"),
        ("Show S04 Part 2 [01-12]", "incompatible"),
        ("Show S2 Part 2 [01-10]", "incompatible"),
    ],
)
def test_title_can_name_a_part_of_the_season(title, expected):
    collection = merged() if "S2 Part" in title else halves()
    assert season_pack.status(title, collection) == expected


def test_a_named_part_is_the_only_one_its_files_can_cover():
    local = [f"[{n:02d}].mkv" for n in range(1, 13)]
    later = [f"[{n:02d}].mkv" for n in range(13, 25)]
    collection = halves()
    # 「Part 2」的包从 01 数起：是后半，换算到 13–24。
    assert season_continuations(local, collection, "Show Part.2") == {3: (3, 12)}
    assert season_pack.manifest_status(local, collection, release="Show Part.2") == (
        "season"
    )
    assert source_keys(
        local[0], collection, release="Show Part.2", continuations={3: (3, 12)}
    )[0] == ["S03E13"]
    assert season_pack.manifest_status(later, collection, release="Show Part 2") == (
        "season"
    )
    # 什么都没点名的 01–12 是前半，13–24 是后半。
    assert season_continuations(local, collection, "Show") == {}
    assert season_pack.manifest_status(local, collection, release="Show") == "season"
    assert season_pack.manifest_status(later, collection, release="Show") == "season"
    # 点名了不存在的一段，或点名前半而文件是后半：不算覆盖。
    for release, paths in [
        ("Show Part 3", local),
        ("Show Part 1", later),
        ("Show S04", local),
    ]:
        assert (
            season_pack.manifest_status(paths, collection, release=release)
            == "incompatible"
        ), release
    assert release_seasons.named_part("Show Part 2", HALVES, 3) == (True, HALVES[1])
    assert release_seasons.named_part("Show S03 第2クール", HALVES, 3) == (
        True,
        HALVES[1],
    )
    assert release_seasons.named_part("Show S03", HALVES, 3) == (False, None)
    assert release_seasons.named_part("Show S2", PARTS, 1) == (True, PARTS[1])
    assert release_seasons.named_part("Show S3", PARTS, 1) == (True, None)
    assert release_seasons.named_part("Show Part 10", HALVES, 3) == (False, None)


def test_title_without_a_known_label_needs_the_parts_own_numbers():
    unlabelled = merged([{**p, "label": None} for p in PARTS])
    assert season_pack.status("Show S2 [01-10]", unlabelled) == "incompatible"
    assert season_pack.status("Show [29-38]", unlabelled) == "season"
    assert season_pack.title_part("Show [29-38]", unlabelled)["first"] == 29
    # 没有分段信息时和以前一样。
    assert season_pack.status("Show S2 [01-10]", merged(None)) == "incompatible"
    assert season_pack.status("Show [29-38]", merged(None)) == "incompatible"


@pytest.mark.parametrize(
    "release, paths, expected",
    [
        ("Show S2", [f"Show S2 [{n:02d}].mkv" for n in range(1, 11)], "season"),
        ("Show S2", [f"Show S02E{n:02d}.mkv" for n in range(1, 11)], "season"),
        ("Show S2", [f"Show S02E{n:02d}.mkv" for n in range(29, 39)], "season"),
        ("Show S2", [f"Show - {n:02d}.mkv" for n in range(1, 11)], "season"),
        ("Show 第二季", [f"[{n:02d}].mkv" for n in range(1, 11)], "season"),
        ("Show", [f"[{n:02d}].mkv" for n in range(29, 39)], "season"),
        ("Show", [f"[{n:02d}].mkv" for n in range(1, 29)], "season"),
        ("Show", [f"[{n:02d}].mkv" for n in range(1, 39)], "season"),
        # 少一集、多出这一段没有的集、没写是第几季的 01–10，都不算覆盖。
        ("Show S2", [f"Show S2 [{n:02d}].mkv" for n in range(1, 10)], "incompatible"),
        ("Show S2", [f"Show S2 [{n:02d}].mkv" for n in range(1, 13)], "incompatible"),
        ("Show", [f"[{n:02d}].mkv" for n in range(1, 11)], "incompatible"),
        ("Show S3", [f"Show S3 [{n:02d}].mkv" for n in range(1, 11)], "incompatible"),
        # 单集、单卷：文件清单凑不齐这一段。
        ("[G] Show S2 - 02 [1080p].mkv", ["[G] Show S2 - 02 [1080p].mkv"], "incompatible"),
        (
            "[G] Show S2 Vol.3 [BD]",
            [f"[G] Show S2 [{n:02d}][BD].mkv" for n in range(7, 11)],
            "incompatible",
        ),
    ],
)
def test_manifest_of_a_later_season_covers_its_part(release, paths, expected):
    assert season_pack.manifest_status(paths, merged(), release=release) == expected


def test_manifest_without_parts_still_needs_the_whole_season():
    paths = [f"Show S2 [{n:02d}].mkv" for n in range(1, 11)]
    assert season_pack.manifest_status(paths, merged(None), release="Show S2") == (
        "incompatible"
    )
    absolute = [f"[{n:02d}].mkv" for n in range(29, 39)]
    assert season_pack.manifest_status(absolute, merged(None), release="Show") == (
        "incompatible"
    )


@pytest.mark.parametrize(
    "release, name, continued, key",
    [
        ("Show S2", "Show S2 [{:02d}].mkv", {2: (1, 28)}, "S01E31"),
        ("Show S2", "Show S02E{:02d}.mkv", {2: (1, 28)}, "S01E31"),
        ("Show 2nd Season", "Show - {:02d}.mkv", {1: (1, 28)}, "S01E31"),
    ],
)
def test_files_of_a_later_season_land_on_the_merged_numbers(
    release, name, continued, key
):
    collection = merged()
    paths = [name.format(n) for n in range(1, 11)]
    assert season_continuations(paths, collection, release) == continued
    keys, _ = source_keys(
        paths[2], collection, release=release, continuations=continued
    )
    assert keys == [key]


def test_files_already_on_the_merged_numbers_are_left_alone():
    collection = merged()
    # 标着第二季、集号却是并进去之后的：只换季，不加偏移。
    labelled = [f"Show S02E{n:02d}.mkv" for n in range(29, 39)]
    assert season_continuations(labelled, collection, "Show S2") == {2: (1, 0)}
    assert source_keys(
        labelled[0], collection, release="Show S2", continuations={2: (1, 0)}
    )[0] == ["S01E29"]
    # 没标季、集号就是这一段自己的：不用换算。
    assert season_continuations(
        [f"[{n:02d}].mkv" for n in range(29, 39)], collection, "Show S2"
    ) == {}
    # 带累计集号的，要和换算结果一致。
    running = [f"Show S2 [{n:02d}({n + 28})].mkv" for n in range(1, 11)]
    assert season_continuations(running, collection, "Show S2") == {2: (1, 28)}
    drifting = [f"Show S2 [{n:02d}({n + 24})].mkv" for n in range(1, 11)]
    assert season_continuations(drifting, collection, "Show S2") == {}
    # 没有分段信息、或这一段没有叫法时不换算。
    assert season_continuations(running, merged(None), "Show S2") == {}
    unlabelled = merged([{**p, "label": None} for p in PARTS])
    assert season_continuations(running, unlabelled, "Show S2") == {}


def test_parts_saved_with_a_download_are_used_when_its_files_are_mapped():
    collection = merged(None)
    assets = [
        {
            "transfer_id": "t1",
            "relative": f"Show S2 [{n:02d}].mkv",
            "release": "Show S2",
            "parts": PARTS,
        }
        for n in range(1, 11)
    ] + [{"transfer_id": "t2", "relative": "Show S2 [01].mkv", "release": "Show S2"}]
    assert transfer_continuations(assets, collection) == {"t1": {2: (1, 28)}}
    row = {"pack_selection": '{"targets": [], "parts": [{"label": 2}]}'}
    assert service._link_meta(row)["parts"] == [{"label": 2}]
    assert "parts" not in service._link_meta({"pack_selection": '{"targets": []}'})
    assert "parts" not in service._link_meta({})


def test_search_asks_for_the_later_seasons_by_name():
    work = {"title": "葬送的芙莉莲", "english_title": "Frieren", "aliases": []}
    assert search.later_seasons(merged()) == (2,)
    assert search.later_seasons(merged(None)) == ()
    nyaa = search.source_terms("nyaa", work, season=1, later=(2,))
    assert nyaa[:2] == ["Frieren S01", "Frieren (S2|S02)"] and "Frieren" in nyaa
    assert search.source_terms("nyaa", work, season=1, later=(10,))[1] == "Frieren S10"
    dmhy = search.source_terms("dmhy", work, season=1, later=(2,))
    assert dmhy[:2] == ["葬送的芙莉莲 S01", "葬送的芙莉莲 第二季"]
    assert "葬送的芙莉莲 BDRip" in dmhy
    # 没有续作时关键词不变。
    assert search.source_terms("nyaa", work, season=1) == [
        "Frieren S01",
        "Frieren BDRip",
        "Frieren",
    ]


def test_a_later_season_pack_is_accepted_for_a_merged_season(tmp_path, monkeypatch):
    episodes = [
        {
            **row,
            "provider_episode_id": row["key"],
            "title": row["key"],
        }
        for row in season(1, 1, 6, "2024-01-05") + season(1, 7, 4, "2026-01-09")
    ]
    monkeypatch.setattr(fixtures, "targets", lambda work, order="aired": episodes)
    release_seasons._failed.clear()
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post(
            "/api/collections",
            json={"work_ref": REF, "keys": [e["key"] for e in episodes]},
        ).json()
        endpoint = "/api/collections/" + order["id"] + "/transfers"

        def submit(title, numbers, name="Show S2 [{:02d}].mkv"):
            paths = [name.format(n) for n in numbers]
            return api.post(
                endpoint, json={"torrent_base64": torrent(title, paths, False)}
            )

        # 集数对不上、站上没有的第三季、没写第几季的 01–04：都不收。
        for title, numbers, name in [
            ("Show S2 [BDRip]", range(1, 7), "Show S2 [{:02d}].mkv"),
            ("Show S3 [BDRip]", range(1, 5), "Show S3 [{:02d}].mkv"),
            ("Show [BDRip]", range(1, 5), "[{:02d}].mkv"),
        ]:
            refused = submit(title, numbers, name)
            assert (
                refused.status_code == 422
                and refused.json()["detail"]["code"] == "NOT_SEASON_PACK"
            ), title
        assert api.get(endpoint).json()["items"] == []

        accepted = submit("Show S2 [BDRip]", range(1, 5))
        assert accepted.status_code == 202
        root = api.app.state.data_dir
        with db(root, "demo") as conn:
            saved = load(
                conn.execute("SELECT selection FROM season_pack_links").fetchone()[0]
            )
        assert saved["parts"] == [
            {"season": 1, "index": 1, "first": 1, "last": 6, "label": None},
            {"season": 1, "index": 2, "first": 7, "last": 10, "label": 2},
        ]
        # 保存下来的核对范围在之后轮询下载器时照样认这个包。
        (row,) = service.list_transfers(root, {"mode": "demo"}, order["id"])
        scope = service._pack_scope(row, {"work": order["work"]})
        paths = [f"Show S2 [{n:02d}].mkv" for n in range(1, 5)]
        assert (
            season_pack.manifest_status(paths, scope, release=row["title"]) == "season"
        )
