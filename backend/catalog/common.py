"""Shared normalization, persistence and bounded HTTP reads for catalog adapters."""

import base64
import http.client
import json
import re
import ssl
import threading
import time
import unicodedata
import zlib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
    urlopen,
)

from ..db import catalog_path, transaction
from ..settings import PROXY_HOSTS, proxy_address
from ..settings_ui import settings_path

_ORIG_BUILD_OPENER = build_opener
_ORIG_URLOPEN = urlopen


def _origin(url):
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


class _SafeAuthRedirectHandler(HTTPRedirectHandler):
    """Strip Authorization headers when a redirect crosses origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(newurl) != _origin(req.full_url):
            for store in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(store):
                    if key.lower() == "authorization":
                        store.pop(key, None)
        return redirected


class CatalogError(ValueError):
    def __init__(self, message, status=422, *, field=None):
        super().__init__(message)
        self.status = status
        self.field = field


def fold(value):
    return "".join(
        c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum()
    )


def numeric_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,14}", str(value)):
        raise CatalogError("条目 ID 必须是正整数")
    return str(value)


_UPSTREAM_ERRORS = {
    401: "授权失效，请检查访问凭据",
    403: "当前授权无权访问",
    404: "目标不存在或已移除",
    429: "上游请求频率受限，请稍后重试",
}


def _status_error(code, host):
    if code in (401, 403):
        field = {
            "api.themoviedb.org": "tmdb_token",
            "api4.thetvdb.com": "tvdb_key",
            "api.bgm.tv": "bangumi_token",
        }.get(host)
        if field:
            reason = "授权失效" if code == 401 else "当前授权无权访问"
            return CatalogError(f"{reason}，请在{settings_path(field)}检查访问凭据", code, field=field)
    return CatalogError(
        _UPSTREAM_ERRORS.get(code, "上游服务暂不可用"),
        code if code in _UPSTREAM_ERRORS else 502,
    )


def _connection_error(service):
    if service:
        return CatalogError(
            f"无法连接上游数据源，请检查网络及{settings_path('proxy_services')}中的服务选择",
            503, field="proxy_services",
        )
    return CatalogError("无法连接上游数据源，请检查连接后重试", 503)


# ── 连接复用 ──
# 每次请求都重新经代理连到 TMDB、再做一遍加密握手，单次就要一秒上下；点进一部作品要连着问
# 好几次。这几个元数据接口的普通读取改用留着的连接，握手只做一次，回复也请对方压缩。
_POOLED_HOSTS = {"api.themoviedb.org", "api.bgm.tv", "api4.thetvdb.com"}
_POOL_IDLE = 30.0
_POOL_PER_KEY = 12
_pool_lock = threading.Lock()
_pool = {}
# 留着的连接被对方（或代理）关掉时会这样失败，换新连接重试一次是安全的：都是只读请求。
_RETRY_ON_REUSE = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)


def _pool_take(key):
    now = time.monotonic()
    with _pool_lock:
        idle = _pool.get(key) or []
        while idle:
            conn, since = idle.pop()
            if now - since < _POOL_IDLE:
                return conn
            conn.close()
    return None


def _pool_give(key, conn):
    with _pool_lock:
        idle = _pool.setdefault(key, [])
        if len(idle) < _POOL_PER_KEY:
            idle.append((conn, time.monotonic()))
            return
    conn.close()


def _proxy_parts(proxy):
    """(host, port, tunnel headers) for an http(s) proxy URL, or None to leave it to urllib."""
    parts = urlsplit(proxy)
    if parts.scheme not in ("http", "https") or not parts.hostname or not parts.port:
        return None
    headers = {}
    if parts.username is not None:
        token = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(token.encode()).decode()
    return parts.hostname, parts.port, headers


def _new_connection(host, port, proxy, timeout):
    if not proxy:
        return http.client.HTTPSConnection(host, port, timeout=timeout)
    proxy_host, proxy_port, tunnel_headers = proxy
    # 和 urllib 一样：明文连到代理，CONNECT 打通隧道后再和目标站点握手。
    conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout)
    conn.set_tunnel(host, port, headers=tunnel_headers)
    return conn


def _pooled_get(request, timeout, limit, proxy_url):
    """The body of a GET over a kept connection; None hands the request back to urllib."""
    proxy = None
    if proxy_url:
        proxy = _proxy_parts(proxy_url)
        if proxy is None:
            return None
    target = urlsplit(request.full_url)
    host, port = target.hostname, target.port or 443
    headers = {**dict(request.header_items()), "Accept-Encoding": "gzip"}
    key = (host, port, proxy_url)
    for attempt in range(2):
        conn = _pool_take(key) if attempt == 0 else None
        reused = conn is not None
        if conn is None:
            conn = _new_connection(host, port, proxy, timeout)
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
        try:
            conn.request("GET", request.selector, headers=headers)
            response = conn.getresponse()
            body = response.read(limit + 1)
        except _RETRY_ON_REUSE:
            conn.close()
            if reused:
                # 留着的连接已被对方关掉：换一条新的再问一次。
                continue
            raise
        except BaseException:
            conn.close()
            raise
        if response.isclosed() and not response.will_close:
            _pool_give(key, conn)
        else:
            conn.close()
        if 300 <= response.status < 400:
            # 跳转交给 urllib，它会在跨站时去掉授权头。
            return None
        if response.status >= 400:
            raise _status_error(response.status, host)
        if len(body) > limit:
            return body
        if (response.getheader("Content-Encoding") or "").lower() == "gzip":
            try:
                # 解压后最多留 limit+1 字节，超出的由调用方按「超过大小限制」处理。
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, limit + 1)
            except zlib.error:
                raise CatalogError("上游响应格式有误", 502) from None
        return body
    return None


def read_url(
    url,
    *,
    headers=None,
    data=None,
    limit=16 * 1024 * 1024,
    timeout=15,
    config=None,
    method=None,
):
    base_headers = {
        "User-Agent": "AnimeBD/1.0 (personal Blu-ray catalog)",
        "Accept": "application/json",
    }
    if data is not None:
        base_headers["Content-Type"] = "application/json"
    request = Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={**base_headers, **(headers or {})},
        method=method,
    )
    open_request = urlopen
    routing = config or {}
    service = PROXY_HOSTS.get(request.host)
    proxy_handler = None
    if request.type == "https" and service:
        address = (
            proxy_address(routing)
            if service in routing.get("proxy_services", ["bangumi"])
            else ""
        )
        if address:
            proxy_handler = ProxyHandler({"https": address})
        elif routing.get("proxy_mode") in {"off", "custom"} or (
            config is not None and routing.get("proxy_mode", "inherit") == "inherit"
        ):
            proxy_handler = ProxyHandler({})
    elif request.type == "https" and config is not None and routing.get("proxy_mode") == "off":
        proxy_handler = ProxyHandler({})
    untouched = build_opener is _ORIG_BUILD_OPENER and urlopen is _ORIG_URLOPEN
    if (
        untouched
        and proxy_handler is not None
        and request.host in _POOLED_HOSTS
        and data is None
        and (method or "GET") == "GET"
    ):
        try:
            result = _pooled_get(
                request, timeout, limit, proxy_handler.proxies.get("https", "")
            )
        except (OSError, http.client.HTTPException):
            raise _connection_error(service) from None
        if result is not None:
            if len(result) > limit:
                raise CatalogError("上游响应超过大小限制", 502)
            return result
    if untouched:
        handlers = [_SafeAuthRedirectHandler()]
        if proxy_handler is not None:
            handlers.append(proxy_handler)
        open_request = build_opener(*handlers).open
    elif proxy_handler is not None:
        open_request = build_opener(proxy_handler).open
    try:
        with open_request(request, timeout=timeout) as response:
            result = response.read(limit + 1)
    except HTTPError as exc:
        exc.close()
        raise _status_error(exc.code, request.host) from None
    except (OSError, URLError, TimeoutError, http.client.HTTPException):
        raise _connection_error(service) from None
    if len(result) > limit:
        raise CatalogError("上游响应超过大小限制", 502)
    return result


def http_json(url, params=None, **kwargs):
    if params:
        url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
    try:
        return json.loads(read_url(url, **kwargs))
    except (UnicodeError, json.JSONDecodeError):
        raise CatalogError("上游响应格式有误", 502) from None


_CATALOG_BASE_SCHEMA = """
        CREATE TABLE IF NOT EXISTS years(
            namespace TEXT, year INTEGER, version TEXT, updated REAL,
            cards TEXT, PRIMARY KEY(namespace, year));
        CREATE TABLE IF NOT EXISTS imports(
            namespace TEXT, year INTEGER, offset INTEGER, total INTEGER,
            draft TEXT, error TEXT, attempted REAL,
            PRIMARY KEY(namespace, year));
        CREATE TABLE IF NOT EXISTS decisions(
            namespace TEXT, subject INTEGER, provider TEXT, ordering TEXT,
            kind TEXT, work_id TEXT, scope TEXT, action TEXT, work TEXT, checked TEXT,
            PRIMARY KEY(namespace, subject, provider, ordering, kind, work_id, scope));
        CREATE TABLE IF NOT EXISTS mapping_version(id INTEGER PRIMARY KEY, version TEXT, refreshed REAL);
        CREATE TABLE IF NOT EXISTS community(subject INTEGER PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS decision_sources(
            namespace TEXT, subject INTEGER, provider TEXT, ordering TEXT, signature TEXT,
            PRIMARY KEY(namespace, subject, provider, ordering));
        CREATE TABLE IF NOT EXISTS metadata_cache(
            namespace TEXT, cache_key TEXT, value TEXT, updated REAL,
            PRIMARY KEY(namespace, cache_key));
        CREATE TABLE IF NOT EXISTS catalog_watched(
            namespace TEXT, year INTEGER, PRIMARY KEY(namespace, year));
        CREATE TABLE IF NOT EXISTS catalog_schedule(
            namespace TEXT PRIMARY KEY, interval_days INTEGER NOT NULL DEFAULT 7,
            next_run REAL NOT NULL, last_success REAL, started REAL,
            status TEXT NOT NULL DEFAULT 'idle', pending TEXT NOT NULL DEFAULT '[]',
            total INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS source_overrides(
            namespace TEXT NOT NULL, subject INTEGER NOT NULL,
            tier TEXT NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(namespace, subject));
        CREATE TABLE IF NOT EXISTS artwork_overrides(
            namespace TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL,
            work_id TEXT NOT NULL, logo_mode TEXT NOT NULL DEFAULT 'auto',
            logo_url TEXT NOT NULL DEFAULT '', backdrop_url TEXT NOT NULL DEFAULT '',
            updated REAL NOT NULL,
            PRIMARY KEY(namespace, provider, kind, work_id));
        CREATE TABLE IF NOT EXISTS artwork_season_overrides(
            namespace TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL,
            work_id TEXT NOT NULL, season INTEGER NOT NULL,
            logo_mode TEXT NOT NULL DEFAULT 'inherit',
            logo_url TEXT NOT NULL DEFAULT '', backdrop_url TEXT NOT NULL DEFAULT '',
            updated REAL NOT NULL,
            PRIMARY KEY(namespace, provider, kind, work_id, season));
        CREATE TABLE IF NOT EXISTS subjects(
            namespace TEXT NOT NULL, subject_id INTEGER NOT NULL,
            year INTEGER NOT NULL, updated REAL NOT NULL, card TEXT NOT NULL,
            PRIMARY KEY(namespace, subject_id));
        CREATE INDEX IF NOT EXISTS ix_subjects_ns_year ON subjects(namespace, year);
        CREATE TABLE IF NOT EXISTS community_targets(
            kind TEXT NOT NULL, target_id TEXT NOT NULL, subject INTEGER NOT NULL,
            PRIMARY KEY(kind, target_id, subject));
"""


def _migrate_catalog_v3(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS source_overrides(
               namespace TEXT NOT NULL, subject INTEGER NOT NULL,
               tier TEXT NOT NULL, updated REAL NOT NULL,
               PRIMARY KEY(namespace, subject))"""
    )


def _migrate_catalog_v4(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS artwork_overrides(
               namespace TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL,
               work_id TEXT NOT NULL, logo_mode TEXT NOT NULL DEFAULT 'auto',
               logo_url TEXT NOT NULL DEFAULT '', backdrop_url TEXT NOT NULL DEFAULT '',
               updated REAL NOT NULL,
               PRIMARY KEY(namespace, provider, kind, work_id))"""
    )


def _migrate_catalog_v5(conn):
    # 某一季自己的标题 Logo 和横幅；没有这一行的季跟着整部作品（artwork_overrides）。
    conn.execute(
        """CREATE TABLE IF NOT EXISTS artwork_season_overrides(
               namespace TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL,
               work_id TEXT NOT NULL, season INTEGER NOT NULL,
               logo_mode TEXT NOT NULL DEFAULT 'inherit',
               logo_url TEXT NOT NULL DEFAULT '', backdrop_url TEXT NOT NULL DEFAULT '',
               updated REAL NOT NULL,
               PRIMARY KEY(namespace, provider, kind, work_id, season))"""
    )


def index_year_cards(conn, ns, year, updated, cards):
    """Maintain the O(log N) subject lookup table for one namespace/year snapshot."""
    conn.execute("DELETE FROM subjects WHERE namespace=? AND year=?", (ns, int(year)))
    rows = []
    for card in cards:
        if isinstance(card, dict) and card.get("subject_id") is not None:
            try:
                sid = int(card["subject_id"])
            except (TypeError, ValueError):
                continue
            rows.append((ns, sid, int(year), float(updated or 0), compact(card)))
    if rows:
        conn.executemany(
            """INSERT INTO subjects(namespace, subject_id, year, updated, card)
               VALUES(?,?,?,?,?)
               ON CONFLICT(namespace, subject_id) DO UPDATE SET
                   year=excluded.year,
                   updated=excluded.updated,
                   card=excluded.card
               WHERE excluded.updated >= subjects.updated""",
            rows,
        )


def index_community_targets(conn, buckets):
    """Maintain the reverse index (kind, target_id) -> Bangumi subject."""
    conn.execute("DELETE FROM community_targets")
    rows = []
    for sid, val in buckets.items():
        if not isinstance(val, dict):
            continue
        for target in val.get("targets") or ():
            if (
                isinstance(target, dict)
                and target.get("type") in ("tv", "movie")
                and target.get("id") is not None
            ):
                rows.append((str(target["type"]), str(target["id"]), int(sid)))
    if rows:
        conn.executemany(
            "INSERT OR IGNORE INTO community_targets(kind, target_id, subject) VALUES(?,?,?)",
            rows,
        )


def _migrate_catalog_v6(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS subjects(
               namespace TEXT NOT NULL, subject_id INTEGER NOT NULL,
               year INTEGER NOT NULL, updated REAL NOT NULL, card TEXT NOT NULL,
               PRIMARY KEY(namespace, subject_id))"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_subjects_ns_year ON subjects(namespace, year)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS community_targets(
               kind TEXT NOT NULL, target_id TEXT NOT NULL, subject INTEGER NOT NULL,
               PRIMARY KEY(kind, target_id, subject))"""
    )
    for row in conn.execute("SELECT namespace, year, updated, cards FROM years").fetchall():
        try:
            cards = json.loads(row["cards"] or "[]")
        except (TypeError, ValueError):
            continue
        if isinstance(cards, list):
            index_year_cards(conn, row["namespace"], row["year"], row["updated"], cards)
    buckets = {}
    for row in conn.execute("SELECT subject, payload FROM community").fetchall():
        try:
            doc = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict):
            buckets[int(row["subject"])] = doc
    if buckets:
        index_community_targets(conn, buckets)


def db_at(root):
    """catalog.sqlite3 上的一次事务（见 backend.db.transaction）。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    return transaction(
        catalog_path(root),
        _CATALOG_BASE_SCHEMA,
        migrations={
            3: _migrate_catalog_v3,
            4: _migrate_catalog_v4,
            5: _migrate_catalog_v5,
            6: _migrate_catalog_v6,
        },
        base_version=2,
        timeout=10,
    )


def namespace(config):
    return "demo" if config.get("mode", "demo") == "demo" else "live"


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
