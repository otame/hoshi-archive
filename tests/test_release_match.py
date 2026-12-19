"""BD 作品匹配。所有发行标题和发布数据均为离线样例。"""

import pytest

from backend.transfers import demo, search, sources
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


def test_long_movie_does_not_block_dmhy_fallback_with_an_oversize_query():
    movie = {**MOVIE, "title": "超长片名" * 20 + " 第2章", "original_title": ""}
    terms = search.source_terms("dmhy", movie)
    assert terms and all(len(q) <= search.DMHY_LIMIT for q in terms)
    assert any("第2章" in term for term in terms)


@pytest.mark.parametrize(
    ("title", "level"),
    [
        (SERIES + " [01-13]", "conflict"),
        (SERIES + " S02", "conflict"),
        (SERIES + " S02 Part 2 [01-13]", "conflict"),
        (SERIES + " 2nd Season", "conflict"),
        (CN + " 第一季 全13集", "conflict"),
        (CN + " 完结篇 第1章", "conflict"),
        (SERIES + " Kanketsu-hen Dai 1 Shou", "conflict"),
        (SERIES + " Final Chapter Part 1", "conflict"),
        (SERIES + " OVA", "conflict"),
        (SERIES, "uncertain"),
        (SERIES + " Vol.2", "uncertain"),
        (SERIES + " Disc 1-2", "uncertain"),
        (SERIES + " 2", "uncertain"),
        ("Other Work Final Chapter Part 2", "uncertain"),
        (SERIES + " Kanketsu-hen", "possible"),
        (SERIES + " Kanketsu-hen [02]", "possible"),
        (SERIES + " S01 + Movie", "possible"),
        ("Nijigasaki Kanketsu-hen Part 2", "possible"),
        ("虹咲 完结篇 第2章", "possible"),
        (SERIES + " Chapter 2", "possible"),
        (SERIES + " Kanketsu-hen Chapters 1-3", "possible"),
        (CN + " 完结篇 第1-2章 合集", "possible"),
        (CN + " 完结篇 第1章+第2章", "possible"),
        (CN + " 完结篇 第1章+第3章", "conflict"),
        (MOVIE["title"] + " + TV S1-S2", "possible"),
        (MOVIE["title"], "exact"),
        (MOVIE["english_title"], "exact"),
        (MOVIE["original_title"], "exact"),
        (JP + " 完結編 第二章", "exact"),
        (SERIES + " Kanketsu-hen Dai2Shou", "exact"),
        (SERIES + " Kanketsu-hen Dai 2 Shō", "exact"),
        (SERIES + " Kanketsu-hen 2", "exact"),
        (SERIES + " Kanketsu-hen Part ２", "exact"),
    ],
)
def test_movie_matches_distinguish_chapters_from_tv_and_discs(title, level):
    got, reason = Matcher(SCOPE).match({"title": f"[Orbit] {title} [BDRip 1080p]"})
    assert got == level, reason
    assert reason


def test_dates_and_split_films_are_evidence_not_download_permissions():
    film = {"kind": "movie", "title": "星轨档案 后篇", "aliases": ["Orbit Archive Kouhen"]}
    matcher = Matcher({**SCOPE, "work": film})
    assert matcher.match({"title": "星轨档案 前編"})[0] == "conflict"
    assert matcher.match({"title": "Orbit Archive Kouhen"})[0] == "exact"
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
            titles = [(MOVIE["title"], 1)]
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
