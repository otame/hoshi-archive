"""应用内更新的接口。身份校验沿用 /api 的管理员登录；演示模式不能执行写操作。"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns

router = APIRouter()


class UpdateWindow:
    """有些 GET 会发起同步或写入任务。切换期间只开放必要的只读接口及取消。"""

    _readable = {
        "/api/updates", "/api/health", "/api/health/scheduling", "/api/settings", "/api/auth/session",
    }

    def __init__(self, app, updater):
        self.app = app
        self.updater = updater

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/"):
            return await self.app(scope, receive, send)
        if not self.updater.begin_request():
            if (
                (scope["method"] in ("GET", "HEAD") and path in self._readable)
                or (scope["method"] == "POST" and path == "/api/updates/cancel")
            ):
                scope.setdefault("state", {})["update_read_only"] = True
                return await self.app(scope, receive, send)
            return await JSONResponse(
                {"code": "UPDATE_RUNNING", "detail": "正在更新，操作未执行，请在更新完成后重试"},
                503, headers={"Retry-After": "2", "Cache-Control": "no-store"},
            )(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            self.updater.end_request()


@router.get("/updates", responses=returns(rs.UpdateStatus))
def update_status(request: Request):
    return request.app.state.updater.status()


@router.post("/updates/check", responses=returns(rs.UpdateStatus, "检查后的状态"))
def check_updates(request: Request):
    updater = request.app.state.updater
    updater.require_supported()
    updater.check(force=True)
    return updater.status()


@router.post("/updates/install", status_code=202, responses={202: {"model": rs.UpdateStatus}})
def install_update(request: Request, payload: rq.UpdateInstall):
    """开始更新。有任务在处理而没有指定 when 时返回 409（UPDATE_BUSY）和任务列表。"""
    updater = request.app.state.updater
    updater.install(payload.version, backup=payload.backup, when=payload.when)
    return updater.status()


@router.post("/updates/cancel", responses=returns(rs.UpdateStatus, "取消后的状态"))
def cancel_update(request: Request):
    updater = request.app.state.updater
    updater.cancel()
    return updater.status()
