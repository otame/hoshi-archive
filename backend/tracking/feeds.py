"""RSS feed fetchers, Mikan adapter, SSRF-protected custom RSS, and demo fixtures."""

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib import error, request
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape

from bs4 import BeautifulSoup

from ..bd_structure import episode_evidence
from ..rate_limit import DOMAIN_LIMITER
from ..release_groups import credited_groups
from ..settings import MIKAN_ALLOWED_BASES, mask_feed_url, proxy_address
from ..transfers.sources import (
    _xml_preview_text,
    digest,
    dmhy_keyword,
    enclosure_length,
    local,
    size_bytes,
    timestamp,
)
from ..transfers.torrents import TransferError, magnet_payload
from ..transfers.transport import Http, conditional_headers, conditional_result

MAX_CUSTOM_RSS_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 3
CUSTOM_RSS_TOTAL_TIMEOUT = 30.0
_READ_CHUNK_BYTES = 64 * 1024
_MIKAN_HOSTS = frozenset({urlsplit(u).hostname.lower() for u in MIKAN_ALLOWED_BASES if urlsplit(u).hostname})
_ALLOWED_FEED_HOSTS: dict[str, frozenset[str]] = {
    "mikan": _MIKAN_HOSTS,
    "anibt": frozenset({"anibt.net", "www.anibt.net"}),
    "animegarden": frozenset({"animes.garden", "api.animes.garden", "www.animes.garden"}),
    "dmhy": frozenset({"share.dmhy.org", "dmhy.org", "www.dmhy.org", "dl.dmhy.org"}),
    "nyaa": frozenset({"nyaa.si", "www.nyaa.si"}),
}
# New-anime RSS sources searched by keyword. DMHY and Nyaa stay readable for
# subscriptions created before they were retired from the subscribe panel.
KEYWORD_FEEDS: dict[str, dict] = {
    "anibt": {
        "label": "AniBT",
        "url": "https://anibt.net/rss/magnets.xml",
        "param": "q",
    },
    "animegarden": {
        "label": "AnimeGarden",
        "url": "https://api.animes.garden/feed.xml",
        "param": "search",
    },
    "dmhy": {
        "label": "动漫花园",
        "url": "https://share.dmhy.org/topics/rss/rss.xml",
        "param": "keyword",
    },
    "nyaa": {
        "label": "Nyaa",
        "url": "https://nyaa.si/",
        "param": "q",
        "extra": {"page": "rss", "c": "1_0"},
    },
}
FEED_TYPES = frozenset({"mikan", "custom_rss", *KEYWORD_FEEDS})
_DEMO_LOCK = threading.Lock()
_FEED_CACHE_LOCK = threading.Lock()
_FEED_CACHE: dict[tuple, tuple[float, dict]] = {}
_FEED_INFLIGHT: dict[tuple, threading.Event] = {}


def clear_feed_cache() -> None:
    with _FEED_CACHE_LOCK:
        _FEED_CACHE.clear()
_HEX_HASH_RE = re.compile(r"([a-fA-F0-9]{40}|[a-fA-F0-9]{64})")
_DEMO_MIKAN_CATALOG = (
    ("9001", "星轨档案", "/art/cover-1.jpg"),
    ("9002", "星路观察局", "/art/cover-1.jpg"),
    ("9003", "轨道来信", "/art/cover-2.jpg"),
    ("9004", "潮汐电台", "/art/cover-3.jpg"),
    ("9005", "群青列车", "/art/cover-4.jpg"),
    ("9006", "雨后长街", "/art/cover-5.jpg"),
    ("9007", "零号天文台", "/art/cover-6.jpg"),
    ("9008", "轨道补录", "/art/cover-4.jpg"),
)
_DEMO_SUBGROUPS = (
    ("382", "喵萌奶茶屋"),
    ("370", "LoliHouse"),
    ("583", "ANi"),
)


class AddressBlocked(TransferError):
    """域名解析到了内网、回环或保留地址，没有发出请求。"""


class HostUnresolved(TransferError):
    """域名现在解析不出地址。"""


def _is_forbidden_ip(addr) -> bool:
    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            candidates.append(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            candidates.append(addr.sixtofour)
        if addr.teredo is not None:
            candidates.extend(addr.teredo)
    for ip in candidates:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        ):
            return True
    return False


def _validate_ip_text(ip_str: str) -> None:
    clean = str(ip_str or "").split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        raise TransferError(
            "UNSAFE_FEED_URL", "自定义 RSS 域名解析到无效 IP 地址", 422
        ) from None
    if _is_forbidden_ip(addr):
        raise AddressBlocked(
            "UNSAFE_FEED_URL",
            "自定义 RSS 仅允许访问公网 HTTPS 地址，禁止内网、回环或保留地址",
            422,
        )


def _resolve_safe_custom_url(url: str, *, resolver=None) -> tuple[str, str, list[str]]:
    """Strictly validate a custom RSS URL against SSRF and return (url, hostname, validated_ips)."""
    raw = str(url or "").strip()
    if (
        not raw
        or len(raw) > 2048
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 地址格式无效", 422)
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 地址无法解析", 422) from None
    if parts.scheme.lower() != "https":
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 必须使用 HTTPS 协议", 422)
    if not parts.hostname:
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 缺少主机名", 422)
    if parts.username or parts.password:
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 禁止在地址中内嵌凭据", 422)
    if port not in (None, 443):
        raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 仅允许使用默认 443 端口", 422)

    host = parts.hostname.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise TransferError(
            "UNSAFE_FEED_URL",
            "自定义 RSS 仅允许访问公网 HTTPS 地址，禁止内网或回环地址",
            422,
        )
    validated_ips: list[str] = []
    try:
        direct_ip = ipaddress.ip_address(host)
    except ValueError:
        direct_ip = None
    if direct_ip is not None:
        if _is_forbidden_ip(direct_ip):
            raise TransferError(
                "UNSAFE_FEED_URL",
                "自定义 RSS 仅允许访问公网 HTTPS 地址，禁止内网、回环或保留地址",
                422,
            )
        validated_ips.append(str(direct_ip))
    else:
        if "." not in host:
            raise TransferError(
                "UNSAFE_FEED_URL", "自定义 RSS 必须使用公网域名", 422
            )
        resolve_fn = resolver or socket.getaddrinfo
        try:
            infos = resolve_fn(host, 443)
        except OSError:
            raise HostUnresolved(
                "UNSAFE_FEED_URL", "无法解析自定义 RSS 域名，请检查地址", 422
            ) from None
        if not infos:
            raise HostUnresolved(
                "UNSAFE_FEED_URL", "自定义 RSS 域名未解析到有效公网地址", 422
            )
        seen_ips: set[str] = set()
        for info in infos:
            sockaddr = info[4] if len(info) >= 5 else info
            ip_text = sockaddr[0] if isinstance(sockaddr, (tuple, list)) else str(sockaddr)
            _validate_ip_text(ip_text)
            clean_ip = str(ip_text).split("%", 1)[0].strip()
            if clean_ip not in seen_ips:
                seen_ips.add(clean_ip)
                validated_ips.append(clean_ip)
    return raw, host, validated_ips


def validate_custom_rss_url(url: str, *, resolver=None) -> str:
    """Strictly validate a user-supplied custom RSS URL against SSRF."""
    raw, _, _ = _resolve_safe_custom_url(url, resolver=resolver)
    return raw


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting directly to pre-validated IPs while keeping TLS SNI/cert check."""

    def __init__(self, host, port=None, *, pinned_ips=None, sni_host=None, **kwargs):
        self._pinned_ips = list(pinned_ips or ())
        self._sni_host = sni_host or host
        if "context" not in kwargs or kwargs["context"] is None:
            ctx = ssl.create_default_context()
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            kwargs["context"] = ctx
        super().__init__(host, port=port, **kwargs)

    def connect(self):
        if not self._pinned_ips:
            return super().connect()
        last_exc = None
        raw_sock = None
        for ip in self._pinned_ips:
            try:
                raw_sock = socket.create_connection(
                    (ip, self.port or 443),
                    self.timeout,
                    self.source_address,
                )
                break
            except OSError as exc:
                last_exc = exc
        if raw_sock is None:
            raise last_exc or OSError("Unable to connect to pinned IP")
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)


class _PinnedHTTPSHandler(request.HTTPSHandler):
    """HTTPSHandler that pins sockets to pre-validated DNS IPs to defeat DNS rebinding."""

    def __init__(self, pinned_map: dict[str, list[str]], *, context=None):
        ctx = context or ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        super().__init__(context=ctx)
        self._pinned_map = pinned_map

    def https_open(self, req):
        host = (urlsplit(req.full_url).hostname or "").rstrip(".").lower()
        ips = getattr(req, "_pinned_ips", None) or self._pinned_map.get(host) or []
        sni_host = getattr(req, "_pinned_host", None) or host

        def _factory(h, port=None, **kwargs):
            return _PinnedHTTPSConnection(
                h, port=port, pinned_ips=ips, sni_host=sni_host, **kwargs
            )

        return self.do_open(_factory, req, context=self._context)


class _SafeCustomRedirect(request.HTTPRedirectHandler):
    def __init__(
        self,
        resolver,
        pinned_map: dict[str, list[str]] | None = None,
        allowed_hosts: frozenset[str] | None = None,
    ):
        super().__init__()
        self._resolver = resolver
        self._pinned_map = pinned_map if pinned_map is not None else {}
        self._allowed_hosts = allowed_hosts
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._hops += 1
        if self._hops > MAX_REDIRECTS:
            raise TransferError("UNSAFE_FEED_URL", "自定义 RSS 重定向次数超过上限", 502)
        target = urljoin(req.full_url, newurl)
        validated, host, ips = _resolve_safe_custom_url(target, resolver=self._resolver)
        if self._allowed_hosts is not None and host not in self._allowed_hosts:
            raise TransferError("UNSAFE_FEED_URL", "重定向目标超出允许的来源域名", 502)
        self._pinned_map[host] = ips
        DOMAIN_LIMITER.acquire(validated)
        next_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if next_req is not None:
            next_req._pinned_ips = ips
            next_req._pinned_host = host
        return next_req


def _read_bounded_stream(
    response,
    *,
    max_bytes: int,
    deadline: float,
    limit_message: str,
    timeout_message: str,
) -> bytes:
    """Read an HTTP response in chunks while enforcing both byte limit and total wall-clock deadline."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransferError("UPSTREAM_TIMEOUT", timeout_message, 503)
        raw_fp = getattr(response, "fp", None)
        raw_sock = getattr(getattr(raw_fp, "raw", None), "_sock", None)
        if raw_sock is not None and hasattr(raw_sock, "settimeout"):
            try:
                raw_sock.settimeout(max(0.1, remaining))
            except OSError:
                pass
        to_read = min(_READ_CHUNK_BYTES, max_bytes - total + 1)
        chunk = response.read(to_read)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise TransferError("RESPONSE_LIMIT", limit_message, 502)
        if time.monotonic() > deadline:
            raise TransferError("UPSTREAM_TIMEOUT", timeout_message, 503)
        chunks.append(chunk)
    return b"".join(chunks)


def safe_custom_rss_fetch(
    url: str,
    config: dict,
    *,
    etag: str = "",
    last_modified: str = "",
    max_bytes: int = MAX_CUSTOM_RSS_BYTES,
    timeout: float = 12.0,
    total_timeout: float = CUSTOM_RSS_TOTAL_TIMEOUT,
    resolver=None,
    opener_factory=None,
    allowed_hosts: frozenset[str] | None = None,
    proxy_service: str = "rss",
):
    """Fetch an HTTPS RSS/torrent URL with DNS-rebinding IP pinning, SSRF redirect checks & wall-clock deadline."""
    validated_url, host, ips = _resolve_safe_custom_url(url, resolver=resolver)
    if allowed_hosts is not None and host not in allowed_hosts:
        raise TransferError("UNSAFE_FEED_URL", "下载地址超出允许的来源域名", 422)
    DOMAIN_LIMITER.acquire(validated_url)
    proxy = (
        proxy_address(config)
        if proxy_service in (config.get("proxy_services") or [])
        else ""
    )
    pinned_map: dict[str, list[str]] = {host: ips}
    redirect_handler = _SafeCustomRedirect(
        resolver, pinned_map=pinned_map, allowed_hosts=allowed_hosts
    )
    if opener_factory is not None:
        opener = opener_factory(redirect_handler, proxy)
    else:
        handlers = [redirect_handler]
        if proxy:
            handlers.append(request.ProxyHandler({"https": proxy, "http": proxy}))
        else:
            handlers.append(request.ProxyHandler({}))
            handlers.append(_PinnedHTTPSHandler(pinned_map))
        opener = request.build_opener(*handlers)
    hdr = {"User-Agent": "AnimeBDShelf/1.0", **conditional_headers(etag, last_modified)}
    req = request.Request(validated_url, headers=hdr)
    req._pinned_ips = ips
    req._pinned_host = host
    deadline = time.monotonic() + max(0.05, float(total_timeout))
    try:
        per_op_timeout = min(float(timeout), max(0.05, deadline - time.monotonic()))
        with opener.open(req, timeout=per_op_timeout) as response:
            body = _read_bounded_stream(
                response,
                max_bytes=max_bytes,
                deadline=deadline,
                limit_message="自定义 RSS 响应超过 4 MiB 上限",
                timeout_message="读取自定义 RSS 总耗时超时",
            )
            return conditional_result(response, body)
    except error.HTTPError as exc:
        exc.close()
        if exc.code == 304:
            return conditional_result(exc, b"", etag, last_modified)
        if exc.code in (401, 403):
            raise TransferError("AUTH_REQUIRED", "自定义 RSS 拒绝访问，请检查订阅权限", 502) from None
        if exc.code == 429:
            DOMAIN_LIMITER.note_retry_after(validated_url, (exc.headers or {}).get("Retry-After"))
            raise TransferError("RATE_LIMITED", "自定义 RSS 暂时限流，请稍后重试", 503) from None
        raise TransferError(
            "UPSTREAM_HTTP", f"自定义 RSS 返回 HTTP {exc.code}", 502
        ) from None
    except (OSError, error.URLError, http.client.HTTPException) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise TransferError("UPSTREAM_TIMEOUT", "读取自定义 RSS 超时", 503) from None
        raise TransferError(
            "UPSTREAM_UNAVAILABLE",
            f"无法连接自定义 RSS：{mask_feed_url(validated_url)}",
            503,
        ) from None


def mikan_base_url(config: dict) -> str:
    candidate = str(config.get("mikan_base_url") or "https://mikanani.me").strip().rstrip("/")
    return candidate if candidate in MIKAN_ALLOWED_BASES else "https://mikanani.me"


def _mikan_http(config: dict) -> Http:
    return _feed_http("mikan", config)


def _feed_http(feed_type: str, config: dict) -> Http:
    proxy = (
        proxy_address(config)
        if feed_type in (config.get("proxy_services") or [])
        else ""
    )
    return Http(
        direct=True,
        proxy=proxy,
        timeout=config.get("probe_timeout", 12),
        sibling_hosts=_ALLOWED_FEED_HOSTS.get(feed_type, frozenset()),
    )


def keyword_feed_url(feed_type: str, keyword: str) -> str:
    spec = KEYWORD_FEEDS[feed_type]
    if feed_type == "dmhy":
        keyword = dmhy_keyword(keyword)
    query = {**spec.get("extra", {}), spec["param"]: keyword}
    return f"{spec['url']}?{urlencode(query)}"


def test_keyword_feed(feed_type: str, config: dict) -> dict:
    """Reachability check for a keyword RSS source: the endpoint must answer with RSS."""
    label = KEYWORD_FEEDS[feed_type]["label"]
    if config.get("mode") == "demo":
        return {"ok": True, "message": "演示模式使用本地离线夹具"}
    body = _feed_http(feed_type, config).get(keyword_feed_url(feed_type, "1080p"))
    if b"<rss" not in body[:4096].lower():
        return {"ok": False, "message": f"{label} 返回了非 RSS 内容"}
    return {"ok": True, "message": f"{label} 连通"}


def validate_mikan_url(url: str, config: dict) -> str:
    raw = str(url or "").strip()
    parts = urlsplit(raw)
    origin_str = f"{parts.scheme.lower()}://{parts.hostname.lower()}" if parts.hostname else ""
    if (
        parts.scheme.lower() != "https"
        or origin_str not in MIKAN_ALLOWED_BASES
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
    ):
        raise TransferError("UNSAFE_FEED_URL", "Mikan 订阅地址仅允许官方 HTTPS 域名", 422)
    return raw


def build_mikan_rss_url(bangumi_id: str, subgroup_id: str, config: dict) -> str:
    bid = str(bangumi_id or "").strip()
    sid = str(subgroup_id or "").strip()
    if not bid.isdecimal():
        raise TransferError("INVALID_INPUT", "无效的 Mikan 番剧 ID", 422)
    query = {"bangumiId": bid}
    if sid:
        if not sid.isdecimal():
            raise TransferError("INVALID_INPUT", "无效的 Mikan 字幕组 ID", 422)
        query["subgroupid"] = sid
    return f"{mikan_base_url(config)}/RSS/Bangumi?{urlencode(query)}"


def _mikan_bangumi_list_read(page) -> bool:
    """Whether the part of a Mikan search page read so far holds the whole bangumi list.

    The page lists the matching bangumi first, then every matching torrent, and Mikan
    renders that table as it sends it. For 「福星」 that was 410 rows, 1.8 MB and up to
    two minutes, while the bangumi list was done after 15 KB and a second or two.
    """
    start = page.find(b"an-ul")
    if start >= 0:
        return page.find(b"</ul>", start) >= 0
    # No bangumi matched: the torrent table comes next, and nothing above it is needed.
    return b"episode-table" in page


def search_mikan(query: str, config: dict, *, mode: str = "demo") -> list[dict]:
    q = str(query or "").strip()
    if not q:
        return []
    base = mikan_base_url(config)

    def result(bid, title, poster):
        return {
            "mikan_bangumi_id": bid,
            "title": title,
            "poster": poster,
            "url": f"{base}/Home/Bangumi/{bid}",
        }

    if mode == "demo":
        needle = q.casefold()
        hits = [
            result(bid, title, poster)
            for bid, title, poster in _DEMO_MIKAN_CATALOG
            if needle in title.casefold() or needle in bid
        ]
        if hits:
            return hits
        synthetic_id = str(9100 + (int(hashlib.sha1(q.encode()).hexdigest()[:4], 16) % 800))
        return [result(synthetic_id, q, "/art/cover-1.jpg")]

    html = _mikan_http(config).get(
        f"{base}/Home/Search", params={"searchstr": q}, until=_mikan_bangumi_list_read
    )
    doc = BeautifulSoup(html, "html.parser")
    items = []
    seen = set()
    for link in doc.select("a[href*='/Home/Bangumi/']"):
        href = link.get("href", "")
        match = re.search(r"/Home/Bangumi/(\d+)", href)
        if not match:
            continue
        bid = match[1]
        if bid in seen:
            continue
        seen.add(bid)
        li = link.find_parent("li") or link
        title_node = li.select_one(".an-text") or link
        title = (title_node.get("title") or title_node.get_text(" ", strip=True) or "").strip()
        if not title:
            continue
        img = li.select_one("span[data-src], img[data-src], img[src]")
        poster_raw = (img.get("data-src") or img.get("src") or "") if img else ""
        poster = urljoin(base, poster_raw) if poster_raw else None
        items.append(result(bid, title, poster))
    return items[:24]


_SIZE_CELL = re.compile(r"\d+(?:\.\d+)?\s*[KMGT]i?B", re.IGNORECASE)
_DATE_CELL = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:\s+(\d{1,2}:\d{2}))?")
_RESOLUTION = re.compile(r"(?<![0-9])(2160|1080|720|480)[pP](?![a-zA-Z0-9])|(?<![a-zA-Z])4K(?![a-zA-Z])")
_LANG_RUN = re.compile(r"((?:简体|繁体|简|繁|中|日|英){1,4})文?(?:双语|内封|内嵌|外挂|字幕|多语)")
_LANG_CODE = re.compile(r"(?<![A-Za-z])(CHS|CHT|GB|BIG5|JPN?|ENG?)(?![A-Za-z])", re.IGNORECASE)
_LANG_NAMES = {
    "简体": "简", "繁体": "繁", "中": "简", "chs": "简", "gb": "简", "cht": "繁",
    "big5": "繁", "jp": "日", "jpn": "日", "en": "英", "eng": "英",
}


def release_tags(title: str) -> list[str]:
    """Short labels a person scans first: resolution, subtitle languages and form."""
    text = str(title or "")
    tags = []
    if found := _RESOLUTION.search(text):
        tags.append(f"{found[1]}p" if found[1] else "4K")
    langs = set()
    for run in _LANG_RUN.findall(text):
        for token in re.findall(r"简体|繁体|简|繁|中|日|英", run):
            langs.add(_LANG_NAMES.get(token, token))
    # Latin codes only count inside brackets, where release names list their tracks.
    for chunk in re.findall(r"[\[【(（]([^\]】)）]*)[\]】)）]", text):
        for code in _LANG_CODE.findall(chunk):
            langs.add(_LANG_NAMES[code.lower()])
    tags.extend(lang for lang in ("简", "繁", "日", "英") if lang in langs)
    for form in ("内封", "内嵌", "外挂"):
        if form in text:
            tags.append(form)
            break
    return tags


def _release_row(title: str, size: str, published: str) -> dict:
    evidence = episode_evidence(title)
    single = len(evidence.numbers) == 1 and not evidence.is_decimal_or_recap
    return {
        "title": title,
        "size": size,
        "published": published,
        "episode": int(evidence.numbers[0]) if single else None,
    }


MIKAN_RELEASES_SHOWN = 15
_LEFTBAR_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")


def _mikan_id(value, what: str) -> str:
    text = str(value or "").strip()
    if not text.isdecimal():
        raise TransferError("INVALID_INPUT", f"无效的 Mikan {what} ID", 422)
    return text


def _mikan_release_rows(table, *, downloads=False) -> list[dict]:
    """The releases in a Mikan episode table, newest first as Mikan lists them."""
    releases = []
    for row in table.select("tbody tr") if table else []:
        link = row.select_one("a.magnet-link-wrap")
        if not link:
            continue
        size = published = ""
        for cell in row.select("td"):
            text = cell.get_text(" ", strip=True)
            if not size and _SIZE_CELL.fullmatch(text):
                size = text
            elif not published and (when := _DATE_CELL.fullmatch(text)):
                clock = f" {when[4]:0>5}" if when[4] else ""
                published = f"{when[1]}-{when[2]:0>2}-{when[3]:0>2}{clock}"
        entry = _release_row(link.get_text(" ", strip=True), size, published)
        if downloads:
            magnet = row.select_one("[data-magnet], a[href^='magnet:']")
            torrent = row.select_one("a[href*='/Download/']")
            entry.update(
                detail=link.get("href", ""),
                magnet=(magnet.get("data-magnet") or magnet.get("href", "")) if magnet else "",
                torrent=torrent["href"] if torrent else "",
            )
        releases.append(entry)
    return releases


def mikan_season_rows(bangumi_id, subgroup_id, config):
    """整季下载读完整表，追更面板仍只取最近的发布。"""
    bid = _mikan_id(bangumi_id, "番剧")
    sid = _mikan_id(subgroup_id, "字幕组")
    html = _mikan_http(config).get(
        f"{mikan_base_url(config)}/Home/ExpandEpisodeTable",
        params={"bangumiId": bid, "subtitleGroupId": sid, "take": 5000},
    )
    return _mikan_release_rows(BeautifulSoup(html, "html.parser"), downloads=True)


def _subgroup_entry(bid, sid, name, updated_at, config) -> dict:
    """One subgroup in the list a person picks from: its name, feed and last publish day."""
    return {
        "subgroup_id": sid,
        "name": name or f"字幕组 #{sid}",
        "rss_url": build_mikan_rss_url(bid, sid, config),
        "updated_at": updated_at,
    }


def _subgroup_releases(bid, sid, releases, *, more, config) -> dict:
    """One subgroup's newest releases, and the progress and format they show."""
    numbered = [r["episode"] for r in releases if r["episode"] is not None]
    latest = releases[0] if releases else {}
    return {
        "subgroup_id": sid,
        "rss_url": build_mikan_rss_url(bid, sid, config),
        "latest_title": latest.get("title", ""),
        "updated_at": latest.get("published", ""),
        "latest_episode": max(numbered) if numbered else None,
        "tags": release_tags(latest.get("title", "")),
        "releases": releases[:MIKAN_RELEASES_SHOWN],
        "more": more,
    }


def _mikan_subgroup_list_read(page) -> bool:
    """Whether the left bar of a Mikan bangumi page, which names every subgroup, is read.

    Below it each subgroup gets a table of its releases, and Mikan renders those as it
    sends them, about 3 s per group: 福星小子 (9 groups) took 26 s to list them all and
    34 s to the end of the page, against 2.6 s for the left bar. A left bar without
    subgroup names keeps the read going, so the fallbacks see the whole page.
    """
    start = page.find(b"leftbar-nav")
    if start < 0:
        return False
    end = page.find(b"</ul>", start)
    return end >= 0 and page.find(b"subgroup-name", start, end) >= 0


def _leftbar_subgroups(doc):
    """(id, name, last publish day) for each subgroup in the left bar, latest first."""
    for link in doc.select(".leftbar-nav a.subgroup-name"):
        sid = str(link.get("data-anchor") or "").lstrip("#")
        item = link.find_parent("li")
        day = item.select_one(".date") if item else None
        # Mikan writes the day as month/day/year: 3/25/2023.
        when = _LEFTBAR_DATE.search(day.get_text(" ", strip=True) if day else "")
        yield sid, link.get_text(" ", strip=True), (
            f"{when[3]}-{when[1]:0>2}-{when[2]:0>2}" if when else ""
        )


def _block_subgroups(doc, base):
    """The same from the group headers above each release table, for a page without a left bar."""
    for block in doc.select(".subgroup-text"):
        rss_link = block.select_one("a.mikan-rss[href*='subgroupid='], a[href*='subgroupid=']")
        if not rss_link:
            continue
        href = urljoin(base, rss_link.get("href", ""))
        sid = parse_qs(urlsplit(href).query).get("subgroupid", [""])[0]
        name_node = block.select_one("a[href*='/Home/PublishGroup/']")
        # Groups without a publisher page (e.g. "生肉/不明字幕") carry their name as text.
        name = (
            name_node.get_text(" ", strip=True)
            if name_node
            else next(
                (t.strip() for t in block.find_all(string=True, recursive=False) if t.strip()),
                "",
            )
        )
        releases = _mikan_release_rows(_mikan_group_table(block))
        yield sid, name, releases[0]["published"][:10] if releases else ""


def _rss_link_subgroups(doc, base):
    """Last resort: any per-group RSS link on the page."""
    for a in doc.select("a[href*='/RSS/Bangumi']"):
        href = urljoin(base, a.get("href", ""))
        sid = parse_qs(urlsplit(href).query).get("subgroupid", [""])[0]
        yield sid, a.get_text(" ", strip=True), ""


def _mikan_group_table(block):
    """The release table that belongs to one .subgroup-text header (up to the next header)."""
    for sibling in block.find_next_siblings():
        classes = sibling.get("class") or []
        if "subgroup-text" in classes:
            return None
        if sibling.name == "table":
            return sibling
        if table := sibling.select_one("table"):
            return table
    return None


def _demo_releases(bid: str, group: str) -> list[dict]:
    title = next((t for i, t, _ in _DEMO_MIKAN_CATALOG if i == bid), "演示新番")
    entries = sorted(_default_demo_entries(title, group, 1), key=lambda e: e["pub"], reverse=True)
    return [
        _release_row(
            e["title"], f"{e['size'] / 1024**2:.1f} MB", e["pub"][:16].replace("T", " ")
        )
        for e in entries
    ]


def mikan_subgroups(bangumi_id: str, config: dict, *, mode: str = "demo") -> list[dict]:
    """Every subgroup of a bangumi and the day it last published, without its releases.

    Those come one group at a time from mikan_subgroup_releases, once a group is picked.
    """
    bid = _mikan_id(bangumi_id, "番剧")
    if mode == "demo":
        return [
            _subgroup_entry(bid, sid, name, _demo_releases(bid, name)[0]["published"][:10], config)
            for sid, name in _DEMO_SUBGROUPS
        ]
    base = mikan_base_url(config)
    html = _mikan_http(config).get(
        f"{base}/Home/Bangumi/{bid}", until=_mikan_subgroup_list_read
    )
    doc = BeautifulSoup(html, "html.parser")
    found = (
        list(_leftbar_subgroups(doc))
        or list(_block_subgroups(doc, base))
        or list(_rss_link_subgroups(doc, base))
    )
    groups = []
    seen = set()
    for sid, name, day in found:
        if sid.isdecimal() and sid not in seen:
            seen.add(sid)
            groups.append(_subgroup_entry(bid, sid, name, day, config))
    return groups


def mikan_subgroup_releases(
    bangumi_id: str, subgroup_id: str, config: dict, *, mode: str = "demo"
) -> dict:
    """The newest releases of one subgroup, from the table behind Mikan's 「显示更多」.

    That endpoint renders just the one group, so it answers in about 3 s wherever the
    group sits on the bangumi page. One row more than shown tells whether there are more.
    """
    bid = _mikan_id(bangumi_id, "番剧")
    sid = _mikan_id(subgroup_id, "字幕组")
    if mode == "demo":
        name = dict(_DEMO_SUBGROUPS).get(sid, "演示字幕组")
        return _subgroup_releases(bid, sid, _demo_releases(bid, name), more=False, config=config)
    html = _mikan_http(config).get(
        f"{mikan_base_url(config)}/Home/ExpandEpisodeTable",
        params={"bangumiId": bid, "subtitleGroupId": sid, "take": MIKAN_RELEASES_SHOWN + 1},
    )
    releases = _mikan_release_rows(BeautifulSoup(html, "html.parser"))
    return _subgroup_releases(
        bid, sid, releases, more=len(releases) > MIKAN_RELEASES_SHOWN, config=config
    )


def test_mikan_connection(config: dict) -> dict:
    if config.get("mode") == "demo":
        return {"ok": True, "message": "演示模式使用本地离线 Mikan 夹具"}
    base = mikan_base_url(config)
    body = _mikan_http(config).get(f"{base}/RSS/Classic")
    if b"<rss" not in body[:2048].lower():
        return {"ok": False, "message": "Mikan 返回了非 RSS 内容"}
    return {"ok": True, "message": f"Mikan ({base}) 连通"}


def _safe_tracking_link(url: str, feed_type: str, base_url: str, *, detail: bool = False) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if not detail and raw.lower().startswith("magnet:?"):
        return raw
    resolved = urljoin(base_url, raw) if base_url else raw
    try:
        parsed = urlsplit(resolved)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.username or parsed.password or not host:
        return ""
    if feed_type == "custom_rss":
        if scheme != "https" or port not in (None, 443):
            return ""
        return resolved
    # Known built-in sources must stay on their allowlisted HTTPS origins (preventing
    # attacker-controlled enclosures in feeds from triggering SSRF to third-party/LAN hosts).
    allowed = _ALLOWED_FEED_HOSTS.get(feed_type)
    if allowed is not None:
        if scheme != "https" or port not in (None, 443) or host not in allowed:
            return ""
        return resolved
    if scheme != "https" or port not in (None, 443):
        return ""
    return resolved


def parse_tracking_feed(
    body: bytes,
    feed_type: str,
    base_url: str = "",
    config: dict | None = None,
) -> list[dict]:
    """Parse RSS XML (with Mikan <torrent> support and strict XXE rejection)."""
    if not isinstance(body, (bytes, bytearray)) or not body:
        return []
    try:
        upper_raw = bytes(body).upper()
        upper_text = _xml_preview_text(bytes(body)).upper()
        if (
            b"<!DOCTYPE" in upper_raw
            or b"<!ENTITY" in upper_raw
            or "<!DOCTYPE" in upper_text
            or "<!ENTITY" in upper_text
        ):
            raise ValueError("xxe")
        root = ElementTree.fromstring(body)
        if local(root.tag) != "rss" or root.find("channel") is None:
            raise ValueError("not_rss")
    except (ElementTree.ParseError, ValueError):
        raise TransferError("PARSE_FAILED", "无法识别订阅来源的 RSS 内容", 502) from None

    items = []
    for item in root.findall("./channel/item"):
        tags = {}
        attrs = {}
        torrent_meta = {}
        enclosure_url = ""
        enclosure_len = None
        for child in item:
            name = local(child.tag)
            if name == "enclosure":
                url_val = (child.get("url") or "").strip()
                if url_val and (
                    not enclosure_url
                    or "bittorrent" in (child.get("type") or "").lower()
                    or ".torrent" in url_val.lower()
                    or url_val.lower().startswith("magnet:")
                ):
                    enclosure_url = url_val
                    enclosure_len = child.get("length")
            elif name == "attr":
                attr_name = child.get("name")
                if attr_name:
                    attrs[attr_name.lower()] = child.get("value", "")
            elif name == "torrent":
                for subchild in child:
                    torrent_meta[local(subchild.tag)] = (subchild.text or "").strip()
            elif name == "comments" and child.tag.startswith("{"):
                # <nyaa:comments> is a comment count, not the RSS <comments> post link.
                continue
            else:
                tags[name] = (child.text or "").strip()

        title = tags.get("title", "").strip()
        if not title:
            continue
        link_candidates = [
            enclosure_url,
            attrs.get("magneturl", ""),
            tags.get("link", ""),
            torrent_meta.get("link", ""),
        ]
        download_raw = next(
            (
                u
                for u in link_candidates
                if u
                and (
                    u.lower().startswith("magnet:")
                    or ".torrent" in u.lower()
                    or u == enclosure_url
                )
            ),
            "",
        )
        download_url = _safe_tracking_link(download_raw, feed_type, base_url, detail=False)
        if not download_url:
            continue
        # Nyaa's <link> is the .torrent itself; its post page is in <guid>.
        link = tags.get("link", "")
        guid_link = tags.get("guid", "")
        detail_raw = (
            torrent_meta.get("link")
            or tags.get("comments")
            or (link if link != download_raw else "")
            or (guid_link if guid_link.lower().startswith(("https://", "http://")) else "")
            or link
        )
        detail_url = _safe_tracking_link(detail_raw, feed_type, base_url, detail=True)
        infohash = (
            tags.get("infohash")
            or attrs.get("infohash")
            # AniBT ships the hash inside its Mikan-style <torrent> block.
            or torrent_meta.get("infohash")
            or ""
        ).strip().lower()
        if not infohash and download_url.lower().startswith("magnet:"):
            try:
                infohash = magnet_payload(download_url).hashes[0]
            except TransferError:
                infohash = ""
        if not infohash and ".torrent" in download_url.lower():
            stem = Path(urlsplit(download_url).path).stem
            if m := _HEX_HASH_RE.fullmatch(stem):
                infohash = m[1].lower()
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", infohash):
            infohash = ""

        guid = tags.get("guid") or detail_url or infohash or digest(title + "|" + download_url)
        raw_size = (
            torrent_meta.get("contentlength")
            or tags.get("size")
            or enclosure_length(enclosure_len)
        )
        parsed_size = None
        if raw_size is not None and str(raw_size).strip():
            raw_str = str(raw_size).strip()
            parsed_size = int(raw_str) if raw_str.isdecimal() else size_bytes(raw_str)
            if parsed_size == 0 and torrent_meta.get("contentlength"):
                parsed_size = size_bytes(torrent_meta.get("contentlength"))
        published_at = timestamp(
            torrent_meta.get("pubdate") or tags.get("pubdate") or ""
        )
        groups = credited_groups(title)
        demo_recipe = tags.get("recipe", "")
        items.append(
            {
                "guid": guid,
                "title": title,
                "download_url": download_url,
                "detail_url": detail_url,
                "infohash": infohash,
                "size_bytes": parsed_size,
                "published_at": published_at,
                "groups": groups,
                "group": groups[0] if groups else "",
                "source_type": feed_type,
                "demo_recipe": demo_recipe,
            }
        )
    return items


# --- Demo offline Mikan feed simulator ---


def _demo_state_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "tracking-demo-state.json"


def _load_demo_state(data_dir: Path | str) -> dict:
    path = _demo_state_path(data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_demo_state(data_dir: Path | str, state: dict) -> None:
    path = _demo_state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def demo_feed_key(feed_spec: dict, collection: dict | None = None) -> str:
    if collection and collection.get("id"):
        return f"col:{collection['id']}"
    if feed_spec.get("bangumi_id"):
        return f"mikan:{feed_spec['bangumi_id']}:{feed_spec.get('subgroup_id', '')}"
    if feed_spec.get("keyword"):
        return f"{feed_spec.get('type', 'dmhy')}:{feed_spec['keyword']}"
    return f"url:{digest(str(feed_spec.get('url', 'demo')))[:12]}"


def _default_demo_entries(title: str, group: str, season: int) -> list[dict]:
    """Initial demo feed showcasing E01/E02 hits, E02.5 recap skip, 720p skip, and batch skip."""
    return [
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01][1080p][简日双语][WEB-DL]",
            "size": 420 * 1024 * 1024,
            "recipe": f"rss_ep:{season}:1:1",
            "pub": "2026-10-08T12:00:00+00:00",
        },
        {
            "ep": 2,
            "rev": 1,
            "title": f"[{group}][{title}][02][1080p][简日双语][WEB-DL]",
            "size": 435 * 1024 * 1024,
            "recipe": f"rss_ep:{season}:2:1",
            "pub": "2026-10-15T12:00:00+00:00",
        },
        {
            "ep": 2,
            "rev": 1,
            "special": True,
            "title": f"[{group}][{title}][02.5 总集篇][1080p][简日双语][WEB-DL]",
            "size": 310 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-16T12:00:00+00:00",
        },
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01][720p][简日双语][WEB-DL]",
            "size": 210 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-08T12:05:00+00:00",
        },
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01-02 合集][1080p][WEB-DL]",
            "size": 850 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-15T12:10:00+00:00",
        },
    ]


def mutate_demo_feed(
    data_dir: Path | str,
    collection: dict,
    *,
    action: str,
    group: str = "喵萌奶茶屋",
    episode: int | None = None,
    fin: bool = False,
    season: int | None = None,
    custom_entries: list[dict] | None = None,
) -> list[dict]:
    """Advance or customize the offline demo RSS feed for a collection."""
    title = collection["work"]["title"]
    targets = collection.get("targets") or []
    eff_season = (
        int(season)
        if season is not None
        else int(next((t.get("season", 1) for t in targets if t.get("season") is not None), 1))
    )
    key = demo_feed_key({}, collection)
    with _DEMO_LOCK:
        state = _load_demo_state(data_dir)
        entries = list(state.get(key) or _default_demo_entries(title, group, eff_season))
        if action == "reset":
            entries = _default_demo_entries(title, group, eff_season)
        elif action == "set" and custom_entries is not None:
            entries = list(custom_entries)
        elif action == "v2":
            ep_num = int(episode or 2)
            entries.append(
                {
                    "ep": ep_num,
                    "rev": 2,
                    "title": f"[{group}][{title}][{ep_num:02d}v2][1080p][简日双语][WEB-DL]",
                    "size": 438 * 1024 * 1024,
                    "recipe": f"rss_ep:{eff_season}:{ep_num}:2",
                    "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
        elif action == "next_episode":
            existing_eps = [
                int(e["ep"])
                for e in entries
                if e.get("recipe") and not e.get("special")
            ]
            ep_num = int(episode) if episode is not None else (max(existing_eps, default=0) + 1)
            fin_tag = " FIN" if fin else ""
            entries.append(
                {
                    "ep": ep_num,
                    "rev": 1,
                    "title": f"[{group}][{title}][{ep_num:02d}{fin_tag}][1080p][简日双语][WEB-DL]",
                    "size": 440 * 1024 * 1024,
                    "recipe": f"rss_ep:{eff_season}:{ep_num}:1",
                    "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
        elif action == "fin":
            total = int(episode or len(targets) or 6)
            existing_eps = {
                int(e["ep"])
                for e in entries
                if e.get("recipe") and not e.get("special")
            }
            for ep_num in range(1, total + 1):
                if ep_num in existing_eps and ep_num < total:
                    continue
                if ep_num in existing_eps and ep_num == total:
                    # Add FIN marker item for final episode if not already marked FIN
                    if any(
                        int(e.get("ep", 0)) == total and "FIN" in e.get("title", "")
                        for e in entries
                    ):
                        continue
                fin_tag = " FIN" if ep_num == total else ""
                entries.append(
                    {
                        "ep": ep_num,
                        "rev": 1,
                        "title": f"[{group}][{title}][{ep_num:02d}{fin_tag}][1080p][简日双语][WEB-DL]",
                        "size": 442 * 1024 * 1024,
                        "recipe": f"rss_ep:{eff_season}:{ep_num}:1",
                        "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                    }
                )
        state[key] = entries
        _save_demo_state(data_dir, state)
        return entries


def _build_demo_rss_xml(entries: list[dict], base: str, channel_title: str) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<rss version="2.0" xmlns:hoshi="https://hoshi.local/ns">',
        "<channel>",
        f"<title>{xml_escape(channel_title)}</title>",
    ]
    for idx, entry in enumerate(entries):
        title = entry["title"]
        ih = entry.get("infohash") or hashlib.sha1(
            f"demo-rss:{title}:{entry.get('recipe', '')}".encode()
        ).hexdigest()
        magnet = f"magnet:?xt=urn:btih:{ih}&dn={quote(title)}"
        guid = entry.get("guid") or f"demo-guid-{ih[:16]}-{idx}"
        size = int(entry.get("size") or 420 * 1024 * 1024)
        pub = entry.get("pub") or "2026-10-15T12:00:00+00:00"
        recipe = entry.get("recipe") or ""
        parts.append("<item>")
        parts.append(f"<guid isPermaLink=\"false\">{xml_escape(guid)}</guid>")
        parts.append(f"<link>{xml_escape(base + '/Home/Episode/' + ih)}</link>")
        parts.append(f"<title>{xml_escape(title)}</title>")
        parts.append(
            f'<torrent xmlns="https://mikanani.me/0.1/">'
            f"<link>{xml_escape(base + '/Home/Episode/' + ih)}</link>"
            f"<contentLength>{size}</contentLength>"
            f"<pubDate>{xml_escape(pub)}</pubDate>"
            f"</torrent>"
        )
        parts.append(
            f'<enclosure type="application/x-bittorrent" length="{size}" url="{xml_escape(magnet)}" />'
        )
        if recipe:
            parts.append(f"<hoshi:recipe>{xml_escape(recipe)}</hoshi:recipe>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "\n".join(parts).encode("utf-8")


def fetch_feed(
    feed_spec: dict,
    config: dict,
    *,
    mode: str = "demo",
    data_dir: Path | str | None = None,
    work: dict | None = None,
    etag: str = "",
    last_modified: str = "",
    collection: dict | None = None,
    resolver=None,
    cache_ttl: float = 0.0,
) -> dict:
    """Unified feed fetcher across Mikan, keyword sources, Custom RSS, and offline Demo."""
    feed_type = str(feed_spec.get("type") or "mikan").strip().lower()
    if feed_type not in FEED_TYPES:
        raise TransferError("INVALID_INPUT", f"不支持的订阅源类型：{feed_type}", 422)

    if mode == "demo" and not feed_spec.get("_force_live"):
        base = mikan_base_url(config)
        title = (
            (work or {}).get("title")
            or (collection or {}).get("work", {}).get("title")
            or feed_spec.get("keyword")
            or "演示新番"
        )
        subgroup_name = str(feed_spec.get("subgroup_name") or "").strip()
        if not subgroup_name and feed_spec.get("subgroup_id"):
            subgroup_name = next(
                (n for sid, n in _DEMO_SUBGROUPS if sid == str(feed_spec["subgroup_id"])),
                "喵萌奶茶屋",
            )
        group = subgroup_name or "喵萌奶茶屋"
        targets = (collection or {}).get("targets") or []
        season = int(
            next((t.get("season", 1) for t in targets if t.get("season") is not None), 1)
        )
        entries = None
        if data_dir is not None:
            key = demo_feed_key(feed_spec, collection)
            with _DEMO_LOCK:
                saved = _load_demo_state(data_dir).get(key)
                if saved is not None:
                    entries = saved
        if entries is None:
            entries = _default_demo_entries(title, group, season)
        xml_bytes = _build_demo_rss_xml(entries, base, f"Mikan Demo - {title}")
        items = parse_tracking_feed(xml_bytes, feed_type, base, config)
        return {
            "status": 200,
            "items": items,
            "etag": digest(xml_bytes.decode("utf-8", "replace"))[:16],
            "last_modified": last_modified,
        }

    if feed_type == "mikan":
        url = feed_spec.get("url") or build_mikan_rss_url(
            feed_spec.get("bangumi_id", ""),
            feed_spec.get("subgroup_id", ""),
            config,
        )
        url = validate_mikan_url(url, config)
        base = mikan_base_url(config)
        fetch_fn = lambda: _mikan_http(config).get_conditional(  # noqa: E731
            url, etag=etag, last_modified=last_modified, max_bytes=MAX_CUSTOM_RSS_BYTES
        )
    elif feed_type in KEYWORD_FEEDS:
        keyword = str(feed_spec.get("keyword") or "").strip()
        if not keyword:
            raise TransferError(
                "INVALID_INPUT",
                f"{KEYWORD_FEEDS[feed_type]['label']} 订阅需要关键词",
                422,
            )
        url = keyword_feed_url(feed_type, keyword)
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        fetch_fn = lambda: _feed_http(feed_type, config).get_conditional(  # noqa: E731
            url, etag=etag, last_modified=last_modified, max_bytes=MAX_CUSTOM_RSS_BYTES
        )
    else:
        url = str(feed_spec.get("url") or "").strip()
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        fetch_fn = lambda: safe_custom_rss_fetch(  # noqa: E731
            url,
            config,
            etag=etag,
            last_modified=last_modified,
            max_bytes=MAX_CUSTOM_RSS_BYTES,
            resolver=resolver,
        )

    use_cache = cache_ttl > 0 and resolver is None
    cache_key = None
    leader = None
    if use_cache:
        cache_key = (
            feed_type,
            url,
            etag,
            last_modified,
            proxy_address(config),
            tuple(sorted(config.get("proxy_services") or ())),
        )
        now = time.monotonic()
        waiter = None
        with _FEED_CACHE_LOCK:
            hit = _FEED_CACHE.get(cache_key)
            if hit is not None and hit[0] > now:
                return {**hit[1], "items": list(hit[1]["items"])}
            if cache_key in _FEED_INFLIGHT:
                waiter = _FEED_INFLIGHT[cache_key]
            else:
                leader = _FEED_INFLIGHT[cache_key] = threading.Event()
        if waiter is not None:
            waiter.wait(timeout=35)
            with _FEED_CACHE_LOCK:
                hit = _FEED_CACHE.get(cache_key)
                if hit is not None and hit[0] > time.monotonic():
                    return {**hit[1], "items": list(hit[1]["items"])}
            # Leader failed; fall through to try ourselves without singleflight hold.
            use_cache = False

    try:
        status, body, new_etag, new_lm = fetch_fn()
        items = [] if status == 304 else parse_tracking_feed(body, feed_type, base, config)
        result = {"status": status, "items": items, "etag": new_etag, "last_modified": new_lm}
        if use_cache and cache_key is not None:
            with _FEED_CACHE_LOCK:
                if len(_FEED_CACHE) > 256:
                    now = time.monotonic()
                    for k in [k for k, (exp, _) in _FEED_CACHE.items() if exp <= now]:
                        _FEED_CACHE.pop(k, None)
                    while len(_FEED_CACHE) > 256:
                        _FEED_CACHE.pop(next(iter(_FEED_CACHE)))
                _FEED_CACHE[cache_key] = (time.monotonic() + cache_ttl, result)
            return {**result, "items": list(items)}
        return result
    finally:
        if leader is not None and cache_key is not None:
            with _FEED_CACHE_LOCK:
                if _FEED_INFLIGHT.get(cache_key) is leader:
                    _FEED_INFLIGHT.pop(cache_key, None)
                leader.set()


def fetch_torrent_bytes(
    download_url: str,
    feed_spec: dict,
    config: dict,
    *,
    resolver=None,
    opener_factory=None,
) -> bytes:
    """Download a .torrent enclosure with SSRF + same-origin allowlist validation on every hop."""
    feed_type = str(feed_spec.get("type") or "mikan").strip().lower()
    allowed = _ALLOWED_FEED_HOSTS.get(feed_type)
    proxy_service = feed_type if feed_type in _ALLOWED_FEED_HOSTS else "rss"
    if feed_type == "mikan":
        validate_mikan_url(download_url, config)
    elif allowed is not None:
        parts = urlsplit(str(download_url or "").strip())
        host = (parts.hostname or "").rstrip(".").lower()
        if (
            parts.scheme.lower() != "https"
            or parts.port not in (None, 443)
            or parts.username
            or parts.password
            or host not in allowed
        ):
            raise TransferError("UNSAFE_FEED_URL", "种子下载地址超出允许的来源域名", 422)
    _, body, _, _ = safe_custom_rss_fetch(
        download_url,
        config,
        max_bytes=16 * 1024 * 1024,
        resolver=resolver,
        opener_factory=opener_factory,
        allowed_hosts=allowed,
        proxy_service=proxy_service,
    )
    return body
