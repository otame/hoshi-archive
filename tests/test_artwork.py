import base64
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.catalog import artwork, fixtures, metadata, router, showcase
from backend.catalog.common import CatalogError, db_at

pytestmark = pytest.mark.integration

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    app.state.data_dir = tmp_path
    app.state.config = lambda: {"mode": "demo"}
    app.include_router(router, prefix="/api")
    return TestClient(app)


@pytest.fixture(autouse=True)
def no_pause():
    artwork._paused_until.clear()
    yield
    artwork._paused_until.clear()


@pytest.fixture
def trigger(monkeypatch):
    """The scraped showcase instead of the fictional records."""
    monkeypatch.setattr(fixtures, "PACK", "showcase")


# 斩服少女 (Kill la Kill) as TMDB and TheTVDB know it.
KLK, KLK_TVDB = "60728", "272074"


def live(tmp_path, **extra):
    return {"mode": "live", "tmdb_token": "test", "data_dir": tmp_path, **extra}


def tmdb_images(config, path, **params):
    assert path == "/tv/42/images"
    # Chinese, Japanese, English and textless art are asked for in one request.
    assert params == {"include_image_language": "zh,ja,en,null"}
    return {
        "logos": [
            {"file_path": "/english.png", "iso_639_1": "en", "vote_average": 9.0, "width": 800},
            {"file_path": "/japanese.png", "iso_639_1": "ja", "vote_average": 5.0, "width": 900},
            {"file_path": "/taiwan.png", "iso_639_1": "zh", "iso_3166_1": "TW", "vote_average": 8.0},
            {"file_path": "/mainland.svg", "iso_639_1": "zh", "iso_3166_1": "CN", "vote_average": 2.0},
            {"file_path": "../../etc/passwd", "iso_639_1": "zh"},
            "not an image",
        ],
        "backdrops": [
            {"file_path": "/titled.jpg", "iso_639_1": "en", "vote_average": 9.5, "width": 3840},
            {"file_path": "/clean.jpg", "iso_639_1": None, "vote_average": 6.0, "width": 1920},
        ],
    }


def test_tmdb_logos_follow_the_language_preference_and_backdrops_prefer_textless(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(metadata, "tmdb", tmdb_images)
    found = artwork.resolve(tmp_path, live(tmp_path), "tmdb", "tv", "42", detail=True)
    # Vector logos are requested rasterised; unsafe paths never become URLs.
    assert found["logo"] == "https://image.tmdb.org/t/p/w500/mainland.png"
    assert [item["url"].rsplit("/", 1)[1] for item in found["logos"]] == [
        "mainland.png",
        "taiwan.png",
        "japanese.png",
        "english.png",
    ]
    assert found["backdrop"] == "https://image.tmdb.org/t/p/w1280/clean.jpg"
    assert found["backdrop_full"] == "https://image.tmdb.org/t/p/original/clean.jpg"
    assert found["logo_mode"] == "auto" and found["notice"] == ""

    japanese = artwork.resolve(tmp_path, live(tmp_path, title_logo="ja"), "tmdb", "tv", "42")
    assert japanese["logo"].endswith("/japanese.png")
    off = artwork.resolve(tmp_path, live(tmp_path, title_logo="off"), "tmdb", "tv", "42")
    assert off["logo"] is None and off["backdrop"].endswith("/clean.jpg")


def test_candidates_are_cached_and_a_failing_source_is_not_asked_again_in_bulk(
    tmp_path, monkeypatch
):
    calls = []

    def flaky(config, path, **params):
        calls.append(path)
        if path == "/tv/7/images":
            raise CatalogError("无法连接上游数据源，请检查连接后重试", 503)
        return {"logos": [{"file_path": "/logo42.png", "iso_639_1": "zh"}], "backdrops": []}

    monkeypatch.setattr(metadata, "tmdb", flaky)
    config = live(tmp_path)
    assert artwork.resolve(tmp_path, config, "tmdb", "tv", "42")["logo"].endswith("/logo42.png")
    assert calls == ["/tv/42/images"]

    # A page of several works gives up on the source after its first refusal …
    found = artwork.resolve_many(
        tmp_path, config, [("tmdb", "tv", "7"), ("tmdb", "tv", "8"), ("tmdb", "tv", "42")], workers=1
    )
    assert calls == ["/tv/42/images", "/tv/7/images"]
    assert found[("tmdb", "tv", "7")]["logo"] is None
    assert found[("tmdb", "tv", "42")]["logo"].endswith("/logo42.png")
    # … while opening one work still tries, and reports why nothing came back.
    detail = artwork.resolve(tmp_path, config, "tmdb", "tv", "7", detail=True)
    assert calls[-1] == "/tv/7/images" and "无法连接" in detail["notice"]


def test_the_home_page_uses_cached_artwork_and_refreshes_it_behind_the_scenes(tmp_path, monkeypatch):
    version, release = ["old"], threading.Event()

    def images(config, path, **params):
        if version[0] == "new":
            assert release.wait(5)
        return {"logos": [], "backdrops": [{"file_path": f"/{version[0]}.jpg", "iso_639_1": None}]}

    monkeypatch.setattr(metadata, "tmdb", images)
    config, ref = live(tmp_path), ("tmdb", "tv", "42")

    def backdrop():
        found = artwork.resolve_many(tmp_path, config, [ref], nonblocking=True)
        return found[ref]["backdrop"].rsplit("/", 1)[1]

    # 从没取过的稍等一下，第一次打开首页就有横幅。
    assert backdrop() == "old.jpg"
    # 过期的先照旧用着，不等上游；取到新的以后换上。
    with db_at(tmp_path) as con:
        con.execute("UPDATE metadata_cache SET updated=updated-?", (2 * 24 * 3600,))
    version[0] = "new"
    assert backdrop() == "old.jpg"
    release.set()
    deadline = time.monotonic() + 5
    while (seen := backdrop()) != "new.jpg" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen == "new.jpg"


def test_tvdb_clear_logos_and_tmdb_fallback(tmp_path, monkeypatch):
    def tvdb(config, path, **params):
        assert path == "/series/81/extended"
        return {
            "data": {
                "seasons": [
                    {"number": 1, "type": {"type": "dvd"}, "image": "/banners/v4/dvd-1.jpg"},
                    {"number": 1, "type": {"type": "official"}, "image": "/banners/v4/aired-1.jpg"},
                    {"number": 2, "type": {"type": "official"}, "image": None},
                    {"number": 3, "image": "/banners/v4/untyped.jpg"},
                ],
                "artworks": [
                    {"type": 23, "image": "https://artworks.thetvdb.com/banners/v4/logo-eng.png", "language": "eng", "score": 3},
                    {"type": 23, "image": "/banners/v4/logo-jpn.png", "language": "jpn", "score": 1},
                    {"type": 3, "image": "https://artworks.thetvdb.com/banners/v4/back.jpg", "language": None},
                    {"type": 2, "image": "https://artworks.thetvdb.com/banners/v4/poster.jpg"},
                    {"type": 25, "image": "https://artworks.thetvdb.com/banners/v4/movie-logo.png"},
                ]
            }
        }

    monkeypatch.setattr(metadata, "tvdb", tvdb)
    config = {"mode": "live", "tvdb_key": "key", "data_dir": tmp_path, "title_logo": "ja"}
    found = artwork.resolve(tmp_path, config, "tvdb", "tv", "81", detail=True)
    assert found["logo"] == "https://artworks.thetvdb.com/banners/v4/logo-jpn.png"
    assert [item["language"] for item in found["logos"]] == ["ja", "en"]
    assert found["backdrop"].endswith("/back.jpg") and len(found["backdrops"]) == 1
    assert artwork.season_posters(config, "tvdb", "tv", "81") == {
        "1": "https://artworks.thetvdb.com/banners/v4/aired-1.jpg"
    }
    assert artwork.season_posters(config, "tvdb", "movie", "81") == {}

    # No clear logo on TheTVDB: the linked TMDB entry supplies one.
    monkeypatch.setattr(metadata, "tvdb", lambda *a, **k: {"data": {"artworks": []}})
    monkeypatch.setattr(metadata, "get_work", lambda *a: {"external_ids": {"tmdb": "42"}})
    monkeypatch.setattr(metadata, "tmdb", tmdb_images)
    config = {**live(tmp_path), "tvdb_key": "key"}
    assert artwork.resolve(tmp_path, config, "tvdb", "tv", "82")["logo"].endswith("/mainland.png")


def test_manual_choice_custom_upload_and_reset(client, trigger):
    base = f"/api/works/tmdb/tv/{KLK}/artwork"
    scraped = showcase.artwork("tmdb", "tv", KLK)
    chinese = next(item for item in scraped["logos"] if item["language"] == "zh")
    japanese = next(item for item in scraped["logos"] if item["language"] == "ja")
    auto = client.get(base, params={"detail": True}).json()
    assert auto["logo"] == chinese["url"] and auto["logo_mode"] == "auto"
    assert auto["logo"].startswith("https://image.tmdb.org/t/p/w500/")
    assert [item["language"] for item in auto["logos"]][:2] == ["zh", "ja"]
    assert auto["backdrop"].startswith("https://image.tmdb.org/t/p/w1280/")
    assert not auto["backdrop_custom"]
    # The same work is reachable through its TheTVDB id.
    assert client.get(f"/api/works/tvdb/tv/{KLK_TVDB}/artwork").json()["logo"] == auto["logo"]

    picked = client.put(base, json={"logo_mode": "image", "logo_url": japanese["url"]})
    assert picked.status_code == 200 and picked.json()["logo"] == japanese["url"]
    # Changing only the backdrop keeps the chosen logo.
    stored = client.post(
        "/api/artwork/custom", files={"file": ("backdrop.png", PNG, "image/png")}
    ).json()["url"]
    both = client.put(base, json={"backdrop_url": stored}).json()
    assert both["logo"] == japanese["url"] and both["backdrop"] == stored
    assert both["backdrop_custom"] is True
    served = client.get(stored)
    assert served.status_code == 200 and served.content == PNG
    assert served.headers["content-type"] == "image/png"
    assert served.headers["x-content-type-options"] == "nosniff"

    text = client.put(base, json={"logo_mode": "text"}).json()
    assert text["logo"] is None and text["logo_mode"] == "text" and text["backdrop"] == stored
    reset = client.put(base, json={"logo_mode": "auto", "backdrop_url": ""}).json()
    assert reset["logo"] == auto["logo"] and reset["backdrop"] == auto["backdrop"]
    assert client.get(base).json()["logo_mode"] == "auto"


def test_a_season_has_its_own_poster_and_follows_the_series_for_the_rest(client):
    # 虚构条目里只有这一部的第二季另有一张主视觉。
    base = "/api/works/tmdb/tv/900001/artwork"
    second = client.get(base, params={"season": 2}).json()
    assert second["season"] == 2 and second["poster"] == "/art/cover-5.jpg"
    assert second["own_logo"] is False and second["own_backdrop"] is False
    # 元数据源没有这一季的海报时为 null，页面接着用整部作品的。
    assert client.get(base, params={"season": 1}).json()["poster"] is None
    # 不说哪一季，就是整部作品：没有季的字段；虚构条目没有按语言分的海报。
    whole = client.get(base, params={"detail": True}).json()
    assert "season" not in whole and whole["poster"] is None
    assert whole["logo"] is None and whole["backdrop"] is None and whole["logos"] == []
    assert client.get("/api/works/tvdb/tv/810001/artwork?season=2").json()["poster"] == (
        "/art/cover-5.jpg"
    )
    # 电影没有季可分。
    assert "season" not in client.get("/api/works/tmdb/movie/900002/artwork?season=2").json()
    assert client.get(base, params={"season": -1}).status_code == 422


def test_a_logo_and_backdrop_picked_for_one_season_leave_the_series_alone(client, trigger):
    base = f"/api/works/tmdb/tv/{KLK}/artwork"
    scraped = showcase.artwork("tmdb", "tv", KLK)
    chinese = next(item for item in scraped["logos"] if item["language"] == "zh")
    japanese = next(item for item in scraped["logos"] if item["language"] == "ja")
    other = scraped["backdrops"][-1]["url"]
    auto = client.get(base).json()
    assert auto["logo"] == chinese["url"] and auto["backdrop"] != other

    picked = client.put(
        base, params={"season": 2}, json={"logo_mode": "image", "logo_url": japanese["url"]}
    ).json()
    assert picked["logo"] == japanese["url"] and picked["own_logo"] is True
    assert picked["own_backdrop"] is False and picked["backdrop"] == auto["backdrop"]
    assert picked["logos"]  # 和整部作品的选择一样，回的是带候选的那一份
    # 整部作品和别的季没有变。
    assert client.get(base).json()["logo"] == chinese["url"]
    assert client.get(base, params={"season": 1}).json()["logo"] == chinese["url"]

    # 整部作品改成文字标题：没单独选过的季跟着变，第二季还是它自己的。
    assert client.put(base, json={"logo_mode": "text"}).json()["logo"] is None
    assert client.get(base, params={"season": 1}).json()["logo"] is None
    assert client.get(base, params={"season": 2}).json()["logo"] == japanese["url"]

    # 横幅同样可以只给这一季；只改横幅不动这一季的 Logo。
    both = client.put(base, params={"season": 2}, json={"backdrop_url": other}).json()
    assert both["backdrop"] == other and both["own_backdrop"] is True
    assert both["logo"] == japanese["url"]
    assert client.get(base).json()["backdrop"] == auto["backdrop"]

    # 交还给整部作品：Logo 用 inherit，横幅留空。
    back = client.put(
        base, params={"season": 2}, json={"logo_mode": "inherit", "backdrop_url": ""}
    ).json()
    assert back["logo"] is None and back["logo_mode"] == "text"
    assert back["own_logo"] is False and back["own_backdrop"] is False
    assert back["backdrop"] == auto["backdrop"]
    # inherit 只对某一季有意义。
    assert client.put(base, json={"logo_mode": "inherit"}).status_code in (400, 422)
    unsafe = client.put(
        base, params={"season": 2}, json={"logo_mode": "image", "logo_url": "http://x/l.png"}
    )
    assert unsafe.status_code in (400, 422)


def test_season_posters_come_from_the_source_and_never_hold_up_the_rest(tmp_path, monkeypatch):
    calls = []

    def tmdb(config, path, **params):
        calls.append(path)
        if path == "/tv/42/images":
            return tmdb_images(config, path, **params)
        if path == "/tv/7":
            raise CatalogError("无法连接上游数据源，请检查连接后重试", 503)
        if path.startswith("/tv/42/season/"):
            return {"posters": []}  # 没有按语言分的季海报：用元数据源默认的那张。
        assert path == "/tv/42"
        return {
            "seasons": [
                {"season_number": 0, "poster_path": "/specials.jpg"},
                {"season_number": 1, "poster_path": "/first.jpg"},
                {"season_number": 2, "poster_path": None},
                {"season_number": 3, "poster_path": "../../etc/passwd"},
                {"season_number": True, "poster_path": "/bool.jpg"},
                "not a season",
            ]
        }

    monkeypatch.setattr(metadata, "tmdb", tmdb)
    config = live(tmp_path)
    first = artwork.resolve(tmp_path, config, "tmdb", "tv", "42", season=1)
    assert first["poster"] == "https://image.tmdb.org/t/p/w342/first.jpg"
    assert first["logo"].endswith("/mainland.png")
    assert artwork.resolve(tmp_path, config, "tmdb", "tv", "42", season=0)["poster"].endswith(
        "/specials.jpg"
    )
    # 没有海报的季、不像图片地址的路径都不算。
    assert artwork.resolve(tmp_path, config, "tmdb", "tv", "42", season=2)["poster"] is None
    assert artwork.resolve(tmp_path, config, "tmdb", "tv", "42", season=3)["poster"] is None
    # 各季的海报一次取回、记下来，换季不再问。
    assert calls.count("/tv/42") == 1
    # 取不到季海报时，Logo 和横幅照常给。
    calls.clear()
    monkeypatch.setattr(
        metadata,
        "tmdb",
        lambda config, path, **params: (
            tmdb(config, path, **params) if path == "/tv/7" else {"logos": [], "backdrops": []}
        ),
    )
    failed = artwork.resolve(tmp_path, config, "tmdb", "tv", "7", season=1)
    assert failed["poster"] is None and failed["season"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"logo_mode": "image", "logo_url": "javascript:alert(1)"},
        {"logo_mode": "image", "logo_url": "https://user:pw@example.com/logo.png"},
        {"logo_mode": "image", "logo_url": "/api/artwork/custom/../../secret.png"},
        {"logo_mode": "image"},
        {"backdrop_url": "data:image/png;base64,AAAA"},
        {"logo_mode": "sparkles"},
    ],
)
def test_unsafe_choices_are_refused(client, payload):
    response = client.put("/api/works/tmdb/tv/900022/artwork", json=payload)
    assert response.status_code in (400, 422)
    found = client.get("/api/works/tmdb/tv/900022/artwork").json()
    assert found["logo_mode"] == "auto" and found["backdrop"] is None


def upload(client, raw, name="image.bin"):
    return client.post(
        "/api/artwork/custom", files={"file": (name, raw, "application/octet-stream")}
    )


def test_uploads_must_be_real_images_within_the_raw_size_limit(client):
    assert upload(client, b"<svg onload=alert(1)>").status_code == 422
    assert upload(client, b"").status_code == 422
    assert client.post("/api/artwork/custom", files={"other": ("a.png", PNG)}).status_code == 422
    assert upload(client, b"RIFF\x10\0\0\0WEBPVP8 ").json()["url"].endswith(".webp")
    assert client.get("/api/artwork/custom/..%2F..%2Fcatalog.sqlite3").status_code == 404
    assert client.get("/api/artwork/custom/" + "0" * 32 + ".png").status_code == 404

    exact = PNG + b"\0" * (artwork.UPLOAD_LIMIT - len(PNG))
    assert upload(client, exact, "exact.png").json()["url"].endswith(".png")
    over = upload(client, exact + b"\0", "over.png")
    assert over.status_code == 413 and over.json() == {"detail": "图片不能超过 4 MiB"}


def test_legacy_base64_upload_is_still_accepted(client):
    """已弃用：打开得早的页面还会把图片 base64 编码后放进 JSON。"""

    def send(raw):
        return client.post(
            "/api/artwork/custom", json={"content_base64": base64.b64encode(raw).decode()}
        )

    stored = send(PNG).json()["url"]
    assert client.get(stored).content == PNG
    assert send(b"GIF89a" + b"\0" * 20).status_code == 422
    assert client.post("/api/artwork/custom", json={"content_base64": "not base64!"}).status_code == 422


def test_spotlight_leads_with_key_art_and_builds_shelves(client, trigger):
    page = client.get("/api/spotlight").json()
    hero = page["hero"]
    assert 3 <= len(hero) <= 6
    assert all(item["backdrop"] and item["logo"] for item in hero), "shows with key art lead"
    klk = next(item for item in hero if item["title"] == "斩服少女")
    assert klk["work"] == {"provider": "tmdb", "kind": "tv", "source_id": KLK}
    assert showcase.targets_of(int(klk["href"].removeprefix("#/subjects/"))) == [
        {"type": "tv", "id": int(KLK), "season": 1}
    ]
    assert klk["label"] == "当季在播" and "本能字学院" in klk["overview"]
    assert klk["logo"].startswith("https://image.tmdb.org/")
    # Two wall entries of one work do not both take a slide.
    works = [tuple(item["work"].values()) for item in hero if item["work"]]
    assert len(works) == len(set(works))
    shelves = {shelf["key"]: shelf for shelf in page["shelves"]}
    assert shelves["top"]["style"] == "ranked" and len(shelves["top"]["items"]) <= 10
    assert "ready" not in shelves, "nothing is ready yet: no shelf for it"
    # This is where shows are picked up, so every slide says where it stands.
    assert {item["status"]["state"] for item in hero} == {"new"}

    # A manual pick shows up on the home page too.
    japanese = next(
        item["url"] for item in showcase.artwork("tmdb", "tv", KLK)["logos"] if item["language"] == "ja"
    )
    client.put(
        f"/api/works/tmdb/tv/{KLK}/artwork", json={"logo_mode": "image", "logo_url": japanese}
    )
    again = client.get("/api/spotlight").json()["hero"]
    assert next(i for i in again if i["title"] == "斩服少女")["logo"] == japanese


def test_fictional_spotlight_falls_back_to_posters(client):
    hero = client.get("/api/spotlight").json()["hero"]
    assert hero and all(item["logo"] is None and item["backdrop"] is None for item in hero)
    assert all(item["poster"] for item in hero)
