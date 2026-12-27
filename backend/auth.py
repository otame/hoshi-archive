"""LAN administrator authentication and revocable browser sessions."""

import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import threading
import time
from collections import deque
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .access_tokens import AccessTokens, presented
from .access_tokens import router as token_router
from .db import change_stamp
from .operations import required_access
from .settings_ui import settings_metadata

COOKIE = "hoshi_session"
SESSION_SECONDS = 7 * 24 * 60 * 60
# Remembers that a browser has signed in before. It grants no access: it only gives that
# browser its own failure counter. Behind a container bridge or proxy every client can
# share one address, and a stranger's wrong guesses must not lock the owner out.
DEVICE_COOKIE = "hoshi_device"
DEVICE_SECONDS = 365 * 24 * 60 * 60
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PASSWORD_ITERATIONS = 600_000
MAX_PASSWORD_BYTES = 1024
LIMIT_WINDOW = 60


def _json(data, status=200, headers=None):
    return JSONResponse(
        data, status, headers={"Cache-Control": "no-store", **(headers or {})}
    )


def _origin_key(scheme, hostname, port):
    s = (scheme or "").lower()
    h = (hostname or "").lower()
    p = port or (443 if s == "https" else 80 if s == "http" else None)
    return s, h, p


def _is_private_ip(host):
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _foreign_write(request):
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return False
    if request.headers.get("sec-fetch-site") == "cross-site":
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return False
    try:
        parsed = urlsplit(origin)
        return _origin_key(
            parsed.scheme, parsed.hostname, parsed.port
        ) != _origin_key(
            request.url.scheme, request.url.hostname, request.url.port
        )
    except ValueError:
        return True


class AttemptLimit(Exception):
    def response(self):
        return _json(
            {"detail": "密码尝试次数过多，请在一分钟后重试"},
            429,
            {"Retry-After": str(LIMIT_WINDOW)},
        )


async def _password_body(request):
    # Keep FastAPI validation errors from echoing a malformed credential payload.
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        return {}
    return body if isinstance(body, dict) else {}


_UNSET = object()


class AdminSessions:
    def __init__(self, store, password):
        self.store = store
        self.bootstrap = password.encode()
        self.attempts = deque()
        self.lock = threading.Lock()
        self._cache_stamp = None
        self._cached_credential = _UNSET
        self._session_cache = {}

    def _stamp(self):
        path = getattr(self.store, "path", None)
        return change_stamp(path) if isinstance(path, (str, bytes, os.PathLike)) else None

    def invalidate_cache(self):
        with self.lock:
            self._cache_stamp = None
            self._cached_credential = _UNSET
            self._session_cache.clear()

    def credential(self):
        stamp = self._stamp()
        if stamp is not None:
            with self.lock:
                if stamp == self._cache_stamp and self._cached_credential is not _UNSET:
                    return self._cached_credential
        row = self.store.one(
            "SELECT salt,iterations,verifier FROM admin_password WHERE id=1"
        )
        if stamp is not None:
            with self.lock:
                if stamp != self._cache_stamp:
                    self._session_cache.clear()
                    self._cache_stamp = stamp
                self._cached_credential = row
        return row

    def device_key(self, token, credential):
        if token and len(token) == 43 and token.isascii():
            key = self.bootstrap if credential is None else credential["verifier"]
            return hmac.digest(key, b"device:" + token.encode("ascii"), "sha256").hex()
        return ""

    def known_device(self, request, credential=None):
        if credential is None:
            credential = self.credential()
        key = self.device_key(request.cookies.get(DEVICE_COOKIE), credential)
        if key and self.store.one(
            "SELECT 1 FROM known_devices WHERE token_key=? AND expires>?",
            (key, time.time()),
        ):
            return key
        return ""

    def verify(self, request, secret, credential):
        device = self.known_device(request, credential)
        peer = "device:" + device if device else (
            request.client.host if request.client else ""
        )
        with self.lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0][0] <= now - LIMIT_WINDOW:
                self.attempts.popleft()
            if (
                len(self.attempts) >= 1024 and not device
            ) or sum(item[1] == peer for item in self.attempts) >= 8:
                raise AttemptLimit()
            ticket = (now, peer, object())
            self.attempts.append(ticket)
        valid = False
        if secret is not None and len(secret) <= MAX_PASSWORD_BYTES:
            if credential is None:
                valid = bool(self.bootstrap) and hmac.compare_digest(
                    secret, self.bootstrap
                )
            else:
                digest = hashlib.pbkdf2_hmac(
                    "sha256", secret, credential["salt"], credential["iterations"]
                )
                valid = hmac.compare_digest(digest, credential["verifier"])
        if valid:
            with self.lock:
                if ticket in self.attempts:
                    self.attempts.remove(ticket)
        return valid

    def basic(self, request):
        # An existing browser may still send credentials cached by a previous deployment.
        if request.headers.get("X-Hoshi-Client") == "browser":
            return False
        scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic" or len(encoded) > 2048:
            return False
        try:
            credentials = base64.b64decode(encoded, validate=True)
        except ValueError:
            return False
        name, sep, secret = credentials.partition(b":")
        return self.verify(
            request, secret if sep and name == b"admin" else None, self.credential()
        )

    def token_key(self, token, credential):
        if token and len(token) == 43 and token.isascii():
            key = self.bootstrap if credential is None else credential["verifier"]
            return hmac.digest(key, token.encode("ascii"), "sha256").hex()
        return ""

    def active(self, request):
        token = request.cookies.get(COOKIE)
        if not token:
            return False
        stamp = self._stamp()
        cred = self.credential()
        key = self.token_key(token, cred)
        if not key:
            return False
        now = time.time()
        if stamp is not None:
            with self.lock:
                if stamp == self._cache_stamp and key in self._session_cache:
                    return self._session_cache[key] > now
        row = self.store.one(
            "SELECT expires FROM browser_sessions WHERE token_key=? AND expires>?",
            (key, now),
        )
        if stamp is not None and row is not None:
            with self.lock:
                if stamp == self._cache_stamp:
                    if len(self._session_cache) >= 256:
                        self._session_cache.clear()
                    self._session_cache[key] = float(row["expires"])
        return row is not None

    def create(self, request, credential, replacement=None):
        token = secrets.token_urlsafe(32)
        now = time.time()
        device = (
            secrets.token_urlsafe(32)
            if replacement is not None or not self.known_device(request, credential)
            else request.cookies.get(DEVICE_COOKIE)
        )
        with self.store.tx() as run:
            latest = (
                run("SELECT salt,iterations,verifier FROM admin_password WHERE id=1")
                .mappings()
                .first()
            )
            if latest != credential:
                return _json(
                    {"detail": "密码刚刚已更改，请重新登录"},
                    401,
                    {"X-Hoshi-Auth": "required"},
                )
            if replacement is not None:
                run(
                    "INSERT OR REPLACE INTO admin_password(id,salt,iterations,verifier) VALUES(1,?,?,?)",
                    (
                        replacement["salt"],
                        replacement["iterations"],
                        replacement["verifier"],
                    ),
                )
                run("DELETE FROM browser_sessions")
                run("DELETE FROM known_devices")
                credential = replacement
            else:
                run(
                    "DELETE FROM browser_sessions WHERE expires<=? OR token_key=?",
                    (now, self.token_key(request.cookies.get(COOKIE), credential)),
                )
            run(
                "INSERT INTO browser_sessions(token_key,expires) VALUES(?,?)",
                (self.token_key(token, credential), now + SESSION_SECONDS),
            )
            run("DELETE FROM known_devices WHERE expires<=?", (now,))
            run(
                "INSERT OR REPLACE INTO known_devices(token_key,expires) VALUES(?,?)",
                (self.device_key(device, credential), now + DEVICE_SECONDS),
            )
        self.invalidate_cache()
        response = _json({"authenticated": True, "required": True})
        response.set_cookie(
            COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/",
        )
        response.set_cookie(
            DEVICE_COOKIE,
            device,
            max_age=DEVICE_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/api/auth",
        )
        return response


_WEBHOOK = "/api/plex/webhook/"


async def _plex_webhook(request: Request, path: str) -> bool:
    if request.method != "POST" or not path.startswith(_WEBHOOK):
        return False
    library = getattr(request.app.state, "library", None)
    if library is None:
        return False
    from . import plex

    return await run_in_threadpool(
        plex.webhook_allowed, library.folder, path[len(_WEBHOOK) :]
    )


def install_auth(app, store, password, published_bind):
    sessions = AdminSessions(store, password)
    tokens = app.state.access_tokens = AccessTokens(store)
    required = app.state.login_required = bool(password) or sessions.credential() is not None
    if published_bind and published_bind not in LOCAL_HOSTS and not required:
        raise ValueError("局域网监听需要设置 ANIMEBD_ADMIN_PASSWORD")

    @app.exception_handler(AttemptLimit)
    async def limited(_, exc):
        return exc.response()

    def check_token(request, secret):
        # 备份与确认期间仍然校验令牌，但不写最近使用时间。
        return tokens.check(secret, touch=not getattr(request.state, "update_read_only", False))

    async def token_refused(request, secret):
        """带了访问令牌就只按令牌判断，不再看 Cookie：令牌的权限可能更小。"""
        token = await run_in_threadpool(check_token, request, secret)
        if token is None:
            return _json({"detail": "访问令牌无效、已过期或已撤销", "code": "TOKEN_INVALID"}, 401)
        request.state.access_token = token
        # 和路由用同一个 scope["path"]，两边不会对同一个地址有不同的理解。
        refusal = tokens.refusal(token, required_access(request.method, request.scope["path"]))
        return _json(refusal, 403) if refusal else None

    @app.middleware("http")
    async def local_access(request: Request, next_handler):
        if _foreign_write(request):
            return _json({"detail": "请从本应用页面提交操作"}, 403)
        path = request.url.path
        if await _plex_webhook(request, path):
            # Plex cannot log in; the secret in the address is the credential.
            return await next_handler(request)
        if not required:
            peer = request.client.host if request.client else ""
            hostname = (request.url.hostname or "").lower()
            # A loopback-published Compose port arrives here from the private container bridge.
            trusted = (
                peer in LOCAL_HOSTS
                or (published_bind in LOCAL_HOSTS and _is_private_ip(peer))
            ) and hostname in LOCAL_HOSTS
            if not trusted:
                return _json({"detail": "局域网访问需要先设置管理员密码"}, 403)
        elif not (
            (
                request.method in {"GET", "HEAD"}
                and (
                    path
                    in {
                        "/",
                        "/index.html",
                        "/favicon.ico",
                        "/api/auth/wallpapers",
                        "/healthz",
                        "/tls/ca.crt",
                    }
                    or path.startswith(("/assets/", "/art/"))
                )
            )
            or path in {"/api/auth/session", "/api/auth/login", "/api/auth/logout"}
        ):
            if secret := presented(request):
                if refused := await token_refused(request, secret):
                    return refused
            elif not await run_in_threadpool(sessions.active, request):
                try:
                    basic = await run_in_threadpool(sessions.basic, request)
                except AttemptLimit as exc:
                    return exc.response()
                if not basic:
                    return _json(
                        {"detail": "请先登录星轨片库"},
                        401,
                        {"X-Hoshi-Auth": "required"},
                    )
        response = await next_handler(request)
        if required and path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/auth/session")
    def session(request: Request):
        if required and (secret := presented(request)):
            token = check_token(request, secret)
            return _json(
                {"required": True, "authenticated": token is not None}
                | ({"scope": token["scope"]} if token else {})
            )
        return _json(
            {
                "required": required,
                "authenticated": not required or sessions.active(request),
            }
        )

    @app.post("/api/auth/login")
    async def login(request: Request):
        if not required:
            return _json({"authenticated": True, "required": False})
        body = await _password_body(request)
        name, secret = body.get("username"), body.get("password")
        candidate = (
            secret.encode("utf-8", errors="surrogatepass")
            if name == "admin" and isinstance(secret, str)
            else None
        )
        credential = await run_in_threadpool(sessions.credential)
        if not await run_in_threadpool(sessions.verify, request, candidate, credential):
            return _json({"detail": "用户名或密码不正确"}, 401)
        return await run_in_threadpool(sessions.create, request, credential)

    @app.post("/api/auth/password")
    async def change_password(request: Request):
        if not required:
            return _json({"detail": "请先在容器中配置初始管理员密码"}, 409)
        body = await _password_body(request)
        current, new, confirm = (
            body.get(key)
            for key in ("current_password", "new_password", "confirm_password")
        )

        def invalid(message, field, *related, status=422):
            return _json({"detail": message, **settings_metadata(field, *related)}, status)

        if not isinstance(current, str) or not current:
            return invalid("请输入当前密码", "current_password")
        if not isinstance(new, str) or not 8 <= len(new) <= 128:
            return invalid("新密码须为 8 至 128 个字符", "new_password")
        if new != confirm:
            return invalid("两次输入的新密码不一致", "confirm_password", "new_password")
        if new == current:
            return invalid("请使用不同于当前密码的新密码", "new_password", "current_password")
        credential = await run_in_threadpool(sessions.credential)
        if not await run_in_threadpool(
            sessions.verify,
            request,
            current.encode("utf-8", "surrogatepass"),
            credential,
        ):
            return invalid("当前密码不正确", "current_password", status=400)
        salt = secrets.token_bytes(16)
        verifier = await run_in_threadpool(
            hashlib.pbkdf2_hmac,
            "sha256",
            new.encode("utf-8", "surrogatepass"),
            salt,
            PASSWORD_ITERATIONS,
        )
        return await run_in_threadpool(
            sessions.create,
            request,
            credential,
            {
                "salt": salt,
                "iterations": PASSWORD_ITERATIONS,
                "verifier": verifier,
            },
        )

    @app.post("/api/auth/logout")
    def logout(request: Request):
        key = sessions.token_key(request.cookies.get(COOKIE), sessions.credential())
        if key:
            with store.tx() as run:
                run("DELETE FROM browser_sessions WHERE token_key=?", (key,))
            sessions.invalidate_cache()
        response = _json({"authenticated": not required, "required": required})
        response.delete_cookie(
            COOKIE,
            path="/",
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
        )
        return response

    app.include_router(token_router, prefix="/api")
