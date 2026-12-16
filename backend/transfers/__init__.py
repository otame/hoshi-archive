"""Release discovery, persistent submission intents and downloader reconciliation."""

from contextlib import nullcontext
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request

from .. import release_seasons
from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns
from ..schemas.errors import SettingsError
from . import cloud_jobs, controls, openlist, search, service, web, work_search
from .service import poll_assets, test_connection
from .store import public_transfer
from .torrents import TransferError

__all__ = ["router", "poll_assets", "test_connection", "TransferError"]

router = APIRouter()


def call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except TransferError as exc:
        # 设置错误与全局处理器一致；其他下载错误沿用旧客户端读取的 detail.code。
        if exc.field:
            raise SettingsError(exc.message, exc.field, status_code=exc.status, code=exc.code) from None
        raise HTTPException(
            exc.status, detail={"code": exc.code, "message": exc.message}
        ) from None


def context(request):
    return request.app.state.data_dir, request.app.state.config()


def transfer_guard(request):
    library = getattr(request.app.state, "library", None)
    return library.guard if library else nullcontext()


@router.get("/openlist")
def openlist_status(request: Request):
    state = request.app.state
    if state.mode != "live":
        return {"connected": False}
    return openlist.public(call(openlist.read, state.data_dir))


def _openlist_connection(request, payload=None, *, save=False):
    state = request.app.state
    if state.mode != "live":
        raise HTTPException(409, "演示模式不连接 OpenList")
    try:
        if payload is None:
            return call(openlist.disconnect, state.data_dir)
        return call(openlist.configure, state.data_dir, payload.model_dump(), save=save)
    except OSError:
        raise HTTPException(500, "无法保存 OpenList 连接，请检查状态目录权限") from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SettingsError("OpenList 返回的数据不完整，请核对地址和版本", "url", status_code=502) from None


@router.post("/openlist/test")
def test_openlist(request: Request, payload: rq.OpenListConnection):
    return _openlist_connection(request, payload)


@router.put("/openlist")
def save_openlist(request: Request, payload: rq.OpenListConnection):
    return _openlist_connection(request, payload, save=True)


@router.delete("/openlist")
def disconnect_openlist(request: Request):
    return _openlist_connection(request)


@router.post("/cloud-boost", status_code=202, responses={202: {"model": rs.TransferBoost}})
def cloud_boost_many(request: Request, payload: rq.CloudBoostMany):
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接 OpenList")
    with transfer_guard(request):
        result = call(cloud_jobs.boost_many, request.app.state.library, payload.raw().get("ids"))
        request.app.state.cloud_worker.wake_event.set()
    return result


@router.post("/collections/{cid}/transfers/{tid}/openlist", status_code=202)
def cloud_action(cid: str, tid: str, request: Request, payload: rq.CloudDownloadAction):
    with transfer_guard(request):
        call(cloud_jobs.action, request.app.state.library, cid, tid, payload.action)
        request.app.state.cloud_worker.wake_event.set()
    return {"ok": True}


def with_parts(request, collection):
    """片单带上这一季能由发行包单独覆盖的几段，搜索和提交下载都按它核对。"""
    return release_seasons.with_parts(*context(request), collection)


def owner_context(request, config, owner):
    if owner.startswith("draft-"):
        # search_owner 读取草稿保存的分段，并为旧草稿补全。
        return call(work_search.search_owner, request.app.state.library, config, owner)
    return with_parts(request, request.app.state.collection(owner))


@router.post("/collections/{cid}/searches", responses=returns(rs.ReleaseSearch))
def create_search(
    cid: str,
    request: Request,
    payload: Annotated[rq.SearchStart, Body(default_factory=rq.SearchStart)],
):
    return call(
        search.start,
        *context(request),
        with_parts(request, request.app.state.collection(cid)),
        payload.raw(),
    )


@router.get("/searches/{sid}", responses=returns(rs.ReleaseSearch))
def show_search(sid: str, request: Request):
    root, config = context(request)
    owner = call(work_search.owner_id, root, config, sid)
    return call(
        search.get,
        root,
        config,
        sid,
        owner_context(request, config, owner),
    )


@router.post("/searches/{sid}/more", responses=returns(rs.ReleaseSearch))
def more_results(
    sid: str,
    request: Request,
    payload: Annotated[rq.SearchMore, Body(default_factory=rq.SearchMore)],
):
    body = payload.raw()
    root, config = context(request)
    cid = call(work_search.owner_id, root, config, sid)
    return call(
        search.more,
        root,
        config,
        sid,
        body.get("source"),
        owner_context(request, config, cid),
    )


@router.post("/work-searches", responses=returns(rs.ReleaseSearch))
def search_before_download(request: Request, payload: rq.WorkSearchStart):
    return call(work_search.start, request.app.state.library, payload.raw())


@router.post("/work-transfers", status_code=202)
def import_from_work(request: Request, payload: rq.WorkImport):
    with transfer_guard(request):
        return call(work_search.import_pack, request.app.state.library, payload.raw())


@router.post("/searches/{sid}/web-download", status_code=202, responses={202: {"model": rs.WebAccepted}})
def download_web(sid: str, request: Request, payload: rq.WebDownload):
    root, config = context(request)
    owner = call(work_search.owner_id, root, config, sid)
    scope = owner_context(request, config, owner)
    return call(web.download, request.app.state.library, sid, scope, payload.raw())


@router.post("/work-searches/{sid}/download", status_code=202)
def download_from_work(sid: str, request: Request, payload: rq.WorkSearchDownload):
    with transfer_guard(request):
        return call(
            work_search.download, request.app.state.library, sid, payload.raw()
        )


# 种子文件仍以 torrent_base64 放在这份 JSON 里：它和幂等键、发行包选择是同一次提交，
# 种子本身又很小（上限 16 MiB），不值得为它拆成 multipart。
@router.post("/collections/{cid}/transfers", status_code=202)
def create_transfer(cid: str, request: Request, body: rq.TransferSubmit):
    payload = {**body.raw()}
    if request.headers.get("idempotency-key"):
        payload["idempotency_key"] = request.headers["idempotency-key"]
    if "subtitle_assumption" in payload:
        collection = with_parts(request, request.app.state.collection(cid))
        return call(web.import_manual, request.app.state.library, collection, payload)["transfer"]
    # 分段要读作品的集表，可能联网：先在锁外读一次，锁里再读时已有缓存。
    with_parts(request, request.app.state.collection(cid))
    with transfer_guard(request):
        row = call(
            service.submit,
            *context(request),
            with_parts(request, request.app.state.collection(cid)),
            payload,
        )
        request.app.state.wake_collection(cid)
        return row


@router.get("/collections/{cid}/transfers")
def show_transfers(cid: str, request: Request):
    request.app.state.collection(cid)
    return {
        "items": [
            public_transfer(t)
            for t in call(service.list_transfers, *context(request), cid)
        ]
    }


@router.post("/collections/{cid}/transfers/{tid}/reconcile")
def manual_reconcile(
    cid: str, tid: str, request: Request, payload: rq.TransferReconcile
):
    body = payload.raw()
    with transfer_guard(request):
        c = request.app.state.collection(cid)
        if c.get("state", "active") != "active":
            raise HTTPException(409, "请先恢复片单")
        message = call(
            service.reconcile,
            *context(request),
            c,
            tid,
            body.get("remote_hash"),
            body.get("confirm_resubmit") is True,
        )
        library = getattr(request.app.state, "library", None)
        if library:
            library.wake(cid, audit=("reconcile", message))
        else:
            request.app.state.wake_collection(cid)
        return {"ok": True}


@router.post("/collections/{cid}/transfers/remove", responses=returns(rs.TransferRemoval))
def remove_transfers(cid: str, request: Request, payload: rq.TransferBatch):
    with transfer_guard(request):
        request.app.state.collection(cid)
        return call(controls.remove_many, request.app.state.library, cid, payload.raw().get("ids"))


@router.post("/collections/{cid}/transfers/boost", status_code=202, responses={202: {"model": rs.TransferBoost}})
def boost_transfers(cid: str, request: Request, payload: rq.TransferBatch):
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接 OpenList")
    with transfer_guard(request):
        request.app.state.collection(cid)
        tids = call(controls.task_ids, payload.raw().get("ids"))
        result = call(cloud_jobs.boost_many, request.app.state.library, [cid], tids)
        request.app.state.cloud_worker.wake_event.set()
        return result


@router.delete("/collections/{cid}/transfers/{tid}")
def remove_transfer(cid: str, tid: str, request: Request):
    """移除下错的下载：删掉 qB 里的任务和下载的文件，片单里不再有这个下载。"""
    with transfer_guard(request):
        request.app.state.collection(cid)
        title, message = call(
            controls.remove, request.app.state.library, cid, tid
        )
        request.app.state.library.wake(
            cid, audit=("transfer_removed", f"{title}：{message}" if title else message)
        )
    return {"ok": True, "message": message}


@router.post("/collections/{cid}/transfers/{tid}/confirm-season")
def confirm_season_manifest(
    cid: str, tid: str, request: Request, payload: rq.SeasonManifestConfirm
):
    if payload.raw().get("confirm_season_pack") is not True:
        raise HTTPException(422, "请核对文件后确认整季覆盖")
    with transfer_guard(request):
        call(
            service.confirm_manifest,
            *context(request),
            request.app.state.collection(cid),
            tid,
        )
        request.app.state.wake_collection(cid)
    return {"ok": True}
