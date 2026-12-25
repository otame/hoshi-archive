"""找片源、提交下载、下载任务的查看与处理，以及 OpenList / 115 云下载的接口。"""

from contextlib import nullcontext
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request

from .. import release_seasons
from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns
from ..schemas.errors import SettingsError
from ..schemas.u2 import U2Captcha, U2Login, U2Status
from . import cloud_jobs, controls, manifests, openlist, search, service, u2_auth, web, work_search
from .commands import command
from .torrents import TransferError

router = APIRouter()


def call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except TransferError as exc:
        # 设置错误与全局处理器一致；其他下载错误沿用旧客户端读取的 detail.code。
        if exc.field:
            raise SettingsError(exc.message, exc.field, status_code=exc.status, code=exc.code) from None
        detail = {"code": exc.code, "message": exc.message}
        if exc.coverage:
            detail["coverage"] = exc.coverage
        if exc.meta:
            detail.update(exc.meta)
        raise HTTPException(exc.status, detail=detail) from None


def _reject_transfer_combo(message, *, fields, allowed_combinations):
    raise TransferError(
        "INVALID_INPUT",
        message,
        400,
        meta={"fields": fields, "allowed_combinations": allowed_combinations},
    )


def context(request):
    return request.app.state.data_dir, request.app.state.config()


def transfer_guard(request):
    library = getattr(request.app.state, "library", None)
    return library.guard if library else nullcontext()


def _u2_root(request):
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接 U2")
    return request.app.state.data_dir


@router.get("/u2", responses=returns(U2Status))
def u2_status(request: Request):
    if request.app.state.mode != "live":
        return {"connected": False}
    return u2_auth.public(u2_auth.read(request.app.state.data_dir))


@router.post("/u2/captcha", responses=returns(U2Captcha))
def u2_captcha(request: Request):
    return u2_auth.captcha(_u2_root(request), request.app.state.config())


@router.put("/u2", responses=returns(U2Status))
def connect_u2(request: Request, payload: U2Login):
    return u2_auth.connect(_u2_root(request), payload, request.app.state.config())


@router.post("/u2/test", responses=returns(U2Status))
def test_u2(request: Request):
    return u2_auth.check(_u2_root(request), request.app.state.config())


@router.delete("/u2", responses=returns(U2Status))
def disconnect_u2(request: Request):
    return u2_auth.disconnect(_u2_root(request))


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
    result = call(cloud_jobs.boost_many, request.app.state.library, payload.raw().get("ids"))
    request.app.state.cloud_worker.wake_event.set()
    return result


@router.post("/collections/{cid}/transfers/{tid}/openlist", status_code=202)
def cloud_action(cid: str, tid: str, request: Request, payload: rq.CloudDownloadAction):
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
    return search_scope(request, owner)


def search_scope(request, cid):
    """在片单里搜索时，也列出只含其中几集的发行包，供缺集时补入。"""
    return {**with_parts(request, request.app.state.collection(cid)), "list_partial": True}


@router.post("/collections/{cid}/searches", responses=returns(rs.ReleaseSearch))
def create_search(
    cid: str,
    request: Request,
    payload: Annotated[rq.SearchStart, Body(default_factory=rq.SearchStart)],
):
    return call(
        search.start,
        *context(request),
        search_scope(request, cid),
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
    return call(work_search.import_pack, request.app.state.library, payload.raw())


@router.post("/searches/{sid}/web-download", status_code=202, responses={202: {"model": rs.WebAccepted}})
def download_web(sid: str, request: Request, payload: rq.WebDownload):
    root, config = context(request)
    owner = call(work_search.owner_id, root, config, sid)
    scope = owner_context(request, config, owner)
    return call(web.download, request.app.state.library, sid, scope, payload.raw())


@router.post("/work-searches/{sid}/download", status_code=202)
def download_from_work(sid: str, request: Request, payload: rq.WorkSearchDownload):
    body = {**payload.raw()}
    if request.headers.get("idempotency-key"):
        body["idempotency_key"] = request.headers["idempotency-key"]
    return call(work_search.download, request.app.state.library, sid, body)


def _transfer_body(body):
    """核对清单和正式提交用同一套互斥参数检查，核对通过的不会在提交时才被拒绝。"""
    payload = {**body.raw()}
    if payload.get("subtitle_assumption") is None:
        payload.pop("subtitle_assumption", None)
    elif payload.get("release_id") or payload.get("origin_id"):
        call(
            _reject_transfer_combo,
            "已指定发行包（release_id / origin_id）时不能同时传入 subtitle_assumption；"
            "请移除 subtitle_assumption 后重提，或改用 WEB 搜索下载接口，或仅传 magnet / torrent_base64 手动导入",
            fields=["release_id", "subtitle_assumption"],
            allowed_combinations=[
                ["release_id", "origin_id", "target_keys"],
                ["release_id", "origin_id"],
                ["magnet", "subtitle_assumption"],
                ["torrent_base64", "subtitle_assumption"],
            ],
        )
    return payload


# 种子文件仍以 torrent_base64 放在这份 JSON 里：它和幂等键、发行包选择是同一次提交，
# 种子本身又很小（上限 16 MiB），不值得为它拆成 multipart。
@router.post("/collections/{cid}/transfers", status_code=202)
def create_transfer(cid: str, request: Request, body: rq.TransferSubmit):
    payload = _transfer_body(body)
    if request.headers.get("idempotency-key"):
        payload["idempotency_key"] = request.headers["idempotency-key"]
    if "subtitle_assumption" in payload:
        collection = with_parts(request, request.app.state.collection(cid))
        found = call(web.import_manual, request.app.state.library, collection, payload)
        return {**found["transfer"], "entry": found["entry"]}
    library = getattr(request.app.state, "library", None)
    collection = with_parts(request, request.app.state.collection(cid))
    row = call(
        service.submit,
        *context(request),
        collection,
        payload,
        library=library,
        hold=call(work_search.preview_hold, library, collection, payload) if library else None,
    )
    if library and row.get("status") not in {"ready", "waiting_files"}:
        library.downloads.wake()
    else:
        request.app.state.wake_collection(cid)
    return {**row, "entry": work_search.entry(library, cid)} if library else row


@router.post("/collections/{cid}/transfers/inspect", responses=returns(rs.PackCheck))
def inspect_transfer(cid: str, request: Request, payload: rq.TransferSubmit):
    """下载之前核对种子里的文件各是哪一集，不创建任务。"""
    collection = with_parts(request, request.app.state.collection(cid))
    return call(service.inspect, *context(request), collection, _transfer_body(payload))


@router.post("/work-transfers/inspect", responses=returns(rs.PackCheck))
def inspect_from_work(request: Request, payload: rq.WorkInspect):
    return call(work_search.inspect, request.app.state.library, payload.raw())


@router.post("/collections/{cid}/transfers/{tid}/manifest", responses=returns(rs.ManifestFetched))
def fetch_manifest(cid: str, tid: str, request: Request, payload: rq.ManifestFetch):
    """等不到种子元数据时，从同一发行的其他入口取文件清单，交给下载器里原来的任务。"""
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接下载器")
    result = call(manifests.fetch, request.app.state.library, cid, tid, payload.raw().get("torrent_base64"))
    request.app.state.library.wake(cid, audit=("manifest", result["message"]))
    return result


@router.get("/collections/{cid}/transfers")
def show_transfers(cid: str, request: Request):
    from ..listing import current_transfers

    state = request.app.state
    return {"items": current_transfers(state.library, state.config(), state.collection(cid))}


@router.post("/collections/{cid}/transfers/{tid}/reconcile")
def manual_reconcile(
    cid: str, tid: str, request: Request, payload: rq.TransferReconcile
):
    body = payload.raw()
    library = getattr(request.app.state, "library", None)
    with command(library, tid) if library else nullcontext():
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
        if library:
            library.wake(cid, audit=("reconcile", message))
        else:
            request.app.state.wake_collection(cid)
        return {"ok": True}


@router.post("/collections/{cid}/transfers/remove", responses=returns(rs.TransferRemoval))
def remove_transfers(cid: str, request: Request, payload: rq.TransferBatch):
    request.app.state.collection(cid)
    return call(controls.remove_many, request.app.state.library, cid, payload.raw().get("ids"))


@router.post("/collections/{cid}/transfers/boost", status_code=202, responses={202: {"model": rs.TransferBoost}})
def boost_transfers(cid: str, request: Request, payload: rq.TransferBatch):
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接 OpenList")
    request.app.state.collection(cid)
    tids = call(controls.task_ids, payload.raw().get("ids"))
    result = call(cloud_jobs.boost_many, request.app.state.library, [cid], tids)
    request.app.state.cloud_worker.wake_event.set()
    return result


@router.get(
    "/collections/{cid}/transfers/{tid}/removal-preview",
    responses=returns(rs.TransferRemovalPreview),
)
def preview_transfer_removal(cid: str, tid: str, request: Request):
    """移除下载前列明云端（115/OpenList）与本地各自保留或移除的文件。"""
    request.app.state.collection(cid)
    return call(controls.removal_preview, request.app.state.library, cid, tid)


@router.delete("/collections/{cid}/transfers/{tid}")
def remove_transfer(cid: str, tid: str, request: Request):
    """移除下错的下载：删掉 qB 里的任务和下载的文件，片单里不再有这个下载。"""
    request.app.state.collection(cid)
    title, message = call(controls.remove, request.app.state.library, cid, tid)
    request.app.state.library.wake(
        cid, audit=("transfer_removed", f"{title}：{message}" if title else message)
    )
    return {"ok": True, "message": message}


@router.post("/collections/{cid}/transfers/{tid}/confirm-season")
def confirm_season_manifest(
    cid: str, tid: str, request: Request, payload: rq.SeasonManifestConfirm
):
    body = payload.raw()
    if body.get("confirm_season_pack") is not True:
        raise HTTPException(422, "请核对文件后再确认")
    with transfer_guard(request):
        call(
            service.confirm_manifest,
            *context(request),
            with_parts(request, request.app.state.collection(cid)),
            tid,
            body,
        )
        request.app.state.wake_collection(cid)
    return {"ok": True}
