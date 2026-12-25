import http.client
import json
from urllib import error, parse, request

from ..rate_limit import DOMAIN_LIMITER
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
    status = getattr(response, "status", None) or getattr(response, "code", 200)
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
        handlers = [
            SafeRedirect(sibling_hosts),
            request.HTTPCookieProcessor(cookie_jar),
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
