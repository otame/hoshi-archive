"""日志配置与密钥脱敏：ANIMEBD_LOG_LEVEL、统一的处理器和格式、各类密钥的遮盖。"""

import io
import logging
import re
import sys
import threading

import pytest
import uvicorn

from backend import logging_setup, server
from backend.logging_setup import (
    RedactingFilter,
    RedactingFormatter,
    RedactingHandler,
    configure_logging,
    parse_level,
    redact,
    secret_values,
    set_secret_source,
)

_LOGGERS = (
    "backend",
    "backend.logging_setup",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "uvicorn.asgi",
    "httpx2",
)


@pytest.fixture(autouse=True)
def isolated_logging(monkeypatch):
    for name in (
        logging_setup.LEVEL_ENV,
        "ANIMEBD_ADMIN_PASSWORD",
        "ANIMEBD_BANGUMI_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    root = logging.getLogger()
    saved_root = (root.level, list(root.handlers))
    saved = {
        name: (
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
            list(logging.getLogger(name).handlers),
        )
        for name in _LOGGERS
    }
    logging_setup._secrets.reset()
    logging_setup._warned_level = None
    yield
    logging_setup._secrets.reset()
    logging_setup._secrets.clock = logging_setup.time.monotonic
    logging_setup._warned_level = None
    root.setLevel(saved_root[0])
    for handler in list(root.handlers):
        if handler not in saved_root[1]:
            root.removeHandler(handler)
    for name, (level, propagate, handlers) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.propagate = propagate
        logger.handlers[:] = handlers


def configured():
    stream = io.StringIO()
    configure_logging(stream=stream)
    return stream


def ours():
    return [h for h in logging.getLogger().handlers if isinstance(h, RedactingHandler)]


# ---------------------------------------------------------------------------
# 模式脱敏
# ---------------------------------------------------------------------------


def test_redacts_request_without_losing_non_secret_parameters():
    request = (
        "GET https://bob:pw123456@h/x?api_key=tmdbKEY123&language=zh-CN&X-Plex-Token=plex9"
        "&access_token=acc.tok-1&pin=987654&key=k3y-value&auth=user&sig=hash&signature=hash2"
        "&amp;token=entity99&page=2\n"
        "Authorization: Bearer abc.def.ghi\nX-Api-Key: prowlarrHeader1\n"
        "Cookie: SID=qbSessionId1; lang=zh"
    )
    masked = redact(request)
    assert masked == (
        "GET https://***@h/x?api_key=***&language=zh-CN&X-Plex-Token=***"
        "&access_token=***&pin=***&key=***&auth=***&sig=***&signature=***&amp;token=***&page=2\n"
        "Authorization: Bearer ***\nX-Api-Key: ***\nCookie: SID=***; lang=***"
    )
    assert redact(masked) == masked


def test_redacts_tracker_credentials_but_preserves_infohash():
    magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    assert redact(
        magnet + "&tr=https%3A%2F%2Ft.example%2Fannounce.php%3Fpasskey%3Dmagnetpk99"
        "&tr=https://t.example/0123456789abcdef0123456789abcdef/announce"
        "&tr=udp://t.example:2710/announce/fedcba9876543210fedcba98&dn=name"
    ) == (
        magnet + "&tr=https%3A%2F%2Ft.example%2Fannounce.php%3Fpasskey%3D***"
        "&tr=https://t.example/***/announce&tr=udp://t.example:2710/announce/***&dn=name"
    )


def test_redacts_both_proxy_and_destination_credentials():
    route = "socks5h://bob:p@ss:word@10.0.0.1:1080 -> https://onlyuser@host.example/"
    assert redact(route) == "socks5h://***@10.0.0.1:1080 -> https://***@host.example/"


def test_redacts_login_form_and_session_cookie_but_preserves_attributes():
    login = (
        "username=admin&password=hunter22\n"
        "Set-Cookie: SID=qbSessionId2; HttpOnly; path=/; SameSite=Strict\n"
        "<Cookie SID=jarCookie1 for 127.0.0.1/>"
    )
    assert redact(login) == (
        "username=admin&password=***\n"
        "Set-Cookie: SID=***; HttpOnly; path=/; SameSite=Strict\n"
        "<Cookie SID=*** for 127.0.0.1/>"
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ("sent Bearer abc.def-ghi_jkl or Basic dXNlcjpwYXNz", "sent Bearer *** or Basic ***"),
        (
            "[('Proxy-Authorization', 'Basic Ym9iOnNlY3JldA=='), ('Set-Cookie', 'SID=secret; Path=/')]",
            "[('Proxy-Authorization', 'Basic ***'), ('Set-Cookie', 'SID=***; Path=/')]",
        ),
        (
            "{b'x-plex-token': b'plex123', b'authorization': b'Digest abcdefgh', b'cookie': b'SID=abc'}",
            "{b'x-plex-token': b'***', b'authorization': b'Digest ***', b'cookie': b'SID=***'}",
        ),
        (
            '{"opensubtitles_password": "s3cret pw", "port": 8080}',
            '{"opensubtitles_password": "***", "port": 8080}',
        ),
        ("Config(tmdb_token=rb'abc\\'def', mode='live')", "Config(tmdb_token=rb'***', mode='live')"),
    ],
)
def test_redacts_secret_patterns(text, expected):
    assert redact(text) == expected


def test_leaves_ordinary_text_and_empty_credentials_alone():
    text = (
        "Basic settings saved; Basic Authentication disabled\n"
        "sort key=title; monkey=1; tokens=5; https://h/search?keyword=x&page=2\n"
        "invalid token, 'abc' given; expected ('token', 5)\n"
        "    token = config['plex_token']\nKeyError: 'plex_token'\n"
        "password: \n"
        'payload {"password": ""}\n'
        "('password', '') {'secret': b''}"
    )
    assert redact(text) == text


def test_redacts_real_header_objects_logged_at_debug():
    import httpx2
    from starlette.datastructures import Headers

    stream = configured()
    logging.getLogger("backend").setLevel(logging.DEBUG)
    log = logging.getLogger("backend.test")
    outgoing = httpx2.Headers(
        {"X-Plex-Token": "plexHdr12345", "Cookie": "SID=qbCookie99", "Authorization": "Token tokHdr777"}
    )
    incoming = Headers(
        raw=[(b"cookie", b"hoshi_session=sess123456"), (b"cookie", b"x=1"), (b"x-api-key", b"apiHdr4321")]
    )
    scope = {"type": "http", "headers": [(b"host", b"nas.lan"), (b"cookie", b"hoshi_session=scope98765")]}
    log.debug("multi %s", outgoing.multi_items())
    log.debug("raw %s", outgoing.raw)
    log.debug("starlette %r", incoming)
    log.debug("scope %s", scope)
    out = stream.getvalue()
    for secret in ("plexHdr12345", "qbCookie99", "tokHdr777", "sess123456", "apiHdr4321", "scope98765"):
        assert secret not in out
    for kept in ("x-plex-token", "X-Plex-Token", "hoshi_session=***", "x-api-key", "nas.lan"):
        assert kept in out


# ---------------------------------------------------------------------------
# 当前保存的密钥原文
# ---------------------------------------------------------------------------


def test_secret_source_values_are_masked_anywhere():
    set_secret_source(
        lambda: {
            "plex_token": "plexsecret123",
            "tvdb_pin": "1234",
            "proxy_url": "http://bob:pr0xy-pass@10.0.0.2:3128",
            "opensubtitles_password": "p@ss word!",
            "opensubtitles_username": "somebody",
            "tv_root": "/data/TV Shows",
        }
    )
    out = redact(
        "plain plexsecret123 / short 1234 / pr0xy-pass / p@ss word! / "
        "p%40ss%20word%21 / p%40ss+word%21 / somebody / /data/TV Shows / 10.0.0.2:3128"
    )
    for secret in ("plexsecret123", "pr0xy-pass", "p@ss word!", "p%40ss%20word%21", "p%40ss+word%21"):
        assert secret not in out
    # 少于 6 个字符、非密钥字段、代理地址本身都保留。
    for kept in ("short 1234", "somebody", "/data/TV Shows", "10.0.0.2:3128"):
        assert kept in out


def test_secret_values_reads_settings_secret_fields():
    from backend.settings import SECRET_FIELDS

    config = {field: f"{field}-value" for field in SECRET_FIELDS}
    config["proxy_url"] = "http://user:proxypass99@proxy:8080"
    found = secret_values(config)
    assert {f"{f}-value" for f in SECRET_FIELDS if f != "proxy_url"} <= found
    assert "proxypass99" in found
    assert not any("proxy:8080" in value for value in found)
    assert secret_values(None) == set()
    assert secret_values({"plex_token": 12345678, "tmdb_token": "  "}) == set()


def test_environment_admin_password_and_proxy_credentials(monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "admin-pass-9")
    monkeypatch.setenv("ANIMEBD_BANGUMI_PROXY", "http://u:envproxy77@10.1.1.1:8080")
    out = redact("login admin-pass-9 via envproxy77")
    assert "admin-pass-9" not in out and "envproxy77" not in out


def test_secret_values_are_cached_for_thirty_seconds():
    now = [1000.0]
    calls = []
    value = ["firstsecret1"]

    def source():
        calls.append(1)
        return {"plex_token": value[0]}

    logging_setup._secrets.clock = lambda: now[0]
    set_secret_source(source)
    assert "firstsecret1" not in redact("x firstsecret1 x")
    assert len(calls) == 1
    value[0] = "secondsecret2"
    now[0] += 29
    assert "secondsecret2" in redact("x secondsecret2 x")
    assert len(calls) == 1
    now[0] += 1
    assert "secondsecret2" not in redact("x secondsecret2 x")
    assert len(calls) == 2


def test_failing_secret_source_keeps_last_values_and_logging_alive():
    now = [0.0]
    state = {"fail": False}

    def source():
        if state["fail"]:
            raise RuntimeError("database is locked")
        return {"plex_token": "keepme123456"}

    logging_setup._secrets.clock = lambda: now[0]
    set_secret_source(source)
    stream = configured()
    logging.getLogger("backend.test").warning("one keepme123456")
    state["fail"] = True
    now[0] += 60
    logging.getLogger("backend.test").warning("two keepme123456")
    out = stream.getvalue()
    assert "keepme123456" not in out
    assert "one ***" in out and "two ***" in out


def test_secret_source_that_logs_does_not_recurse_or_block():
    calls = []

    def source():
        calls.append(1)
        logging.getLogger("backend.test").warning("inside source")
        return {"plex_token": "recursive123"}

    set_secret_source(source)
    stream = configured()
    done = threading.Event()

    def write():
        logging.getLogger("backend.test").warning("outer recursive123")
        done.set()

    thread = threading.Thread(target=write)
    thread.start()
    thread.join(5)
    assert done.is_set()
    assert len(calls) == 1
    out = stream.getvalue()
    assert "inside source" in out and "outer ***" in out


# ---------------------------------------------------------------------------
# 处理器、过滤器与异常堆栈
# ---------------------------------------------------------------------------


def _raise_with_secret():
    raise RuntimeError("GET https://api.example/v1?apikey=traceSecret1 failed")


def test_exception_tracebacks_are_scrubbed():
    set_secret_source(lambda: {"tmdb_token": "literalKey77"})
    stream = configured()
    logging.getLogger("backend").setLevel(logging.DEBUG)
    log = logging.getLogger("backend.test")
    try:
        _raise_with_secret()
    except RuntimeError:
        log.exception("请求失败")
        log.debug("详细原因", exc_info=True)
    try:
        raise ValueError("token literalKey77 rejected")
    except ValueError:
        log.error("出错", exc_info=True, stack_info=True)
    out = stream.getvalue()
    assert "Traceback (most recent call last)" in out
    assert "RuntimeError" in out and "_raise_with_secret" in out
    assert "Stack (most recent call last)" in out
    assert "traceSecret1" not in out and "literalKey77" not in out
    assert out.count("apikey=***") >= 2


def test_filter_scrubs_the_record_itself():
    set_secret_source(lambda: {"tmdb_token": "recordSecret9"})
    try:
        raise OSError("connect to http://u:recordPass1@h failed")
    except OSError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        "backend.test",
        logging.ERROR,
        __file__,
        1,
        "token %s for %s",
        ("recordSecret9", "https://h/x?api_key=argSecret3"),
        exc_info,
    )
    assert RedactingFilter().filter(record) is True
    assert record.args == ()
    assert "recordSecret9" not in record.getMessage()
    assert "argSecret3" not in record.getMessage()
    assert "recordPass1" not in record.exc_text
    assert "OSError" in record.exc_text


def test_filter_failure_never_breaks_logging(monkeypatch):
    stream = configured()

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(logging_setup, "redact", broken)
    log = logging.getLogger("backend.test")
    log.warning("still logged https://h/?token=hiddenTok1")
    out = stream.getvalue()
    assert "WARNING backend.test: 日志脱敏失败，已省略原文" in out
    assert "hiddenTok1" not in out
    monkeypatch.undo()
    log.warning("after recovery")
    assert "after recovery" in stream.getvalue()


def test_broken_format_arguments_are_not_echoed(monkeypatch, capsys):
    monkeypatch.setattr(logging, "raiseExceptions", True)
    stream = configured()
    # 不经过根日志器：pytest 自己的捕获处理器遇到格式错误会直接抛出。
    log = logging.getLogger("hoshi.test.isolated")
    monkeypatch.setattr(log, "propagate", False)
    monkeypatch.setattr(log, "handlers", ours())
    log.warning("%d items", "plain-arg-secret")
    log.warning("next line")
    out = stream.getvalue()
    assert "日志输出失败：TypeError" in out
    assert "plain-arg-secret" not in out + capsys.readouterr().err
    assert "next line" in out


def test_formatter_alone_scrubs_output():
    formatter = RedactingFormatter("%(message)s")
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "GET %s", ("https://h/?apikey=fmtOnly1",), None
    )
    assert formatter.format(record) == "GET https://h/?apikey=***"


# ---------------------------------------------------------------------------
# ANIMEBD_LOG_LEVEL 与幂等
# ---------------------------------------------------------------------------


def test_parse_level_handles_aliases_and_unknown_numbers():
    assert parse_level("  ") == (logging.INFO, True)
    assert parse_level(" Info ") == (logging.INFO, True)
    assert parse_level("warn") == parse_level("Warning") == (logging.WARNING, True)
    assert parse_level("fatal") == parse_level("critical") == (logging.CRITICAL, True)
    assert parse_level("10") == (logging.INFO, False)


def test_level_applies_to_app_and_uvicorn_but_not_third_party(monkeypatch):
    monkeypatch.setenv(logging_setup.LEVEL_ENV, "debug")
    stream = configured()
    logging.getLogger("backend.catalog").debug("app debug")
    logging.getLogger("uvicorn.error").debug("uvicorn debug")
    logging.getLogger("httpx2").info("HTTP Request: GET https://h/?api_key=x")
    logging.getLogger("httpx2").warning("third-party warning")
    out = stream.getvalue()
    assert "DEBUG backend.catalog: app debug" in out
    assert "DEBUG uvicorn.error: uvicorn debug" in out
    assert "HTTP Request" not in out
    assert "WARNING httpx2: third-party warning" in out
    assert logging.getLogger().level == logging.WARNING


def test_default_level_and_format_show_app_info():
    stream = configured()
    logging.getLogger("backend.tracking.poller").info("visible info")
    logging.getLogger("backend.tracking.poller").debug("hidden debug")
    out = stream.getvalue()
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO backend\.tracking\.poller: visible info",
        out.strip(),
    )


def test_error_level_quiets_warnings_everywhere(monkeypatch):
    monkeypatch.setenv(logging_setup.LEVEL_ENV, "ERROR")
    stream = configured()
    logging.getLogger("backend.x").warning("w1")
    logging.getLogger("uvicorn.error").info("startup")
    logging.getLogger("httpx2").warning("w2")
    logging.getLogger("backend.x").error("e1")
    out = stream.getvalue()
    assert "w1" not in out and "startup" not in out and "w2" not in out
    assert "ERROR backend.x: e1" in out
    assert logging.getLogger().level == logging.ERROR


def test_invalid_level_falls_back_to_info_with_one_warning(monkeypatch):
    monkeypatch.setenv(logging_setup.LEVEL_ENV, "verbose")
    stream = io.StringIO()
    assert configure_logging(stream=stream) == logging.INFO
    assert configure_logging(stream=stream) == logging.INFO
    logging.getLogger("backend.x").info("info shown")
    out = stream.getvalue()
    assert out.count("ANIMEBD_LOG_LEVEL='verbose' 无效，已改用 INFO") == 1
    assert "WARNING backend.logging_setup:" in out
    assert "info shown" in out


def test_configure_logging_is_idempotent():
    stream = io.StringIO()
    for _ in range(3):
        configure_logging(stream=stream)
    handlers = ours()
    assert len(handlers) == 1
    assert sum(isinstance(f, RedactingFilter) for f in handlers[0].filters) == 1
    logging.getLogger("backend.x").warning("exactly once")
    assert stream.getvalue().count("exactly once") == 1
    # 再次调用（不传 stream）仍沿用同一个处理器。
    configure_logging()
    assert ours() == handlers


def test_uvicorn_loggers_share_the_handler():
    stray = logging.StreamHandler(io.StringIO())
    logging.getLogger("uvicorn").addHandler(stray)
    logging.getLogger("uvicorn").propagate = False
    stream = configured()
    uvicorn.Config(lambda: None, factory=True, access_log=False, log_config=None)
    logging.getLogger("uvicorn.error").info("Started server process [1]")
    logging.getLogger("uvicorn.access").info('%s - "%s" %d', "1.2.3.4", "GET /?token=a", 200)
    out = stream.getvalue()
    assert "INFO uvicorn.error: Started server process [1]" in out
    assert stray not in logging.getLogger("uvicorn").handlers
    # 访问日志维持现状：关闭。
    assert "GET /" not in out


def test_uvicorn_access_log_would_be_redacted_when_enabled():
    stream = configured()
    uvicorn.Config(lambda: None, factory=True, access_log=True, log_config=None)
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/feed?passkey=accessPk1", "1.1", 200
    )
    out = stream.getvalue()
    assert 'INFO uvicorn.access: 1.2.3.4:5 - "GET /feed?passkey=*** HTTP/1.1" 200' in out


# ---------------------------------------------------------------------------
# server.py 接线
# ---------------------------------------------------------------------------


def test_main_configures_logging_and_hands_uvicorn_no_log_config(monkeypatch):
    captured = {}

    class FakeServer:
        def __init__(self, config):
            captured["config"] = config

        def run(self):
            captured["ran"] = True

    for name in ("ANIMEBD_TLS_CERTFILE", "ANIMEBD_TLS_KEYFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    before = sys.getswitchinterval()
    try:
        server.main()
        # 后台线程一直在算时，网页请求等 GIL 的时间由这个间隔决定，默认的 5 毫秒会拖成几秒。
        assert sys.getswitchinterval() <= 0.001
    finally:
        sys.setswitchinterval(before)
    config = captured["config"]
    assert captured["ran"]
    assert config.log_config is None
    assert config.access_log is False
    assert config.factory is True and config.app is server.build_app
    assert len(ours()) == 1
    assert logging.getLogger("uvicorn.access").propagate is False


@pytest.mark.integration
def test_build_app_registers_the_library_settings_as_secret_source(monkeypatch, tmp_path):
    monkeypatch.setenv("ANIMEBD_STATE", str(tmp_path))
    app = server.build_app()
    library = app.state.library
    try:
        assert logging_setup._secrets.source == library.config
        library.configure({"plex_token": "wiredPlexToken42"})
        logging_setup._secrets.expires = None
        assert redact("token wiredPlexToken42 seen") == "token *** seen"
    finally:
        library.close()
