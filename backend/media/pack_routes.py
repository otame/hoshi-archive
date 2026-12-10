import base64
import binascii
import hashlib
import io
import zipfile
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from ..schemas import requests as rq
from ..schemas import uploads
from . import network, pack_review, pack_sources
from .core import MediaError
from .subtitles import import_subtitles

router = APIRouter(prefix="/collections/{cid}/subtitle-packs")

# 字幕包上传的上限：原先按 base64 文本计 48 MiB，折合原始字节 36 MiB。
UPLOAD_LIMIT = 36 * 1024 * 1024


def _demo_pack(c):
    name = c["work"]["title"] + ".BD.chs.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for target in c["targets"]:
            key = target["key"]
            archive.writestr(
                key + ".chs.srt",
                f"1\n00:00:00,100 --> 00:00:02,000\n{key} 演示对白。\n",
            )
    return name, buf.getvalue()


@router.get("")
def packages(
    request: Request, cid: str, source: str = "vcb", keyword: str = "", post: str = ""
):
    lib = request.app.state.library
    c = lib.collection(cid)
    if source not in ("vcb", "nekomoe") or len(keyword) > 120 or len(post) > 2048:
        raise HTTPException(422, "请选择有效的字幕来源和片名")
    if keyword.strip():
        c = {**c, "work": {"title": keyword.strip()}}
    if lib.config()["mode"] == "demo" and not post:
        return {
            "items": [
                {
                    "label": "演示整季字幕包.zip",
                    "source": "demo",
                    "title": "本地演示字幕",
                    "url": "demo-season",
                    "post": "",
                    "supported": True,
                    "script": "zh-Hans",
                }
            ]
            if source == "vcb"
            else [],
            "issues": [],
        }
    try:
        with network.online_routes(lib.config()):
            result = (
                pack_sources.forum_packages(lib.folder, c, post)
                if source == "vcb"
                else pack_sources.group_packages(lib.folder, c)
            )
    except MediaError as exc:
        result = {"items": [], "issues": [exc.issue()]}
    if result["issues"]:
        lib.record_activity("subtitle_error", result["issues"][0]["message"], cid)
    return result


@router.get("/preview")
def current_preview(request: Request, cid: str):
    lib = request.app.state.library
    lib.collection(cid)
    return {"draft": pack_review.public(pack_review.latest(lib.folder, cid))}


@router.post(
    "/preview",
    openapi_extra=uploads.request_body(
        rq.PackPreviewJson, "ZIP、7z 字幕包或单份 ASS、SSA、SRT 字幕，不超过 36 MiB"
    ),
)
def preview(
    request: Request,
    cid: str,
    payload: Annotated[
        uploads.Upload | rq.PackPreviewJson,
        Depends(uploads.file_or_json(rq.PackPreviewJson, UPLOAD_LIMIT)),
    ],
):
    """整季字幕预览：上传字幕包（multipart 的 file 字段），或 JSON 指定在线字幕包。"""
    lib = request.app.state.library
    c = lib.collection(cid)
    if c["cancelled"] or c.get("state") != "active":
        raise HTTPException(409, "请先恢复片单")
    if isinstance(payload, uploads.Upload):
        if payload.too_large:
            raise HTTPException(413, "单次上传上限为 36 MiB")
        name, result = _unpack(lib, c, _upload_name(payload.filename), payload.data)
    else:
        name, result = _from_json(lib, c, payload.raw())
    with lib.guard:
        c = lib.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise HTTPException(409, "片单状态已变化，请重新打开")
        draft = pack_review.make_draft(lib, c, name, result)
    lib.record_activity(
        "subtitle_preview", f"已生成整季字幕预览，共 {len(draft['rows'])} 集", cid
    )
    return draft


def _upload_name(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 300
        or "/" in name
        or "\\" in name
    ):
        raise HTTPException(422, "上传文件名无效")
    return name


def _unpack(lib, c, name, raw):
    staged = pack_review.staged_collection(c, [name, hashlib.sha256(raw).hexdigest()])
    return name, import_subtitles(lib.folder, staged, name, raw)


def _from_json(lib, c, body):
    source = body.get("source")
    if source == "demo":
        if lib.config()["mode"] != "demo":
            raise HTTPException(422, "演示字幕包仅供本地演示")
        return _unpack(lib, c, *_demo_pack(c))
    if source == "upload":
        # 已弃用：base64 放在 JSON 里的上传，只为已经打开的旧页面保留。
        encoded, name = body.get("content_base64"), body.get("filename")
        if not isinstance(encoded, str) or len(encoded) > 48 * 1024 * 1024:
            raise HTTPException(413, "单次上传上限为 36 MiB")
        name = _upload_name(name)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "字幕包编码无效") from None
        return _unpack(lib, c, name, raw)
    if source in ("vcb", "nekomoe"):
        post = body.get("post", "")
        address = body.get("url")
        if (
            not isinstance(post, str)
            or not isinstance(address, str)
            or not address
            or max(len(post), len(address)) > 4096
        ):
            raise HTTPException(422, "请选择有效的在线字幕包")
        identity = network._attachment_identity(address) if source == "vcb" else address
        staged = pack_review.staged_collection(c, [source, post, identity])
        with network.online_routes(lib.config()):
            return pack_sources.get_package(lib.folder, staged, source, post, address)
    raise HTTPException(422, "请选择在线字幕包或上传文件")


@router.post("/confirm")
def confirm(request: Request, cid: str, payload: rq.PackConfirm):
    body = payload.raw()
    return pack_review.confirm(
        request.app.state.library,
        cid,
        body.get("id"),
        body.get("choices"),
        body.get("overrides", []),
    )
