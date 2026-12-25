import base64
import binascii
import hashlib
import io
import time
import zipfile
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas import uploads
from ..schemas.base import returns
from ..schemas.errors import inactive
from . import network, pack_review, pack_sources
from .core import MediaError
from .subtitles import import_subtitles

router = APIRouter(prefix="/collections/{cid}/subtitle-packs")

# 字幕包上传的上限：原先按 base64 文本计 48 MiB，折合原始字节 36 MiB。
UPLOAD_LIMIT = 36 * 1024 * 1024

# 压缩包本身不能预览的原因。缺密码和网络错误换个时候再试就好，不记。
_UNREADABLE = {"ARCHIVE_UNSAFE", "ARCHIVE_LIMIT", "SUBTITLE_EMPTY", "SUBTITLE_INVALID"}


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


@router.get("", responses=returns(rs.SubtitlePackSearch))
def packages(
    request: Request, cid: str, source: str = "vcb", keyword: str = "", post: str = "",
    refresh: bool = False,
):
    """搜索一个来源的字幕包。``refresh`` 时不用缓存；同一个搜索正在进行时等它的结果。"""
    from ..routes.collections import Timing

    timing = Timing(request)
    lib = request.app.state.library
    c = lib.collection(cid)
    timing.mark("read")
    if source not in ("vcb", "nekomoe") or len(keyword) > 120 or len(post) > 2048:
        raise HTTPException(422, "请选择有效的字幕来源和片名")
    if lib.config()["mode"] == "demo" and not post:
        return {
            "items": [
                {
                    "label": "演示整季字幕包.zip",
                    "source": "demo",
                    "title": "本地演示字幕",
                    "url": "demo-season",
                    "post": "",
                    "script": "zh-Hans",
                }
            ]
            if source == "vcb"
            else [],
            "issues": [],
            "source": source,
            "cached": False,
            "elapsed": 0,
            "last_success": None,
        }
    started = time.monotonic()
    try:
        with network.online_routes(lib.config()), network.search_clock(refresh) as clock:
            result = (
                pack_sources.forum_packages(lib.folder, c, post, keyword=keyword.strip())
                if source == "vcb"
                else pack_sources.group_packages(lib.folder, c, keyword=keyword.strip())
            )
    except MediaError as exc:
        result = {"items": [], "issues": [exc.issue()]}
    if result["issues"]:
        lib.record_activity("subtitle_error", result["issues"][0]["message"], cid)
    failed = pack_review.failures(lib)
    for item in result["items"]:
        if known := failed.get(pack_review.failure_id(source, _identity(source, item["url"]))):
            at = datetime.fromtimestamp(known["at"], UTC).isoformat(timespec="seconds")
            item["last_failure"] = {"at": at, "message": known["message"]}
    ident = network.token([cid, source, keyword.strip().casefold(), post])
    at = clock.finish(lib.folder, ident, not result["issues"])
    # 附件是并行读的，各自的等待加起来会超过实际经过的时间。
    elapsed = time.monotonic() - started
    timing.split("source", min(clock.upstream, elapsed), "local")
    return timing.json(
        {
            **result,
            "source": source,
            "cached": not clock.upstream,
            "elapsed": round(elapsed, 1),
            "last_success": (
                datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds") if at else None
            ),
        }
    )


@router.post("/auto", responses=returns(rs.SubtitleAutofill))
def find_now(request: Request, cid: str):
    """马上去 VCB 字幕论坛和喵萌奶茶屋找一次整季字幕包（后台进行）。"""
    c = request.app.state.library.collection(cid)
    if c["cancelled"] or c.get("state") != "active":
        raise inactive()
    return request.app.state.subtitle_autofill.request(cid)


@router.get("/preview")
def current_preview(request: Request, cid: str):
    lib = request.app.state.library
    lib.collection(cid)
    return {"draft": pack_review.current(lib, cid)}


def _identity(source, address):
    """What an online package stays the same under; a forum attachment's address expires."""
    return network._attachment_identity(address) if source == "vcb" else address


@router.get("/opening", responses=returns(rs.SubtitleOpening))
def opening(request: Request, cid: str, key: str, item: str, source: str | None = None):
    """这一集现在的开头几句，和预览里一份字幕的开头几句，用来核对是不是同一集。"""
    return pack_review.opening(request.app.state.library, cid, key, item, source)


def _password(value):
    """The optional archive password. It is used for this request only, never stored."""
    value = value or ""
    try:
        if isinstance(value, str) and len(value) <= 127 and "\x00" not in value:
            value.encode("utf-8")  # Rejects lone surrogates, which no unpacker takes.
            return value
    except UnicodeEncodeError:
        pass
    raise HTTPException(422, "解压密码无效")


def _preview_openapi():
    extra = uploads.request_body(
        rq.PackPreviewJson, "ZIP、7z、RAR 字幕包或单份 ASS、SSA、SRT 字幕，不超过 36 MiB"
    )
    form = extra["requestBody"]["content"]["multipart/form-data"]["schema"]
    form["properties"]["password"] = {
        "type": "string",
        "maxLength": 127,
        "description": "解压密码：字幕包加密时填写，只用于这次请求，不保存",
    }
    return extra


_PreviewPayload = Annotated[
    uploads.Upload | rq.PackPreviewJson,
    Depends(uploads.file_or_json(rq.PackPreviewJson, UPLOAD_LIMIT)),
]


async def _password_field(request: Request, payload: _PreviewPayload):
    """解压密码的原始取值：multipart 上传在表单的 password 字段，JSON 在请求体里。"""
    if isinstance(payload, uploads.Upload):
        # 表单已由上面的依赖项按上传限额解析过，Starlette 把它缓存在 request 上，
        # 这里不会再读一遍请求体。
        return (await request.form()).get("password")
    return payload.raw().get("password")


@router.post("/preview", openapi_extra=_preview_openapi())
def preview(
    request: Request,
    cid: str,
    payload: _PreviewPayload,
    password_field: Annotated[object, Depends(_password_field)],
):
    """整季字幕预览：上传字幕包（multipart 的 file 字段），或 JSON 指定在线字幕包。

    加密的字幕包另带 password：multipart 放在表单的 password 字段，JSON 放在请求体里。
    """
    lib = request.app.state.library
    c = lib.collection(cid)
    if c["cancelled"] or c.get("state") != "active":
        raise inactive()
    password = _password(password_field)
    if isinstance(payload, uploads.Upload):
        if payload.too_large:
            raise HTTPException(413, "单次上传上限为 36 MiB")
        name, result = _unpack(lib, c, _upload_name(payload.filename), payload.data, password)
    else:
        name, result = _from_json(lib, c, payload.raw(), password)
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


def _unpack(lib, c, name, raw, password):
    staged = pack_review.staged_collection(c, [name, hashlib.sha256(raw).hexdigest()])
    return name, import_subtitles(lib.folder, staged, name, raw, password=password)


def _from_json(lib, c, body, password):
    source = body.get("source")
    if source == "demo":
        if lib.config()["mode"] != "demo":
            raise HTTPException(422, "演示字幕包仅供本地演示")
        return _unpack(lib, c, *_demo_pack(c), password)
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
        return _unpack(lib, c, name, raw, password)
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
        identity = _identity(source, address)
        staged = pack_review.staged_collection(c, [source, post, identity])
        with network.online_routes(lib.config()):
            name, result = pack_sources.get_package(
                lib.folder, staged, source, post, address, password
            )
        blocked = next((i for i in result["issues"] if i.get("code") in _UNREADABLE), None)
        if result["items"]:
            pack_review.record_failure(lib, source, identity)
        elif blocked:
            pack_review.record_failure(lib, source, identity, blocked["message"])
        return name, result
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
        body.get("keep_old") or [],
        body.get("languages"),
    )
