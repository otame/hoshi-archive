"""修改点 7: RSS sources for new-anime tracking, the airing wall and the one-click site check."""

import base64
import threading
import time
from datetime import date
from pathlib import Path
from urllib.request import Request

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import site_checks
from backend.app import create_app
from backend.catalog import discovery
from backend.catalog.common import CatalogError
from backend.settings import PROXY_HOSTS, defaults
from backend.tracking import feeds
from backend.tracking.service import _normalize_feeds
from backend.transfers.torrents import TransferError
from backend.transfers.transport import SafeRedirect

TITLE = "[SweetSub&amp;LoliHouse] 冰之城墙 / Koori no Jouheki - 23 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]"

ANIBT_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:anibt="https://anibt.net/xmlns/rss/1.0/">
  <channel>
    <title>AniBT Anime Releases - Search: 冰之城墙</title>
    <item>
      <title>{TITLE}</title>
      <link>https://anibt.net/release/rel_VhZoZSUW3jM0</link>
      <guid isPermaLink="false">rel_VhZoZSUW3jM0</guid>
      <pubDate>Sat, 28 Nov 2026 02:32:52 +0800</pubDate>
      <anibt:type>anime</anibt:type>
      <anibt:torrentUrl>https://anibt.net/api/torrent/rel_VhZoZSUW3jM0.torrent</anibt:torrentUrl>
      <anibt:groupName>LoliHouse</anibt:groupName>
      <anibt:fileSize>546552966</anibt:fileSize>
      <description><![CDATA[<p>来源: <a href="https://nyaa.si/view/2191036">nyaa</a></p>]]></description>
      <torrent xmlns="https://anibt.moe/xmlns/0.1/">
        <link>https://anibt.net/release/rel_VhZoZSUW3jM0</link>
        <contentLength>546552966</contentLength>
        <pubDate>2026-11-28T02:32:52+08:00</pubDate>
        <infohash>C185B5B9F85BD994212287C9917E491399527E98</infohash>
      </torrent>
      <enclosure url="https://anibt.net/api/torrent/rel_VhZoZSUW3jM0.torrent" length="546552966" type="application/x-bittorrent" />
    </item>
    <item>
      <title>[Evil] forged enclosure</title>
      <guid isPermaLink="false">rel_evil</guid>
      <enclosure url="https://evil.example/x.torrent" type="application/x-bittorrent" />
    </item>
  </channel>
</rss>
""".encode()

GARDEN_BTIH = "YGC3LOPYLPMZIIJCQ7EZC7SJCOMVE7UY"
ANIMEGARDEN_XML = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:animegarden="https://animes.garden/ns/rss/1.0"><channel><title>冰之城墙 最新动画资源</title><item><title>{TITLE}</title><link>https://animes.garden/detail/dmhy/731690</link><guid isPermaLink="true">https://animes.garden/detail/dmhy/731690</guid><pubDate>Fri, 27 Nov 2026 18:31:00 GMT</pubDate><enclosure url="magnet:?xt=urn:btih:{GARDEN_BTIH}&amp;dn=&amp;tr=http%3A%2F%2Ft.acg.rip%3A6699%2Fannounce" length="0" type="application/x-bittorrent"/></item></channel></rss>""".encode()


def _demo_config(tmp_path: Path) -> dict:
    cfg = defaults(tmp_path, "demo")
    cfg["mode"] = "demo"
    return cfg


# --- 1. AniBT / AnimeGarden 关键词订阅 ---------------------------------------------


def test_anibt_feed_reads_infohash_from_torrent_block_and_drops_foreign_enclosures():
    items = feeds.parse_tracking_feed(ANIBT_XML, "anibt")
    assert len(items) == 1
    item = items[0]
    assert item["title"].startswith("[SweetSub&LoliHouse] 冰之城墙")
    assert item["infohash"] == "c185b5b9f85bd994212287c9917e491399527e98"
    assert item["download_url"] == "https://anibt.net/api/torrent/rel_VhZoZSUW3jM0.torrent"
    assert item["detail_url"] == "https://anibt.net/release/rel_VhZoZSUW3jM0"
    assert item["size_bytes"] == 546552966
    assert item["published_at"].startswith("2026-11-28")
    assert item["group"] == "SweetSub&LoliHouse"


def test_animegarden_feed_decodes_base32_magnet_hash():
    items = feeds.parse_tracking_feed(ANIMEGARDEN_XML, "animegarden")
    assert len(items) == 1
    item = items[0]
    assert item["infohash"] == base64.b32decode(GARDEN_BTIH).hex()
    assert item["download_url"].startswith("magnet:?xt=urn:btih:" + GARDEN_BTIH)
    assert item["detail_url"] == "https://animes.garden/detail/dmhy/731690"
    # AnimeGarden writes length="0" and dmhy length="1": placeholders, not sizes.
    assert item["size_bytes"] is None


def test_dmhy_feed_placeholder_length_is_not_a_size():
    xml = f"""<rss><channel><item><title>{TITLE}</title>
    <link>http://share.dmhy.org/topics/view/731690_x.html</link>
    <enclosure url="magnet:?xt=urn:btih:{GARDEN_BTIH}" length="1" type="application/x-bittorrent" />
    </item></channel></rss>""".encode()
    assert feeds.parse_tracking_feed(xml, "dmhy", "https://share.dmhy.org/")[0]["size_bytes"] is None


def test_nyaa_feed_detail_is_the_view_page_not_the_comment_count():
    xml = f"""<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa" version="2.0"><channel><item>
    <title>{TITLE}</title><link>https://nyaa.si/download/2191036.torrent</link>
    <guid isPermaLink="true">https://nyaa.si/view/2191036</guid>
    <nyaa:infoHash>{"d" * 40}</nyaa:infoHash><nyaa:comments>2</nyaa:comments>
    </item></channel></rss>""".encode()
    item = feeds.parse_tracking_feed(xml, "nyaa", "https://nyaa.si/?page=rss&q=x")[0]
    assert item["download_url"] == "https://nyaa.si/download/2191036.torrent"
    assert item["detail_url"] == "https://nyaa.si/view/2191036"


def test_keyword_feed_urls_route_through_their_own_proxy_service():
    anibt = feeds.keyword_feed_url("anibt", "冰之城墙 1080p")
    garden = feeds.keyword_feed_url("animegarden", "冰之城墙")
    assert anibt.startswith("https://anibt.net/rss/magnets.xml?q=")
    assert garden.startswith("https://api.animes.garden/feed.xml?search=")
    assert "%E5%86%B0" in anibt and "%E5%86%B0" in garden
    assert {"anibt", "animegarden"} <= feeds.FEED_TYPES
    assert PROXY_HOSTS["anibt.net"] == "anibt"
    assert PROXY_HOSTS["api.animes.garden"] == "animegarden"
    assert {"anibt", "animegarden", "mikan"} <= set(defaults(Path("."), "demo")["proxy_services"])


def test_dmhy_keyword_feed_drops_the_hyphen_dmhy_rejects():
    from urllib.parse import parse_qs, urlsplit

    url = feeds.keyword_feed_url("dmhy", "物理魔法使-马修-")
    assert parse_qs(urlsplit(url).query) == {"keyword": ["物理魔法使-马修"]}
    # Only dmhy rejects it; other sources get the keyword unchanged.
    garden = feeds.keyword_feed_url("animegarden", "物理魔法使-马修-")
    assert parse_qs(urlsplit(garden).query)["search"] == ["物理魔法使-马修-"]


def test_normalize_feeds_accepts_new_sources_and_keeps_legacy_ones(tmp_path):
    cfg = _demo_config(tmp_path)
    out = _normalize_feeds(
        [
            {"type": "AniBT", "keyword": " 冰之城墙 LoliHouse "},
            {"type": "animegarden", "keyword": "冰之城墙"},
            {"type": "dmhy", "keyword": "冰之城墙"},
        ],
        cfg,
    )
    assert [(f["type"], f["keyword"]) for f in out] == [
        ("anibt", "冰之城墙 LoliHouse"),
        ("animegarden", "冰之城墙"),
        ("dmhy", "冰之城墙"),
    ]
    with pytest.raises(HTTPException) as empty:
        _normalize_feeds([{"type": "anibt", "keyword": "  "}], cfg)
    assert empty.value.status_code == 422
    with pytest.raises(HTTPException) as unknown:
        _normalize_feeds([{"type": "acgrip", "keyword": "x"}], cfg)
    assert "acgrip" in unknown.value.detail


# --- 3. Mikan 跳转与一键站点检测 ---------------------------------------------------


def test_mikan_mirror_may_redirect_to_its_sibling_but_not_elsewhere():
    assert {"mikanani.me", "mikanime.tv"} <= feeds._MIKAN_HOSTS
    handler = SafeRedirect(feeds._MIKAN_HOSTS)
    req = Request("https://mikanime.tv/RSS/Classic")
    moved = handler.redirect_request(req, None, 302, "Found", {}, "https://mikanani.me/rss/classic")
    assert moved.full_url == "https://mikanani.me/rss/classic"

    with pytest.raises(TransferError) as foreign:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/rss")
    assert foreign.value.code == "UPSTREAM_REDIRECT"
    assert "evil.example" in foreign.value.message
    # Plain HTTP or another port on the sibling is still a different origin.
    for target in ("http://mikanani.me/rss/classic", "https://mikanani.me:8443/rss"):
        with pytest.raises(TransferError):
            handler.redirect_request(req, None, 302, "Found", {}, target)
    # Without sibling hosts every cross-origin hop stays blocked.
    with pytest.raises(TransferError):
        SafeRedirect().redirect_request(req, None, 302, "Found", {}, "https://mikanani.me/rss/classic")


def test_site_check_reports_each_site_independently(monkeypatch, tmp_path):
    cfg = {
        **_demo_config(tmp_path),
        "mode": "live",
        "proxy_mode": "custom",
        "proxy_url": "http://127.0.0.1:7890",
        "proxy_services": ["mikan"],
    }

    def boom(config):
        raise TransferError("UPSTREAM_REDIRECT", "来源转向其他主机（evil.example）", 502)

    def crash(config):
        raise RuntimeError()

    seen = []
    checks = {service: (lambda config, s=service: (seen.append(config["probe_timeout"]), (True, s))[1]) for service, _ in site_checks.SITES}
    checks["mikan"] = boom
    checks["tvdb"] = crash
    monkeypatch.setattr(site_checks, "_CHECKS", checks)

    items = {row["service"]: row for row in site_checks.check_sites(cfg, "live")["items"]}
    assert list(items) == [service for service, _ in site_checks.SITES]
    assert items["mikan"]["ok"] is False
    assert items["mikan"]["message"] == "来源转向其他主机（evil.example）"
    assert items["mikan"]["route"] == "代理"
    assert items["tvdb"] == {**items["tvdb"], "ok": False, "message": "检测失败", "route": "直连"}
    assert items["bangumi"]["ok"] is True and items["bangumi"]["message"] == "bangumi"
    assert seen and set(seen) == {8}


def test_settings_test_sites_endpoint_in_demo_mode(tmp_path):
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False)
    client = TestClient(app)
    res = client.post(
        "/api/settings/test-sites",
        json={"draft": {"proxy_mode": "custom", "proxy_url": "http://127.0.0.1:7890", "proxy_services": ["anibt"]}},
    )
    assert res.status_code == 200
    items = res.json()["items"]
    assert [row["service"] for row in items] == [service for service, _ in site_checks.SITES]
    assert all(row["ok"] for row in items)
    routes = {row["service"]: row["route"] for row in items}
    assert routes["anibt"] == "代理" and routes["bangumi"] == "直连"

    bad = client.post("/api/settings/test-sites", json={"draft": ["not", "a", "dict"]})
    assert bad.status_code == 422


# --- 2. 当季在播海报墙 ---------------------------------------------------------------


def test_airing_wall_lists_recent_calendar_shows_and_filters_by_weekday(tmp_path):
    discovery._airing_cache.clear()
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False)
    client = TestClient(app)

    today = date.today()
    oldest = date.fromordinal(today.toordinal() - discovery._AIRING_WINDOW_DAYS).isoformat()
    newest = date.fromordinal(today.toordinal() + 14).isoformat()

    full = client.get("/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100")
    assert full.status_code == 200
    body = full.json()
    assert body["today_weekday"] == today.isoweekday()
    assert body["total"] == len(body["items"])
    for card in body["items"]:
        assert oldest <= card["date"] <= newest
        assert card["weekday"] == date.fromisoformat(card["date"]).isoweekday()

    for day in range(1, 8):
        picked = client.get(f"/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100&weekday={day}").json()
        assert all(card["weekday"] == day for card in picked["items"])
        assert picked["total"] == sum(card["weekday"] == day for card in body["items"])

    assert client.get("/api/discovery/airing?weekday=8").status_code == 422
    assert client.get("/api/discovery/airing?region=XX").status_code == 422


def test_airing_drops_long_running_shows_and_enriches_from_snapshot(monkeypatch, tmp_path):
    discovery._airing_cache.clear()
    today = date.today()
    recent = date.fromordinal(today.toordinal() - 30).isoformat()
    calendar = [
        {"subject_id": 1, "title": "新番", "original_title": "", "date": recent, "weekday": 3,
         "type": "TV", "regions": [], "poster": None, "score": 7.5, "votes": 100, "aliases": [], "enriched": False},
        {"subject_id": 2, "title": "长寿番", "original_title": "", "date": "1999-10-20", "weekday": 3,
         "type": "TV", "regions": [], "poster": None, "score": 8.0, "votes": 5000, "aliases": [], "enriched": False},
    ]
    monkeypatch.setattr(discovery, "_calendar_cards", lambda config: [dict(c) for c in calendar])
    monkeypatch.setattr(
        discovery,
        "_snapshot_cards",
        lambda root, ns, year: [{"subject_id": 1, "type": "WEB", "regions": ["JP"], "poster": "/art/p.jpg", "aliases": ["别名"]}],
    )
    config = {**_demo_config(tmp_path), "mode": "live"}
    out = discovery.airing(
        tmp_path, config, types="TV,WEB", region="JP", score_min=None, score_max=None,
        votes_min=0, sort="date_desc", limit=24,
    )
    assert [card["subject_id"] for card in out["items"]] == [1]
    assert out["items"][0]["type"] == "WEB"
    with pytest.raises(CatalogError):
        discovery.airing(
            tmp_path, config, types="TV", region="JP", score_min=None, score_max=None,
            votes_min=0, sort="date_desc", limit=24, weekday=9,
        )
    discovery._airing_cache.clear()


def test_an_outdated_calendar_is_served_while_a_fresh_one_is_fetched(monkeypatch, tmp_path):
    # The home page and 当季在播 read the calendar; neither should wait on Bangumi
    # each time the half-hour cache runs out.
    discovery._airing_cache.clear()
    today = date.today()
    fetches = []
    release = threading.Event()

    def calendar(config):
        fetches.append(1)
        if len(fetches) > 1:
            release.wait(10)
        return [{"subject_id": 1, "title": f"第 {len(fetches)} 版", "original_title": "",
                 "date": today.isoformat(), "weekday": today.isoweekday(), "type": "TV",
                 "regions": [], "poster": None, "score": None, "votes": 0, "aliases": [],
                 "enriched": False}]

    monkeypatch.setattr(discovery, "_calendar_cards", calendar)
    monkeypatch.setattr(discovery, "_snapshot_cards", lambda root, ns, year: [])
    config = {**_demo_config(tmp_path), "mode": "live"}
    cards, _ = discovery._airing_source(tmp_path, config, "live", False, today=today)
    assert cards[0]["title"] == "第 1 版"
    key = (str(tmp_path), "live")
    fetched, merged, day = discovery._airing_cache[key]
    discovery._airing_cache[key] = (fetched - discovery._AIRING_TTL - 1, merged, day)

    started = time.monotonic()
    cards, _ = discovery._airing_source(tmp_path, config, "live", False, today=today)
    assert cards[0]["title"] == "第 1 版"
    assert time.monotonic() - started < 2
    # Asking again while the fetch runs does not start another one.
    discovery._airing_source(tmp_path, config, "live", False, today=today)
    release.set()
    deadline = time.monotonic() + 10
    while discovery._airing_cache[key][1][0]["title"] != "第 2 版":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert len(fetches) == 2
    # 刷新 still waits for Bangumi.
    cards, _ = discovery._airing_source(tmp_path, config, "live", True, today=today)
    assert cards[0]["title"] == "第 3 版"
    discovery._airing_cache.clear()


def test_calendar_images_are_upgraded_to_https():
    assert discovery._https_image("http://lain.bgm.tv/pic/cover/c/1.jpg") == "https://lain.bgm.tv/pic/cover/c/1.jpg"
    assert discovery._https_image("http://evil.example/x.jpg") is None
    assert discovery._https_image("https://lain.bgm.tv/x.jpg") == "https://lain.bgm.tv/x.jpg"


def test_the_id_map_download_follows_the_tmdb_proxy_choice():
    # 直连不了 TMDB 的网络通常也直连不了 GitHub；对照表下不来，海报墙就对不上 TMDB 作品。
    from urllib.parse import urlsplit

    from backend.catalog import matching

    assert PROXY_HOSTS[urlsplit(matching._release).hostname] == "tmdb"
