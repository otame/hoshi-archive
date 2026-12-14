"""Posters in the preferred language: 设置 → 元数据 → 海报语言."""

import json
import threading

import pytest

from backend.catalog import artwork, metadata, posters
from backend.catalog.common import CatalogError, db_at
from backend.schemas.errors import SettingsError
from backend.settings import defaults, validated


@pytest.fixture(autouse=True)
def fresh():
    artwork._paused_until.clear()
    posters._failed.clear()
    posters._inflight.clear()
    yield
    artwork._paused_until.clear()


def live(tmp_path, **extra):
    return {"mode": "live", "tmdb_token": "test", "data_dir": tmp_path, **extra}


SERIES = [
    {"file_path": "/zh-tw.jpg", "iso_639_1": "zh", "iso_3166_1": "TW", "vote_average": 9.0},
    {"file_path": "/zh-cn.jpg", "iso_639_1": "zh", "iso_3166_1": "CN", "vote_average": 4.0},
    {"file_path": "/ja-low.jpg", "iso_639_1": "ja", "vote_average": 3.0},
    {"file_path": "/ja.jpg", "iso_639_1": "ja", "vote_average": 6.0},
    {"file_path": "/textless.jpg", "iso_639_1": None, "vote_average": 9.9},
    {"file_path": "../../etc/passwd", "iso_639_1": "en"},
]


def source(calls, seasons=None):
    """TMDB as it answers for series 42: posters for the series and, per season, its own."""
    seasons = seasons or {}

    def tmdb(config, path, **params):
        calls.append(path)
        if path == "/tv/42/images":
            assert params == {"include_image_language": "zh,ja,en,null"}
            return {"logos": [], "backdrops": [], "posters": SERIES}
        if path.startswith("/tv/42/season/"):
            number = int(path.split("/")[4])
            if number > 5:
                raise CatalogError("上游没有这一季", 404)
            return {"posters": seasons.get(number, [])}
        if path == "/tv/42":
            return {"seasons": [{"season_number": 2, "poster_path": "/s2-default.jpg"}]}
        raise AssertionError(path)

    return tmdb


def poster(name, size="w342"):
    return f"https://image.tmdb.org/t/p/{size}/{name}"


def test_the_whole_work_shows_a_poster_in_the_preferred_language(tmp_path, monkeypatch):
    monkeypatch.setattr(metadata, "tmdb", source([]))
    found = artwork.resolve(tmp_path, live(tmp_path), "tmdb", "tv", "42", detail=True)
    # Simplified Chinese first, even when the traditional one is rated higher.
    assert found["poster"] == poster("zh-cn.jpg")
    japanese = live(tmp_path, poster_language="ja")
    assert artwork.resolve(tmp_path, japanese, "tmdb", "tv", "42")["poster"] == poster("ja.jpg")
    # No English poster: nothing is put in place of the default one.
    english = live(tmp_path, poster_language="en")
    assert artwork.resolve(tmp_path, english, "tmdb", "tv", "42")["poster"] is None


def test_a_season_prefers_its_own_poster_in_the_language_then_its_default(tmp_path, monkeypatch):
    calls = []
    own = {2: [{"file_path": "/s2-ja.jpg", "iso_639_1": "ja", "vote_average": 5.0}]}
    monkeypatch.setattr(metadata, "tmdb", source(calls, own))
    japanese = live(tmp_path, poster_language="ja")
    found = artwork.resolve(tmp_path, japanese, "tmdb", "tv", "42", season=2)
    assert found["poster"] == poster("s2-ja.jpg")
    # No Chinese poster for this season: its default poster, not the series' Chinese one.
    chinese = artwork.resolve(tmp_path, live(tmp_path), "tmdb", "tv", "42", season=2)
    assert chinese["poster"] == poster("s2-default.jpg")
    # A season with neither follows the series.
    third = artwork.resolve(tmp_path, live(tmp_path), "tmdb", "tv", "42", season=3)
    assert third["poster"] == poster("zh-cn.jpg")
    # Every answer is kept: asking again costs nothing.
    asked = len(calls)
    artwork.resolve(tmp_path, japanese, "tmdb", "tv", "42", season=2)
    assert len(calls) == asked


def test_lookup_lets_only_the_first_season_fall_back_to_the_series(tmp_path, monkeypatch):
    calls = []
    own = {2: [{"file_path": "/s2-zh.jpg", "iso_639_1": "zh", "vote_average": 1.0}]}
    monkeypatch.setattr(metadata, "tmdb", source(calls, own))
    config = live(tmp_path)
    assert posters.lookup(config, "tmdb", "tv", "42") == {
        "zh": poster("zh-cn.jpg"),
        "ja": poster("ja.jpg"),
        "en": None,
    }
    assert posters.lookup(config, "tmdb", "tv", "42", 1)["ja"] == poster("ja.jpg")
    # The series poster would show the first season on the second one's card.
    assert posters.lookup(config, "tmdb", "tv", "42", 2) == {
        "zh": poster("s2-zh.jpg"),
        "ja": None,
        "en": None,
    }
    # Remembered for a week.
    asked = len(calls)
    posters.lookup(config, "tmdb", "tv", "42", 2)
    assert len(calls) == asked
    # A season TMDB does not list is remembered as having none, not asked about again.
    assert posters.lookup(config, "tmdb", "tv", "42", 9) == {"zh": None, "ja": None, "en": None}
    asked = len(calls)
    posters.lookup(config, "tmdb", "tv", "42", 9)
    assert len(calls) == asked
    # A film has no seasons.
    assert posters._ref("tmdb", "movie", 7, 3) == ("tmdb", "movie", "7", None)


def test_tvdb_posters_carry_their_language(tmp_path, monkeypatch):
    def tvdb(config, path, **params):
        assert path == "/series/81/extended"
        return {
            "data": {
                "artworks": [
                    {"type": 2, "image": "/banners/v4/poster-jpn.jpg", "language": "jpn", "score": 4},
                    {"type": 2, "image": "/banners/v4/poster-eng.jpg", "language": "eng", "score": 9},
                    {"type": 14, "image": "/banners/v4/movie-poster.jpg", "language": "eng"},
                ]
            }
        }

    monkeypatch.setattr(metadata, "tvdb", tvdb)
    config = {"mode": "live", "tvdb_key": "key", "data_dir": tmp_path, "poster_language": "ja"}
    found = artwork.resolve(tmp_path, config, "tvdb", "tv", "81")
    assert found["poster"] == "https://artworks.thetvdb.com/banners/v4/poster-jpn.jpg"
    # TheTVDB does not sort season posters by language.
    assert posters.lookup(config, "tvdb", "tv", "81", 2) == {"zh": None, "ja": None, "en": None}


def collection(cid, source_id, poster_url="https://image.tmdb.org/t/p/w342/old.jpg"):
    work = dict(provider="tmdb", kind="tv", source_id=source_id, title="T", poster=poster_url)
    return {"id": cid, "work": work}


def test_the_library_shows_known_posters_and_leaves_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(metadata, "tmdb", source([]))
    config = live(tmp_path, poster_language="ja")
    posters.lookup(config, "tmdb", "tv", "42")
    items = [collection("a", 42), collection("b", 43), {"id": "c", "work": {"provider": "x"}}]
    original = items[0]["work"]
    out = posters.apply_collections(config, items)
    assert out[0]["work"]["poster"] == poster("ja.jpg")
    # The scraped poster stays as the one to fall back to; the stored record is not touched.
    assert out[0]["work"]["poster_fallback"] == "https://image.tmdb.org/t/p/w342/old.jpg"
    assert original["poster"].endswith("/old.jpg") and "poster_fallback" not in original
    # Not looked up yet (and the suite does not look anything up in the background).
    assert out[1]["work"]["poster"].endswith("/old.jpg")
    # English has no poster for 42: the scraped one stays.
    out = posters.apply_collections(live(tmp_path, poster_language="en"), [collection("a", 42)])
    assert out[0]["work"]["poster"].endswith("/old.jpg")


def test_posters_not_known_yet_are_looked_up_in_the_background(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    asked = []

    def slow(config, provider, kind, source_id, season=None, *, patient=True):
        asked.append((provider, kind, source_id, season, patient))
        started.set()
        release.wait(5)
        if source_id == "44":
            raise CatalogError("无法连接上游数据源", 503)
        metadata.memo_put(config, posters._key((provider, kind, source_id, season)), {"zh": "u"})
        return {"zh": "u"}

    monkeypatch.setattr(posters, "lookup", slow)
    monkeypatch.setattr(posters, "BACKGROUND", True)
    config = live(tmp_path)
    refs = [("tmdb", "tv", "43", None)]
    assert posters._known(config, refs) == ({}, True)
    assert started.wait(5)
    # Asked once, without waiting on a source that is down.
    assert posters._known(config, refs) == ({}, True)
    release.set()
    for _ in range(100):
        if not posters._inflight:
            break
        threading.Event().wait(0.05)
    assert posters._known(config, refs) == ({refs[0]: {"zh": "u"}}, False)
    assert asked == [("tmdb", "tv", "43", None, False)]
    # A lookup that fails is not repeated on every poll.
    failing = [("tmdb", "tv", "44", None)]
    posters._known(config, failing)
    for _ in range(100):
        if not posters._inflight:
            break
        threading.Event().wait(0.05)
    assert posters._known(config, failing) == ({}, False)
    assert [a[2] for a in asked].count("44") == 1
    # Nothing is asked of a source that is not set up.
    assert posters._known(live(tmp_path, tmdb_token=""), [("tmdb", "tv", "45", None)]) == ({}, False)


def map_subjects(root, rows):
    with db_at(root) as con:
        con.executemany(
            "INSERT INTO community VALUES(?,?)",
            ((sid, json.dumps({"targets": targets})) for sid, targets in rows.items()),
        )


def test_wall_cards_follow_the_matched_season_and_japanese_keeps_bangumi(tmp_path, monkeypatch):
    own = {2: [{"file_path": "/s2-zh.jpg", "iso_639_1": "zh"}]}
    monkeypatch.setattr(metadata, "tmdb", source([], own))
    map_subjects(
        tmp_path,
        {
            1: [{"type": "tv", "id": 42, "season": 1}],
            2: [{"type": "tv", "id": 42, "season": 2}],
            3: [{"type": "tv", "id": 42, "season": 3}],
        },
    )
    config = live(tmp_path)
    for season in (1, 2, 3):
        posters.lookup(config, "tmdb", "tv", "42", season)
    bangumi = "https://lain.bgm.tv/pic/cover/l/x.jpg"
    cards = [dict(subject_id=sid, poster=bangumi) for sid in (1, 2, 3, 4)]
    assert posters.apply_cards(tmp_path, config, cards) is False
    assert [card["poster"] for card in cards] == [
        poster("zh-cn.jpg"),
        poster("s2-zh.jpg"),
        bangumi,  # No poster of its own: the Bangumi cover stays.
        bangumi,  # Not matched to a work.
    ]
    assert cards[0]["poster_fallback"] == bangumi and "poster_fallback" not in cards[2]
    # Bangumi's covers are the Japanese originals.
    cards = [dict(subject_id=1, poster=bangumi)]
    posters.apply_cards(tmp_path, live(tmp_path, poster_language="ja"), cards)
    assert cards[0]["poster"] == bangumi


def test_home_shelves_change_library_items_too(tmp_path, monkeypatch):
    monkeypatch.setattr(metadata, "tmdb", source([]))
    config = live(tmp_path, poster_language="ja")
    posters.lookup(config, "tmdb", "tv", "42")
    item = dict(
        subject_id=None,
        work=dict(provider="tmdb", kind="tv", source_id="42"),
        poster="https://image.tmdb.org/t/p/w342/old.jpg",
        poster_fallback=None,
    )
    page = posters.apply_spotlight(
        tmp_path, config, dict(hero=[], shelves=[dict(items=[item])])
    )
    assert page["shelves"][0]["items"][0]["poster"] == poster("ja.jpg")


def test_poster_language_setting_is_validated(tmp_path):
    config = defaults(tmp_path, "demo")
    assert config["poster_language"] == "zh"
    assert validated(config, {"poster_language": "en"})["poster_language"] == "en"
    with pytest.raises(SettingsError, match="海报语言无效"):
        validated(config, {"poster_language": "off"})
