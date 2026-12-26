import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from types import SimpleNamespace
from urllib.request import Request

import pytest

from backend.catalog import metadata
from backend.selfupdate import releases
from backend.transfers import search, sources
from backend.transfers.store import db, dumps
from backend.transfers.torrents import TransferError


def work():
    raw = {
        "id": 209867,
        "name": "葬送的芙莉莲",
        "original_name": "葬送のフリーレン",
        "translations": {
            "translations": [
                {"iso_639_1": "de", "data": {"name": "Falscher Titel"}},
                {
                    "iso_639_1": "en",
                    "iso_3166_1": "US",
                    "data": {"name": "Frieren: Beyond Journey's End"},
                },
            ]
        },
        "alternative_titles": {
            "results": [
                {"title": "葬送のフリーレン", "iso_3166_1": "JP"},
                {"title": "Sousou no Frieren", "iso_3166_1": "JP"},
            ]
        },
    }
    return metadata.metadata_row("tmdb", "tv", raw)


def finish(root, config, result):
    end = time.monotonic() + 5
    while result["status"] == "searching" and time.monotonic() < end:
        time.sleep(0.01)
        result = search.get(root, config, result["id"])
    assert result["status"] == "done"
    return result


def test_public_sources_route_independently(monkeypatch):
    config = {"proxy_mode": "inherit", "proxy_services": ["nyaa", "tmdb", "u2"]}
    monkeypatch.setenv("ANIMEBD_BANGUMI_PROXY", "http://proxy.lan:8234")
    monkeypatch.setattr(sources, "Http", lambda **kwargs: kwargs)
    assert sources.source_http("nyaa", config)["proxy"] == "http://proxy.lan:8234"
    assert sources.source_http("dmhy", config) == {"direct": True, "proxy": "", "timeout": 12}
    assert not sources.source_http("nyaa", {**config, "proxy_mode": "off"})["proxy"]

    # 应用内更新只看 github 这一项；没走镜像时，下载只能跳转到 GitHub 自己的域名。
    opened = []
    monkeypatch.setattr(releases, "build_opener", lambda proxy, _redirects: SimpleNamespace(
        open=lambda request, timeout: opened.append((request.host, proxy.proxies))
    ))
    releases.open_url(releases.API, config)
    download = releases.asset_url("1.2.0", "app.tar.gz")
    releases.open_url(download, {**config, "proxy_services": ["github"]})
    assert opened == [("api.github.com", {}), ("github.com", {"https": "http://proxy.lan:8234"})]
    request = Request(download)
    for target, mirrored, allowed in (
        ("https://release-assets.githubusercontent.com/x", False, True),
        ("https://example.com/x", False, False),
        ("https://example.com/x", True, True),
        ("http://github.com/x", True, False),
    ):
        follow = releases._Redirects(mirrored).redirect_request
        with nullcontext() if allowed else pytest.raises(releases.ReleaseError):
            assert follow(request, None, 302, "", {}, target).full_url == target


def test_second_season_search_uses_scope_and_keeps_plain_title_fallback():
    series = work()
    for source, name in [("nyaa", "Frieren"), ("dmhy", "葬送的芙莉莲")]:
        terms = search.source_terms(source, series, season=2)
        assert terms[0] == name + " S02"
        assert any(name in t.split("|") for t in terms)
        assert search.source_terms(source, series, "my specific query", 2) == [
            "my specific query"
        ]


# 2026-12-17 线上 TVDB 给「北海道辣妹贼拉可爱」的数据。7³ACG 的包在 Nyaa 叫
# 「Dosanko Gal wa Namara Menkoi」，在 dmhy 叫「北海道辣妹金古锥/Dosanko Gal wa Namara Menkoi」。
DOSANKO = {
    "title": "北海道辣妹贼拉可爱",
    "original_title": "道産子ギャルはなまらめんこい",
    "english_title": "Hokkaido Gals Are Super Adorable!",
    "romanized_titles": [],
    "aliases": [
        "Dosanko Gal wa Namaramenkoi",
        "Dosanko Gyaru wa Namaramenkoi",
        "Dosanko Gal wa Namara Menkoi",
        "Dosanko Gyaru wa Namara Menkoi",
        "Hokkaido Gals Are Super Adorable!",
    ],
}


def test_every_spelling_is_searched_even_when_there_are_many():
    nyaa = search.source_terms("nyaa", DOSANKO, season=1)
    assert nyaa == [
        "Hokkaido Gals Are Super Adorable! S01",
        # 几种写法共有的开头：哪种写法起名的 BD 包都搜得到。
        '("Hokkaido Gals Are Super Adorable!"|"Dosanko") BDRip',
        # 第 5 种写法以前被搜索词个数上限截掉了，现在并成一个搜索词。
        '"Hokkaido Gals Are Super Adorable!"|"Dosanko Gal wa Namaramenkoi"'
        '|"Dosanko Gyaru wa Namaramenkoi"|"Dosanko Gal wa Namara Menkoi"'
        '|"Dosanko Gyaru wa Namara Menkoi"',
        "道産子ギャルはなまらめんこい",
    ]
    # dmhy 上的中文译名各不相同，罗马字核心词并进去；「|」两边只放没有空格的名字。
    assert search.source_terms("dmhy", DOSANKO, season=1) == [
        "北海道辣妹贼拉可爱 S01",
        "北海道辣妹贼拉可爱|Dosanko BDRip",
        "北海道辣妹贼拉可爱|Dosanko|道産子ギャルはなまらめんこい",
    ]
    web = search.source_terms("dmhy", DOSANKO, target="web")
    assert web[0] == "北海道辣妹贼拉可爱|Dosanko 合集"


def test_title_cores_need_several_spellings_and_a_distinctive_start():
    cores = search.title_cores
    # Nyaa 按词的开头匹配，「Oji」也搜得到「Ojisan」；dmhy 只认整词，剩下的「Isekai」太常见。
    assert cores(["Isekai Ojisan", "Isekai Oji-san"], partial=True) == ["Isekai Oji"]
    assert cores(["Isekai Ojisan", "Isekai Oji-san"], partial=False) == []
    # 不以 no、wa 这类小词结尾，也不只剩「Kimi」这种常见的开头。
    assert cores(["Kimi no Na wa", "Kimi no Nawa"], partial=True) == []
    assert cores(
        ["Boku no Kokoro no Yabai Yatsu", "Boku no Kokoro no Yabaiyatsu"], partial=False
    ) == ["Boku no Kokoro"]
    # 只有一种写法时没有核心词；原名里的标点照旧保留。
    assert cores(["Sousou no Frieren"], partial=True) == []
    assert cores(
        ["Tensei shitara Slime Datta Ken", "Tensei Shitara Suraimu Datta Ken"], partial=True
    ) == ["Tensei shitara"]


def test_nyaa_terms_never_exclude_words_of_the_title():
    # Nyaa 把「-Starting」读成「不要 Starting」，这个片名以前一条结果也搜不到。
    zero = {"title": "Re:从零开始的异世界生活", "english_title": "Re:ZERO -Starting Life in Another World-"}
    assert search.source_terms("nyaa", zero) == [
        "Re:ZERO Starting Life in Another World- BDRip",
        "Re:ZERO Starting Life in Another World-",
    ]
    # 引号里的「-」是普通字符；片名里的引号去掉，免得把合并的搜索词拆坏。
    quoted = {"title": "示例", "english_title": "Other Name", "aliases": ['Say "Hello" -World']}
    assert search.source_terms("nyaa", quoted)[1] == '"Other Name"|"Say Hello -World"'


def test_nyaa_searches_the_japanese_title_when_there_is_no_latin_one():
    only = {"title": "葬送的芙莉莲", "original_title": "葬送のフリーレン", "aliases": []}
    assert search.source_terms("nyaa", only, season=1) == ["葬送のフリーレン"]
    assert search.source_terms("nyaa", {"title": "葬送的芙莉莲"}) == []


def test_merged_terms_stay_within_each_site_limit():
    many = {
        "title": "很长的中文片名第一部分",
        "english_title": "A Rather Long English Title Number " + "X" * 20,
        "aliases": [f"Alternative Spelling Number {i} " + "Y" * 20 for i in range(9)]
        + [f"中文别名{i}号很长很长" for i in range(9)]
        + ["有 空格 的别名", "日本語の別名です"],
    }
    nyaa = search.source_terms("nyaa", many)
    assert all(len(t) <= search.TERM_LIMIT for t in nyaa)
    assert nyaa[1].count('"') % 2 == 0 and nyaa[1].count("|") >= 2
    dmhy = search.source_terms("dmhy", many)
    assert all(len(t) <= search.DMHY_LIMIT for t in dmhy)
    # 有空格、带假名的别名都不并进 dmhy 的搜索词。
    assert dmhy[0].startswith("很长的中文片名第一部分|中文别名0号很长很长|")
    assert "空格" not in str(dmhy) and "別名" not in str(dmhy)
    # 片名本身有空格时照旧单独搜片名，不和别的名字用「|」并在一起。
    spaced = {"title": "间谍过家家 代号：白", "aliases": ["间谍过家家剧场版"]}
    assert search.source_terms("dmhy", spaced) == ["间谍过家家 代号：白 BDRip", "间谍过家家 代号：白"]


def test_tvdb_expanded_translation_is_usable_for_nyaa():
    row = metadata.metadata_row(
        "tvdb",
        "tv",
        {
            "id": 6,
            "name": "葬送のフリーレン",
            "translations": {
                "nameTranslations": [
                    {"language": "eng", "name": "Frieren"},
                    {"language": "zho", "name": "葬送的芙莉莲"},
                ]
            },
        },
    )
    assert row["title"] == "葬送的芙莉莲"
    assert search.source_terms("nyaa", row) == ["Frieren BDRip", "Frieren", "葬送のフリーレン"]


@pytest.mark.integration
def test_search_uses_english_nyaa_terms_and_chinese_dmhy_terms_including_legacy_work(
    tmp_path, monkeypatch
):
    updated = work()
    stored = {
        k: v
        for k, v in updated.items()
        if k not in {"english_title", "romanized_titles"}
    }
    monkeypatch.setattr(metadata, "get_work", lambda *args: updated)
    attempted = {"nyaa": [], "dmhy": []}

    def query(site, term, config, page):
        attempted[site].append((page, term))
        return [], True

    monkeypatch.setattr(search, "query_source", query)
    cfg = {"mode": "live"}
    collection = {"id": "old", "work": stored}
    out = finish(
        tmp_path,
        cfg,
        search.start(tmp_path, cfg, collection, {"sources": list(attempted)}),
    )
    terms = {row["source"]: row["queries"] for row in out["sources"]}
    # 「Frieren」已经包含另外两种写法能搜到的结果，不必再分开搜。
    assert terms["nyaa"] == ["Frieren BDRip", "Frieren", "葬送のフリーレン"]
    assert terms["dmhy"][0] == "葬送的芙莉莲 BDRip"
    assert all(attempted[k] == [(0, t) for t in v] for k, v in terms.items())
    finish(tmp_path, cfg, search.more(tmp_path, cfg, out["id"], "nyaa", collection))
    assert [t for n, t in attempted["nyaa"] if n == 1] == terms["nyaa"]
    # Previous builds stored one list of user keywords for all sources.
    with db(tmp_path, "live") as conn:
        conn.execute(
            "UPDATE searches SET queries=? WHERE id=?",
            (dumps(["Custom Keyword"]), out["id"]),
        )
    finish(tmp_path, cfg, search.more(tmp_path, cfg, out["id"], "nyaa", collection))
    assert attempted["nyaa"][-1] == (2, "Custom Keyword")


@pytest.mark.integration
def test_poll_reports_terms_and_finished_state_from_same_snapshot(
    tmp_path, monkeypatch
):
    old = {"nyaa": ["Sousou no Frieren"]}
    new = {"nyaa": ["Frieren BDRip"]}
    with db(tmp_path, "live") as conn:
        conn.execute("INSERT INTO searches VALUES('s','c',?,0)", (dumps(old),))
        conn.execute(
            "INSERT INTO results VALUES('s','nyaa','[]','searching','',0,0,?)",
            (int(time.time()),),
        )

    def publish():
        with closing(sqlite3.connect(tmp_path / "transfer.sqlite3", timeout=0)) as conn, conn:
            conn.execute("UPDATE searches SET queries=? WHERE id='s'", (dumps(new),))
            conn.execute("UPDATE results SET busy=0,status='empty' WHERE search_id='s'")

    @contextmanager
    def interleave(*args):
        with db(*args) as conn:

            class Poll:
                def execute(self, sql, params):
                    cur = conn.execute(sql, params)
                    if not sql.startswith("SELECT * FROM searches"):
                        return cur
                    snapshot = cur.fetchone()
                    try:
                        publish()
                    except sqlite3.OperationalError as error:
                        # A polling transaction holding the write lock defers the worker's commit.
                        assert error.sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
                    return SimpleNamespace(fetchone=lambda: snapshot)

            yield Poll()

    monkeypatch.setattr(search, "db", interleave)
    observed = search.get(tmp_path, {"mode": "live"}, "s")
    expected = new if observed["status"] == "done" else old
    assert observed["sources"][0]["queries"] == expected["nyaa"]
    publish()
    observed = search.get(tmp_path, {"mode": "live"}, "s")
    assert (
        observed["status"] == "done"
        and observed["sources"][0]["queries"] == new["nyaa"]
    )


@pytest.mark.integration
def test_first_feed_timeout_retries_same_page_without_restarting_other_sources(
    tmp_path, monkeypatch
):
    cfg = {"mode": "live"}
    attempted = []

    def query(site, term, config, page):
        attempted.append((site, term, page))
        if site == "nyaa" and attempted.count(("nyaa", term, 0)) == 1:
            raise TransferError("UPSTREAM_TIMEOUT", "来源超时", 503)
        return [], False

    monkeypatch.setattr(search, "query_source", query)
    collection = {"id": "job", "work": work()}
    out = finish(
        tmp_path,
        cfg,
        search.start(
            tmp_path,
            cfg,
            collection,
            {"sources": ["nyaa", "dmhy"], "query": "User Search"},
        ),
    )
    state = {s["source"]: s for s in out["sources"]}
    assert state["nyaa"]["has_more"] and state["nyaa"]["status"] == "upstream_timeout"
    assert state["dmhy"]["status"] == "empty"
    out = finish(
        tmp_path, cfg, search.more(tmp_path, cfg, out["id"], "nyaa", collection)
    )
    assert all(s["status"] == "empty" for s in out["sources"])
    assert (
        attempted.count(("nyaa", "User Search", 0)) == 2
        and attempted.count(("dmhy", "User Search", 0)) == 1
    )


def test_sources_xml_utf16_nyaa_empty_dmhy_date_and_apikey_strip():
    xml_u16 = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a [<!ENTITY x "1">]><rss><channel></channel></rss>'.encode(
        "utf-16"
    )
    with pytest.raises(TransferError) as exc:
        sources.parse_feed(xml_u16, "nyaa", {})
    assert exc.value.code == "PARSE_FAILED"

    assert sources.parse_history(b"<html><body><h3>No results found</h3></body></html>", "nyaa", {}) == ([], False)
    assert sources.parse_history(b'<table class id="topic_list"><tr><td><a rel href>x</a></td></tr></table>', "dmhy", {}) == ([], False)

    dmhy_html = (
        '<table id="topic_list"><tr>'
        '<td><span style="display:none">2024/5/9 8:30</span>2024/05/09</td>'
        '<td>cat</td>'
        '<td><a href="/topics/view/99">[VCB-Studio] Show [1080p]</a></td>'
        '<td><a href="magnet:?xt=urn:btih:' + "c" * 40 + '">m</a></td>'
        '<td>2.0GB</td><td>5</td></tr></table>'
    ).encode("utf-8")
    items, _ = sources.parse_history(dmhy_html, "dmhy", {})
    assert len(items) == 1 and items[0]["published"].startswith("2024-05-09T08:30:00")

    # U2 的结果只保存「连接编号 + 种子编号」，带密钥的地址和详情页地址都不留。
    reference = "u2:" + "a" * 32 + ":42"
    assert sources.safe_link("u2", reference, {}) == reference
    assert not sources.safe_link("u2", reference, {}, detail=True)
    assert not sources.safe_link("u2", "https://u2.dmhy.org/download.php?id=42&passkey=MYSECRET", {})
