"""U2 直连。登录凭据只用于本次提交，已验证的会话单独保存，不进配置库或备份。"""

import base64
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request

from bs4 import BeautifulSoup

from ..schemas.u2 import U2Login
from ..settings import proxy_address
from .torrents import TransferError
from .transport import Http

BASE = "https://u2.dmhy.org"
_PORTAL = BASE + "/portalbc.php"
_SESSION_FILE = "u2-session.json"
_LOCK = threading.Lock()
_CHALLENGES: dict[str, tuple[Path, float, CookieJar]] = {}
_ATTEMPTS: deque[float] = deque()


def _http(config, cookie_jar=None):
    """登录、搜索和取种走同一出口。启用 IP 锁定的会话换出口后会失效。"""
    proxy = proxy_address(config) if "u2" in config.get("proxy_services", []) else ""
    return Http(
        direct=True, proxy=proxy, timeout=config.get("probe_timeout", 10), cookie_jar=cookie_jar,
    )


def _cookie(value):
    # 只接受请求里的 Cookie 值。不能把换行、额外请求头带给站点。
    if not isinstance(value, str) or not re.fullmatch(r"[ -~]{1,16384}", value):
        return ""
    parts = re.sub(r"(?i)^cookie:\s*", "", value.strip()).rstrip(";").split(";")
    if not all(re.fullmatch(r"[\w.$%!-]+=\S*", item.strip()) for item in parts):
        return ""
    return "; ".join(item.strip() for item in parts)


def read(root):
    root = Path(root)
    try:
        data = json.loads((root / _SESSION_FILE).read_text(encoding="utf-8"))
        if (
            isinstance(data, dict) and isinstance(data.get("id"), str)
            and re.fullmatch(r"[0-9a-f]{32}", data["id"])
            and data.get("method") in ("account", "cookie")
            and (data.get("expired") is True or _cookie(data.get("cookie")))
        ):
            return {**data, "_root": root}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    raise TransferError("CONFIG_INVALID", "U2 会话读取失败，请检查状态目录或解除绑定", 409)


def _save(root, data):
    temp = None
    try:
        # NamedTemporaryFile 的文件权限仅限当前用户；替换前已关闭文件，兼容 Windows。
        with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="utf-8", delete=False) as f:
            temp = Path(f.name)
            json.dump(data, f)
        os.replace(temp, root / _SESSION_FILE)
    except OSError:
        raise TransferError("CONFIG_WRITE", "无法保存 U2 会话，请检查状态目录权限", 500) from None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def public(connection):
    if not connection:
        return {"connected": False}
    result = {"connected": not connection.get("expired"), "method": connection["method"]}
    if connection.get("expired"):
        result["expired"] = True
    elif connection.get("username"):
        result["username"] = connection["username"]
    return result


def disconnect(root):
    with _LOCK:
        try:
            (Path(root) / _SESSION_FILE).unlink(missing_ok=True)
        except OSError:
            raise TransferError("CONFIG_WRITE", "无法解除 U2 绑定，请检查状态目录权限", 500) from None
        for key, (folder, _, _) in list(_CHALLENGES.items()):
            if folder == root:
                del _CHALLENGES[key]
    return public({})


def _captcha_path(http):
    page = BeautifulSoup(http.get(_PORTAL).decode("utf-8", "replace"), "html.parser")
    image = page.select_one('form#form-login[action="takelogin.php"] img[src^="captcha.php?"]')
    path = image.get("src") if image else ""
    if not re.fullmatch(r"captcha\.php\?sid=[a-f0-9]{32}", path):
        raise TransferError("INVALID_RESPONSE", "无法识别 U2 登录页，请稍后重试或改用 Cookie", 502)
    return path


def reachable(config):
    """站点检测只读公开登录页，不使用已绑定的会话。"""
    _captcha_path(_http(config))


def captcha(root, config):
    """简版入口为验证码设置 PHP 会话。图和登录表单必须使用同一个 CookieJar。"""
    jar = CookieJar()
    http = _http(config, jar)
    path = _captcha_path(http)
    raw = http.get(BASE + "/" + path, headers={"Referer": _PORTAL})
    formats = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpeg", b"GIF8": "gif"}
    kind = next((name for magic, name in formats.items() if raw.startswith(magic)), None)
    if not kind or len(raw) > 256 * 1024:
        raise TransferError("INVALID_RESPONSE", "未能从 U2 获取验证码图片，请刷新", 502)
    ident = secrets.token_hex(16)
    with _LOCK:
        now = time.monotonic()
        while _CHALLENGES:
            first = next(iter(_CHALLENGES))
            if _CHALLENGES[first][1] > now and len(_CHALLENGES) < 12:
                break
            del _CHALLENGES[first]
        _CHALLENGES[ident] = (Path(root), now + 180, jar)
    return {"challenge_id": ident, "image": f"data:image/{kind};base64,{base64.b64encode(raw).decode()}"}


def _account_cookie(root, payload, config):
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", payload.email.strip()) or not payload.password:
        raise TransferError("INVALID_INPUT", "请填写 U2 邮箱和密码", 422)
    if len(payload.captcha.strip()) != 4 or (payload.otp and not re.fullmatch(r"[0-9]{6}", payload.otp)):
        raise TransferError("INVALID_INPUT", "请输入四位验证码，启用两步验证时另填六位动态码", 422)
    with _LOCK:
        challenge = _CHALLENGES.pop(payload.challenge_id, None)
        now = time.monotonic()
        if not challenge or challenge[0] != root or challenge[1] <= now:
            raise TransferError("CAPTCHA_EXPIRED", "验证码已失效，请刷新后重试", 409)
        # 站点限制同一 IP 的失败次数。每张图只提交一次，即便超时也不重发。
        while _ATTEMPTS and _ATTEMPTS[0] <= now - 300:
            _ATTEMPTS.popleft()
        if len(_ATTEMPTS) >= 5:
            raise TransferError("RATE_LIMITED", "U2 登录次数过多，请五分钟后再试", 429)
        _ATTEMPTS.append(now)
    jar = challenge[2]
    form = {
        "login_type": "email", "username": payload.email.strip(), "password": payload.password,
        "otp_code": payload.otp, "captcha": payload.captcha.strip(),
    }
    _http(config, jar).send(
        BASE + "/takelogin.php", data=urlencode(form).encode("ascii"),
        headers={"Origin": BASE, "Referer": _PORTAL, "Content-Type": "application/x-www-form-urlencoded"},
    )
    # 保留站点为实际访问地址设置的非过期 Cookie，不保存表单或登录页。
    req = Request(BASE + "/index.php")
    jar.add_cookie_header(req)
    return _cookie(req.get_header("Cookie"))


def _expired(connection):
    # 验证新凭据失败时不触碰原连接。旧请求迟到时也不能覆盖后来绑定的新账号。
    if root := connection.get("_root"):
        with _LOCK:
            if read(root).get("id") == connection["id"]:
                _save(root, {"id": connection["id"], "method": connection["method"], "expired": True})
    raise TransferError("AUTH_REQUIRED", "U2 登录已失效，请重新登录或更新 Cookie", 409)


def get(connection, path, config, *, params=None):
    if not connection:
        raise TransferError("CONFIG_REQUIRED", "请先在下载设置中登录 U2", 409)
    # 搜索多个别名、读详情和取种会连续发请求。解绑或换号后不再使用旧会话。
    if root := connection.get("_root"):
        current = read(root)
        if current.get("id") != connection["id"]:
            raise TransferError("CONFIG_CHANGED", "U2 连接已更新，请重新搜索", 409)
        connection = current
    if connection.get("expired"):
        raise TransferError("AUTH_REQUIRED", "U2 登录已失效，请重新登录或更新 Cookie", 409)
    if path not in ("/index.php", "/torrents.php", "/details.php", "/download.php"):
        raise TransferError("INVALID_SOURCE", "无法识别 U2 地址", 502)
    try:
        body = _http(config).get(
            BASE + path, params=params, headers={"Cookie": connection["cookie"]},
        )
    except TransferError as exc:
        if exc.code == "AUTH_REQUIRED":
            # 403 也可能是临时访问限制，不因此删除已验证的会话。
            raise TransferError("ACCESS_DENIED", "U2 拒绝访问，请检查登录状态和站点限制", 403) from None
        raise
    if not body.startswith(b"d") and re.search(
        rb"""<form\b[^>]+(?:action=["']/?takelogin\.php["']|id=["']form-login["'])""", body, re.I
    ):
        _expired(connection)
    return body


def _verify(connection, config):
    raw = get(connection, "/index.php", config)
    page = BeautifulSoup(raw.decode("utf-8", "replace"), "html.parser")
    if not page.select_one('a[href^="logout.php?"], a[href^="/logout.php?"]'):
        raise TransferError("INVALID_RESPONSE", "无法确认 U2 登录状态，请检查站点访问是否正常", 502)
    user = page.select_one('#info_block a[href^="userdetails.php?id="]')
    if user and (name := user.get_text(strip=True)):
        connection["username"] = name[:80]
    return public(connection)


def check(root, config):
    return _verify(read(root), config)


def connect(root, payload: U2Login, config):
    root = Path(root)
    previous = read(root)
    if payload.method == "cookie":
        cookie = _cookie(payload.cookie)
        if not cookie:
            raise TransferError("INVALID_INPUT", "请填写有效的 U2 Cookie，不能包含换行或其他请求头", 422)
    else:
        cookie = _account_cookie(root, payload, config)
    connection = {"id": secrets.token_hex(16), "method": payload.method, "cookie": cookie}
    try:
        if not cookie:
            _expired(connection)
        result = _verify(connection, config)
    except TransferError as exc:
        if exc.code != "AUTH_REQUIRED":
            raise
        message = "U2 Cookie 已失效" if payload.method == "cookie" else "U2 登录失败，请检查邮箱、密码及验证码"
        raise TransferError("AUTH_REQUIRED", message, 409) from None
    with _LOCK:
        if read(root) != previous:
            raise TransferError("CONFIG_CHANGED", "U2 连接已更新，请刷新后重试", 409)
        _save(root, connection)
    return result
