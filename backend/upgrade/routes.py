"""自动洗版的接口：总览、立即扫描、单张片单的开关与复查。"""

from fastapi import APIRouter, HTTPException, Request

from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns
from ..schemas.errors import SettingsError
from ..settings_ui import settings_path
from . import rules

router = APIRouter()


def _scanner(request):
    return request.app.state.upgrade_scanner


@router.get("/upgrade", responses=returns(rs.UpgradeOverview))
def overview(request: Request):
    """设置页用：洗版开没开，有多少张片单在等、在下。"""
    library = request.app.state.library
    scanner = _scanner(request)
    config = scanner.config()
    on = rules.enabled(config)
    items = []
    if on:
        rows = library.store.all(
            "SELECT * FROM collections WHERE state<>'deleted' AND cancelled=0 ORDER BY created DESC"
        )
        for row in rows:
            collection = library.from_row(row)
            info = scanner.describe(collection, config)
            if info["rule"] or info["busy"] or info["state"] in {"submitted", "done", "error", "partial"}:
                items.append(
                    {
                        "collection_id": collection["id"],
                        "title": collection["work"].get("title", ""),
                        **info,
                    }
                )
    return {
        "enabled": on,
        "groups": rules.parse_groups(config.get("upgrade_groups")),
        "waiting": sum(1 for i in items if i["rule"] and not i["busy"]),
        # 只算洗版自己提交的下载；手动开始的下载不算在这里。
        "downloading": sum(
            1 for i in items if i["state"] == "submitted" and i["busy"] and not i["attention"]
        ),
        "attention": sum(1 for i in items if i["attention"]),
        "items": items,
    }


def _enabled_scanner(request):
    scanner = _scanner(request)
    if not rules.enabled(scanner.config()):
        raise SettingsError(
            f"请先在{settings_path('upgrade_web')}开启自动洗版",
            "upgrade_web", "upgrade_bd", status_code=409,
        )
    return scanner


@router.post("/upgrade/scan", status_code=202)
def scan_all(request: Request):
    _enabled_scanner(request).request()
    return {"queued": True}


@router.put("/collections/{cid}/upgrade", responses=returns(rs.UpgradeWatch))
def configure(cid: str, request: Request, payload: rq.UpgradeToggle):
    disabled = payload.raw().get("disabled")
    if not isinstance(disabled, bool):
        raise HTTPException(422, "disabled 需要布尔值")
    scanner = _scanner(request)
    scanner.set_disabled(cid, disabled)
    return scanner.describe(request.app.state.library.collection(cid))


@router.post(
    "/collections/{cid}/upgrade/check",
    status_code=202,
    responses={202: {"model": rs.UpgradeWatch, "description": "已安排复查"}},
)
def check_now(cid: str, request: Request):
    scanner = _enabled_scanner(request)
    scanner.request(cid)
    return scanner.describe(request.app.state.library.collection(cid))
