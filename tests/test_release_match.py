"""发行包作品匹配。所有发行标题和发布数据均为离线样例。"""

import pytest

from backend.transfers import demo, search, sources, web
from backend.transfers.release_match import Matcher
from backend.upgrade import rules

SERIES = "Love Live! Nijigasaki Gakuen School Idol Doukoukai"
CN = "LoveLive! 虹咲学园学园偶像同好会"
JP = "ラブライブ！虹ヶ咲学園スクールアイドル同好会"
MOVIE = {
    "kind": "movie",
    "title": CN + " 完结篇 第2章",
    "original_title": JP + " 完結編 第2章",
    "english_title": SERIES + ": Final Chapter Part 2",
    "romanized_titles": [SERIES + " Kanketsu-hen Dai 2 Shou"],
    "aliases": [SERIES, CN],
    "year": 2025,
    "date": "2025-11-07",
}
SCOPE = {
    "id": "chapter",
    "work": MOVIE,
    "policy": {"season_pack": False},
    "targets": [{"key": "movie"}],
}


def test_precise_movie_names_are_not_eaten_by_the_series_or_the_colon():
    nyaa = search.source_terms("nyaa", MOVIE)
    assert "Final Chapter Part 2" in nyaa[0] and "Dai 2 Shou" in nyaa[0]
    assert nyaa[1] == MOVIE["original_title"]
    assert SERIES + " BDRip" in nyaa and SERIES in nyaa
    assert all(len(q) <= search.TERM_LIMIT for q in nyaa)
    dmhy = search.source_terms("dmhy", MOVIE)
    assert dmhy[:2] == [MOVIE["title"], MOVIE["original_title"]]
    assert SERIES + " BDRip" in dmhy
    assert all(len(q) <= search.DMHY_LIMIT for q in dmhy)
    assert MOVIE["english_title"] in search.source_terms("u2", MOVIE)
    for source in sources.SOURCES:
        assert search.source_terms(source, MOVIE, "  Nijigasaki  ") == ["Nijigasaki"]
    # 同一条系列名既是别名也是英文名，罗马字里的章节仍有单独的搜索机会。
    assert "Dai 2 Shou" in search.source_terms("nyaa", {**MOVIE, "english_title": SERIES})[0]
    web_nyaa = search.source_terms("nyaa", MOVIE, target="web")
    web_dmhy = search.source_terms("dmhy", MOVIE, target="web")
    assert web_nyaa[:2] == nyaa[:2] and SERIES + " WEB" in web_nyaa
    assert web_dmhy[:2] == dmhy[:2] and SERIES + " WEB" in web_dmhy
    assert not any("BDRip" in q or "合集" in q for q in web_nyaa + web_dmhy)


def test_long_movie_does_not_block_dmhy_fallback_with_an_oversize_query():
    movie = {**MOVIE, "title": "超长片名" * 20 + " 第2章", "original_title": ""}
    terms = search.source_terms("dmhy", movie)
    assert terms and all(len(q) <= search.DMHY_LIMIT for q in terms)
    assert any("第2章" in term for term in terms)


def movie_match(title):
    return Matcher(SCOPE).match({"title": f"[Orbit] {title} [BDRip 1080p]"})


@pytest.mark.parametrize(
    ("title", "level"),
    [
        (SERIES + " [01-13]", "conflict"),
        (SERIES + " OVA", "conflict"),
        (SERIES + " Vol.2", "uncertain"),
        ("Other Work Final Chapter Part 2", "uncertain"),
        ("Nijigasaki Kanketsu-hen Part 2", "possible"),
        (SERIES + " Chapter 2", "possible"),
        (CN + " 完结篇 第1-2章 合集", "possible"),
        (CN + " 完结篇 第1章+第3章", "conflict"),
        (MOVIE["title"] + " + TV S1-S2", "possible"),
    ],
)
def test_movie_matches_distinguish_chapters_from_tv_and_discs(title, level):
    got, reason = movie_match(title)
    assert got == level, reason
    assert reason


def test_final_chapter_matches_equally_across_number_spellings():
    chapter = movie_match(JP + " 完結編 第二章")
    assert chapter == ("exact", "片名和章节相符")
    assert movie_match(SERIES + " Kanketsu-hen Dai2Shō") == chapter
    assert movie_match(SERIES + " Kanketsu-hen Part ２") == chapter


def test_dates_and_split_films_are_evidence_not_download_permissions():
    film = {"kind": "movie", "title": "星轨档案 后篇", "aliases": ["Orbit Archive Kouhen"]}
    matcher = Matcher({**SCOPE, "work": film})
    assert matcher.match({"title": "星轨档案 前編"})[0] == "conflict"
    assert matcher.match({"title": "Orbit Archive Kouhen"})[0] == "exact"
    assert "web_role" not in web.analyze({"title": "星轨档案 前編 [WEB-DL]"}, matcher.collection)
    assert web.analyze({"title": "Orbit Archive Kouhen [WEB]"}, matcher.collection)["web_role"] == "pack"
    assert Matcher(SCOPE).match({"title": MOVIE["title"] + " [2006]"})[0] == "uncertain"
    assert Matcher(SCOPE).match({
        "title": MOVIE["title"], "published": "2024-10-12T00:00:00Z"
    })[0] == "uncertain"
    # 手动搜索兼容非标准写法。自动洗版仍然要求真实别名和严格匹配。
    item = {"title": SERIES + " Kanketsu-hen 2 [BDRip]", "type": "bdrip"}
    assert Matcher(SCOPE).match(item)[0] == "exact"
    assert rules.reject_reason(item, SCOPE) == "标题和作品名对不上"


def test_web_and_verified_tv_parts_keep_their_scope(tmp_path):
    tv = {"title": "Orbit", "kind": "tv", "aliases": ["星轨档案"]}
    scope = {
        "id": "tv",
        "work": tv,
        "targets": [{"season": 1, "episode": n, "key": f"S01E{n:02}"} for n in range(1, 13)],
        "policy": {"season_pack": True},
    }
    match = Matcher(scope).match
    assert match({"title": "Orbit S02", "pack_part": {"first": 7, "last": 12}})[0] == "possible"
    assert match({"title": "Orbit S02"})[0] == "conflict"
    assert match({"title": "Orbit The Movie"})[0] == "conflict"
    result = search.start(tmp_path, {"mode": "demo"}, scope, {"target": "web", "sources": ["dmhy"]})
    assert result["items"] and all("match_level" not in item for item in result["items"])


def test_search_keeps_all_levels_and_ranks_by_identity_before_seeders(tmp_path, monkeypatch):
    calls = []

    def releases(collection, source, query, page):
        calls.append((query, page))
        if page:
            titles = [(MOVIE["original_title"], 2)]
        elif "Dai 2 Shou" in query:
            titles = [(MOVIE["english_title"], 1)]
        else:
            titles = [(SERIES + " S02", 999), (SERIES, 200), (SERIES + " Kanketsu-hen", 99)]
        return [
            sources.make_item(source, title + " [BDRip]", f"/view/{n}", f"/download/{n}.torrent", seeds=n)
            for title, n in titles
        ], not page

    monkeypatch.setattr(demo, "search", releases)
    config = {"mode": "demo"}
    out = search.start(tmp_path, config, SCOPE, {"sources": ["nyaa"]})
    assert calls == [(q, 0) for q in out["sources"][0]["queries"]]
    assert [item["match_level"] for item in out["items"]] == [
        "exact", "possible", "uncertain", "conflict"
    ]
    assert all(item["match_reason"] for item in out["items"])
    more = search.more(tmp_path, config, out["id"], "nyaa", SCOPE)
    assert [item["seeders"] for item in more["items"]] == [2, 1, 99, 200, 999]
    assert search.get(tmp_path, config, out["id"], SCOPE)["items"] == more["items"]
    assert all("_download" not in item["origins"][0] for item in more["items"])


@pytest.mark.parametrize(("short", "expected"), [(SERIES, "exact"), (SERIES + " S2", "possible")])
def test_mirrors_can_supply_missing_title_without_rewriting_the_download(
    short, expected, tmp_path, monkeypatch
):
    def releases(collection, source, query, page):
        title = short if source == "dmhy" else MOVIE["title"]
        return [
            sources.make_item(source, title + " [BDRip]", "/view/5", "/download/5.torrent", "f" * 40)
        ], False

    monkeypatch.setattr(demo, "search", releases)
    result = search.start(tmp_path, {"mode": "demo"}, SCOPE, {"sources": ["dmhy", "nyaa"]})
    item, = result["items"]
    assert item["match_level"] == expected
    assert item["title"] == short + " [BDRip]"
    assert len(item["origins"]) == 2 and "_titles" not in item
    assert rules.reject_reason(item, SCOPE)


def test_short_title_ignores_subgroup_name_while_subgroup_filter_still_works():
    # 短英文片名不能命中字幕组名；含片名和中文名的混合包继续提示核对剧集与电影；字幕组筛选保留。
    short_movie = {
        "id": "sky",
        "work": {
            "kind": "movie",
            "title": "SKY",
            "original_title": "SKY",
            "english_title": "SKY",
            "aliases": ["青空"],
            "year": 2005,
        },
        "policy": {"season_pack": False},
        "targets": [{"key": "movie"}],
    }
    matcher = Matcher(short_movie)
    group_decoys = [
        f"[Skyline-Subs] Concert Hall Movie {i} [BDRip 1080p]" for i in range(1, 6)
    ] + [
        f"[Skyline&LoliHouse] Blade Chronicle Movie {i} [BDRip 1080p]" for i in range(1, 5)
    ]
    for title in group_decoys:
        item = sources.make_item("dmhy", title, "/topics/view/1", "/download/1.torrent")
        assert item["groups"] and any("Skyline" in g for g in item["groups"])
        level, reason, fragment = matcher.match_detail(item)
        assert level == "uncertain" and "系列名和电影标记相符" not in reason
        assert "字幕组" in reason and fragment is None
    mixed = sources.make_item(
        "dmhy", "[VCB-Studio] SKY / 青空 [TV + Movie][BDRip 1080p]", "/topics/view/9", "/download/9.torrent"
    )
    level, reason, fragment = matcher.match_detail(mixed)
    assert level == "possible" and "剧集和电影" in reason and fragment in {"SKY", "青空"}


def test_movie_candidates_separate_source_quality_audio_and_bonus_shorts(tmp_path, monkeypatch):
    # 片名置信度与片源类型分开；1080p HDCAM 不满足 BD 目标；主题曲音频和礼仪短片不当正片首选。
    movie_scope = {
        "id": "waltz",
        "work": {
            "kind": "movie",
            "title": "Moon Waltz",
            "original_title": "ムーンワルツ",
            "english_title": "Moon Waltz",
            "aliases": ["月光圆舞曲"],
            "year": 2026,
            "date": "2026-02-01",
        },
        "policy": {"season_pack": False},
        "targets": [{"key": "movie"}],
    }
    samples = [
        ("[SubGroup] Moon Waltz (2026) 1080p HDCAM", "cam", "exact", 100),
        ("[SubGroup] Moon Waltz (2026) CAMRIP", "cam", "exact", 90),
        ("[SubGroup] Moon Waltz (2026) 1080p WEB-DL", "web", "exact", 40),
        ("[SubGroup] Moon Waltz (2026) 1080p BDRip FLAC", "bdrip", "exact", 20),
        ("[Hi-Res] 劇場版 Moon Waltz 主題歌「Starlight」 / Singer [FLAC]", "audio", "conflict", 80),
        ("[SubGroup] 劇場版 Moon Waltz 观影礼仪短片 [1080p]", "unknown", "conflict", 70),
        ("[SubGroup] 劇場版 Moon Waltz 舞台问候 [1080p]", "unknown", "conflict", 60),
    ]

    def fake_search(collection, source, query, page):
        if page:
            return [], False
        return [
            sources.make_item(source, title, f"/view/{idx}", f"/download/{idx}.torrent", seeds=seeds)
            for idx, (title, _, _, seeds) in enumerate(samples, 1)
        ], False

    monkeypatch.setattr(demo, "search", fake_search)
    out = search.start(tmp_path, {"mode": "demo"}, movie_scope, {"sources": ["nyaa"]})
    by_title = {item["title"]: item for item in out["items"]}
    for title, exp_type, exp_level, _ in samples:
        got = by_title[title]
        assert got["type"] == exp_type and got["match_level"] == exp_level, (title, got)
    # BDRip 和 WEB 排在 HDCAM / CAMRIP / 主题曲 / 观影礼仪之前。
    top_types = [item["type"] for item in out["items"][:2]]
    assert top_types == ["bdrip", "web"]
    # 短篇电影仅体积小而不带礼仪/花絮标记时，不被误判为附加短片。
    short_film = Matcher(movie_scope).match(
        {"title": "[SubGroup] Moon Waltz (2026) [BDRip 1080p]", "size_bytes": 15 * 1024**2}
    )
    assert short_film[0] == "exact"

    # 电影原版与 v2 修订版均确认片名相符并标出修订标记；续集 2、第二章与 TV 剧集作为反例不误判为补丁。
    whisper = {
        "id": "whisper",
        "work": {
            "kind": "movie",
            "title": "黎明低语",
            "original_title": "Kawatare",
            "english_title": "Kawatare",
            "year": 2023,
            "date": "2023-05-01",
        },
        "policy": {"season_pack": False},
        "targets": [{"key": "movie"}],
    }
    wm = Matcher(whisper)
    orig = sources.make_item("nyaa", "[Sub] Kawatare (2023) [1080p FLAC BDRip]", "/v/1", "/d/1.torrent")
    rev2 = sources.make_item("nyaa", "[Sub] Kawatare v2 (2023) [1080p FLAC BDRip]", "/v/2", "/d/2.torrent")
    sequel = sources.make_item("nyaa", "[Sub] Kawatare 2 (2023) [1080p BDRip]", "/v/3", "/d/3.torrent")
    chapter2 = sources.make_item("nyaa", "[Sub] Kawatare 第2章 (2023) [1080p BDRip]", "/v/4", "/d/4.torrent")
    tv_ver = sources.make_item("nyaa", "[Sub] Kawatare TV S01E01 (2023) [1080p]", "/v/5", "/d/5.torrent")
    assert wm.match(orig) == ("exact", "片名相符")
    assert wm.match(rev2) == ("exact", "片名相符（修订版 v2）")
    assert any("v2" in f for f in wm.match_fields(rev2))
    assert wm.match(sequel)[0] != "exact"
    assert wm.match(chapter2)[0] != "exact"
    assert wm.match(tv_ver)[0] == "conflict"
