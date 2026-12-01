import http.client
import http.cookiejar
import json
from urllib import error, parse, request

from .torrents import TransferError


def base_url(value):
    parts = parse.urlsplit(str(value or "").rstrip("/"))
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise TransferError("CONFIG_REQUIRED", "请在设置中配置有效服务地址")
    return parts.geturl()


def origin(url):
    parts = parse.urlsplit(url)
    return (
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
    )


class SafeRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin(newurl) != origin(req.full_url):
            raise TransferError(
                "UPSTREAM_REDIRECT", "来源转向其他主机，请核对配置的服务地址", 502
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Http:
    def __init__(self, *, direct=False, proxy="", timeout=10):
        self.timeout = timeout
        handlers = [
            SafeRedirect,
            request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        ]
        if proxy:
            handlers.append(request.ProxyHandler({"https": proxy, "http": proxy}))
        elif direct:
            handlers.append(request.ProxyHandler({}))
        self.opener = request.build_opener(*handlers)

    def get(self, url, *, params=None, headers=None):
        if params:
            url += ("&" if "?" in url else "?") + parse.urlencode(params)
        return self.send(url, headers=headers)

    def send(self, url, data=None, headers=None):
        hdr = {"User-Agent": "AnimeBDShelf/1.0", **(headers or {})}
        req = request.Request(url, data=data, headers=hdr)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                result = response.read(16 * 1024 * 1024 + 1)
                if len(result) > 16 * 1024 * 1024:
                    raise TransferError("RESPONSE_LIMIT", "来源响应过大", 502)
                return result
        except error.HTTPError as exc:
            if exc.code in (401, 403):
                raise TransferError(
                    "AUTH_REQUIRED", "授权失效，请检查账号、索引器或访问权限", 502
                ) from None
            if exc.code == 429:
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


def json_data(raw):
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError, TypeError):
        raise TransferError("INVALID_RESPONSE", "来源响应格式无法识别", 502) from None
