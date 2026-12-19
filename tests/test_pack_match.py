"""公开帖子标题的离线回归，不请求论坛或下载附件。"""

from urllib.parse import parse_qs, urlsplit

import pytest

from backend.media import network, pack_sources
from backend.media.pack_match import PackMatcher

TITLE = "虹咲学园学园偶像同好会 完结篇 第2章"
SUBJECT = (
    "Love Live! 虹咲學園學園偶像同好會 完結篇 第2章 / "
    "Love Live! Nijigasaki Gakuen School Idol Doukoukai Kanketsuhen"
)
ARCHIVE = "[ Love Live! 虹咲學園學園偶像同好會 完結篇 第2章 ][BDRip][1080p].rar"
POST = "https://bbs.acgrip.com/thread-13613-1-1.html"
MOVIE = {"work": {"title": TITLE, "kind": "movie", "year": 2025}, "targets": [{"key": "movie"}]}


def test_real_title_search_and_cache_without_downloading(tmp_path, monkeypatch):
    calls = []

    def read(url, *_):
        calls.append(url)
        if "forum-37" in url:
            return b"<html></html>"
        if "search.php" in url:
            query = parse_qs(urlsplit(url).query)["srchtxt"][0]
            assert TITLE in query and "虹咲學園學園偶像同好會 完結篇 第2章" in query
            assert len(query) <= 40
            title = SUBJECT.replace("虹咲", "<em>虹咲</em>")
            return f'<meta charset="utf-8"><h3 class="xs3"><a href="{POST}">{title}</a></h3>'.encode()
        assert url == POST
        return (
            f'<meta charset="utf-8"><span id="thread_subject">{SUBJECT}</span>'
            '<a href="attachment.php?id=1">第1章 简体.zip</a>'
            f'<a href="attachment.php?id=2">{ARCHIVE}</a>'
        ).encode()

    monkeypatch.setattr(network, "_read", read)
    for _ in range(2):
        result = pack_sources.forum_packages(tmp_path, MOVIE)
        assert not result["issues"]
        good, wrong = result["items"]
        assert (good["post"], good["label"], good["match_level"]) == (POST, ARCHIVE, "exact")
        assert wrong["match_level"] == "conflict" and "第1章" in wrong["match_reason"]
    assert len(calls) == 3


def test_cached_wrong_chapter_and_first_twelve_posts_do_not_block_search(tmp_path, monkeypatch):
    wrong = SUBJECT.replace("第2章", "第1章")
    posts = "".join(f'<a class="xst" href="thread-{i}-1-1.html">{wrong}</a>' for i in range(1, 15))
    seen = []

    def read(url, *_):
        if "forum-37" in url:
            return posts.encode()
        if "search.php" in url:
            return f'<h3 class="xs3"><a href="{POST}">{SUBJECT}</a></h3>'.encode()
        seen.append(url)
        title = SUBJECT if url == POST else wrong
        return f'<title>{title}</title><a href="attachment.php?id=1">字幕.zip</a>'.encode()

    monkeypatch.setattr(network, "_read", read)
    assert len(network.search_forum(tmp_path, MOVIE, page=2)["items"]) == 14
    result = pack_sources.forum_packages(tmp_path, MOVIE)
    assert result["items"][0]["post"] == POST
    assert result["items"][0]["match_level"] == "exact"
    assert len(set(seen)) == len(seen) == 12


def test_translated_long_title_broadens_once_and_checks_both_ends(tmp_path, monkeypatch):
    movie = {**MOVIE, "work": {
        **MOVIE["work"], "title": "电影 Love Live! 虹咲学园校园偶像同好会 完结篇 第2章",
        "original_title": "映画 ラブライブ！虹ヶ咲学園スクールアイドル同好会 完結編 第2章",
    }}
    queries = []

    def search(folder, query):
        queries.append(query)
        if "虹咲學園" not in query.split("|"):
            return [{"label": SUBJECT.replace("第2章", "第1章"), "url": "other"}]
        return [
            {"label": "虹咲學園短篇動畫 完結篇 第2章", "url": "unrelated"},
            {"label": SUBJECT, "url": POST},
        ]

    monkeypatch.setattr(network, "_read", lambda *_: b"<html></html>")
    monkeypatch.setattr(network, "_forum_keyword", search)
    results = network.search_forum(tmp_path, movie)["items"]
    assert [item["url"] for item in results] == [POST, "other"]
    assert len(queries) == 2 and all(len(q) <= 40 for q in queries)
    assert PackMatcher(movie).rank(SUBJECT, ARCHIVE)[0] == "possible"
    assert PackMatcher(movie).rank(SUBJECT + " [1996]")[0] == "uncertain"
    assert PackMatcher(movie, movie["work"]["title"]).related(SUBJECT)


def test_keyword_does_not_erase_chapter_or_expand_to_unrelated_aliases():
    matcher = PackMatcher(MOVIE, "虹咲")
    assert matcher.related(SUBJECT)
    assert matcher.rank(SUBJECT, ARCHIVE)[0] == "exact"
    assert matcher.rank(SUBJECT.replace("第2章", "第1章"))[0] == "conflict"
    assert not PackMatcher(MOVIE, "另一部电影").related(SUBJECT)


def test_full_title_replaces_truncated_cached_label(tmp_path, monkeypatch):
    board = f'<a class="xst" href="{POST}">虹咲學園學園偶像同好會…</a>'
    monkeypatch.setattr(network, "_read", lambda *_: board.encode())
    monkeypatch.setattr(network, "_forum_keyword", lambda *_: [{"url": POST, "label": SUBJECT}])
    network.search_forum(tmp_path, MOVIE, page=2)
    assert network.search_forum(tmp_path, MOVIE)["items"] == [{"url": POST, "label": SUBJECT}]


@pytest.mark.parametrize(("suffix", "expected"), [
    (" 完結編 第二章", "exact"),
    (" 完結篇 第１章", "conflict"),
    (" 完结篇 第1-2章", "possible"),
    (" Kanketsu-hen Dai 2 Shou", "exact"),
    (" S02", "conflict"),
    (" 第2季 全13集", "conflict"),
    (" Vol.2", "uncertain"),
    ("", "uncertain"),
])
def test_movie_versions(suffix, expected):
    matcher = PackMatcher(MOVIE)
    title = "虹咲學園學園偶像同好會" + suffix
    assert matcher.related(title)
    assert matcher.rank(title)[0] == expected


def test_group_filename_identity_before_bd_and_keyword_keeps_season(tmp_path, monkeypatch):
    tv = {"work": {"title": "星轨档案", "kind": "tv", "aliases": ["AIR"]},
          "targets": [{"season": 2, "episode": 1}]}
    names = [
        "AIR_S01_BD_SC.7z", "Fairy_S02_BD_SC.7z", "AIR_BD_SC.zip",
        "AIR_S02_WEB_SC.7z", "星軌檔案_第二季_BD_JPCH.7z", "AIR_Gear_S02_BD_SC.7z",
    ]
    monkeypatch.setattr(pack_sources, "group_index", lambda _: {n: n for n in names})
    result = pack_sources.group_packages(tmp_path, tv)
    assert [item["label"] for item in result["items"][:2]] == [names[4], names[3]]
    filtered = pack_sources.group_packages(tmp_path, tv, keyword="AIR")
    assert [(i["label"], i["match_level"]) for i in filtered["items"]] == [
        (names[3], "exact"), (names[2], "uncertain"),
        (names[5], "uncertain"), (names[0], "conflict"),
    ]
    assert PackMatcher(tv).rank("星轨档案 第一季+第二季", "S01.chs.zip")[0] == "conflict"


def test_weak_hit_keeps_forum_cooldown_visible_and_auto_search_strict(tmp_path, monkeypatch):
    def read(url, *_):
        if "forum-37" in url:
            return f'<a class="xst" href="{POST}">{SUBJECT.replace("第2章", "第1章")}</a>'.encode()
        return '<meta charset="utf-8"><div id="messagetext">每天最多搜索 5 次</div>'.encode()

    monkeypatch.setattr(network, "_read", read)
    result = network.search_forum(tmp_path, MOVIE)
    assert result["items"] and result["issues"][0]["code"] == "FORUM_SEARCH_LIMIT"
    assert not network.search_forum(tmp_path, MOVIE, automatic=True)["items"]


def test_later_season_query_continues_past_unmarked_post(tmp_path, monkeypatch):
    tv = {"work": {"title": "星轨档案", "kind": "tv"}, "targets": [{"season": 2}]}
    board = '<a class="xst" href="thread-3-1-1.html">星軌檔案</a>'

    def search(folder, query):
        assert "星轨档案 S02" in query and "星轨档案 第二季" in query
        return [{"label": "星軌檔案 第二季", "url": POST}]

    monkeypatch.setattr(network, "_read", lambda *_: board.encode())
    monkeypatch.setattr(network, "_forum_keyword", search)
    listing = network.search_forum(tmp_path, tv)
    assert [x["label"] for x in listing["items"]] == ["星軌檔案 第二季", "星軌檔案"]
    matcher = PackMatcher(tv)
    assert matcher.rank("星軌檔案", "S02_SC.zip")[0] == "exact"
    assert matcher.rank("星軌檔案 第一季", "S02_SC.zip")[0] == "conflict"


def test_spaced_numbers_and_season_aliases_are_preserved():
    work = {"title": "魔王2099 第二季", "kind": "tv"}
    matcher = PackMatcher({"work": work, "targets": [{"season": 2}]})
    assert matcher.related("魔王 2099 S02")
    assert matcher.rank("魔王 2099 S02")[0] == "exact"
    assert matcher.rank("魔王 2099 S01")[0] == "conflict"
    assert work == {"title": "魔王2099 第二季", "kind": "tv"}
