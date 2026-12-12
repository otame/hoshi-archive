"""Release discovery, persistent submission intents and downloader reconciliation."""

from contextlib import nullcontext
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request

from .. import release_seasons
from ..schemas import requests as rq
from . import search, service, work_search
from .service import poll_assets, test_connection
from .store import public_transfer
from .torrents import TransferError

__all__ = ["router", "poll_assets", "test_connection", "TransferError"]

router = APIRouter()


def call(function, *args):
    try:
        return function(*args)
    except TransferError as exc:
        raise HTTPException(
            exc.status, detail={"code": exc.code, "message": exc.message}
        ) from None


def context(request):
    return request.app.state.data_dir, request.app.state.config()


def transfer_guard(request):
    library = getattr(request.app.state, "library", None)
    return library.guard if library else nullcontext()


def with_parts(request, collection):
    """片单带上这一季能由发行包单独覆盖的几段，搜索和提交下载都按它核对。"""
    return release_seasons.with_parts(*context(request), collection)


def owner_context(request, config, owner):
    if owner.startswith("draft-"):
        return work_search.search_owner(request.app.state.library, config, owner)
    return with_parts(request, request.app.state.collection(owner))


@router.post("/collections/{cid}/searches")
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


@router.get("/searches/{sid}")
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


@router.post("/searches/{sid}/more")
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


@router.post("/work-searches")
def search_before_download(request: Request, payload: rq.WorkSearchStart):
    return call(work_search.start, request.app.state.library, payload.raw())


@router.post("/work-transfers", status_code=202)
def import_from_work(request: Request, payload: rq.WorkImport):
    with transfer_guard(request):
        return call(work_search.import_pack, request.app.state.library, payload.raw())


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
