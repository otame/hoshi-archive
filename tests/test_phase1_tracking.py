"""Phase 1 comprehensive tests: rate limiting, SSRF, WEB episode parser, RSS rules,
single-episode tracking loop, restricted v2 atomic supersede with WAL crash recovery,
poller lock isolation, exclusive nav badges, and discovery archive_badge.

Designed to pass BOTH without FFPROBE_PATH set (mocking ffprobe when absent) AND with
real FFPROBE_PATH / FFMPEG_PATH set (exercising real ffprobe on sample.mkv).
"""

import os
import shutil
import sqlite3
import threading
import time
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.bd_structure import episode_evidence
from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger, publish, retirement, supersede, workflow
from backend.media.core import MediaError, stamp, token
from backend.media.subtitles import database as operations_db
from backend.rate_limit import DomainRateLimiter, is_local_host, parse_retry_after
from backend.settings import defaults, mask_feed_url, validated
from backend.tracking import feeds, poller, rules
from backend.tracking import service as tracking_service
from backend.transfers.demo import _write_mkv_variant
from backend.transfers.season_pack import require_single_episode
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http

SAMPLE_MKV = Path(__file__).resolve().parents[1] / "backend" / "media" / "fixtures" / "sample.mkv"


def _fake_probe(path, _config):
    """Lightweight ffprobe substitute used only when real ffprobe is unavailable."""
    p = Path(path)
    if not p.is_file():
        raise MediaError("FILE_UNAVAILABLE", "file missing")
    return {
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "ffv1",
                "width": 64,
                "height": 36,
            }
        ],
        "chapters": [],
        "format": {
            "filename": str(p),
            "format_name": "matroska,webm",
            "duration": "4.000000",
            "size": str(p.stat().st_size),
        },
    }


def _ffprobe_available() -> bool:
    configured = os.environ.get("FFPROBE_PATH", "").strip()
    if configured and Path(configured).is_file():
        return True
    return bool(shutil.which("ffprobe"))


@pytest.fixture(autouse=True)
def _ensure_probe_when_ffprobe_missing(monkeypatch):
    """Ensure tests pass without FFPROBE_PATH while using real ffprobe whenever available."""
    if not _ffprobe_available():
        monkeypatch.setattr(workflow, "probe", _fake_probe)
        monkeypatch.setattr(publish, "probe", _fake_probe, raising=False)


def _demo_config(tmp_path: Path, **overrides) -> dict:
    dl = tmp_path / "downloads"
    tv = tmp_path / "tv"
    movies = tmp_path / "movies"
    fonts = tmp_path / "fonts"
    for folder in (dl, tv, movies, fonts):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = defaults(tmp_path, "demo")
    cfg.update(
        mode="demo",
        download_root=str(dl),
        tv_root=str(tv),
        movie_root=str(movies),
        font_root=str(fonts),
        **overrides,
    )
    return cfg


def _make_demo_app(tmp_path: Path, clock=None):
    base_dir = tmp_path / "state"
    app = create_app(data_dir=base_dir, mode="demo", start_worker=False, clock=clock)
    return app, app.state.data_dir


# ---------------------------------------------------------------------------
# Component 1: DomainRateLimiter, Conditional GET, Settings & URL Masking
# ---------------------------------------------------------------------------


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
        def __init__(self, handler):
            self._handler = handler

        def open(self, req, timeout=None):
            captured_headers.clear()
            captured_headers.update(dict(req.header_items()))
            return self._handler(req)

    # 1) 200 OK returns body + ETag/Last-Modified.
    http = Http(direct=True)
    http.opener = _FakeOpener(
        lambda req: _FakeResp(
            200,
            b"<rss/>",
            {"ETag": '"v1-abc"', "Last-Modified": "Wed, 01 Apr 2026 12:00:00 GMT"},
        )
    )
    status, body, etag, lm = http.get_conditional("https://mikanani.me/RSS/Bangumi?bangumiId=1")
    assert status == 200
    assert body == b"<rss/>"
    assert etag == '"v1-abc"'
    assert lm == "Wed, 01 Apr 2026 12:00:00 GMT"

    # 2) 304 Not Modified passes conditional headers and returns zero-byte body.
    def _raise_304(req):
        raise HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"v1-abc"'}, None)

    http.opener = _FakeOpener(_raise_304)
    status, body, etag, lm = http.get_conditional(
        "https://mikanani.me/RSS/Bangumi?bangumiId=1",
        etag='"v1-abc"',
        last_modified="Wed, 01 Apr 2026 12:00:00 GMT",
    )
    assert status == 304
    assert body == b""
    assert captured_headers.get("If-none-match") == '"v1-abc"'
    assert captured_headers.get("If-modified-since") == "Wed, 01 Apr 2026 12:00:00 GMT"

    # 3) 429 triggers DOMAIN_LIMITER.note_retry_after.
    def _raise_429(req):
        raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "9"}, None)

    http.opener = _FakeOpener(_raise_429)
    with pytest.raises(TransferError) as exc_429:
        http.get_conditional("https://mikanani.me/RSS/Bangumi?bangumiId=1")
    assert exc_429.value.code == "RATE_LIMITED"
    with pytest.raises(TransferError) as exc_cool:
        limiter.acquire("https://mikanani.me/RSS/Bangumi", timeout=0.5)
    assert exc_cool.value.code == "RATE_LIMITED"


def test_settings_phase1_validation_and_mask_feed_url(tmp_path):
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

    # URL credential masking hides token/apikey while preserving safe params.
    masked = mask_feed_url(
        "https://mikanani.me/RSS/Bangumi?bangumiId=1234&token=secret123&apikey=k999&subgroupid=382"
    )
    assert "secret123" not in masked
    assert "k999" not in masked
    assert "bangumiId=1234" in masked
    assert "subgroupid=382" in masked
    assert "token=***" in masked


# ---------------------------------------------------------------------------
# Component 2: Episode Parser Enhancements (WEB / v2 / Decimal / Recap)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,exp_ep,exp_rev,exp_decimal",
    [
        ("[ANi] 潮汐电台 - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4", 1, 1, False),
        ("[LoliHouse] Shiosai Radio - 02 [WebRip 1080p HEVC-10bit AAC].mkv", 2, 1, False),
        ("[喵萌奶茶屋&LoliHouse] 潮汐电台 / Shiosai Radio - 03v2 [WebRip 1080p HEVC-10bit 简日内嵌字幕].mkv", 3, 2, False),
        ("[桜都字幕组] 潮汐电台 / Shiosai Radio [04v3][1080p][简体内嵌].mp4", 4, 3, False),
        ("[幻樱字幕组][4月新番][潮汐电台][05][GB_MP4][1920X1080].mp4", 5, 1, False),
        ("[Lilith-Raws] Shiosai Radio - 06 [Baha][WEB-DL][1080p][AVC AAC][CHT][MP4].mp4", 6, 1, False),
        ("[北宇治字幕组] 潮汐电台 [07][WebRip][HEVC_AAC][简日内嵌].mkv", 7, 1, False),
        ("[SubsPlease] Shiosai Radio - 08v2 (1080p) [DEADBEEF].mkv", 8, 2, False),
        ("[Erai-raws] Shiosai Radio - 09 [1080p][Multiple Subtitle][ENG][POR-BR].mkv", 9, 1, False),
        ("[星空字幕组] 潮汐电台 第10话 [1080p][简中内嵌].mp4", 10, 1, False),
        ("[千夏字幕组][潮汐电台][第11话v2][1080p_HEVC][简繁内封].mkv", 11, 2, False),
        ("[喵萌奶茶屋] 潮汐电台 S01E12 [WEB-DL 1080p DDP5.1 H.265 AAC2.0].mkv", 12, 1, False),
        # Season episode followed by the running number since season 1.
        ("【豌豆字幕组】[药屋少女的呢喃（药师少女的独语）/ Kusuriya no Hitorigoto S3][09(57)][简体][1080P][MP4]", 9, 1, False),
        ("[豌豆字幕组][潮汐电台][10v2(22)][简体][1080P].mp4", 10, 2, False),
        ("[豌豆字幕组][潮汐电台]【11（23）】[简体][1080P].mp4", 11, 1, False),
        # P1-3 BD regression counterexamples: audio channel / fps tags, SP01+Recap, integer ep+Recap.
        ("[Group] Show - 05 [1080p][5.1].mkv", 5, 1, False),
        ("[Group] Show - 05 [1080p][2.0].mkv", 5, 1, False),
        ("[Group] Show - 05 [1080p][29.97].mkv", 5, 1, False),
        ("[VCB-Studio] Show [SP01][Recap][Ma10p_1080p].mkv", 1, 1, False),
        ("[喵萌奶茶屋] 潮汐电台 - 06 总集篇 [1080p][简中内嵌].mp4", 6, 1, False),
        ("[ANi] 潮汐电台 - 08 總集篇 [1080p].mp4", 8, 1, False),
        ("[SubsPlease] Shiosai Radio - 09 Recap (1080p).mkv", 9, 1, False),
        # Pure decimal episodes & unnumbered recaps MUST be flagged as DECIMAL_OR_RECAP.
        ("[LoliHouse] Shiosai Radio - 07.5 [WebRip 1080p HEVC-10bit].mkv", None, 1, True),
        ("[喵萌奶茶屋] 潮汐电台 [12.5][1080p][简中内嵌].mp4", None, 1, True),
        ("[喵萌奶茶屋] 潮汐电台 [02.5 总集篇][1080p][简中内嵌].mkv", None, 1, True),
        ("[ANi] 潮汐电台 S01E07.5 [1080p WEB-DL].mp4", None, 1, True),
        ("[桜都字幕组] 潮汐电台 第12.5话 [1080p].mp4", None, 1, True),
        ("[SubsPlease] Shiosai Radio - Recap (1080p).mkv", None, 1, True),
    ],
)
def test_episode_parser_web_fansub_v2_decimal_and_recap(title, exp_ep, exp_rev, exp_decimal):
    ev = episode_evidence(title)
    assert ev.is_decimal_or_recap is exp_decimal
    if exp_decimal:
        assert ev.reason == "DECIMAL_OR_RECAP"
        assert ev.numbers == ()
    else:
        assert ev.numbers == (exp_ep,)
        assert ev.revision == exp_rev


def test_running_episode_number_in_parentheses_maps_to_the_season_episode():
    col = {
        "id": "c1",
        "work": {"kind": "tv", "title": "药屋少女的呢喃", "original_title": "薬屋のひとりごと"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S03E{n:02d}", "season": 3, "episode": n} for n in range(1, 25)],
    }
    item = {
        "guid": "g1",
        "title": "【豌豆字幕组】[药屋少女的呢喃（药师少女的独语）/ Kusuriya no Hitorigoto S3][09(57)][简体][1080P][MP4]",
        "infohash": "1" * 40,
        "group": "豌豆字幕组",
    }
    result = rules.evaluate_item(item, {"rules": {}}, col)
    assert result["verdict"] == "submit"
    assert result["parsed"]["target_key"] == "S03E09"
    # The running number is the larger of a reversed pair; a range is never guessed.
    reversed_pair = episode_evidence("[Grp][潮汐电台][57(09)][1080P]")
    assert (reversed_pair.numbers, reversed_pair.running) == ((9,), (57,))
    assert episode_evidence("[Grp][潮汐电台][09(57)-10][1080P]").numbers == ()


def test_skip_specials_toggle_controls_recap_while_blocking_decimals():
    col = {
        "id": "c1",
        "work": {"kind": "tv", "title": "潮汐电台"},
        "target_mode": "dynamic",
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(1, 13)],
    }
    recap_ep = {
        "guid": "g1",
        "title": "[喵萌奶茶屋] 潮汐电台 - 06 总集篇 [1080p][简中内嵌].mp4",
        "infohash": "1" * 40,
        "group": "喵萌奶茶屋",
    }
    decimal_ep = {
        "guid": "g2",
        "title": "[LoliHouse] 潮汐电台 - 07.5 [1080p].mkv",
        "infohash": "2" * 40,
        "group": "LoliHouse",
    }
    # skip_specials=True skips integer-numbered recap AND decimal episode.
    assert rules.evaluate_item(recap_ep, {"rules": {}, "skip_specials": True}, col)["verdict"] == "skipped_special"
    assert rules.evaluate_item(decimal_ep, {"rules": {}, "skip_specials": True}, col)["verdict"] == "skipped_special"
    # skip_specials=False ALLOWS integer-numbered recap (maps cleanly to S01E06) while STILL blocking 07.5!
    res_allow = rules.evaluate_item(recap_ep, {"rules": {}, "skip_specials": False}, col)
    assert res_allow["verdict"] == "submit"
    assert res_allow["parsed"]["target_key"] == "S01E06"
    assert rules.evaluate_item(decimal_ep, {"rules": {}, "skip_specials": False}, col)["verdict"] == "skipped_special"


# ---------------------------------------------------------------------------
# Component 3: SSRF Protection, Mikan XML Parser, Pure Rule Engine & Preview
# ---------------------------------------------------------------------------


def test_custom_rss_ssrf_blocks_and_allows(monkeypatch):
    def public_resolver(host, port):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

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

    # > 4 MiB response MUST be rejected by safe_custom_rss_fetch.
    class _OversizedOpener:
        def open(self, req, timeout=None):
            class _BigResp:
                status = 200
                headers = {}

                def read(self, n=-1):
                    return b"x" * (4 * 1024 * 1024 + 1)

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _BigResp()

    with pytest.raises(TransferError) as exc_big:
        feeds.safe_custom_rss_fetch(
            "https://feeds.example.org/huge.xml",
            {"proxy_services": []},
            resolver=public_resolver,
            opener_factory=lambda _h, _p: _OversizedOpener(),
        )
    assert exc_big.value.code == "RESPONSE_LIMIT"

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


def test_rule_engine_verdicts_offsets_bd_protection_and_v2():
    collection = {
        "id": "c1",
        "target_mode": "dynamic",
        "targets": [
            {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"Ep {n}"}
            for n in range(1, 13)
        ],
    }
    sub = {
        "rules": {
            "include_regex": "1080p",
            "exclude_regex": "CHT|BIG5",
            "resolution": "1080p",
            "release_group": "",
            "skip_batches": True,
        },
        "episode_offset": 0,
        "start_episode": 1,
        "skip_specials": True,
        "allow_v2_replace": True,
    }

    def item(title, h="1" * 40, group="喵萌奶茶屋"):
        return {"guid": title, "title": title, "infohash": h, "group": group, "groups": [group]}

    # Global exclude
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [720p]"), sub, collection, global_exclude="720p|招募")
    assert r["verdict"] == "skipped_regex"

    # Sub exclude & include
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [1080p][CHT]"), sub, collection)
    assert r["verdict"] == "skipped_regex"
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [480p]"), sub, collection)
    assert r["verdict"] == "skipped_regex"

    # Batch skip
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 [01-12 合集][1080p]"), sub, collection)
    assert r["verdict"] == "skipped_batch"

    # Decimal / recap skip
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 07.5 [1080p]"), sub, collection)
    assert r["verdict"] == "skipped_special"
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 06 总集篇 [1080p]"), sub, collection)
    assert r["verdict"] == "skipped_special"

    # Duplicate infohash
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [1080p]", h="b" * 40), sub, collection, seen_hashes={"b" * 40})
    assert r["verdict"] == "skipped_duplicate"

    # Positive offset (+12): split-cour Part 2 raw Ep 01 -> S01E13
    part2_col = {
        "id": "c2",
        "target_mode": "frozen",
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(13, 25)],
    }
    sub_pos = {**sub, "episode_offset": 12, "start_episode": 13}
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 01 [1080p]"), sub_pos, part2_col)
    assert r["verdict"] == "submit"
    assert r["parsed"]["raw_episode"] == 1
    assert r["parsed"]["mapped_episode"] == 13
    assert r["parsed"]["target_key"] == "S01E13"

    # Negative offset (-12): raw Ep 13 -> S01E01
    sub_neg = {**sub, "episode_offset": -12, "start_episode": 1}
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 13 [1080p]"), sub_neg, collection)
    assert r["verdict"] == "submit"
    assert r["parsed"]["mapped_episode"] == 1
    assert r["parsed"]["target_key"] == "S01E01"

    # Frozen target scope blocks out-of-scope episode
    r = rules.evaluate_item(item("[喵萌奶茶屋] 番名 - 25 [1080p]"), sub_pos, part2_col)
    assert r["verdict"] == "skipped_out_of_scope"

    # NEVER downgrade installed BDRip/Remux
    bd_installed = {"S01E02": {"tier": "bdrip", "revision": 1, "release_group": "VCB-Studio"}}
    r = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=bd_installed,
        allow_global_v2=True,
    )
    assert r["verdict"] == "skipped_already_bd"

    # WEB v1 installed: v2 requires BOTH allow_global_v2 AND allow_v2_replace AND same group
    web_installed = {"S01E02": {"tier": "web", "revision": 1, "release_group": "喵萌奶茶屋"}}
    r_disabled = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=False,
    )
    assert r_disabled["verdict"] == "skipped_v2_disabled"

    r_same = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02v2 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_same["verdict"] == "submit_v2"

    r_diff_group = rules.evaluate_item(
        item("[LoliHouse] 番名 - 02v2 [1080p]", group="LoliHouse"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_diff_group["verdict"] == "skipped_v2_disabled"

    r_same_rev = rules.evaluate_item(
        item("[喵萌奶茶屋] 番名 - 02 [1080p]"),
        sub,
        collection,
        installed_versions=web_installed,
        allow_global_v2=True,
    )
    assert r_same_rev["verdict"] == "skipped_lower_rev"


def test_preview_feed_is_strictly_zero_side_effect(tmp_path):
    app, data_dir = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)

    res = client.post(
        "/api/subscriptions/preview",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feed": {
                "type": "mikan",
                "bangumi_id": "9004",
                "subgroup_id": "382",
                "subgroup_name": "喵萌奶茶屋",
                "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
            },
            "rules": {"skip_batches": True},
            "episode_offset": 0,
            "start_episode": 1,
            "skip_specials": True,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["summary"]["would_submit"] == 2
    assert body["summary"]["skipped"] >= 3
    verdicts = {it["verdict"] for it in body["items"]}
    assert "submit" in verdicts
    assert "skipped_special" in verdicts
    assert "skipped_regex" in verdicts

    # Zero side effects: no collections, no subscriptions, no feed_items, no transfers created.
    assert client.get("/api/collections").json()["items"] == []
    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        assert conn.execute("SELECT count(*) FROM collections").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM feed_items").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Component 3 & 4: Single-Episode Pipeline, Offset Mapping, Full Tracking Loop
# ---------------------------------------------------------------------------


def test_require_single_episode_and_suggest_offset():
    # Split-cour offset suggestion
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": n} for n in range(13, 25)]
    ) == 12
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": n} for n in range(1, 13)]
    ) == 0
    assert tracking_service.suggest_episode_offset(
        [{"season": 1, "episode": 13}, {"season": 2, "episode": 1}]
    ) == 0

    col = {
        "work": {"kind": "tv", "title": "潮汐电台"},
        "targets": [{"key": f"S01E{n:02d}", "season": 1, "episode": n} for n in range(13, 25)],
    }
    # Single episode with offset +12 matches S01E13 cleanly.
    matched = require_single_episode(
        ["[喵萌奶茶屋][潮汐电台][01][1080p][WEB-DL].mkv"],
        col,
        "S01E13",
        episode_offset=12,
    )
    assert matched == "[喵萌奶茶屋][潮汐电台][01][1080p][WEB-DL].mkv"

    # Multi-episode torrent MUST be rejected by require_single_episode.
    with pytest.raises(TransferError) as exc:
        require_single_episode(
            [
                "[喵萌奶茶屋][潮汐电台][01][1080p].mkv",
                "[喵萌奶茶屋][潮汐电台][02][1080p].mkv",
            ],
            col,
            "S01E13",
            episode_offset=12,
        )
    assert exc.value.code == "NOT_SINGLE_EPISODE"


def test_full_tracking_loop_demo_ingest_retirement_append_and_completion(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # 1. Create tracking subscription for full season S01E01..S01E06 of 900022
    sub_payload = {
        "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
        "order": "aired",
        "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
        "feeds": [
            {
                "type": "mikan",
                "bangumi_id": "9004",
                "subgroup_id": "382",
                "subgroup_name": "喵萌奶茶屋",
                "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
            }
        ],
        "rules": {"skip_batches": True},
        "episode_offset": 0,
        "start_episode": 1,
        "skip_specials": True,
    }
    res = client.post("/api/subscriptions", json=sub_payload)
    assert res.status_code == 200, res.text
    created = res.json()
    cid = created["collection"]["id"]
    owner_key = created["collection"]["owner_key"]
    assert created["collection"]["kind"] == "tracking"
    assert created["collection"]["lifecycle"] == "tracking"
    assert created["subscription"]["subtitle_assumption"] == "hardsub_zh_hans"

    # Re-submitting for the same season MUST reuse the exact same collection via owner_key!
    res2 = client.post("/api/subscriptions", json=sub_payload)
    assert res2.status_code == 200
    assert res2.json()["collection"]["id"] == cid
    assert res2.json()["collection"]["owner_key"] == owner_key

    # 2. Poll RSS -> submits E01 and E02; skips decimal/recap, 720p, and batch.
    poll = client.post(f"/api/collections/{cid}/subscription/poll").json()
    assert poll["submitted"] == 2
    assert poll["skipped"] >= 3

    # 3. Worker ingests real sample.mkv bytes with hardsub_zh_hans (no subtitle fetch, no manual confirm).
    library._work_once()
    col = client.get(f"/api/collections/{cid}").json()
    assert col["progress"]["published"] == 2
    assert col["progress"]["subtitled"] == 2
    rows_by_key = {r["key"]: r for r in col["report"]["rows"]}
    assert rows_by_key["S01E01"]["published"] is True
    assert rows_by_key["S01E01"]["subtitle_assumed"] == "hardsub_zh_hans"
    assert rows_by_key["S01E01"]["tier"] == "web"
    assert rows_by_key["S01E01"]["revision"] == 1
    assert Path(rows_by_key["S01E01"]["destination"]).read_bytes() == SAMPLE_MKV.read_bytes()

    # 4. Per-episode retirement: E01 & E02 single-episode transfers are individually ready to
    #    retire on publish even while S01E03..S01E06 have not aired yet!
    from backend.transfers import service as transfer_service

    vers = ledger.active_versions(data_dir, cid)
    assert set(vers.keys()) == {"S01E01", "S01E02"}
    assert vers["S01E01"]["tier"] == "web"
    assert vers["S01E01"]["release_group"] == "喵萌奶茶屋"
    assert col["report"]["complete"] is False
    t_rows = transfer_service.list_transfers(data_dir, library.config(), cid)
    assert len(t_rows) == 2
    for trow in t_rows:
        assert trow["link_role"] == "episode"
        assert retirement._transfer_ready(library.collection(cid), trow, col["report"], data_dir) is True

    # 5. Dynamic append: adopt S01E07 & S01E08 (cour extension) without changing owner_key.
    appended = tracking_service.adopt_appended_targets(
        library,
        library.collection(cid),
        available=[
            {"key": "S01E07", "season": 1, "episode": 7, "title": "航海日志 07", "date": "2026-11-14"},
            {"key": "S01E08", "season": 1, "episode": 8, "title": "航海日志 08", "date": "2026-11-21"},
        ],
    )
    assert appended == ["S01E07", "S01E08"]
    after_append = library.collection(cid)
    assert after_append["owner_key"] == owner_key
    assert [t["key"] for t in after_append["targets"]] == [
        "S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06", "S01E07", "S01E08"
    ]

    # 6. Push FIN up to episode 06 via demo endpoint (delivers E03..E06 FIN), ingest,
    #    then advance ManualClock past 7-day grace.
    adv = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "fin", "episode": 6, "poll": True, "run_worker": True},
    )
    assert adv.status_code == 200, adv.text
    assert adv.json()["poll"]["submitted"] == 4
    assert adv.json()["collection"]["progress"]["published"] == 6

    # Advancing only 3 days stays within 7-day grace window.
    clock_3d = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "advance_clock", "days": 3},
    ).json()
    assert clock_3d["completion"]["completed"] is False

    # Advancing another 5 days (total 8d > 7d) triggers automatic completion!
    clock_8d = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "advance_clock", "days": 5},
    ).json()
    assert clock_8d["completion"]["completed"] is True
    final_col = client.get(f"/api/collections/{cid}").json()
    assert final_col["lifecycle"] == "aired"
    assert final_col["target_mode"] == "frozen"
    final_sub = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert final_sub["status"] == "completed"
    assert final_sub["enabled"] is False


# ---------------------------------------------------------------------------
# Component 4 (Milestone 1B): Restricted v2 Supersede, Guards & Crash Recovery
# ---------------------------------------------------------------------------


def test_v2_supersede_gated_and_atomic_swap_with_superseded_retirement(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "allow_v2_replace": True,
        },
    )
    cid = res.json()["collection"]["id"]

    # Poll & ingest v1 (E01, E02).
    client.post(f"/api/collections/{cid}/subscription/poll")
    library._work_once()
    col_v1 = client.get(f"/api/collections/{cid}").json()
    ep2_dst = Path({r["key"]: r for r in col_v1["report"]["rows"]}["S01E02"]["destination"])
    v1_bytes = ep2_dst.read_bytes()
    assert v1_bytes == SAMPLE_MKV.read_bytes()

    # Global rss_v2_enabled defaults to False -> v2 item MUST be skipped and v1 untouched!
    adv_off = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "v2", "episode": 2, "poll": True, "run_worker": True},
    ).json()
    assert adv_off["poll"]["submitted_v2"] == 0
    assert ep2_dst.read_bytes() == v1_bytes

    # Enable global rss_v2_enabled -> force re-poll picks up E02v2 and atomically swaps!
    put_res = client.put("/api/settings", json={"rss_v2_enabled": True})
    assert put_res.status_code == 200
    poll_v2 = client.post(f"/api/collections/{cid}/subscription/poll").json()
    assert poll_v2["submitted_v2"] == 1

    library._work_once()
    v2_bytes = ep2_dst.read_bytes()
    assert v2_bytes != v1_bytes
    assert b"HOSHI-REV-2" in v2_bytes

    # Verify episode_versions: v1 superseded, v2 installed (revision=2), staging cleaned (0h).
    with operations_db(data_dir) as opdb:
        rows = opdb.execute(
            "SELECT tier, revision, state, release_group, transfer_id, source FROM episode_versions "
            "WHERE collection=? AND target='S01E02' ORDER BY revision ASC",
            (cid,),
        ).fetchall()
        assert len(rows) == 2
        assert (rows[0]["tier"], rows[0]["revision"], rows[0]["state"]) == ("web", 1, "superseded")
        assert (rows[1]["tier"], rows[1]["revision"], rows[1]["state"]) == ("web", 2, "installed")
        v1_tid = rows[0]["transfer_id"]
        v1_src = rows[0]["source"]
        assert rows[1]["release_group"] == "喵萌奶茶屋"

    # Superseded v1 transfer passes _superseded_proof (never deadlocks retirement).
    proof = retirement._superseded_proof(
        data_dir,
        library.collection(cid),
        [{"path": v1_src, "transfer_id": v1_tid}],
        v1_tid,
    )
    assert proof is not None
    assert proof["keys"] == ["S01E02"]

    staging_root = Path(library.config()["tv_root"]) / ".anime-bd-staging"
    if staging_root.exists():
        swap_dirs = [p for p in staging_root.iterdir() if p.name.startswith("swap-")]
        assert swap_dirs == []


def test_v2_supersede_guards_reject_unowned_diff_group_and_cross_suffix(tmp_path):
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dl_root = data_dir / "downloads"
    dl_root.mkdir(parents=True)
    tv_root = Path(cfg["tv_root"])
    dst = tv_root / "Show" / "Season 01" / "Show - S01E02.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_v1 = dl_root / "ep02_v1.mkv"
    src_v2_mkv = dl_root / "ep02_v2.mkv"
    src_v2_mp4 = dl_root / "ep02_v2.mp4"
    _write_mkv_variant(SAMPLE_MKV, src_v1, 1)
    _write_mkv_variant(SAMPLE_MKV, dst, 1)
    _write_mkv_variant(SAMPLE_MKV, src_v2_mkv, 2)
    _write_mkv_variant(SAMPLE_MKV, src_v2_mp4, 2)

    with operations_db(data_dir) as db:
        db.execute(
            "INSERT INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
            (publish._path_key(dst), str(src_v1), token(stamp(dst))),
        )
        db.execute(
            "INSERT INTO published(collection, target, source, dest) VALUES('c1','S01E02',?,?)",
            (str(src_v1), str(dst)),
        )
        ver_id = ledger.record_installed_version(
            db, "c1", "S01E02", source=str(src_v1), dest=str(dst),
            tier="web", revision=1, release_group="喵萌奶茶屋",
        )
        db.commit()

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}
    base_op = {
        "key": "S01E02",
        "source": str(src_v2_mkv),
        "destination": str(dst),
        "old_version_id": ver_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "mode": "copy",
        "transfer_id": "t2",
    }

    # 1. Cross-suffix (.mp4 -> .mkv) rejected.
    with pytest.raises(MediaError) as exc_sfx:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "source": str(src_v2_mp4)})
    assert exc_sfx.value.code == "SUPERSEDE_SUFFIX_MISMATCH"

    # 2. Different group rejected.
    with pytest.raises(MediaError) as exc_grp:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "new_group": "LoliHouse"})
    assert exc_grp.value.code == "SUPERSEDE_GROUP_MISMATCH"

    # 3. Non-WEB tier rejected.
    with pytest.raises(MediaError) as exc_tier:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "old_tier": "bdrip"})
    assert exc_tier.value.code == "SUPERSEDE_UNSUPPORTED"

    # 4. Externally modified / unowned file rejected without overwriting user file!
    user_bytes = b"USER_CUSTOM_EDITED_FILE"
    dst.write_bytes(user_bytes)
    with pytest.raises(MediaError) as exc_own:
        supersede.execute_v2_swap(data_dir, cfg, col, base_op)
    assert exc_own.value.code == "SUPERSEDE_UNOWNED"
    assert dst.read_bytes() == user_bytes


def test_v2_supersede_crash_recovery_rollback_and_rollforward(tmp_path):
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dl_root = data_dir / "downloads"
    dl_root.mkdir(parents=True)
    tv_root = Path(cfg["tv_root"])
    dst = tv_root / "Show" / "Season 01" / "Show - S01E02.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_v1 = dl_root / "ep02_v1.mkv"
    src_v2 = dl_root / "ep02_v2.mkv"
    _write_mkv_variant(SAMPLE_MKV, src_v1, 1)
    _write_mkv_variant(SAMPLE_MKV, dst, 1)
    _write_mkv_variant(SAMPLE_MKV, src_v2, 2)
    v1_bytes = dst.read_bytes()
    v2_bytes = src_v2.read_bytes()
    clock = ManualClock(1_791_000_000.0)

    def _seed_v1():
        dst.write_bytes(v1_bytes)
        with operations_db(data_dir) as db:
            db.execute("DELETE FROM swaps")
            db.execute("DELETE FROM episode_versions")
            db.execute("DELETE FROM writes")
            db.execute("DELETE FROM published")
            db.execute(
                "INSERT INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
                (publish._path_key(dst), str(src_v1), token(stamp(dst))),
            )
            db.execute(
                "INSERT INTO published(collection, target, source, dest) VALUES('c1','S01E02',?,?)",
                (str(src_v1), str(dst)),
            )
            ver_id = ledger.record_installed_version(
                db, "c1", "S01E02", source=str(src_v1), dest=str(dst),
                tier="web", revision=1, release_group="喵萌奶茶屋", now=clock.now(),
            )
            db.commit()
            return ver_id

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}

    # Case A: Crash after staging (BEFORE os.replace) -> recover_pending_swaps rolls back!
    v1_id = _seed_v1()
    swap_op = {
        "key": "S01E02",
        "source": str(src_v2),
        "destination": str(dst),
        "old_version_id": v1_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "mode": "copy",
        "transfer_id": "t2",
    }

    def crash_on_staged(phase, *_rest):
        if phase == "staged":
            raise RuntimeError("simulated power loss after staged")

    with pytest.raises(RuntimeError, match="after staged"):
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op, clock=clock, on_phase=crash_on_staged)

    assert dst.read_bytes() == v1_bytes
    rec_a = supersede.recover_pending_swaps(data_dir, clock=clock)
    assert len(rec_a["rolled_back"]) == 1
    assert len(rec_a["rolled_forward"]) == 0
    assert dst.read_bytes() == v1_bytes
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "aborted"
        assert ledger.active_version(db, "c1", "S01E02")["revision"] == 1

    # Case B: Crash after os.replace (BEFORE DB commit) -> recover_pending_swaps rolls forward!
    v1_id = _seed_v1()
    swap_op["old_version_id"] = v1_id

    def crash_on_replaced(phase, *_rest):
        if phase == "replaced":
            raise RuntimeError("simulated crash after os.replace")

    with pytest.raises(RuntimeError, match="after os.replace"):
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op, clock=clock, on_phase=crash_on_replaced)

    # Disk already has v2 bytes, but DB still records v1 installed & swap in 'staged'.
    assert dst.read_bytes() == v2_bytes
    with operations_db(data_dir) as db:
        assert ledger.active_version(db, "c1", "S01E02")["revision"] == 1

    rec_b = supersede.recover_pending_swaps(data_dir, clock=clock)
    assert len(rec_b["rolled_forward"]) == 1
    assert len(rec_b["rolled_back"]) == 0
    assert dst.read_bytes() == v2_bytes
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "committed"
        active = ledger.active_version(db, "c1", "S01E02")
        assert active["revision"] == 2
        assert active["source"] == str(src_v2)
        old_row = db.execute("SELECT state FROM episode_versions WHERE id=?", (v1_id,)).fetchone()
        assert old_row["state"] == "superseded"


# ---------------------------------------------------------------------------
# Component 3 & 5: Poller Lock Isolation, Health, Badges & Discovery Badge
# ---------------------------------------------------------------------------


def test_rss_poller_never_acquires_library_work_lock(tmp_path):
    # Verify interval & backoff helpers first.
    # 2026-10-05 12:00:00 UTC is Monday (weekday=0).
    mon_noon = 1791201600.0
    assert poller.next_poll_interval(0, mon_noon) == poller.AIR_DAY_INTERVAL
    assert poller.next_poll_interval(3, mon_noon) == poller.OFF_DAY_INTERVAL
    assert poller.backoff_seconds(1) == 120.0
    assert poller.backoff_seconds(2) == 240.0
    assert poller.backoff_seconds(10) == 3600.0

    app, _ = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    library: Library = app.state.library

    cid = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    ).json()["collection"]["id"]

    # Hold library.work continuously on a separate thread while RssPoller polls!
    # If RssPoller ever touched library.work, this would deadlock.
    locked = threading.Event()
    release = threading.Event()

    def _hold_work_lock():
        with library.work:
            locked.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_work_lock, daemon=True)
    holder.start()
    assert locked.wait(timeout=2.0)
    try:
        started = time.monotonic()
        res = app.state.rss_poller.poll_now(cid)
        elapsed = time.monotonic() - started
        assert res["submitted"] == 2
        assert elapsed < 3.0
    finally:
        release.set()
        holder.join(timeout=2.0)


def test_health_mikan_test_dashboard_exclusive_badges_and_discovery_badge(tmp_path, monkeypatch):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # 1. /api/health exposes rss_poller status; /healthz reflects rss_poller health in 200 vs 503.
    h_api = client.get("/api/health")
    assert h_api.status_code == 200
    assert "rss_poller" in h_api.json()
    h_z = client.get("/healthz")
    assert h_z.status_code == 200
    assert h_z.json() == {"status": "ok"}
    orig_health = app.state.rss_poller.health
    monkeypatch.setattr(app.state.rss_poller, "health", lambda: "failing")
    assert client.get("/healthz").status_code == 503
    assert client.get("/api/health").json()["rss_poller"] == "failing"
    monkeypatch.setattr(app.state.rss_poller, "health", orig_health)

    # 2. /api/settings/test supports service == "mikan".
    mikan_test = client.post("/api/settings/test", json={"service": "mikan", "draft": {}})
    assert mikan_test.status_code == 200
    assert mikan_test.json()["ok"] is True

    # 3. Create one tracking subscription (3103 / 900022 潮汐电台) and one regular collection with failure.
    sub_res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "subject_id": "3103",
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    )
    sub_cid = sub_res.json()["collection"]["id"]
    client.post(f"/api/collections/{sub_cid}/subscription/poll")
    library._work_once()

    # Dashboard includes our tracked work & recent arrivals.
    dash = client.get("/api/tracking/dashboard").json()
    assert len(dash["schedule"]) == 7
    assert any(a["collection_id"] == sub_cid for a in dash["recent_arrivals"])
    assert "bd_radar" not in dash
    assert dash["tracking_summary"]["tracking_count"] >= 1

    # Discovery wall attaches archive_badge alongside existing plex status metadata.
    disc = client.get(
        "/api/discovery?year=2026&months=10,11,12&region=JP&types=TV,WEB&limit=24&page=1"
    ).json()
    assert "plex" in disc
    card = next((it for it in disc.get("items", []) if str(it.get("subject_id")) == "3103"), None)
    assert card is not None
    assert card["archive_badge"] is not None
    assert card["archive_badge"]["collection_id"] == sub_cid
    assert card["archive_badge"]["lifecycle"] == "tracking"
    assert card["archive_badge"]["published"] == 2
    assert card["archive_badge"]["total"] == 6
    assert card["archive_badge"]["source_tier"] == "web"
    assert card["in_library"] is True
    assert card["library_source"] == "web"

    # 4. Mutually exclusive nav badges:
    #    - Inject a subscription error ONLY on sub_cid -> tracking_decisions == 1, collections_issues == 0!
    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        conn.execute("UPDATE subscriptions SET last_error='RSS 503' WHERE collection_id=?", (sub_cid,))
        conn.commit()
    badges_a = client.get("/api/tracking/badges").json()
    assert badges_a["tracking_decisions"] == 1
    assert badges_a["collections_issues"] == 0

    #    - Create a regular collection with a collection-level media/runtime failure -> collections_issues == 1,
    #      tracking_decisions stays 1 (strictly zero overlap!).
    reg_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
        },
    ).json()["id"]
    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        conn.execute("UPDATE collections SET failure='磁盘空间不足' WHERE id=?", (reg_cid,))
        conn.commit()
    badges_b = client.get("/api/tracking/badges").json()
    assert badges_b["tracking_decisions"] == 1
    assert badges_b["collections_issues"] == 1


# ---------------------------------------------------------------------------
# P1 & P2 Hardening Regression Suite
# ---------------------------------------------------------------------------


def test_completion_survives_worker_updates_and_hiatus_guard(tmp_path):
    """P1-1: Rule 1 (7d grace) & Rule 3 (21d inactivity) fire even after worker refreshes collection.updated;
    hiatus guard prevents Rule 3 from stopping a show with upcoming air_dates."""
    # Base epoch: 2026-12-01 UTC (after 900022's Oct-Nov 2026 air dates so Rule 3 isn't blocked by future dates)
    clock = ManualClock(1_796_083_200.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # --- Case A: Rule 1 (full 6/6 published + 7d grace) survives library._work_once() ---
    cid_a = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    ).json()["collection"]["id"]

    # Deliver all 6 episodes WITHOUT [FIN] marker so Rule 1 (not Rule 2) is exercised.
    client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid_a,
            "action": "set",
            "entries": [
                {
                    "title": f"[喵萌奶茶屋] 潮汐电台 - {ep:02d} [1080p][WEB-DL][简中内嵌]",
                    "recipe": f"rss_ep:1:{ep}:1",
                }
                for ep in range(1, 7)
            ],
            "poll": True,
            "run_worker": True,
        },
    )
    assert client.get(f"/api/collections/{cid_a}").json()["progress"]["published"] == 6

    # Advance 8 days, then EXPLICITLY run archive-worker (which updates collections.updated = now!).
    clock.advance(8 * 86400)
    library.wake(cid_a)
    library._work_once()
    sub_a = tracking_service.get_subscription(library, cid_a, include_items=False)
    res_a = tracking_service.evaluate_completion(library, sub_a, library.collection(cid_a))
    assert res_a["completed"] is True
    assert "7 天宽限期" in res_a["reason"]

    # --- Case B: Rule 3 (21d inactivity) survives library._work_once() ---
    # Delete first collection and re-create a 2-episode partial run on 900022 (whose air dates are all in Oct-Nov 2026).
    client.delete(f"/api/collections/{cid_a}")
    cid_b = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    ).json()["collection"]["id"]
    client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid_b, "action": "reset", "poll": True, "run_worker": True},
    )
    assert client.get(f"/api/collections/{cid_b}").json()["progress"]["published"] == 2

    # Advance 22 days AND run library._work_once() before evaluating Rule 3!
    clock.advance(22 * 86400)
    library.wake(cid_b)
    library._work_once()
    sub_b = tracking_service.get_subscription(library, cid_b, include_items=False)
    res_b = tracking_service.evaluate_completion(library, sub_b, library.collection(cid_b))
    assert res_b["completed"] is True
    assert "21 天无新集" in res_b["reason"]

    # --- Case C: Hiatus guard prevents Rule 3 when unpublished targets have upcoming air_dates ---
    clock_c = ManualClock(1_791_000_000.0)  # 2026-10-03
    app_c, _ = _make_demo_app(tmp_path / "hiatus", clock=clock_c)
    client_c = TestClient(app_c)
    lib_c: Library = app_c.state.library
    cid_c = client_c.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    ).json()["collection"]["id"]
    client_c.post(f"/api/collections/{cid_c}/subscription/poll")
    lib_c._work_once()
    # Push S01E06's air_date far into the future (mid-cour hiatus) and advance 22 days.
    col_c = lib_c.collection(cid_c)
    hiatus_targets = [
        {**t, "date": "2026-12-20"} if t["key"] == "S01E06" else t for t in col_c["targets"]
    ]
    with lib_c.store.tx() as run:
        run("UPDATE collections SET targets=? WHERE id=?", (json_dumps(hiatus_targets), cid_c))
    clock_c.advance(22 * 86400)
    sub_c = tracking_service.get_subscription(lib_c, cid_c, include_items=False)
    res_c = tracking_service.evaluate_completion(lib_c, sub_c, lib_c.collection(cid_c))
    assert res_c["completed"] is False


def json_dumps(obj) -> str:
    import json as _json

    return _json.dumps(obj, ensure_ascii=False)


def test_same_round_dedup_and_in_flight_v2_gating(tmp_path):
    """P1-2: Same round picks only 1 optimal candidate per target_key; in-flight v1 blocks v2."""
    clock = ManualClock(1_791_000_000.0)
    app, _ = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)

    cid = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "GroupA",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "allow_v2_replace": False,
        },
    ).json()["collection"]["id"]

    # 1) Feed simultaneously contains [GroupA][02], [GroupA][02v2], [GroupB][02] with installed={}
    #    and both v2 toggles OFF -> MUST submit strictly 1 item (best candidate) and skip the rest!
    adv = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 02 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:1"},
                {"title": "[GroupA] 潮汐电台 - 02v2 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:2"},
                {"title": "[GroupB] 潮汐电台 - 02 [1080p][WEB-DL]", "recipe": "rss_ep:1:2:1"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv["poll"]["submitted"] == 1
    assert adv["poll"]["skipped"] == 2

    # 2) Now test in-flight v1 blocking v2: submit ONLY [GroupA][01] without running worker (so it stays in-flight),
    #    then push [GroupA][01v2] -> MUST be skipped as 'skipped_in_flight' (never bypassing v2开关 or causing MAPPING_CONFLICT).
    adv_v1 = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 01 [1080p][WEB-DL]", "recipe": "rss_ep:1:1:1"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv_v1["poll"]["submitted"] == 1

    adv_v2_inflight = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "set",
            "entries": [
                {"title": "[GroupA] 潮汐电台 - 01v2 [1080p][WEB-DL]", "recipe": "rss_ep:1:1:2"},
            ],
            "poll": True,
            "run_worker": False,
        },
    ).json()
    assert adv_v2_inflight["poll"]["submitted"] == 0
    assert adv_v2_inflight["poll"]["submitted_v2"] == 0
    sub_detail = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    v2_item = next(it for it in sub_detail["items"] if "01v2" in it["title"])
    assert v2_item["verdict"] == "skipped_in_flight"


def test_subscription_token_never_leaked_and_preserved_on_put(tmp_path):
    """P1-4: API responses never return plaintext RSS tokens, and PUT edits preserve stored tokens."""
    app, _ = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    library: Library = app.state.library

    secret = "TOPSECRETTOKEN987654"
    secret_url = f"https://mikanani.me/RSS/Bangumi?bangumiId=9004&token={secret}&subgroupid=382"

    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": secret_url,
                }
            ],
        },
    )
    assert res.status_code == 200
    assert secret not in res.text
    cid = res.json()["collection"]["id"]
    assert res.json()["subscription"]["has_secret"] is True
    masked_url = res.json()["subscription"]["feeds"][0]["url"]
    assert "token=***" in masked_url

    # Check every read endpoint leaks ZERO plaintext secret.
    for path in (
        f"/api/collections/{cid}/subscription",
        f"/api/collections/{cid}",
        "/api/collections",
        "/api/tracking/dashboard",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert secret not in resp.text, f"Secret leaked in {path}"

    # PUT editing exclude_regex while sending back the masked URL MUST keep the stored real token!
    put_res = client.put(
        f"/api/collections/{cid}/subscription",
        json={
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": masked_url,
                }
            ],
            "rules": {"exclude_regex": "CHT", "skip_batches": True},
        },
    )
    assert put_res.status_code == 200
    assert secret not in put_res.text
    internal = tracking_service.get_subscription(
        library, cid, include_items=False, include_secrets=True
    )
    assert internal["feeds"][0]["url"] == secret_url

    # Sending an empty URL on edit also preserves the stored secret URL.
    put_blank = client.put(
        f"/api/collections/{cid}/subscription",
        json={
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "",
                }
            ],
            "rules": {"exclude_regex": "BIG5", "skip_batches": True},
        },
    )
    assert put_blank.status_code == 200
    internal2 = tracking_service.get_subscription(
        library, cid, include_items=False, include_secrets=True
    )
    assert internal2["feeds"][0]["url"] == secret_url


def test_redos_regex_streaming_ssrf_enclosure_origin_and_clock_isolation(tmp_path):
    """P2-B: ReDoS rejected, chunked >4MiB & slow streams blocked, off-origin enclosures blocked,
    and DomainRateLimiter does not mutate injected clock by default."""
    base = defaults(tmp_path, "demo")
    # 1) ReDoS nested quantifiers & overlapping repeat alternations MUST be rejected.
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

    # 2) Chunked streaming > 4 MiB rejected cleanly by safe_custom_rss_fetch.
    def public_resolver(host, port):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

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

    # 3) Off-origin enclosures in built-in feeds (Mikan/DMHY/Nyaa) MUST be stripped/rejected!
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

    # 4) DomainRateLimiter default auto_advance=False MUST NOT mutate injected ManualClock!
    clock = ManualClock(1_791_000_000.0)
    # Use a no-op sleeper that does NOT advance the clock; limiter should fail with RATE_LIMITED
    # rather than silently mutating clock!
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


def test_poller_isolation_paused_force_archive_conflict_and_dual_badges(tmp_path, monkeypatch):
    """P2-C: Single-sub exception isolation, paused force-poll status preservation,
    archive BD 409 guard, delete lifecycle preservation, dual decision+fault badges,
    and Season 2 discovery badge isolation."""
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    # 1) Create tracking subscription
    sub_cid = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    ).json()["collection"]["id"]

    # 2) Unexpected exception inside fetch_feed is caught & backed off without crashing poller.
    orig_fetch = feeds.fetch_feed
    monkeypatch.setattr(feeds, "fetch_feed", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    err_res = app.state.rss_poller.poll_subscription(sub_cid, force=True)
    assert err_res["status"] == "error"
    assert "boom" in err_res["error"]
    sub_after_err = tracking_service.get_subscription(library, sub_cid, include_items=False)
    assert sub_after_err["next_poll_at"] > clock.now()
    monkeypatch.setattr(feeds, "fetch_feed", orig_fetch)

    # 3) Pause subscription (enabled=False), then force-poll -> status stays 'paused' (NOT 'active'!).
    client.put(
        f"/api/collections/{sub_cid}/subscription",
        json={
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "enabled": False,
        },
    )
    paused_poll = app.state.rss_poller.poll_subscription(sub_cid, force=True)
    assert paused_poll["status"] == "paused"
    assert tracking_service.get_subscription(library, sub_cid, include_items=False)["status"] == "paused"

    # 4) Same collection with BOTH a subscription error AND a media fault:
    #    decision badge counts decision, fault badge counts fault; transient SUBTITLE_RATE_LIMIT ignored.
    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        conn.execute(
            "UPDATE subscriptions SET enabled=1, status='error', last_error='503' WHERE collection_id=?",
            (sub_cid,),
        )
        conn.execute(
            "UPDATE collections SET report=? WHERE id=?",
            (json_dumps({"issues": [{"code": "SUBTITLE_RATE_LIMIT", "message": "限流"}]}), sub_cid),
        )
        conn.commit()
    b1 = client.get("/api/tracking/badges").json()
    assert b1["tracking_decisions"] == 1
    assert b1["collections_issues"] == 0

    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        conn.execute("UPDATE collections SET failure='磁盘已满' WHERE id=?", (sub_cid,))
        conn.commit()
    b2 = client.get("/api/tracking/badges").json()
    assert b2["tracking_decisions"] == 1
    assert b2["collections_issues"] == 1

    # 5) Delete subscription when lifecycle is 'aired' -> preserves 'aired' and logs 'tracking_deleted'.
    with sqlite3.connect(data_dir / "library.sqlite3") as conn:
        conn.execute("UPDATE collections SET lifecycle='aired', failure=NULL WHERE id=?", (sub_cid,))
        conn.commit()
    del_res = client.delete(f"/api/collections/{sub_cid}/subscription")
    assert del_res.status_code == 200
    assert library.collection(sub_cid)["lifecycle"] == "aired"
    audit_actions = [
        r["action"]
        for r in library.store.all("SELECT action FROM audit WHERE collection_id=?", (sub_cid,))
    ]
    assert "tracking_deleted" in audit_actions

    # 6) Archive BD collection conflict: POST /api/subscriptions returns 409 when archive has installed BDRip.
    bd_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
        },
    ).json()["id"]
    with operations_db(data_dir) as opdb:
        ledger.record_installed_version(
            opdb, bd_cid, "S01E01", source="/dl/bd.mkv", dest="/tv/bd.mkv", tier="bdrip"
        )
        opdb.commit()
    conflict_res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{n:02d}" for n in range(1, 13)],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9001",
                    "subgroup_id": "382",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9001&subgroupid=382",
                }
            ],
        },
    )
    assert conflict_res.status_code == 409

    # 7) Discovery Season 2 guard: a Season 2 collection without link_source MUST NOT badge a Season 1 card.
    from backend.catalog import discovery

    s2_cid = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": ["S02E01", "S02E02"],
        },
    ).json()["id"]
    assert s2_cid != bd_cid
    # Remove the S1 collection row and verify S2 alone does NOT match by title+year!
    client.delete(f"/api/collections/{bd_cid}")
    enriched = discovery._attach_library_state(
        data_dir,
        [{"subject_id": 99999, "title": "星轨档案", "original_title": "星軌の記録", "date": "2023-04-01", "type": "TV"}],
        {"mode": "demo"},
        library=None,
    )
    assert "archive_badge" not in enriched[0]
    assert enriched[0]["in_library"] is False


def test_v2_supersede_rejects_published_sidecar_and_cleans_staging_on_busy(tmp_path, monkeypatch):
    """P2-D: Refuse v2 supersede when external sidecar subtitle exists; clean staging & abort WAL on FILE_BUSY."""
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dl_root = data_dir / "downloads"
    dl_root.mkdir(parents=True)
    tv_root = Path(cfg["tv_root"])
    dst = tv_root / "Show" / "Season 01" / "Show - S01E02.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_v1 = dl_root / "ep02_v1.mkv"
    src_v2 = dl_root / "ep02_v2.mkv"
    _write_mkv_variant(SAMPLE_MKV, src_v1, 1)
    _write_mkv_variant(SAMPLE_MKV, dst, 1)
    _write_mkv_variant(SAMPLE_MKV, src_v2, 2)

    with operations_db(data_dir) as db:
        db.execute(
            "INSERT INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
            (publish._path_key(dst), str(src_v1), token(stamp(dst))),
        )
        db.execute(
            "INSERT INTO published(collection, target, source, dest) VALUES('c1','S01E02',?,?)",
            (str(src_v1), str(dst)),
        )
        ver_id = ledger.record_installed_version(
            db, "c1", "S01E02", source=str(src_v1), dest=str(dst),
            tier="web", revision=1, release_group="喵萌奶茶屋",
        )
        db.commit()

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}
    swap_op = {
        "key": "S01E02",
        "source": str(src_v2),
        "destination": str(dst),
        "from_version": ver_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "transfer_id": "t2",
    }

    # 1) External .ass sidecar present beside dst -> refused with SUPERSEDE_SIDECAR_UNSUPPORTED.
    sidecar = dst.with_name(dst.stem + ".zh-Hans.ass")
    sidecar.write_text("[Script Info]\n", encoding="utf-8")
    with pytest.raises(MediaError) as exc_sc:
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op)
    assert exc_sc.value.code == "SUPERSEDE_SIDECAR_UNSUPPORTED"
    sidecar.unlink()

    # 2) Pre-replace FILE_BUSY failure immediately marks WAL aborted AND removes swap-* staging dir!
    monkeypatch.setattr(
        supersede,
        "_atomic_replace_retry",
        lambda *_a, **_kw: (_ for _ in ()).throw(MediaError("FILE_BUSY", "目标文件正忙")),
    )
    with pytest.raises(MediaError) as exc_busy:
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op)
    assert exc_busy.value.code == "FILE_BUSY"
    staging_root = tv_root / ".anime-bd-staging"
    swap_dirs = [p for p in staging_root.iterdir() if p.name.startswith("swap-")] if staging_root.exists() else []
    assert swap_dirs == []
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "aborted"


def test_transfer_episode_role_validation_and_v5_to_v6_migration(tmp_path):
    """P2-D & E: role='episode' requires single target_key & int episode_offset; real v5->v6 migration works."""
    from backend.transfers import service as transfer_service
    from backend.transfers.store import db as transfer_db

    cfg = _demo_config(tmp_path)
    col = {
        "id": "c1",
        "state": "active",
        "cancelled": False,
        "work": {"kind": "tv", "title": "潮汐电台"},
        "targets": [{"key": "S01E01", "season": 1, "episode": 1}],
        "policy": {},
    }
    magnet = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Test"

    # Empty target_keys on role='episode' MUST return 422 INVALID_INPUT.
    with pytest.raises(TransferError) as exc_empty:
        transfer_service.prepare(
            tmp_path, cfg, col, {"magnet": magnet, "role": "episode", "target_keys": []}
        )
    assert exc_empty.value.code == "INVALID_INPUT"
    assert exc_empty.value.status == 422

    # Multiple target_keys on role='episode' MUST return 422 INVALID_INPUT.
    with pytest.raises(TransferError) as exc_multi:
        transfer_service.prepare(
            tmp_path, cfg, col, {"magnet": magnet, "role": "episode", "target_keys": ["S01E01", "S01E02"]}
        )
    assert exc_multi.value.code == "INVALID_INPUT"
    assert exc_multi.value.status == 422

    # Non-integer episode_offset MUST return 422 INVALID_INPUT (not 500 ValueError).
    with pytest.raises(TransferError) as exc_off:
        transfer_service.prepare(
            tmp_path,
            cfg,
            col,
            {"magnet": magnet, "role": "episode", "target_keys": ["S01E01"], "episode_offset": "abc"},
        )
    assert exc_off.value.code == "INVALID_INPUT"
    assert exc_off.value.status == 422

    # Real v5 -> v6 transfer.sqlite3 migration preserves existing rows with safe defaults!
    mig_root = tmp_path / "mig"
    db_path = mig_root / "transfer.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE transfers(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
                scope TEXT NOT NULL, client TEXT NOT NULL, hashes TEXT NOT NULL,
                tag TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
                progress REAL NOT NULL, raw BLOB NOT NULL, magnet TEXT NOT NULL,
                recipe TEXT NOT NULL, remote_hash TEXT NOT NULL,
                tier TEXT NOT NULL DEFAULT 'unknown',
                retention_mode TEXT NOT NULL DEFAULT 'retire_on_publish',
                seed_ratio REAL NOT NULL DEFAULT 0,
                seed_hours INTEGER NOT NULL DEFAULT 0,
                qb_category TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE identities(client TEXT NOT NULL, hash TEXT NOT NULL, transfer_id TEXT NOT NULL, PRIMARY KEY(client,hash));
            CREATE TABLE links(
                collection TEXT NOT NULL, transfer_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'pack', target_keys TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY(collection,transfer_id)
            );
            CREATE TABLE intents(collection TEXT NOT NULL, key TEXT NOT NULL, signature TEXT NOT NULL, transfer_id TEXT NOT NULL, PRIMARY KEY(collection,key));
            CREATE TABLE searches(id TEXT PRIMARY KEY, collection TEXT, queries TEXT, created REAL);
            CREATE TABLE season_pack_links(collection TEXT NOT NULL, transfer_id TEXT NOT NULL, selection TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(collection,transfer_id));
            CREATE TABLE season_metadata_holds(transfer_id TEXT PRIMARY KEY);
            CREATE TABLE transfer_stats(transfer_id TEXT PRIMARY KEY, completed INTEGER, total INTEGER);
            INSERT INTO transfers(id,title,source,scope,client,hashes,tag,status,message,progress,raw,magnet,recipe,remote_hash)
            VALUES('t_old','Old Pack','nyaa','public','live','["aaa"]','tag1','ready','ok',1.0,X'','','','');
            INSERT INTO links(collection,transfer_id,role,target_keys)
            VALUES('c_old','t_old','pack','["S01E01"]');
            PRAGMA user_version=5;
            """
        )
    with transfer_db(mig_root, "live") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10
        trow = conn.execute("SELECT revision, release_group FROM transfers WHERE id='t_old'").fetchone()
        assert trow["revision"] == 1
        assert trow["release_group"] == ""
        lrow = conn.execute("SELECT episode_offset FROM links WHERE transfer_id='t_old'").fetchone()
        assert lrow["episode_offset"] == 0


def test_a_subscription_with_nothing_in_motion_waits_for_rss_instead_of_a_timer(tmp_path):
    # Mid-season, the aired episodes are in the library and their downloads cleaned up;
    # the rest have not aired. Nothing changes until RSS finds the next one, so the order
    # is not checked on a timer (it used to be every 5 seconds until the season ended).
    from backend.library import UNTIL_WOKEN
    from backend.transfers.store import db as transfer_db

    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library
    created = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": [f"S01E0{n}" for n in range(1, 7)],
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "rules": {"skip_batches": True},
            "episode_offset": 0,
            "start_episode": 1,
            "skip_specials": True,
        },
    ).json()
    cid = created["collection"]["id"]

    def next_run():
        return library.store.one("SELECT next_run FROM collections WHERE id=?", (cid,))[
            "next_run"
        ]

    assert client.post(f"/api/collections/{cid}/subscription/poll").json()["submitted"] == 2
    assert library._work_once()
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] == 2
    # Still downloading or cleaning up: checked again soon, as before.
    assert next_run() < UNTIL_WOKEN

    # The source cleanup retires both downloads (in live mode it does so right after
    # publishing; the demo downloader keeps them).
    with transfer_db(data_dir, "demo") as conn:
        conn.execute("UPDATE transfers SET status='retired'")
    library.wake(cid)
    assert library._work_once()
    report = client.get(f"/api/collections/{cid}").json()["report"]
    assert report["progress"]["published"] == 2
    assert next_run() == UNTIL_WOKEN
    clock.advance(7 * 86400)
    assert not library._work_once()

    # RSS finds the next episode and wakes the order; it runs at once.
    advanced = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "fin", "episode": 3, "poll": True},
    )
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["poll"]["submitted"] >= 1
    assert next_run() == 0
    assert library._work_once()
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] >= 3
    assert next_run() < UNTIL_WOKEN
