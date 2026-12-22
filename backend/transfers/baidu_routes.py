import os

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from ..schemas.requests import OpenListConnection
from . import baidu, baidu_jobs, cloud_jobs

router = APIRouter()
collections = APIRouter(prefix="/collections/{cid}/baidu")


class BaiduImport(BaseModel):
    path: str = Field(default="", max_length=4096)
    source: str = Field(default="", max_length=8192)
    code: str = Field(default="", max_length=4)
    single: StrictBool = False
    watch: StrictBool = False
    subtitles: StrictBool = False
    public_confirmed: StrictBool = False


def live_library(request):
    if request.app.state.mode != "live":
        raise HTTPException(409, "演示模式不连接百度网盘")
    return request.app.state.library


@router.get("/baidu/connection")
def connection(request: Request):
    return baidu.public_connection(live_library(request).folder)


@router.post("/baidu/connection/test")
def probe_connection(request: Request, body: OpenListConnection):
    return baidu.configure(live_library(request).folder, body.model_dump(), save=False)


@router.put("/baidu/connection")
def connect(request: Request, body: OpenListConnection):
    return baidu.configure(live_library(request).folder, body.model_dump())


@router.delete("/baidu/connection")
def disconnect(request: Request):
    return baidu.configure(live_library(request).folder, None)


def library(request, cid):
    lib = live_library(request)
    lib.collection(cid)
    return lib


@collections.get("")
def status(request: Request, cid: str):
    lib = library(request, cid)
    return {
        "configured": baidu.public_connection(lib.folder)["connected"],
        "pcs": bool(os.getenv("ANIMEBD_BAIDU_PCS") and os.getenv("ANIMEBD_BAIDU_PCS_ROOT")),
        "jobs": [baidu_jobs.public(job) for job in baidu_jobs.jobs(lib.folder, cid)],
    }


@collections.get("/files")
def browse(request: Request, cid: str, path: str = ""):
    lib = library(request, cid)
    return {"items": baidu.Disk(lib.folder).entries(path)}


@collections.post("")
def start(request: Request, cid: str, body: BaiduImport):
    job = baidu_jobs.create(library(request, cid), cid, body)
    request.app.state.baidu_worker.wake_event.set()
    return job


@collections.delete("/{ident}")
def stop(request: Request, cid: str, ident: str):
    return baidu_jobs.stop(library(request, cid), cid, ident)


@collections.post("/{ident}/preview")
def preview(request: Request, cid: str, ident: str, body: BaiduImport):
    from ..media import pack_review
    from ..media.pack_routes import _unpack

    lib = library(request, cid)
    for job in baidu_jobs.jobs(lib.folder, cid):
        if job["id"] != ident or not job["subtitles"] or body.path not in job["files"]:
            continue
        path = baidu_jobs.local(job, body.path)
        if job["root"] != cloud_jobs.destination(lib.config()) or not path.is_file() or (
            cloud_jobs.stamp(path) != job["files"][body.path]["stamp"]
        ):
            baidu.fail("字幕文件已变化")
        with lib.guard:
            if not lib.runnable(cid):
                baidu.fail("请先恢复片单")
            c = lib.collection(cid)
            name, result = _unpack(lib, c, path.name, path.read_bytes(), "")
            return pack_review.make_draft(lib, c, name, result)
    raise HTTPException(404, "找不到此任务的字幕文件")


router.include_router(collections)
