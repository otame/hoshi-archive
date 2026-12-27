"""Plex 状态、手动同步和 webhook 的接口。"""

import hmac
import json
import re
import secrets
import sqlite3
import threading
import time

from fastapi import APIRouter, HTTPException, Request

from ..background import track_writer
from ..schemas import responses as rs
from ..schemas.base import returns
from . import sync
from .store import _meta_get, _meta_set, database
from .sync import request_sync
from .watch import refresh_item

router = APIRouter()
# A webhook only says that something changed; these bound what it may cost us.
_webhook_limit = 4 * 1024 * 1024
_webhook_settle = 1.0


@router.get("/plex/status", responses=returns(rs.PlexStatus))
def current(request: Request):
    lib = request.app.state.library
    return sync.snapshot(lib.folder, lib.config(), activity=lib.record_activity)[0]


@router.post("/plex/sync")
def resync(request: Request):
    lib = request.app.state.library
    return sync.snapshot(lib.folder, lib.config(), force=True, activity=lib.record_activity)[
        0
    ]


# ---- Webhooks -------------------------------------------------------------------
# Plex (with Plex Pass) can POST to a URL whenever something is played, finished or
# added. It cannot send a login, so the address itself carries a long random secret.
# A webhook is treated as a hint and nothing more: what it claims is never stored.
# The item it names is read again from Plex with the configured token, so the state
# shown here is always that account's, whoever pressed play.


def webhook_secret(root, *, rotate=False) -> str:
    with database(root) as conn:
        secret = "" if rotate else _meta_get(conn, "webhook_secret")
        if not secret:
            secret = secrets.token_urlsafe(24)
            _meta_set(conn, "webhook_secret", secret)
    return secret


def webhook_allowed(root, candidate: str) -> bool:
    if not 16 <= len(candidate) <= 128:
        return False
    try:
        with database(root) as conn:
            secret = _meta_get(conn, "webhook_secret")
    except sqlite3.Error:
        return False
    return bool(secret) and hmac.compare_digest(secret.encode(), candidate.encode())


def _spawn(target, root, *args):
    thread = threading.Thread(target=target, args=(root, *args), daemon=True, name="plex-webhook")
    thread.start()
    track_writer(root, thread)


def handle_event(root, config, event: str, rating_key: str, activity=None):
    try:
        with database(root) as conn:
            _meta_set(
                conn, "webhook_last", json.dumps({"event": event, "at": time.time()})
            )
    except sqlite3.Error:
        pass
    if not config.get("plex_url"):
        return
    if event == "library.new":
        request_sync(root, config, activity)
    elif event.startswith("media.") and rating_key:
        if _webhook_settle:
            # Plex announces a stop slightly before the position is readable.
            time.sleep(_webhook_settle)
        if refresh_item(root, config, rating_key) == "unknown":
            request_sync(root, config, activity)


@router.get("/plex/webhook")
def webhook_info(request: Request):
    lib = request.app.state.library
    last = None
    with database(lib.folder) as conn:
        try:
            last = json.loads(_meta_get(conn, "webhook_last") or "null")
        except ValueError:
            last = None
    return {
        "path": "/api/plex/webhook/" + webhook_secret(lib.folder),
        "connected": bool(lib.config().get("plex_url")),
        "last": last if isinstance(last, dict) else None,
    }


@router.post("/plex/webhook/rotate")
def webhook_rotate(request: Request):
    lib = request.app.state.library
    return {"path": "/api/plex/webhook/" + webhook_secret(lib.folder, rotate=True)}


@router.post("/plex/webhook/{secret}")
async def webhook(secret: str, request: Request):
    lib = request.app.state.library
    if not webhook_allowed(lib.folder, secret):
        raise HTTPException(404, "没有这个地址")
    try:
        size = int(request.headers.get("content-length") or 0)
    except ValueError:
        size = 0
    if size > _webhook_limit:
        raise HTTPException(413, "通知内容过大")
    try:
        kind = request.headers.get("content-type", "")
        if "multipart/form-data" in kind or "x-www-form-urlencoded" in kind:
            async with request.form(max_files=2, max_fields=8) as form:
                payload = json.loads(str(form.get("payload") or ""))
        else:
            body = await request.body()
            if len(body) > _webhook_limit:
                raise HTTPException(413, "通知内容过大")
            payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "无法识别的 Plex 通知") from None
    event = str(payload.get("event") or "")
    if not re.fullmatch(r"[a-z]+(\.[a-z]+){1,3}", event):
        raise HTTPException(400, "无法识别的 Plex 通知")
    meta = payload.get("Metadata")
    rating_key = str(meta.get("ratingKey") or "") if isinstance(meta, dict) else ""
    if not rating_key.isdecimal():
        rating_key = ""
    _spawn(handle_event, lib.folder, lib.config(), event, rating_key, lib.record_activity)
    return {"ok": True}
