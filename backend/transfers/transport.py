import http.client
import json
import threading
from urllib import error, parse, request

import requests
from requests.adapters import HTTPAdapter

from ..rate_limit import DOMAIN_LIMITER
from ..settings_ui import settings_path
from .torrents import TransferError

MAX_RESPONSE = 16 * 1024 * 1024
_SESSION_LOCK = threading.Lock()
_SESSIONS: dict[tuple, requests.Session] = {}
_MAX_POOLED_SESSIONS = 16
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_ORIG_OPENER_OPEN = request.OpenerDirector.open


def _pooled_session(direct: bool, proxy: str, cookie_jar):
    """按 (直连, 代理, cookie_jar) 复用持久化 HTTP 连接池（Keep-Alive + GZip）。"""
    key = (bool(direct), proxy or "", id(cookie_jar) if cookie_jar is not None else 0)
    with _SESSION_LOCK:
        session = _SESSIONS.get(key)
        if session is not None:
            return session
        session = requests.Session()
        session.trust_env = not (direct or proxy)
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        elif direct:
            session.proxies.clear()
        if cookie_jar is not None:
            session.cookies = cookie_jar
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        if len(_SESSIONS) >= _MAX_POOLED_SESSIONS:
            # 仅驱逐不带共享登录态的会话；保留活动连接池大小有界。
            victim = next((k for k in _SESSIONS if k[2] == 0), next(iter(_SESSIONS)))
            old = _SESSIONS.pop(victim, None)
            if old is not None:
                old.close()
        _SESSIONS[key] = session
        return session


def base_url(value, field="qb_url"):
    try:
        parts = parse.urlsplit(str(value or "").rstrip("/"))
    except ValueError:
        parts = None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise TransferError(
            "CONFIG_REQUIRED", f"请在{settings_path(field)}配置有效服务地址", field=field
        )
    return parts.geturl()


def origin(url):
    parts = parse.urlsplit(url)
    return (
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def _check_redirect_origin(current_url, newurl, sibling_hosts):
    target = origin(newurl)
    if target != origin(current_url) and not (
        target[0] == "https"
        and target[2] == 443
        and (target[1] or "").lower() in sibling_hosts
    ):
        raise TransferError(
            "UPSTREAM_REDIRECT",
            f"来源转向其他主机（{target[1] or '未知'}），请核对配置的服务地址",
            502,
        )


class SafeRedirect(request.HTTPRedirectHandler):
    """Follow redirects on the same origin, or to an explicitly trusted HTTPS sibling host."""

    def __init__(self, sibling_hosts=frozenset()):
        super().__init__()
        self.sibling_hosts = frozenset(h.lower() for h in sibling_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_redirect_origin(req.full_url, newurl, self.sibling_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def conditional_headers(etag, last_modified):
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return headers


def conditional_result(response, body, etag="", last_modified=""):
    """Only a 304 may reuse validators missing from the response."""
    headers = getattr(response, "headers", None) or {}
    status = (
        getattr(response, "status_code", None)
        or getattr(response, "status", None)
        or getattr(response, "code", 200)
    )
    return (
        int(status),
        body,
        headers.get("ETag") or etag or "",
        headers.get("Last-Modified") or last_modified or "",
    )


class Http:
    def __init__(
        self,
        *,
        direct=False,
        proxy="",
        timeout=10,
        rate_limit=True,
        sibling_hosts=frozenset(),
        field=None,
        cookie_jar=None,
    ):
        self.field = field
        self.rate_limit = bool(rate_limit)
        self.timeout = timeout
        self.direct = bool(direct)
        self.proxy = proxy or ""
        self.sibling_hosts = frozenset(h.lower() for h in sibling_hosts)
        self.cookie_jar = cookie_jar
        self._custom_opener = None

    @property
    def opener(self):
        if self._custom_opener is not None:
            return self._custom_opener
        handlers = [
            SafeRedirect(self.sibling_hosts),
            request.HTTPCookieProcessor(self.cookie_jar),
        ]
        if self.proxy:
            handlers.append(request.ProxyHandler({"https": self.proxy, "http": self.proxy}))
        elif self.direct:
            handlers.append(request.ProxyHandler({}))
        return request.build_opener(*handlers)

    @opener.setter
    def opener(self, value):
        self._custom_opener = value

    def get(self, url, *, params=None, headers=None, until=None):
        if params:
            url += ("&" if "?" in url else "?") + parse.urlencode(params)
        return self.send(url, headers=headers, until=until)

    @staticmethod
    def _service_error(code, message, status, field):
        """只有使用用户填写的服务地址时，才引导检查对应的连接设置。"""
        if field:
            if code == "AUTH_REQUIRED":
                field = "prowlarr_key" if field == "prowlarr_url" else "qb_api_key"
            message += f"。请核对{settings_path(field)}中的连接信息"
        return TransferError(code, message, status, field=field)

    def send(self, url, data=None, headers=None, until=None):
        """`until(body)` ends the read early, once the part read so far is enough."""
        return self._request(url, data=data, headers=headers, until=until)

    def get_conditional(
        self,
        url,
        *,
        etag="",
        last_modified="",
        headers=None,
        max_bytes=4 * 1024 * 1024,
    ):
        """Conditional GET supporting ETag / If-Modified-Since 304 responses."""
        return self._request(
            url, headers=headers, validators=(etag, last_modified), max_bytes=max_bytes
        )

    def _request(self, url, *, headers, data=None, until=None, validators=None, max_bytes=MAX_RESPONSE):
        if self.rate_limit:
            DOMAIN_LIMITER.acquire(url)
        hdr = {"User-Agent": "AnimeBDShelf/1.0", **(headers or {})}
        # Conditional requests are for feeds, not user-configured service connections.
        field = self.field
        if validators is not None:
            hdr.update(conditional_headers(*validators))
            field = None
        if self._custom_opener is not None or request.OpenerDirector.open is not _ORIG_OPENER_OPEN:
            return self._request_opener(
                url, hdr, field, data=data, until=until, validators=validators, max_bytes=max_bytes
            )
        return self._request_pooled(
            url, hdr, field, data=data, until=until, validators=validators, max_bytes=max_bytes
        )

    def _request_pooled(self, url, hdr, field, *, data=None, until=None, validators=None, max_bytes=MAX_RESPONSE):
        session = _pooled_session(self.direct, self.proxy, self.cookie_jar)
        method = "POST" if data is not None else "GET"
        req_headers = {"Accept-Encoding": "gzip, deflate", **hdr}
        current_url = url
        body_data = data
        try:
            for _ in range(10):
                with session.request(
                    method,
                    current_url,
                    data=body_data,
                    headers=req_headers,
                    timeout=self.timeout,
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    status = response.status_code
                    if status in _REDIRECT_CODES and response.headers.get("Location"):
                        newurl = parse.urljoin(current_url, response.headers["Location"])
                        _check_redirect_origin(current_url, newurl, self.sibling_hosts)
                        if status in (301, 302, 303) and method == "POST":
                            method = "GET"
                            body_data = None
                        current_url = newurl
                        continue
                    if status == 304 and validators is not None:
                        return conditional_result(response, b"", *validators)
                    if status in (401, 403):
                        raise self._service_error(
                            "AUTH_REQUIRED", "授权失效，请检查账号、索引器或访问权限", 502, field
                        )
                    if status == 429:
                        DOMAIN_LIMITER.note_retry_after(url, response.headers.get("Retry-After"))
                        raise TransferError("RATE_LIMITED", "来源暂时限流，请稍后重试", 503)
                    if status >= 400:
                        raise TransferError(
                            "UPSTREAM_HTTP", f"外部服务返回 HTTP {status}", 502, http_status=status
                        )
                    if until is not None:
                        buf = bytearray()
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            if not chunk:
                                continue
                            buf += chunk
                            if len(buf) > MAX_RESPONSE:
                                raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                            if until(buf):
                                break
                        return bytes(buf)
                    buf = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                    body = bytes(buf)
                    if validators is not None:
                        return conditional_result(response, body)
                    return body
            raise TransferError("UPSTREAM_REDIRECT", "来源重定向次数过多", 502)
        except TransferError:
            raise
        except requests.Timeout:
            raise self._service_error(
                "UPSTREAM_TIMEOUT", "连接或读取来源超时", 503, field
            ) from None
        except (requests.RequestException, OSError, http.client.HTTPException):
            raise self._service_error(
                "UPSTREAM_UNAVAILABLE", "外部服务暂时不可达，请检查连接后重试", 503, field
            ) from None

    def _request_opener(self, url, hdr, field, *, data=None, until=None, validators=None, max_bytes=MAX_RESPONSE):
        req = request.Request(url, data=data, headers=hdr)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                if until is not None:
                    return _read_until(response, until)
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                if validators is not None:
                    return conditional_result(response, body)
                return body
        except error.HTTPError as exc:
            exc.close()
            if exc.code == 304 and validators is not None:
                return conditional_result(exc, b"", *validators)
            if exc.code in (401, 403):
                raise self._service_error(
                    "AUTH_REQUIRED", "授权失效，请检查账号、索引器或访问权限", 502, field
                ) from None
            if exc.code == 429:
                DOMAIN_LIMITER.note_retry_after(url, (exc.headers or {}).get("Retry-After"))
                raise TransferError("RATE_LIMITED", "来源暂时限流，请稍后重试", 503) from None
            raise TransferError(
                "UPSTREAM_HTTP", f"外部服务返回 HTTP {exc.code}", 502, http_status=exc.code
            ) from None
        except (OSError, error.URLError, http.client.HTTPException) as exc:
            if isinstance(getattr(exc, "reason", exc), TimeoutError):
                raise self._service_error(
                    "UPSTREAM_TIMEOUT", "连接或读取来源超时", 503, field
                ) from None
            raise self._service_error(
                "UPSTREAM_UNAVAILABLE", "外部服务暂时不可达，请检查连接后重试", 503, field
            ) from None


def _read_until(response, done):
    """Read piece by piece and stop as soon as done(body) holds.

    Leaving early closes the connection, so the rest is never downloaded. That matters
    for pages a server renders slowly as it sends them, with the useful part on top.
    """
    body = bytearray()
    # read1 hands back what has arrived; read(n) would wait for all n bytes.
    read = getattr(response, "read1", None) or response.read
    while chunk := read(64 * 1024):
        body += chunk
        if len(body) > MAX_RESPONSE:
            raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
        if done(body):
            break
    return bytes(body)


def json_data(raw):
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError, TypeError):
        raise TransferError("INVALID_RESPONSE", "来源响应格式无法识别", 502) from None
