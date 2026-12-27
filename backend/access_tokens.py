"""访问令牌：给脚本和 AI agent 用的凭据，分只读、可操作、完全控制三档，可以单独撤销。

令牌是 256 位随机数，猜不出来，所以不用像密码那样算慢哈希、限制尝试次数，并发请求也不会互相挤占。
数据库只存 SHA-256，明文只在创建时返回一次。每档能调用哪些接口见 ``operations.required_access``，
由 ``auth`` 的中间件统一拦截。令牌不能管理令牌和密码：泄露的令牌撤销后，不会留下它另建的凭据。
"""

import hashlib
import logging
import secrets
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from .operations import ACCESS_LABELS, FULL, OPERATE, READ, allows
from .schemas import requests as rq
from .schemas import responses as rs
from .schemas.base import returns

log = logging.getLogger(__name__)
router = APIRouter()

PREFIX = "hoshi_"
SCOPES = (READ, OPERATE, FULL)
# 写库会让片库列表的缓存失效，「最近使用」不必精确，隔一阵记一次就够。
_TOUCH_SECONDS = 60 * 60
_COLUMNS = "id,name,scope,hint,created,expires,last_used"


def _key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def presented(request):
    """请求带来的访问令牌。别的 Bearer（例如反向代理自己加的）不归这里管。"""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    value = value.strip()
    return value if scheme.lower() == "bearer" and value.startswith(PREFIX) else None


class AccessTokens:
    def __init__(self, store):
        self.store = store

    def check(self, token, *, touch=True):
        """有效令牌的记录；无效、过期或已撤销时为 None。"""
        now = time.time()
        row = self.store.one(
            f"SELECT {_COLUMNS} FROM access_tokens WHERE token_key=? AND (expires IS NULL OR expires>?)",
            (_key(token), now),
        )
        if touch and row and (row["last_used"] or 0) < now - _TOUCH_SECONDS:
            try:
                with self.store.tx() as run:
                    run("UPDATE access_tokens SET last_used=? WHERE id=?", (now, row["id"]))
            except SQLAlchemyError:
                log.warning("没能记下访问令牌的使用时间", exc_info=True)
        return row

    def refusal(self, token, needed):
        """这一档不够时的响应内容；够用时为 None。"""
        if allows(token["scope"], needed):
            return None
        have = ACCESS_LABELS[token["scope"]]
        if needed in SCOPES:
            detail = f"这个访问令牌是「{have}」，此操作需要「{ACCESS_LABELS[needed]}」"
        else:
            detail = "访问令牌不能管理密码和令牌，请登录网页操作"
        return {"detail": detail, "code": "TOKEN_SCOPE", "scope": token["scope"], "required": needed}

    def items(self):
        return [
            dict(row)
            for row in self.store.all(f"SELECT {_COLUMNS} FROM access_tokens ORDER BY created DESC, id")
        ]

    def create(self, name, scope, days):
        token, now = PREFIX + secrets.token_urlsafe(32), time.time()
        item = {
            "id": uuid.uuid4().hex, "name": name, "scope": scope, "hint": token[-4:],
            "created": now, "expires": now + days * 86400 if days else None, "last_used": None,
        }
        with self.store.tx() as run:
            run(
                "INSERT INTO access_tokens(id,name,scope,token_key,hint,created,expires) VALUES(?,?,?,?,?,?,?)",
                (item["id"], name, scope, _key(token), item["hint"], now, item["expires"]),
            )
        return token, item

    def revoke(self, ident):
        row = self.store.one("SELECT name FROM access_tokens WHERE id=?", (ident,))
        if row is None:
            raise HTTPException(404, "这个访问令牌已经撤销")
        with self.store.tx() as run:
            run("DELETE FROM access_tokens WHERE id=?", (ident,))
        return row["name"]


@router.get("/auth/tokens", responses=returns(rs.AccessTokenList))
def list_tokens(request: Request):
    return {"items": request.app.state.access_tokens.items()}


@router.post("/auth/tokens", responses=returns(rs.AccessTokenCreated, "令牌明文只在这里返回一次"))
def create_token(request: Request, body: rq.AccessTokenCreate):
    if not request.app.state.login_required:
        raise HTTPException(409, "当前不用登录就能访问，请先设置管理员密码")
    name = " ".join(body.name.split())
    if not name or not name.isprintable():
        raise HTTPException(422, "请填写令牌名称")
    token, item = request.app.state.access_tokens.create(name, body.scope, body.expires_days)
    request.app.state.library.record_activity(
        "token_created", f"{name}（{ACCESS_LABELS[body.scope]}）"
    )
    return {"token": token, "item": item}


@router.delete("/auth/tokens/{ident}")
def revoke_token(request: Request, ident: str):
    name = request.app.state.access_tokens.revoke(ident)
    request.app.state.library.record_activity("token_revoked", name)
    return {"ok": True}
