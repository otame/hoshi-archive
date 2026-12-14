import sqlite3
import time
from contextlib import contextmanager
from types import SimpleNamespace

from backend.catalog import metadata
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


def test_public_sources_route_independently_and_private_indexer_stays_direct(
    monkeypatch,
):
    config = {"proxy_mode": "inherit", "proxy_services": ["nyaa", "tmdb"]}
    monkeypatch.setenv("ANIMEBD_BANGUMI_PROXY", "http://proxy.lan:8234")
    monkeypatch.setattr(sources, "Http", lambda **kwargs: kwargs)
    assert sources.source_http("nyaa", config)["proxy"] == "http://proxy.lan:8234"
    for site in ("dmhy", "u2"):
        assert sources.source_http(site, config) == {
            "direct": True,
            "proxy": "",
            "timeout": 12,
            "field": "prowlarr_url" if site == "u2" else None,
        }
    assert not sources.source_http("nyaa", {**config, "proxy_mode": "off"})["proxy"]


def test_second_season_search_uses_scope_and_keeps_plain_title_fallback():
    series = work()
    for source, name in [("nyaa", "Frieren"), ("dmhy", "葬送的芙莉莲")]:
        terms = search.source_terms(source, series, season=2)
        assert terms[0] == name + " S02" and name in terms
        assert search.source_terms(source, series, "my specific query", 2) == [
            "my specific query"
        ]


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
    assert search.source_terms("nyaa", row) == ["Frieren BDRip", "Frieren"]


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
    assert terms["nyaa"] == [
        "Frieren BDRip",
        "Frieren",
        "Frieren: Beyond Journey's End",
        "Sousou no Frieren",
    ]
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
        with sqlite3.connect(tmp_path / "transfer.sqlite3", timeout=0) as conn:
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
