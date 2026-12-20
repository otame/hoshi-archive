"""日志配置与密钥脱敏。

``configure_logging()`` 在进程启动时调用一次（见 ``server.py``）：根日志器挂一个输出到
stderr 的处理器，格式带时间、级别和日志器名；Uvicorn 的 ``uvicorn``、``uvicorn.error``、
``uvicorn.access`` 不再自带处理器，统一交给它输出。级别由 ``ANIMEBD_LOG_LEVEL`` 决定
（默认 INFO，不区分大小写），只作用于片库自身（``backend.*``）和 Uvicorn；第三方库
（httpx2 会把每个请求的完整地址记成 INFO）保持 WARNING，设成 ERROR / CRITICAL 时随之调高。

这个处理器输出的每一行都会先脱敏，包括异常堆栈：

* 地址里名字像密钥的查询参数（api_key、apikey、token、access_token、X-Plex-Token、
  passkey、pin、key、auth、sig、signature、password……），也包括百分号编码后的写法；
* ``Authorization`` 请求头（Bearer、Basic 等）和单独出现的 ``Bearer xxx``；
* ``Cookie`` / ``Set-Cookie`` 的值；
* 地址中的账号密码（``scheme://user:pass@host``）；
* 路径里带 passkey 的 Tracker announce 地址（``/<passkey>/announce``）；
* 当前保存的各项密钥原文（``settings.SECRET_FIELDS``，代理地址只取其中的账号密码）
  以及环境变量里的管理员密码、``ANIMEBD_BANGUMI_PROXY`` 中的账号密码。少于 6 个字符的
  值不处理，免得把常见词语也换掉。

请求头和名字像密钥的字段（X-Api-Key、X-Plex-Token 等）无论写成 ``Name: value`` 文本、
字典 / JSON、``(名, 值)`` 元组（ASGI scope、httpx2 ``multi_items()``、Starlette
``Headers(raw=…)``），还是 ``b'…'`` 字节串，都会遮盖。

密钥原文来自 ``set_secret_source()`` 登记的回调（返回当前配置），结果缓存约 30 秒，
不会每写一行日志就查一次 SQLite。脱敏过程中的任何异常都不会让日志丢失或抛到调用方。

日志约定：有了这层脱敏，新代码可以在 DEBUG 级别带 ``exc_info`` 记录完整异常；ERROR
级别的消息仍然只写异常类型名等概要，不要直接拼接异常原文——脱敏靠模式匹配，挡不住
所有写法。
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from urllib.parse import quote, quote_plus, unquote, urlsplit

LEVEL_ENV = "ANIMEBD_LOG_LEVEL"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MASK = "***"
SECRET_TTL = 30.0
MIN_SECRET_LENGTH = 6

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "fatal": logging.CRITICAL,
}
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
# settings.SECRET_FIELDS 读不到时（例如模块被调整）的后备名单。
_FALLBACK_SECRET_FIELDS = frozenset(
    {
        "tmdb_token",
        "tvdb_key",
        "tvdb_pin",
        "qb_password",
        "qb_api_key",
        "plex_token",
        "proxy_url",
        "prowlarr_key",
        "opensubtitles_key",
        "opensubtitles_password",
        "bangumi_token",
    }
)
# 不进配置、只在环境变量里的密钥。
_ENV_SECRETS = ("ANIMEBD_ADMIN_PASSWORD",)
_ENV_SECRET_URLS = ("ANIMEBD_BANGUMI_PROXY",)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 模式脱敏
# ---------------------------------------------------------------------------

# 一看就是密钥的名字：任何位置出现都处理，分隔符可以是 = 或 :（请求头、JSON）。
_STRONG_NAME = (
    r"(?:[a-z0-9]+[_.\-])*"
    r"(?:token|password|passwd|passphrase|pwd|secret|passkey|apikey|authkey"
    r"|signature|torrent_pass|credentials?)"
    r"|(?:[a-z0-9]+[_.\-])+(?:key|pin|sig|auth)"
)
# 单独看可能是普通词的名字，只在查询串里（? & ; 之后）处理。
_WEAK_NAME = r"key|pin|auth|sig|sign|secure"

_QUERY_PARAM = re.compile(
    r"(?P<pre>[?&;]|%3F|%26)"
    rf"(?P<name>{_STRONG_NAME}|{_WEAK_NAME})"
    r"(?P<sep>=|%3D)"
    r"(?P<value>[^\s\"'&#<>;,)\]}]*)",
    re.IGNORECASE,
)
# Python 字符串字面量的前缀：bytes 的 b'…'（ASGI 请求头、httpx2 的 Headers.raw 都这样打印），
# 以及堆栈源码行里可能出现的 r'…'、f'…' 等。
_STR_PREFIX = r"(?:[bfrtu]|br|rb|fr|rf|tr|rt)?"
_QUOTED = rf"{_STR_PREFIX}(?:\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*')"
_NAMED_SECRET = re.compile(
    r"(?<![a-z0-9_.\-])"
    rf"(?P<name>{_STRONG_NAME})"
    r"(?P<sep>=|%3D|[\"']?:[ \t]*)"
    rf"(?P<value>{_QUOTED}|[^\s\"'&,;#<>)\]}}]*)",
    re.IGNORECASE,
)
# (名, 值) 元组：ASGI scope 的 headers、httpx2 的 multi_items()、Starlette 的 Headers(raw=…)
# 都这样打印。名字和值都必须带引号，免得误伤 "invalid token, 'abc'" 这类普通文字。
_PAIR_SECRET = re.compile(
    rf"(?P<pre>{_STR_PREFIX}[\"'])"
    rf"(?P<name>{_STRONG_NAME})"
    r"(?P<sep>[\"'],\s*)"
    rf"(?P<value>{_QUOTED})",
    re.IGNORECASE,
)
_URL_USERINFO = re.compile(
    r"(?P<scheme>\b[a-z][a-z0-9+.\-]{0,31}://)(?P<userinfo>[^\s/?#\"'<>]{1,512})@",
    re.IGNORECASE,
)
_AUTH_HEADER = re.compile(
    r"\b(?P<name>(?:proxy-)?authorization)"
    rf"(?P<sep>[\"']?[ \t]*[:=][ \t]*(?:{_STR_PREFIX}[\"'])?|[\"'],\s*{_STR_PREFIX}[\"'])"
    r"(?P<scheme>(?:bearer|basic|digest|token|negotiate|ntlm)[ \t]+)?"
    r"(?P<value>[^\r\n\"']+)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?<![\w\-])(?P<scheme>bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
# 单独出现的 Basic 凭据：要求像 base64（含数字、+、/，或小写后紧跟大写），
# 免得把 "Basic settings" 这类普通文字当成凭据。
_BASIC = re.compile(
    r"(?<![\w\-])(?P<scheme>(?i:basic)\s+)"
    r"(?=[A-Za-z0-9+/]*(?:[0-9+/]|[a-z][A-Z]))[A-Za-z0-9+/]{8,}={0,2}(?![\w+/=])"
)
_COOKIE_HEADER = re.compile(
    r"\b(?P<name>set-cookie|cookie)"
    rf"(?P<sep>[\"']?[ \t]*:[ \t]*(?:{_STR_PREFIX}[\"'])?|[\"'],\s*{_STR_PREFIX}[\"'])"
    r"(?P<value>[^\r\n\"']+)",
    re.IGNORECASE,
)
_COOKIE_PAIR = re.compile(r"(?P<name>[^=;,\s]+)=(?P<value>[^;]*)")
_COOKIE_ATTRIBUTES = frozenset(
    {"path", "domain", "expires", "max-age", "samesite", "priority", "partitioned"}
)
# requests/http.cookiejar 的 repr：<Cookie SID=abc for host/>
_COOKIE_REPR = re.compile(r"(?P<head><Cookie\s+[^=\s>]+=)[^\s>]+", re.IGNORECASE)
# 私有 Tracker 把 passkey 放在路径里：/<passkey>/announce、/announce/<passkey>。
_TRACKER_PATH = re.compile(
    r"(?P<pre>/|%2F)[A-Za-z0-9]{16,}(?P<post>/|%2F)(?=(?:announce|scrape)\b)",
    re.IGNORECASE,
)
_TRACKER_SUFFIX = re.compile(
    r"(?P<pre>\b(?:announce|scrape)(?:\.php)?(?:/|%2F))[A-Za-z0-9]{16,}",
    re.IGNORECASE,
)


_QUOTED_VALUE = re.compile(
    rf"(?P<prefix>{_STR_PREFIX})(?P<quote>[\"'])(?P<inner>.*)(?P=quote)\Z",
    re.IGNORECASE | re.DOTALL,
)


def _masked_value(value: str) -> str:
    """Mask one captured value, keeping quotes and a b'…' style prefix; empty values stay."""
    quoted = _QUOTED_VALUE.match(value)
    if quoted:
        inner = quoted["inner"]
        if not inner or inner == MASK:
            return value
        return f"{quoted['prefix']}{quoted['quote']}{MASK}{quoted['quote']}"
    return value if not value or value == MASK else MASK


def _named(match: re.Match) -> str:
    pre = match.groupdict().get("pre") or ""
    return f"{pre}{match['name']}{match['sep']}{_masked_value(match['value'])}"


def _auth_header(match: re.Match) -> str:
    return f"{match['name']}{match['sep']}{match['scheme'] or ''}{MASK}"


def _cookie_header(match: re.Match) -> str:
    def pair(item: re.Match) -> str:
        if item["name"].lower() in _COOKIE_ATTRIBUTES:
            return item.group(0)
        return f"{item['name']}={_masked_value(item['value'])}"

    return f"{match['name']}{match['sep']}{_COOKIE_PAIR.sub(pair, match['value'])}"


_PATTERNS: tuple[tuple[re.Pattern, Callable[[re.Match], str] | str], ...] = (
    (_URL_USERINFO, rf"\g<scheme>{MASK}@"),
    (_AUTH_HEADER, _auth_header),
    (_BEARER, rf"\g<scheme>{MASK}"),
    (_BASIC, rf"\g<scheme>{MASK}"),
    (_COOKIE_HEADER, _cookie_header),
    (_COOKIE_REPR, rf"\g<head>{MASK}"),
    (_QUERY_PARAM, _named),
    (_NAMED_SECRET, _named),
    (_PAIR_SECRET, _named),
    (_TRACKER_PATH, rf"\g<pre>{MASK}\g<post>"),
    (_TRACKER_SUFFIX, rf"\g<pre>{MASK}"),
)


# ---------------------------------------------------------------------------
# 当前保存的密钥原文
# ---------------------------------------------------------------------------


def _secret_fields() -> frozenset[str]:
    try:
        from .settings import SECRET_FIELDS
    except Exception:
        return _FALLBACK_SECRET_FIELDS
    return frozenset(SECRET_FIELDS) or _FALLBACK_SECRET_FIELDS


def _add_secret(found: set[str], value) -> None:
    if not isinstance(value, str):
        return
    value = value.strip()
    if len(value) < MIN_SECRET_LENGTH:
        return
    # 同一个值出现在地址里时多半是百分号编码过的。
    found.update({value, quote(value, safe=""), quote_plus(value, safe="")})


def _add_url_credentials(found: set[str], value) -> None:
    """Only the user:password part of a URL is secret; the proxy address itself is not."""
    if not isinstance(value, str) or "://" not in value:
        return
    try:
        parts = urlsplit(value.strip())
        password = parts.password
    except ValueError:
        return
    if password:
        _add_secret(found, unquote(password))
        _add_secret(found, password)


def secret_values(config: Mapping | None) -> set[str]:
    """Return the configured secret strings (and their URL-encoded forms) worth masking."""
    found: set[str] = set()
    if not isinstance(config, Mapping):
        return found
    for field in _secret_fields():
        value = config.get(field)
        if isinstance(value, str) and "://" in value:
            _add_url_credentials(found, value)
        else:
            _add_secret(found, value)
    return found


def _environment_secrets() -> set[str]:
    found: set[str] = set()
    for name in _ENV_SECRETS:
        _add_secret(found, os.environ.get(name))
    for name in _ENV_SECRET_URLS:
        _add_url_credentials(found, os.environ.get(name))
    return found


def _literal_pattern(values: set[str]) -> re.Pattern | None:
    if not values:
        return None
    # 长的在前：一个密钥恰好包含另一个时，先整体替换长的。
    ordered = sorted(values, key=lambda item: (-len(item), item))
    return re.compile("|".join(re.escape(item) for item in ordered))


class _SecretCache:
    """Literal secret values from the registered source, refreshed at most every ``ttl`` s."""

    def __init__(self, ttl: float = SECRET_TTL):
        self.ttl = ttl
        self.clock = time.monotonic
        self.source: Callable[[], Mapping] | None = None
        self.source_values: set[str] = set()
        self.pattern: re.Pattern | None = None
        self.expires: float | None = None
        # 不可重入、只做非阻塞获取：别的线程正在刷新，或刷新过程中又写了日志，
        # 都直接沿用旧结果，不会等待也不会递归。
        self.lock = threading.Lock()

    def set_source(self, source: Callable[[], Mapping] | None) -> None:
        # 等正在进行的刷新结束，免得它把旧来源的结果写回来。
        with self.lock:
            self.source = source
            self.source_values = set()
            self.expires = None

    def reset(self) -> None:
        self.set_source(None)
        self.pattern = None

    def current(self, refresh: bool = True) -> re.Pattern | None:
        expires = self.expires
        if expires is not None and (not refresh or self.clock() < expires):
            return self.pattern
        if not self.lock.acquire(blocking=False):
            return self.pattern
        try:
            self._refresh()
        except Exception:
            pass
        finally:
            self.lock.release()
        return self.pattern

    def _refresh(self) -> None:
        source = self.source
        try:
            if source is not None:
                self.source_values = secret_values(source())
        except Exception:
            pass  # 读配置失败时沿用上次读到的密钥，过了缓存期再试。
        finally:
            self.expires = self.clock() + self.ttl
        self.pattern = _literal_pattern(self.source_values | _environment_secrets())


_secrets = _SecretCache()


def set_secret_source(source: Callable[[], Mapping] | None) -> None:
    """Register a callable returning the current settings; ``None`` stops reading them."""
    _secrets.set_source(source)


def redact(text: str, *, refresh: bool = True) -> str:
    """Return ``text`` with credentials, tokens and configured secret values masked.

    ``refresh=False`` keeps using the cached secret values even when they are due for a
    reload: the formatter runs under the handler lock, so only the filter (which runs
    before it) calls back into settings. Values are still loaded once if none ever were.
    """
    if not text:
        return text
    literal = _secrets.current(refresh)
    if literal is not None:
        text = literal.sub(MASK, text)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# logging 组件
# ---------------------------------------------------------------------------

_EXCEPTION_FORMATTER = logging.Formatter()


class RedactingFilter(logging.Filter):
    """Scrub the record itself: merged message and args, exception text and stack info."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True  # 格式串和参数对不上：交给处理器报告，它不会打印参数原文。
        try:
            record.msg = redact(message)
            record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = _EXCEPTION_FORMATTER.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
        except Exception:
            pass
        return True


class RedactingFormatter(logging.Formatter):
    """Scrub the fully formatted line, whatever reached it."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        try:
            return redact(text, refresh=False)
        except Exception:
            return f"{record.levelname} {record.name}: 日志脱敏失败，已省略原文"


class RedactingHandler(logging.StreamHandler):
    """Stream handler that never echoes raw log arguments when a record cannot be written."""

    def handleError(self, record: logging.LogRecord) -> None:
        # 标准实现会把 record.msg 和 args 原样打到 stderr，里面可能有密钥；这里只报位置。
        if not logging.raiseExceptions:
            return
        try:
            error = sys.exc_info()[1]
            stream = self.stream or sys.stderr
            stream.write(
                f"--- 日志输出失败：{type(error).__name__}"
                f"（{record.name} {record.pathname}:{record.lineno}）\n"
            )
            stream.flush()
        except Exception:
            pass


def parse_level(raw: str | None) -> tuple[int, bool]:
    """Return ``(level, valid)``; empty means INFO, unknown names fall back to INFO."""
    text = str(raw or "").strip().lower()
    if not text:
        return logging.INFO, True
    level = _LEVELS.get(text)
    return (level, True) if level is not None else (logging.INFO, False)


_warned_level: str | None = None


def _installed_handler(root: logging.Logger) -> RedactingHandler | None:
    for handler in root.handlers:
        if getattr(handler, "_hoshi_archive", False):
            return handler
    return None


def configure_logging(stream=None) -> int:
    """Install the redacting stderr handler and apply ``ANIMEBD_LOG_LEVEL``; safe to repeat."""
    global _warned_level
    raw = os.environ.get(LEVEL_ENV)
    level, valid = parse_level(raw)
    root = logging.getLogger()
    handler = _installed_handler(root)
    if handler is None:
        handler = RedactingHandler(stream)
        handler._hoshi_archive = True
        root.addHandler(handler)
    elif stream is not None:
        handler.setStream(stream)
    handler.setLevel(logging.NOTSET)
    handler.setFormatter(RedactingFormatter(LOG_FORMAT))
    if not any(isinstance(item, RedactingFilter) for item in handler.filters):
        handler.addFilter(RedactingFilter())
    root.setLevel(max(level, logging.WARNING))
    logging.getLogger("backend").setLevel(level)
    for name in _UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        for existing in list(logger.handlers):
            logger.removeHandler(existing)
        logger.propagate = True
        logger.setLevel(logging.NOTSET)
    logging.getLogger("uvicorn").setLevel(level)
    if valid:
        _warned_level = None
    elif raw != _warned_level:
        _warned_level = raw
        log.warning(
            "%s=%r 无效，已改用 INFO（可选 DEBUG、INFO、WARNING、ERROR、CRITICAL）",
            LEVEL_ENV,
            raw,
        )
    return level
