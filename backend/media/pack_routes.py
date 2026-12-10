import base64
import binascii
import hashlib
import io
import zipfile

from fastapi import APIRouter, HTTPException, Request

from . import network, pack_review, pack_sources
from .core import MediaError
from .subtitles import import_subtitles

router = APIRouter(prefix="/collections/{cid}/subtitle-packs")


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


def _password(body):
    """The optional archive password. It is used for this request only, never stored."""
    value = body.get("password") or ""
    try:
        if isinstance(value, str) and len(value) <= 127 and "\x00" not in value:
            value.encode("utf-8")  # Rejects lone surrogates, which no unpacker takes.
            return value
    except UnicodeEncodeError:
        pass
    raise HTTPException(422, "解压密码无效")


@router.post("/preview")
def preview(request: Request, cid: str, body: dict):
    lib = request.app.state.library
    c = lib.collection(cid)
    if c["cancelled"] or c.get("state") != "active":
        raise HTTPException(409, "请先恢复片单")
    source = body.get("source")
    password = _password(body)
    if source in ("upload", "demo"):
        if source == "demo":
            if lib.config()["mode"] != "demo":
                raise HTTPException(422, "演示字幕包仅供本地演示")
            name, raw = _demo_pack(c)
        else:
            encoded, name = body.get("content_base64"), body.get("filename")
            if not isinstance(encoded, str) or len(encoded) > 48 * 1024 * 1024:
                raise HTTPException(413, "单次上传上限为 36 MiB")
            if (
                not isinstance(name, str)
                or not name
                or len(name) > 300
                or "/" in name
                or "\\" in name
            ):
                raise HTTPException(422, "上传文件名无效")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(422, "字幕包编码无效") from None
        staged = pack_review.staged_collection(
            c, [name, hashlib.sha256(raw).hexdigest()]
        )
        result = import_subtitles(lib.folder, staged, name, raw, password=password)
    elif source in ("vcb", "nekomoe"):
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
            name, result = pack_sources.get_package(
                lib.folder, staged, source, post, address, password
            )
    else:
        raise HTTPException(422, "请选择在线字幕包或上传文件")
    with lib.guard:
        c = lib.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise HTTPException(409, "片单状态已变化，请重新打开")
        draft = pack_review.make_draft(lib, c, name, result)
    lib.record_activity(
        "subtitle_preview", f"已生成整季字幕预览，共 {len(draft['rows'])} 集", cid
    )
    return draft


@router.post("/confirm")
def confirm(request: Request, cid: str, body: dict):
    return pack_review.confirm(
        request.app.state.library,
        cid,
        body.get("id"),
        body.get("choices"),
        body.get("overrides", []),
    )
