"""应用内更新的接口。身份校验沿用 /api 的管理员登录；演示模式不能执行写操作。"""

from fastapi import APIRouter, Request

from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns

router = APIRouter()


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
