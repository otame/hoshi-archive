"""Shared normalization, persistence and bounded HTTP reads for catalog adapters."""

import http.client
import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
    urlopen,
)

from ..sqlite_schema import migrate_schema
from ..settings import PROXY_HOSTS, proxy_address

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
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def fold(value):
    return "".join(
        c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum()
    )


def numeric_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,14}", str(value)):
        raise CatalogError("条目 ID 必须是正整数")
    return str(value)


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
    if build_opener is _ORIG_BUILD_OPENER and urlopen is _ORIG_URLOPEN:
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
        msg = {
            401: "授权失效，请检查连接设置",
            403: "当前授权无权访问",
            404: "目标不存在或已移除",
            429: "上游请求频率受限，请稍后重试",
        }.get(exc.code, "上游服务暂不可用")
        raise CatalogError(
            msg, exc.code if exc.code in (401, 403, 404, 429) else 502
        ) from None
    except (OSError, URLError, TimeoutError, http.client.HTTPException):
        raise CatalogError("无法连接上游数据源，请检查连接后重试", 503) from None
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


@contextmanager
def db_at(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "catalog.sqlite3", timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        migrate_schema(
            conn,
            _CATALOG_BASE_SCHEMA,
            migrations={3: _migrate_catalog_v3, 4: _migrate_catalog_v4},
            base_version=2,
        )
        yield conn
        conn.commit()
    finally:
        conn.close()


def namespace(config):
    return "demo" if config.get("mode", "demo") == "demo" else "live"


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
