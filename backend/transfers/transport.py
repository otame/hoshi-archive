import http.client
import http.cookiejar
import json
from urllib import error, parse, request

from ..rate_limit import DOMAIN_LIMITER, parse_retry_after
from ..settings_ui import settings_path
from .torrents import TransferError

MAX_RESPONSE = 16 * 1024 * 1024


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


class SafeRedirect(request.HTTPRedirectHandler):
    """Follow redirects on the same origin, or to an explicitly trusted HTTPS sibling host."""

    def __init__(self, sibling_hosts=frozenset()):
        super().__init__()
        self.sibling_hosts = frozenset(h.lower() for h in sibling_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = origin(newurl)
        if target != origin(req.full_url) and not (
            target[0] == "https"
            and target[2] == 443
            and (target[1] or "").lower() in self.sibling_hosts
        ):
            raise TransferError(
                "UPSTREAM_REDIRECT",
                f"来源转向其他主机（{target[1] or '未知'}），请核对配置的服务地址",
                502,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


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
    ):
        self.direct = bool(direct)
        self.field = field
        self.rate_limit = bool(rate_limit)
        self.timeout = timeout
        handlers = [
            SafeRedirect(sibling_hosts),
            request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        ]
        if proxy:
            handlers.append(request.ProxyHandler({"https": proxy, "http": proxy}))
        elif direct:
            handlers.append(request.ProxyHandler({}))
        self.opener = request.build_opener(*handlers)

    def get(self, url, *, params=None, headers=None, until=None):
        if params:
            url += ("&" if "?" in url else "?") + parse.urlencode(params)
        return self.send(url, headers=headers, until=until)

    def _acquire_limit(self, url):
        if self.rate_limit:
            DOMAIN_LIMITER.acquire(url)

    def _service_error(self, code, message, status):
        """只有使用用户填写的服务地址时，才引导检查对应的连接设置。"""
        field = self.field
        if field:
            if code == "AUTH_REQUIRED":
                field = "prowlarr_key" if field == "prowlarr_url" else "qb_api_key"
            message += f"。请核对{settings_path(field)}中的连接信息"
        return TransferError(code, message, status, field=field)

    def send(self, url, data=None, headers=None, until=None):
        """`until(body)` ends the read early, once the part read so far is enough."""
        self._acquire_limit(url)
        hdr = {"User-Agent": "AnimeBDShelf/1.0", **(headers or {})}
        req = request.Request(url, data=data, headers=hdr)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                if until is not None:
                    return _read_until(response, until)
                result = response.read(MAX_RESPONSE + 1)
                if len(result) > MAX_RESPONSE:
                    raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                return result
        except error.HTTPError as exc:
            if exc.code in (401, 403):
                raise self._service_error(
                    "AUTH_REQUIRED", "授权失效，请检查账号、索引器或访问权限", 502
                ) from None
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                DOMAIN_LIMITER.note_retry_after(
                    url, parse_retry_after(retry_after, clock=DOMAIN_LIMITER._clock)
                )
                raise TransferError(
                    "RATE_LIMITED", "来源暂时限流，请稍后重试", 503
                ) from None
            raise TransferError(
                "UPSTREAM_HTTP", f"外部服务返回 HTTP {exc.code}", 502
            ) from None
        except (OSError, error.URLError, http.client.HTTPException) as exc:
            if isinstance(getattr(exc, "reason", exc), TimeoutError):
                raise self._service_error(
                    "UPSTREAM_TIMEOUT", "连接或读取来源超时", 503
                ) from None
            raise self._service_error(
                "UPSTREAM_UNAVAILABLE", "外部服务暂时不可达，请检查连接后重试", 503
            ) from None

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
        self._acquire_limit(url)
        hdr = {"User-Agent": "AnimeBDShelf/1.0", **(headers or {})}
        if etag:
            hdr["If-None-Match"] = etag
        if last_modified:
            hdr["If-Modified-Since"] = last_modified
        req = request.Request(url, headers=hdr)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                resp_headers = getattr(response, "headers", None)
                new_etag = (
                    resp_headers.get("ETag", "") if resp_headers is not None else ""
                ) or ""
                new_lm = (
                    resp_headers.get("Last-Modified", "")
                    if resp_headers is not None
                    else ""
                ) or ""
                status = getattr(response, "status", None) or getattr(
                    response, "code", 200
                )
                return int(status), body, new_etag, new_lm
        except error.HTTPError as exc:
            if exc.code == 304:
                new_etag = (
                    (exc.headers.get("ETag") if exc.headers else None) or etag or ""
                )
                new_lm = (
                    (exc.headers.get("Last-Modified") if exc.headers else None)
                    or last_modified
                    or ""
                )
                return 304, b"", new_etag, new_lm
            if exc.code in (401, 403):
                raise TransferError(
                    "AUTH_REQUIRED", "授权失效，请检查账号、索引器或访问权限", 502
                ) from None
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                DOMAIN_LIMITER.note_retry_after(
                    url, parse_retry_after(retry_after, clock=DOMAIN_LIMITER._clock)
                )
                raise TransferError(
                    "RATE_LIMITED", "来源暂时限流，请稍后重试", 503
                ) from None
            raise TransferError(
                "UPSTREAM_HTTP", f"外部服务返回 HTTP {exc.code}", 502
            ) from None
        except (OSError, error.URLError, http.client.HTTPException) as exc:
            if isinstance(getattr(exc, "reason", exc), TimeoutError):
                raise TransferError(
                    "UPSTREAM_TIMEOUT", "连接或读取来源超时", 503
                ) from None
            raise TransferError(
                "UPSTREAM_UNAVAILABLE", "外部服务暂时不可达，请检查连接后重试", 503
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
