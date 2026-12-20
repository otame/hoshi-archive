"""RSS 请求限制、来源校验、解析与隐私保护。"""

import base64
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from fastapi import HTTPException

from backend.clock import ManualClock
from backend.rate_limit import DomainRateLimiter, is_local_host, parse_retry_after
from backend.settings import PROXY_HOSTS, defaults, mask_feed_url, validated
from backend.tracking import feeds
from backend.tracking import service as tracking_service
from backend.tracking.service import _normalize_feeds
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http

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


def test_domain_rate_limiter_buckets_and_429_cooldown():
    clock = ManualClock(1_700_000_000.0)
    sleeps: list[float] = []

    def fake_sleep(dt: float):
        sleeps.append(dt)
        clock.advance(dt)

    limiter = DomainRateLimiter(
        clock=clock,
        defaults={"mikanani.me": (2.0, 2), "nyaa.si": (1.0, 1)},
        fallback=(2.0, 1),
        sleeper=fake_sleep,
    )

    # Burst of 2 on mikanani.me consumes tokens without sleeping.
    limiter.acquire("https://mikanani.me/RSS/Bangumi?bangumiId=1", timeout=5.0)
    limiter.acquire("https://mikanani.me/RSS/Bangumi?bangumiId=2", timeout=5.0)
    assert sleeps == []

    # Different domain (nyaa.si) is completely independent and does not block.
    limiter.acquire("https://nyaa.si/?page=rss&q=test", timeout=5.0)
    assert sleeps == []

    # Next mikanani.me acquire waits 0.5s (rate = 2.0 req/s).
    limiter.acquire("https://mikanani.me/RSS/Bangumi?bangumiId=3", timeout=5.0)
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(0.5, abs=0.02)

    # Timeout smaller than required wait raises RATE_LIMITED (503).
    with pytest.raises(TransferError) as exc_info:
        limiter.acquire("https://nyaa.si/?page=rss&q=second", timeout=0.05)
    assert exc_info.value.code == "RATE_LIMITED"
    assert exc_info.value.status == 503

    # 429 Retry-After imposes cooldown that blocks until elapsed.
    wait = parse_retry_after("12")
    assert wait == pytest.approx(12.0)
    limiter.note_retry_after("https://mikanani.me/RSS/Bangumi", wait)
    with pytest.raises(TransferError) as exc_429:
        limiter.acquire("https://mikanani.me/RSS/Bangumi", timeout=2.0)
    assert exc_429.value.code == "RATE_LIMITED"
    clock.advance(12.5)
    limiter.acquire("https://mikanani.me/RSS/Bangumi", timeout=1.0)

    # Numeric Retry-After parsing works too.
    assert parse_retry_after("45") == pytest.approx(45.0)

    # Local/private/Docker service hosts are completely exempt.
    from urllib.parse import urlsplit

    for local_url in (
        "http://127.0.0.1:8080/api/v2/app/version",
        "http://localhost:9696/api",
        "http://192.168.1.50:32400/status",
        "http://10.0.0.8:8080/api",
        "http://qbittorrent:8080/api/v2/torrents/info",
        "http://prowlarr:9696/api/v1/search",
        "http://[::1]:8080/api",
    ):
        assert is_local_host(urlsplit(local_url).hostname or "")
        limiter.acquire(local_url, timeout=0.001)
    assert not is_local_host("mikanani.me")

    # An injected clock only advances through the supplied sleeper.
    clock = ManualClock(1_791_000_000.0)
    lim = DomainRateLimiter(
        clock=clock,
        defaults={"mikanani.me": (1.0, 1.0)},
        sleeper=lambda _dt: None,
    )
    lim.acquire("https://mikanani.me/RSS/Bangumi", timeout=2.0)
    before = clock.now()
    with pytest.raises(TransferError) as exc_lim:
        lim.acquire("https://mikanani.me/RSS/Bangumi", timeout=2.0)
    assert exc_lim.value.code == "RATE_LIMITED"
    assert clock.now() == before

    # HTTP-date Retry-After uses injected clock, not wall-clock datetime.now().
    # 1_791_000_000.0 = Sat, 03 Oct 2026 04:00:00 GMT; +30s => 04:00:30 GMT.
    assert parse_retry_after("Sat, 03 Oct 2026 04:00:30 GMT", clock=clock) == pytest.approx(30.0, abs=1.0)


def test_http_get_conditional_304_and_429(monkeypatch):
    from backend.transfers import transport as transport_mod

    clock = ManualClock(1_700_000_000.0)
    limiter = DomainRateLimiter(clock=clock, defaults={"mikanani.me": (5.0, 5)}, sleeper=clock.advance)
    monkeypatch.setattr(transport_mod, "DOMAIN_LIMITER", limiter)

    captured_headers = {}

    class _FakeResp:
        def __init__(self, status: int, body: bytes, headers: dict):
            self.status = status
            self._buf = BytesIO(body)
            self.headers = headers

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakeOpener:
        def __init__(self, response):
            self.response = response

        def open(self, req, timeout=None):
            captured_headers.clear()
            captured_headers.update(dict(req.header_items()))
            if isinstance(self.response, HTTPError):
                raise self.response
            return self.response

    # 1) 200 OK returns body + ETag/Last-Modified.
    url = "https://mikanani.me/RSS/Bangumi?bangumiId=1"
    http = Http(direct=True)
    http.opener = _FakeOpener(
        _FakeResp(
            200,
            b"<rss/>",
            {"ETag": '"v1-abc"', "Last-Modified": "Wed, 01 Apr 2026 12:00:00 GMT"},
        )
    )
    status, body, etag, lm = http.get_conditional(url)
    assert status == 200
    assert body == b"<rss/>"
    assert etag == '"v1-abc"'
    assert lm == "Wed, 01 Apr 2026 12:00:00 GMT"

    # 2) 304 Not Modified passes conditional headers and returns zero-byte body.
    not_modified = HTTPError(url, 304, "Not Modified", {"ETag": '"v2"'}, BytesIO())
    http.opener = _FakeOpener(not_modified)
    status, body, etag, lm = http.get_conditional(
        url,
        etag='"v1-abc"',
        last_modified="Wed, 01 Apr 2026 12:00:00 GMT",
    )
    assert status == 304
    assert not_modified.closed
    assert body == b""
    assert etag == '"v2"'
    assert lm == "Wed, 01 Apr 2026 12:00:00 GMT"
    assert captured_headers.get("If-none-match") == '"v1-abc"'
    assert captured_headers.get("If-modified-since") == "Wed, 01 Apr 2026 12:00:00 GMT"

    # 3) 429 triggers DOMAIN_LIMITER.note_retry_after.
    limited = HTTPError(url, 429, "Too Many Requests", {"Retry-After": "9"}, BytesIO())
    http.opener = _FakeOpener(limited)
    with pytest.raises(TransferError) as exc_429:
        http.get_conditional(url)
    assert exc_429.value.code == "RATE_LIMITED"
    assert limited.closed
    with pytest.raises(TransferError) as exc_cool:
        limiter.acquire("https://mikanani.me/RSS/Bangumi", timeout=0.5)
    assert exc_cool.value.code == "RATE_LIMITED"


def test_rss_settings_and_feed_url_masking(tmp_path):
    base = defaults(tmp_path, "demo")
    assert base["mikan_base_url"] == "https://mikanani.me"
    assert base["rss_v2_enabled"] is False
    assert "720p" in base["rss_global_exclude"]
    assert base["rss_default_category"] == ""

    # Whitelisted mirror and mikan/rss proxy scopes are accepted.
    cfg = validated(
        base,
        {
            "mikan_base_url": "https://mikanime.tv/",
            "rss_global_exclude": "720p|合集",
            "rss_default_category": "anime-rss",
            "rss_v2_enabled": True,
            "proxy_services": ["bangumi", "mikan", "rss"],
        },
    )
    assert cfg["mikan_base_url"] == "https://mikanime.tv"
    assert cfg["rss_v2_enabled"] is True
    assert cfg["rss_default_category"] == "anime-rss"
    assert set(cfg["proxy_services"]) == {"bangumi", "mikan", "rss"}

    # Non-whitelisted Mikan base URL is rejected.
    with pytest.raises(HTTPException) as exc_url:
        validated(base, {"mikan_base_url": "https://evil.example.com"})
    assert exc_url.value.status_code == 422

    # Invalid regex and >500-char regex are rejected.
    with pytest.raises(HTTPException):
        validated(base, {"rss_global_exclude": "[unclosed"})
    with pytest.raises(HTTPException):
        validated(base, {"rss_global_exclude": "a" * 501})

    # Reject unsafe repetition in both service-wide and subscription filters.
    for evil in ("(a|aa)+", "(.*)+", "(a+)+", "([a-z]+)+", "(ab|a)+"):
        with pytest.raises(HTTPException) as exc:
            validated(base, {"rss_global_exclude": evil})
        assert exc.value.status_code == 422, evil
        with pytest.raises(HTTPException) as exc2:
            tracking_service._normalize_rules({"include_regex": evil})
        assert exc2.value.status_code == 422, evil

    # Legitimate anime filters remain accepted.
    assert validated(base, {"rss_global_exclude": "720p|合集|BIG5|招募"})["rss_global_exclude"]
    assert tracking_service._normalize_rules({"include_regex": "(CHS|简中).*1080p"})["include_regex"]

    # URL credential masking hides token/apikey while preserving safe params.
    masked = mask_feed_url(
        "https://mikanani.me/RSS/Bangumi?bangumiId=1234&token=secret123&apikey=k999&subgroupid=382"
    )
    assert "secret123" not in masked
    assert "k999" not in masked
    assert "bangumiId=1234" in masked
    assert "subgroupid=382" in masked
    assert "token=***" in masked


def public_resolver(host, port):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def test_custom_rss_ssrf_blocks_and_allows(monkeypatch):
    assert (
        feeds.validate_custom_rss_url("https://feeds.example.org/anime.xml", resolver=public_resolver)
        == "https://feeds.example.org/anime.xml"
    )

    bad_urls = [
        "http://feeds.example.org/anime.xml",                  # non-HTTPS
        "https://user:pass@feeds.example.org/anime.xml",       # embedded creds
        "https://feeds.example.org:8443/anime.xml",            # non-443 port
        "https://localhost/rss.xml",                           # localhost
        "https://127.0.0.1/rss.xml",                           # IPv4 loopback
        "https://10.0.0.1/rss.xml",                            # RFC1918
        "https://172.16.5.4/rss.xml",                          # RFC1918
        "https://192.168.1.1/rss.xml",                         # RFC1918
        "https://169.254.169.254/latest/meta-data/",           # AWS metadata link-local
        "https://[::1]/rss.xml",                               # IPv6 loopback
        "https://[::ffff:127.0.0.1]/rss.xml",                  # IPv4-mapped loopback
        "https://[fc00::1]/rss.xml",                           # IPv6 ULA
        "https://service.local/rss.xml",                       # .local domain
    ]
    for url in bad_urls:
        with pytest.raises(TransferError) as exc:
            feeds.validate_custom_rss_url(url, resolver=public_resolver)
        assert exc.value.code == "UNSAFE_FEED_URL", url

    # Dual-stack DNS returning one public and one private IP MUST be rejected.
    def mixed_resolver(host, port):
        return [
            (2, 1, 6, "", ("93.184.216.34", port)),
            (2, 1, 6, "", ("10.1.2.3", port)),
        ]

    with pytest.raises(TransferError) as exc_mixed:
        feeds.validate_custom_rss_url("https://rebind.example.org/rss.xml", resolver=mixed_resolver)
    assert exc_mixed.value.code == "UNSAFE_FEED_URL"

    # Redirect hopping to private IP MUST be rejected by _SafeCustomRedirect.
    from urllib import request as urlrequest

    redirect_handler = feeds._SafeCustomRedirect(public_resolver)
    base_req = urlrequest.Request("https://feeds.example.org/start.xml")
    with pytest.raises(TransferError) as exc_redir:
        redirect_handler.redirect_request(
            base_req,
            None,
            302,
            "Found",
            {},
            "https://127.0.0.1/internal.xml",
        )
    assert exc_redir.value.code == "UNSAFE_FEED_URL"

    # > 3 redirects MUST be rejected.
    hop_handler = feeds._SafeCustomRedirect(public_resolver)
    hop_handler._hops = 3
    with pytest.raises(TransferError) as exc_hops:
        hop_handler.redirect_request(
            base_req,
            None,
            302,
            "Found",
            {},
            "https://feeds.example.org/hop4.xml",
        )
    assert exc_hops.value.code == "UNSAFE_FEED_URL"

    # XXE payloads MUST be rejected before XML parsing.
    xxe_xml = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel/></rss>'
    with pytest.raises(TransferError) as exc_xxe:
        feeds.parse_tracking_feed(xxe_xml, "custom_rss")
    assert exc_xxe.value.code == "PARSE_FAILED"


def test_mikan_xml_parser_with_namespace_torrent_node():
    xml_body = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Mikan Project - Test</title>
    <item>
      <guid isPermaLink="false">mikan-item-01</guid>
      <link>https://mikanani.me/Home/Episode/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</link>
      <title>[\xe5\x96\xb5\xe8\x90\x8c\xe5\xa5\xb6\xe8\x8c\xb6\xe5\xb1\x8b] \xe6\xbd\xae\xe6\xb1\x90\xe7\x94\xb5\xe5\x8f\xb0 - 02v2 [1080p][WEB-DL][\xe7\xae\x80\xe4\xb8\xad\xe5\x86\x85\xe5\xb5\x8c]</title>
      <torrent xmlns="https://mikanani.me/0.1/">
        <link>https://mikanani.me/Home/Episode/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</link>
        <contentLength>429916160</contentLength>
        <pubDate>2026-10-10T15:30:00</pubDate>
      </torrent>
      <enclosure type="application/x-bittorrent" length="429916160"
                 url="https://mikanani.me/Download/20261010/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.torrent"/>
    </item>
  </channel>
</rss>
"""
    items = feeds.parse_tracking_feed(xml_body, "mikan")
    assert len(items) == 1
    it = items[0]
    assert it["guid"] == "mikan-item-01"
    assert it["infohash"] == "a" * 40
    assert it["size_bytes"] == 429916160
    assert it["published_at"].startswith("2026-10-10T15:30:00")
    assert it["download_url"].endswith(".torrent")
    assert "喵萌奶茶屋" in it["group"]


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


def test_keyword_feed_urls_encode_site_specific_queries_and_route_to_their_proxy():
    from urllib.parse import parse_qs, urlsplit
    anibt = feeds.keyword_feed_url("anibt", "冰之城墙 1080p")
    garden = feeds.keyword_feed_url("animegarden", "冰之城墙")
    assert anibt.startswith("https://anibt.net/rss/magnets.xml?q=")
    assert garden.startswith("https://api.animes.garden/feed.xml?search=")
    assert "%E5%86%B0" in anibt and "%E5%86%B0" in garden
    assert {"anibt", "animegarden"} <= feeds.FEED_TYPES
    assert PROXY_HOSTS["anibt.net"] == "anibt"
    assert PROXY_HOSTS["api.animes.garden"] == "animegarden"
    assert {"anibt", "animegarden", "mikan"} <= set(defaults(Path("."), "demo")["proxy_services"])


    url = feeds.keyword_feed_url("dmhy", "物理魔法使-马修-")
    assert parse_qs(urlsplit(url).query) == {"keyword": ["物理魔法使-马修"]}
    # Only dmhy rejects it; other sources get the keyword unchanged.
    garden = feeds.keyword_feed_url("animegarden", "物理魔法使-马修-")
    assert parse_qs(urlsplit(garden).query)["search"] == ["物理魔法使-马修-"]


def test_normalize_feeds_accepts_new_sources_and_keeps_legacy_ones(tmp_path):
    cfg = defaults(tmp_path, "demo")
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


def test_custom_rss_rejects_oversized_chunked_streams():
    class _ChunkedOverLimitResp:
        status = 200
        headers = {}

        def __init__(self):
            self._left = 70  # 70 * 64 KiB = 4.375 MiB > 4 MiB

        def read(self, n=65536):
            if self._left <= 0:
                return b""
            self._left -= 1
            return b"A" * min(n, 65536)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _ChunkedOpener:
        def open(self, req, timeout=None):
            return _ChunkedOverLimitResp()

    with pytest.raises(TransferError) as exc_stream:
        feeds.safe_custom_rss_fetch(
            "https://feeds.example.org/stream.xml",
            {"proxy_services": []},
            resolver=public_resolver,
            opener_factory=lambda _h, _p: _ChunkedOpener(),
        )
    assert exc_stream.value.code == "RESPONSE_LIMIT"


def test_builtin_feeds_block_off_origin_torrents():
    evil_mikan_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <item>
    <guid>evil-1</guid>
    <title>[Group] Show - 01 [1080p]</title>
    <enclosure type="application/x-bittorrent" url="https://evil.attacker.example/steal.torrent"/>
  </item>
  <item>
    <guid>evil-2</guid>
    <title>[Group] Show - 02 [1080p]</title>
    <enclosure type="application/x-bittorrent" url="https://127.0.0.1/internal.torrent"/>
  </item>
</channel></rss>"""
    assert feeds.parse_tracking_feed(evil_mikan_xml, "mikan", "https://mikanani.me") == []

    with pytest.raises(TransferError) as exc_off_origin:
        feeds.fetch_torrent_bytes(
            "https://evil.attacker.example/a.torrent",
            {"type": "nyaa"},
            {"proxy_services": []},
            resolver=public_resolver,
        )
    assert exc_off_origin.value.code == "UNSAFE_FEED_URL"
