"""片单：列表、详情、新建、暂停/恢复/删除、重新检查、停止、换集序对比、问题处理、
整理计划和字幕导入，以及手动清理源文件。"""

import base64
import binascii
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from .. import catalog, listing, media, readiness
from ..activity import DETAIL, KEY_ACTION, description
from ..catalog import metadata, posters
from ..catalog.common import CatalogError
from ..clock import local_today
from ..db import (
    catalog_path,
    change_stamp,
    library_path,
    operations_path,
    plex_path,
    transfer_path,
)
from ..projection import Fields, project
from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas import uploads
from ..schemas.base import returns
from ..schemas.errors import CodedError, inactive
from ..settings import known_media_roots

router = APIRouter()
log = logging.getLogger(__name__)

# 单份字幕上传的上限：原先按 base64 文本计 48 MiB，折合原始字节 36 MiB。
SUBTITLE_UPLOAD_LIMIT = 36 * 1024 * 1024
_ARCHIVES = {".zip", ".7z", ".rar"}


class Timing:
    """把一次请求花在排队、读取和序列化上的时间写进 Server-Timing，浏览器的网络面板能看到。
    太慢的另记一条日志，不用等到有人盯着才知道慢在哪一段。"""

    SLOW = 2.0

    def __init__(self, request):
        self.path = request.scope["route"].path
        self.last = time.perf_counter()
        self.parts = [("queue", self.last - getattr(request.state, "received", self.last))]

    def mark(self, name):
        now = time.perf_counter()
        self.parts.append((name, now - self.last))
        self.last = now

    def split(self, name, seconds, rest):
        """上次记录以来的时间分成两份：``seconds`` 记到 ``name``，剩下的记到 ``rest``。"""
        now = time.perf_counter()
        self.parts += [(name, seconds), (rest, max(0.0, now - self.last - seconds))]
        self.last = now

    def header(self):
        return ", ".join(f"{n};dur={s * 1000:.1f}" for n, s in self.parts)

    def json(self, body, status=200):
        response = JSONResponse(body, status)
        self.mark("json")
        response.headers["Server-Timing"] = self.header()
        if sum(seconds for _, seconds in self.parts) > self.SLOW:
            log.warning("%s 响应较慢：%s", self.path, response.headers["Server-Timing"])
        return response


def _db_stamp(path):
    st = change_stamp(path)
    if st is not None:
        return (True, st)
    return (False, None) if not path.exists() else None


def _collections_stamp(request, library, cfg):
    mode = request.app.state.mode
    data_dir = request.app.state.data_dir
    stamps = (
        _db_stamp(library_path(library.folder)),
        _db_stamp(transfer_path(library.folder, mode)),
        _db_stamp(operations_path(library.folder)),
        _db_stamp(plex_path(library.folder)),
        _db_stamp(catalog_path(data_dir)),
    )
    if any(s is None for s in stamps):
        return None
    return (
        stamps,
        mode,
        local_today(getattr(library, "clock", None)).isoformat(),
        cfg.get("poster_language"),
        cfg.get("plex_url"),
        cfg.get("plex_web_url"),
        tuple(sorted((cfg.get("plex_section_tiers") or {}).items())),
    )


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    target = etag.removeprefix("W/").strip()
    for part in header_value.split(","):
        token = part.strip()
        if token == "*" or token.removeprefix("W/").strip() == target:
            return True
    return False


def _collections_cache(app_state):
    lock = getattr(app_state, "_collections_cache_lock", None)
    if lock is None:
        lock = threading.Lock()
        app_state._collections_cache_lock = lock
        app_state._collections_cache = None
    return lock


@router.get("/collections", responses=returns(rs.CollectionList))
def collections(request: Request, fields: Fields = None):
    timing = Timing(request)
    library = request.app.state.library
    collected = library.utcnow()
    cfg = library.config()
    stamp_before = _collections_stamp(request, library, cfg)
    cache_lock = _collections_cache(request.app.state)
    cached = None
    if stamp_before is not None:
        with cache_lock:
            entry = request.app.state._collections_cache if fields is None else None
            if entry is not None and entry[0] == stamp_before:
                cached = entry
    if cached is not None:
        _, etag, items_bytes = cached
        timing.parts.extend([("read", 0.0), ("entries", 0.0), ("posters", 0.0), ("json", 0.0)])
        headers = {
            "ETag": etag,
            "Cache-Control": "no-cache",
            "Server-Timing": timing.header(),
        }
        if _etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        body = (
            b'{"collected_at":'
            + json.dumps(collected, ensure_ascii=False).encode("utf-8")
            + b',"items":'
            + items_bytes
            + b"}"
        )
        return Response(content=body, media_type="application/json", headers=headers)
    cols = library.listed()
    timing.mark("read")
    items = listing.entries(library, request.app.state.mode, cols, config=cfg)
    timing.mark("entries")
    try:
        # 片库的海报按「设置 → 元数据 → 海报语言」换；还没查到的在后台查，下一次轮询就换上。
        items = posters.apply_collections(
            {**cfg, "data_dir": request.app.state.data_dir}, items
        )
    except (CatalogError, sqlite3.Error, KeyError, TypeError, ValueError):
        log.warning("片库换海报语言失败", exc_info=True)
    timing.mark("posters")
    if fields is not None:
        return timing.json({"collected_at": collected, "items": project(items, fields)})
    # 直接给 JSON 字节响应并缓存 items 序列化结果与 ETag：跳过 FastAPI jsonable_encoder 与重复序列化。
    items_bytes = json.dumps(
        items, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    etag = f'W/"{hashlib.blake2b(items_bytes, digest_size=12).hexdigest()}"'
    stamp_after = _collections_stamp(request, library, cfg)
    if stamp_before is not None and stamp_after == stamp_before:
        with cache_lock:
            request.app.state._collections_cache = (stamp_before, etag, items_bytes)
    timing.mark("json")
    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "Server-Timing": timing.header(),
    }
    if sum(seconds for _, seconds in timing.parts) > timing.SLOW:
        log.warning("%s 响应较慢：%s", timing.path, headers["Server-Timing"])
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    body = (
        b'{"collected_at":'
        + json.dumps(collected, ensure_ascii=False).encode("utf-8")
        + b',"items":'
        + items_bytes
        + b"}"
    )
    return Response(content=body, media_type="application/json", headers=headers)


def _origin(request):
    """历史里写明操作从哪来。网页带固定标记，其他一律算接口调用，附上客户端名。"""
    if request.headers.get("X-Hoshi-Client") == "browser":
        return "来自网页操作"
    if token := getattr(request.state, "access_token", None):
        return f"来自访问令牌「{token['name']}」"
    agent = re.sub(r"[^\w./ -]", "", request.headers.get("User-Agent", "")).split(" ")[0][:40]
    return f"来自接口调用（{agent}）" if agent else "来自接口调用"


@router.post("/collections/{cid}/pause")
def pause_download(request: Request, cid: str):
    library = request.app.state.library
    return library.control_download(cid, "pause", _origin(request))


@router.post("/collections/{cid}/resume")
def resume_download(request: Request, cid: str):
    library = request.app.state.library
    return library.control_download(cid, "resume", _origin(request))


@router.delete("/collections/{cid}")
def delete_download(request: Request, cid: str):
    library = request.app.state.library
    return library.control_download(cid, "delete", _origin(request))


@router.post("/source-cleanup/preview")
def source_cleanup_preview(request: Request, payload: rq.SourceCleanupPreview):
    from ..media import manual_cleanup

    body = payload.raw()
    library = request.app.state.library
    return manual_cleanup.preview(library, body.get("ids"))


@router.post("/source-cleanup")
def source_cleanup(request: Request, payload: rq.SourceCleanupRun):
    from ..media import manual_cleanup

    body = payload.raw()
    library = request.app.state.library
    return manual_cleanup.run(library, body.get("ids"), body.get("token"), body.get("keep"))


@router.get("/collections/scopes")
def collection_scopes(
    request: Request, provider: str, kind: str, source_id: str, order: str
):
    library = request.app.state.library
    config = library.config()
    root = config["movie_root" if kind == "movie" else "tv_root"]
    rows = library.store.all(
        "SELECT id, work, targets FROM collections WHERE library_root=? AND ordering=? AND cancelled=0 AND state NOT IN ('deleting','deleted')",
        (root, order),
    )
    scopes = []
    for row in rows:
        work = json.loads(row["work"])
        if (work["provider"], work["kind"], str(work["source_id"])) == (
            provider,
            kind,
            source_id,
        ):
            scopes.append(
                {
                    "id": row["id"],
                    "keys": [t["key"] for t in json.loads(row["targets"])],
                }
            )
    return {"items": scopes}


@router.post("/collections")
def create_collection(request: Request, payload: rq.CollectionCreate):
    from ..selection import resolve

    library = request.app.state.library
    return library.create(**resolve(library, payload.raw(), archive=True))


def _detail_payload(request: Request, cid: str):
    from ..media.adoption import adoption_state
    from ..media.decisions import mapping_progress
    from ..media.ledger import collection_source_tiers
    from ..tracking.service import get_subscription

    timing = Timing(request)
    library = request.app.state.library
    mode = request.app.state.mode
    upgrade_scanner = request.app.state.upgrade_scanner
    c = library.collection(cid)
    timing.mark("read")
    cfg = library.config()
    transfers = listing.current_transfers(library, cfg, c)
    if transfers or "transfers" in c["report"]:
        c["report"]["transfers"] = transfers
    timing.mark("transfers")
    known_roots = known_media_roots(cfg)
    c["source_tier"] = collection_source_tiers(
        library.folder, [c], roots=known_roots
    ).get(cid)
    c["subscription"] = get_subscription(library, cid, include_items=False)
    timing.mark("tiers")
    readiness.annotate(library.folder, cfg, [c], mode=mode, activity=library.record_activity)
    timing.mark("readiness")
    c["mapping_progress"] = mapping_progress(c)
    c["adoption_state"] = adoption_state(library.folder, c)
    c["upgrade_watch"] = upgrade_scanner.describe(c)
    c["subtitle_autofill"] = request.app.state.subtitle_autofill.describe(c)
    timing.mark("status")
    c["siblings"] = listing.siblings(library, c)
    timing.mark("siblings")
    c["staging"] = library.staging.progress(cid)
    c["organize_progress"] = library.organize_status(c)
    c["history"] = [
        {**r, **description(r)}
        for r in library.store.all(
            "SELECT time,action,detail FROM audit WHERE collection_id=? "
            f"AND {KEY_ACTION} ORDER BY seq DESC LIMIT 50",
            (cid, *DETAIL),
        )
    ]
    timing.mark("history")
    return timing, c


@router.get("/collections/{cid}/subtitles/{candidate_id}/preview")
def subtitle_candidate_preview(request: Request, cid: str, candidate_id: str):
    """H76：展开单条候选字幕时按需读取预览对白，避免在片单和计划响应中重复传输正文。"""
    from ..media.subtitles import candidate_preview

    library = request.app.state.library
    c = library.collection(cid)
    found = candidate_preview(library.folder, c, candidate_id)
    if not found:
        raise HTTPException(404, "找不到该字幕候选")
    return found


@router.get("/collections/{cid}", responses=returns(rs.CollectionDetail))
def detail(request: Request, cid: str, fields: Fields = None):
    timing, c = _detail_payload(request, cid)
    return timing.json(project(c, fields))


@router.post("/collections/{cid}/refresh", responses=returns(rs.CollectionDetail))
def refresh_collection(request: Request, cid: str):
    """仅刷新当前这一张片单（不重新认领或建新片单），繁忙时立即返回排队状态，重复提交幂等。"""
    library = request.app.state.library
    c = library.collection(cid)
    ran = True
    if not c["cancelled"] and c["state"] == "active":
        ran = library.refresh_collection(cid)
    timing, refreshed = _detail_payload(request, cid)
    response = timing.json(refreshed)
    if not ran:
        retry = (refreshed.get("organize_progress") or {}).get("retry_after") or 5
        response.headers["Retry-After"] = str(retry)
    return response


@router.get(
    "/collections/{cid}/episodes/{key}/relink",
    responses=returns(rs.EpisodeRelinkOverview),
)
def episode_relink_overview(request: Request, cid: str, key: str):
    """按集检查更换容器后的新成品候选，展示原路径、新路径与音视频字幕差异。"""
    from ..media import adoption
    from ..media.core import MediaError
    from ..plex_import import episode_plex_files

    library = request.app.state.library
    c = library.collection(cid)
    try:
        plex_files = episode_plex_files(library, c, key)
        return adoption.relink_candidates(
            library.folder, library._config_for(c), c, key, plex_files=plex_files
        )
    except MediaError as exc:
        raise CodedError(422, exc.code, exc.message) from None


@router.post(
    "/collections/{cid}/episodes/{key}/relink",
    responses=returns(rs.EpisodeRelinkResult),
)
def episode_relink_apply(
    request: Request, cid: str, key: str, payload: rq.EpisodeRelinkApply
):
    """确认同作品同集与内容一致后更新单集成品登记，并可单独确认画面字幕。"""
    from ..media import adoption
    from ..media.core import MediaError
    from ..plex_import import episode_plex_files
    from ..storage import dump

    library = request.app.state.library
    body = payload.raw()
    with library.guard:
        c = library.collection(cid)
        try:
            plex_files = episode_plex_files(library, c, key)
            result = adoption.relink_episode(
                library.folder,
                library._config_for(c),
                c,
                key,
                body.get("path") or "",
                confirm_same_content=body.get("confirm_same_content") is True,
                confirm_hardsub=body.get("confirm_hardsub") is True,
                plex_files=plex_files,
            )
        except MediaError as exc:
            status = 409 if exc.code in {"RELINK_TAKEN", "RELINK_MISMATCH"} else 422
            raise CodedError(status, exc.code, exc.message) from None
        stamp = library.utcnow()
        with library.store.tx() as run:
            run(
                "UPDATE collections SET decisions=?,next_run=0,media_revision=media_revision+1,updated=? WHERE id=?",
                (dump(result["decisions"]), stamp, cid),
            )
            library.log(run, cid, "relinked", result["message"], now=stamp)
    library.changed.set()
    library.refresh_collection(cid)
    return {k: v for k, v in result.items() if k != "decisions"}


@router.get("/collections/{cid}/archive-scope", responses=returns(rs.ArchiveOptions))
def archive_options(request: Request, cid: str):
    from ..archive_scope import options

    return options(request.app.state.library, cid)


@router.post("/collections/{cid}/archive-scope")
def expand_archive(request: Request, cid: str, payload: rq.ArchiveExpansion):
    from ..archive_scope import expand

    return expand(request.app.state.library, cid, payload.raw())


@router.get("/collections/{cid}/media-review", responses=returns(rs.MediaReviewOverview))
def media_review_overview(request: Request, cid: str):
    """合并视频按章节预排候选与特别篇待核队列。"""
    from ..media import media_review

    return media_review.review_overview(request.app.state.library, cid)


@router.post(
    "/collections/{cid}/media-review/volumes",
    responses=returns(rs.VolumeConfirmResult),
)
def confirm_merged_volumes(request: Request, cid: str, payload: rq.VolumeConfirm):
    """批量确认合并视频的连续集号范围。"""
    from ..media import media_review

    return media_review.confirm_volumes(request.app.state.library, cid, payload.raw())


def _subtitle_only_openapi():
    extra = uploads.request_body(
        rq.SubtitleOnlyJson, "单份 ASS、SSA 或 SRT 字幕文件，不超过 36 MiB"
    )
    form = extra["requestBody"]["content"]["multipart/form-data"]["schema"]
    form["properties"].update(
        {
            "key": {"type": "string", "description": "目标集号，例如 S00E01、S01E05 或 movie"},
            "video_path": {"type": "string", "description": "媒体库已有视频路径（可选）"},
            "language": {
                "type": "string",
                "enum": ["zh-Hans", "zh-Hant", "zh"],
                "description": "字幕语言标签（可选）",
            },
            "replace": {"type": "boolean", "description": "是否覆盖已有同名字幕"},
        }
    )
    return extra


_SubtitleOnlyPayload = Annotated[
    uploads.Upload | rq.SubtitleOnlyJson,
    Depends(uploads.file_or_json(rq.SubtitleOnlyJson, SUBTITLE_UPLOAD_LIMIT)),
]


@router.get("/collections/{cid}/subtitle-timing", responses=returns(rs.SubtitleTiming))
def subtitle_timing_preview(
    request: Request,
    cid: str,
    key: str,
    file: str = "",
    offset: Annotated[float | None, Query(ge=-600, le=600)] = None,
):
    """核对已入库字幕和画面差多少，给出固定偏移和独立片尾的换算建议。不写文件。"""
    from ..media import subtitle_timing

    return subtitle_timing.inspect(
        request.app.state.library, cid, key, file=file or None, offset=offset
    )


@router.get(
    "/collections/{cid}/subtitle-timing/frame",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
def subtitle_timing_frame(request: Request, cid: str, key: str, at: float):
    """视频在某个时间的画面，用来对照字幕。"""
    from ..media import subtitle_timing

    image = subtitle_timing.frame(request.app.state.library, cid, key, at)
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/collections/{cid}/subtitle-timing")
def subtitle_timing_apply(request: Request, cid: str, payload: rq.SubtitleTimingApply):
    """确认预览过的平移或片尾换算。平移交给入库流程写回原来的位置，片尾新建一份字幕。"""
    from ..media import subtitle_timing

    body = payload.raw()
    action = subtitle_timing.apply_ending if body.get("ending") else subtitle_timing.apply_offset
    return action(request.app.state.library, cid, body)


@router.get("/collections/{cid}/audio-tracks", responses=returns(rs.AudioTracks))
def audio_track_languages(request: Request, cid: str, key: str):
    """这一集每条音轨的语言：文件标签、发布说明、Plex 识别到的值和用户的备注。只读。"""
    from ..media import audio_tracks

    return audio_tracks.inspect(request.app.state.library, cid, key)


@router.get(
    "/collections/{cid}/audio-tracks/clip",
    response_class=Response,
    responses={200: {"content": {"audio/wav": {}}}},
)
def audio_track_clip(
    request: Request, cid: str, key: str, index: int, at: Annotated[float, Query(ge=0)] = 0
):
    """一条音轨里的几秒，用来听是什么语言。"""
    from ..media import audio_tracks

    sound = audio_tracks.clip(request.app.state.library, cid, key, index, at)
    return Response(sound, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.post("/collections/{cid}/audio-tracks/note", responses=returns(rs.AudioTracks))
def audio_track_note(request: Request, cid: str, payload: rq.AudioNote):
    """记下听出来的语言和依据。只存备注，不改写视频和播放器设置。"""
    from ..media import audio_tracks

    return audio_tracks.annotate(request.app.state.library, cid, payload.raw())


@router.get("/collections/{cid}/subtitle-only", responses=returns(rs.SubtitleOnlyOverview))
def subtitle_only_overview(request: Request, cid: str):
    """只补字幕入口：列出作品在媒体库里已有的视频与全部集（含 S00 特别篇与未入片单的季）。"""
    from ..media import subtitle_only

    return subtitle_only.inspect_subtitle_only(request.app.state.library, cid)


@router.post("/collections/{cid}/subtitle-only/parts", responses=returns(rs.MoviePartsWritten))
def movie_part_subtitles(request: Request, cid: str, payload: rq.MoviePartSubtitles):
    """给分段电影的几段各写一份字幕；任一段有冲突时都不写。"""
    from ..media import movie_parts

    body = payload.raw()
    return movie_parts.apply(
        request.app.state.library, cid, body.get("choices"), replace=body.get("replace") is True
    )


@router.post("/collections/{cid}/subtitle-only/export", responses=returns(rs.SubtitleExported))
def subtitle_export(request: Request, cid: str, payload: rq.SubtitleExport):
    """把一条没标语言的内封中文轨另存为带语言标记的外挂字幕。"""
    from ..media import subtitle_only

    body = payload.raw()
    return subtitle_only.export_track(
        request.app.state.library, cid, str(body.get("key") or ""), str(body.get("candidate_id") or "")
    )


@router.post("/collections/{cid}/subtitle-only/repair", responses=returns(rs.SubtitleRepaired))
def subtitle_repair(request: Request, cid: str, payload: rq.SubtitleRepair):
    """原位修好一份播放器打不开的外挂字幕，原件先备份。"""
    from ..media import subtitle_only

    body = payload.raw()
    return subtitle_only.repair_sidecar(
        request.app.state.library, cid,
        video_path=str(body.get("video_path") or ""), name=str(body.get("name") or ""),
    )


@router.post(
    "/collections/{cid}/subtitle-only",
    openapi_extra=_subtitle_only_openapi(),
    responses=returns(rs.SubtitleOnlyResult),
)
async def subtitle_only_apply(
    request: Request,
    cid: str,
    payload: _SubtitleOnlyPayload,
):
    """只补单集或特别篇字幕：直接写入媒体库视频旁，不重新下载或改动视频。"""
    from ..media import subtitle_only

    library = request.app.state.library
    if isinstance(payload, uploads.Upload):
        form = await request.form()
        raw_replace = str(form.get("replace") or "").strip().lower()
        return subtitle_only.apply_subtitle_only(
            library,
            cid,
            key=str(form.get("key") or ""),
            video_path=str(form.get("video_path") or "") or None,
            upload=payload,
            chosen_language=str(form.get("language") or "") or None,
            replace=raw_replace in {"1", "true", "yes", "on"},
        )
    body = payload.raw()
    return subtitle_only.apply_subtitle_only(
        library,
        cid,
        key=body.get("key"),
        video_path=body.get("video_path") or None,
        draft_item_id=body.get("draft_item_id") or None,
        candidate_id=body.get("candidate_id") or None,
        chosen_language=body.get("language") or None,
        replace=bool(body.get("replace")),
    )


@router.get("/collections/{cid}/films", responses=returns(rs.OtherFilms))
def other_films(request: Request, cid: str):
    from ..film_share import options

    return options(request.app.state.library, cid)


@router.post("/collections/{cid}/films")
def share_film(request: Request, cid: str, payload: rq.FilmShare):
    from ..film_share import share

    return share(request.app.state.library, cid, payload.raw())


@router.get("/collections/{cid}/issues")
def issues(request: Request, cid: str):
    library = request.app.state.library
    return {"items": library.collection(cid)["report"].get("issues", [])}


@router.post("/collections/{cid}/compare-order")
def compare_order(request: Request, cid: str, payload: rq.CompareOrderRequest):
    """Dry run against a new provider/order; prior collection snapshots stay addressable."""
    body = payload.raw()
    library = request.app.state.library
    c = library.collection(cid)
    old = c["work"]
    provider = body.get("provider", old["provider"])
    sid = str(
        body.get(
            "source_id", old["source_id"] if provider == old["provider"] else ""
        )
    )
    order = body.get("order", "aired")
    if (
        provider not in ("tmdb", "tvdb")
        or not sid.isdecimal()
        or not metadata.order_supported(provider, old["kind"], order)
    ):
        raise HTTPException(422, "请先指定正确的目标库作品 ID 与集序")
    config = {**library.config(), "data_dir": library.folder}
    new_work = catalog.get_work(config, provider, old["kind"], sid)
    available = catalog.get_episodes(config, provider, old["kind"], sid, order)
    old_files = {
        r["key"]: r.get("destination")
        for r in c["report"].get("rows", [])
        if r.get("published")
    }
    same_work = (provider, sid) == (old["provider"], str(old["source_id"]))
    changes = []
    for t in c["targets"]:
        real_id = (
            t.get("provider_episode_id")
            if same_work
            else (t.get("external_ids") or {}).get(provider)
        )
        exact = [
            e
            for e in available
            if real_id and str(e.get("provider_episode_id")) == str(real_id)
        ]
        guesses = [
            e
            for e in available
            if t.get("date")
            and e.get("date") == t["date"]
            and e.get("title") == t["title"]
        ]
        confirmed = len(exact) == 1
        matched = (
            exact[0] if confirmed else guesses[0] if len(guesses) == 1 else None
        )
        changes.append(
            {
                "from": t["key"],
                "to": matched["key"] if matched else None,
                "evidence": "相同剧集条目标识"
                if confirmed
                else "标题与日期相符，需确认"
                if matched
                else "尚无可靠对应",
                "confirmed": confirmed,
                "existing_path": old_files.get(t["key"]),
            }
        )
    return {
        "work": new_work,
        "order": order,
        "changes": changes,
        "verified_keys": [r["to"] for r in changes if r["confirmed"]],
    }


@router.get("/collections/{cid}/conflicts", responses=returns(rs.ConflictList))
def conflicts(request: Request, cid: str, key: str | None = None):
    """目标冲突的集；给了 key 时只看这一集，也读出新下载的文件的画面和字幕。"""
    from ..media.conflicts import compare

    library = request.app.state.library
    c = library.collection(cid)
    return {"items": compare(library.folder, library._config_for(c), c, key)}


@router.get("/collections/{cid}/duplicates", responses=returns(rs.DuplicateAudit))
def duplicates(request: Request, cid: str):
    """跨命名只读查重清单：区分硬链接、重复副本和多版本，不修改或删除任何文件。"""
    from ..media.duplicates import inspect_collection

    library = request.app.state.library
    return inspect_collection(library, cid)


@router.get("/collections/{cid}/edition-compare", responses=returns(rs.EditionCompareReport))
def edition_compare_get(
    request: Request,
    cid: str,
    transfer_id: str | None = None,
    episode_offset: int | None = None,
):
    """H48：分开展示文件名标注、容器实际轨道、历史来源与发行清单大小核对（严格只读）。"""
    from ..media.edition_compare import compare_collection

    return compare_collection(
        request.app.state.library,
        cid,
        transfer_id=transfer_id,
        episode_offset=episode_offset,
    )


@router.post("/collections/{cid}/edition-compare", responses=returns(rs.EditionCompareReport))
def edition_compare_post(
    request: Request,
    cid: str,
    payload: Annotated[rq.EditionCompareRequest, Body(default_factory=rq.EditionCompareRequest)],
):
    """H48：按提供的发行清单与跨季偏移核对库内视频与字幕大小（仅提示，绝不自动覆盖或删除）。"""
    from ..media.edition_compare import compare_collection

    body = payload.raw()
    raw_offset = body.get("episode_offset")
    if raw_offset is not None and (isinstance(raw_offset, bool) or not isinstance(raw_offset, int)):
        raise HTTPException(422, "集号偏移量必须为整数")
    return compare_collection(
        request.app.state.library,
        cid,
        manifest=body.get("manifest"),
        transfer_id=body.get("transfer_id") or None,
        episode_offset=raw_offset,
        release_title=body.get("release_title") or None,
    )


@router.post("/collections/{cid}/media-check", responses=returns(rs.MediaCheckReport))
def media_check(
    request: Request,
    cid: str,
    payload: Annotated[rq.MediaCheckRequest, Body(default_factory=rq.MediaCheckRequest)],
):
    """媒体健康检查：默认轻量（容器、元数据、字幕时间轴），异常或指定文件才升级抽样解码。"""
    from ..media.health import VALID_LEVELS, check_collection
    from ..plex_import import recorded_durations

    body = payload.raw()
    level = body.get("level") or "light"
    if not isinstance(level, str) or level not in VALID_LEVELS:
        raise HTTPException(422, "检查强度仅支持 light 或 sampled")
    raw_keys = body.get("keys")
    if raw_keys is not None:
        if not isinstance(raw_keys, list) or not all(
            isinstance(k, str) and k.strip() for k in raw_keys
        ):
            raise HTTPException(422, "集号列表格式无效")
        keys = [k.strip() for k in raw_keys]
    else:
        keys = None
    library = request.app.state.library
    c = library.collection(cid)
    return check_collection(
        library.folder,
        library._config_for(c),
        c,
        level=level,
        keys=keys,
        plex=recorded_durations(library, c),
    )


@router.post("/issues/{issue_id}/resolve")
def resolve(request: Request, issue_id: str, payload: rq.IssueDecision):
    body = payload.raw()
    library = request.app.state.library
    cid = issue_id.split(".", 1)[0]
    return library.decide(cid, body.get("action"), body)


@router.post("/collections/{cid}/retry")
def retry(request: Request, cid: str):
    library = request.app.state.library
    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c["state"] != "active":
            raise inactive("请先恢复片单，再重新检查")
        library.downloads.login.clear()
        library.staging.retry(cid)
        library.wake(cid, audit=("retry", "已安排重新检查下载、字幕和入库进度"))
        library.invalidate_reviews(cid)  # 已完成的任务可能隔半小时才复核，这里要求马上核对。
    return {"accepted": True}


@router.post("/collections/{cid}/cancel")
def cancel(request: Request, cid: str):
    library = request.app.state.library
    library.stop_collection(cid)
    return library.collection(cid)


@router.post(
    "/collections/{cid}/plans",
    responses={
        **returns(rs.EntryPlan),
        202: {"model": rs.PlanTask, "description": "片库正在整理，预览已排队"},
    },
)
def preview(request: Request, cid: str, fields: Fields = None):
    """生成入库预览。整理繁忙时返回 202 和任务号，用下面的接口查询；同一张片单不会重复排队。"""
    timing = Timing(request)
    library = request.app.state.library
    library.collection(cid)
    job = library.plan_jobs.submit(cid)
    timing.mark("wait")
    if job.error is not None:
        raise job.error
    if job.finished.is_set():
        return timing.json(project(job.plan, fields))
    body = library.plan_jobs.describe(job)
    response = timing.json(body, 202)
    if body.get("retry_after"):
        response.headers["Retry-After"] = str(body["retry_after"])
    return response


@router.get("/collections/{cid}/plans/{task}", responses=returns(rs.PlanTask))
def preview_task(request: Request, cid: str, task: str):
    """排队中的入库预览走到哪一步；完成后带着预览内容。"""
    jobs = request.app.state.library.plan_jobs
    return JSONResponse(jobs.describe(jobs.find(cid, task)))


@router.post("/plans/{pid}/apply", responses=returns(rs.PlanApplied))
def apply(request: Request, pid: str, payload: rq.PlanApply):
    """确认入库。整理繁忙时按这一版计划排队，``queued`` 给出任务号，用预览任务的接口查询。"""
    library = request.app.state.library
    return library.apply(pid, payload.raw().get("plan_version"))


@router.post(
    "/collections/{cid}/subtitle-inputs",
    openapi_extra=uploads.request_body(
        rq.SubtitleInputJson, "单份 ASS、SSA 或 SRT 字幕文件，不超过 36 MiB"
    ),
)
def subtitles(
    request: Request,
    cid: str,
    payload: Annotated[
        uploads.Upload | rq.SubtitleInputJson,
        Depends(uploads.file_or_json(rq.SubtitleInputJson, SUBTITLE_UPLOAD_LIMIT)),
    ],
):
    """上传单份字幕（multipart 的 file 字段），或 JSON 形式的重新授权、论坛搜索。"""
    library = request.app.state.library
    c = library.collection(cid)
    if c["cancelled"] or c["state"] != "active":
        raise inactive()
    if isinstance(payload, uploads.Upload):
        result = _import_uploaded_subtitle(library, c, payload)
    else:
        result = _subtitle_json(library, c, payload.raw())
    library.wake(cid)
    return result


def _reject_packs(filename):
    if isinstance(filename, str) and Path(filename).suffix.lower() in _ARCHIVES:
        raise HTTPException(409, "字幕包已改为整季预览，请刷新页面后选择字幕包并确认匹配")


def _import_uploaded_subtitle(library, c, upload):
    _reject_packs(upload.filename)
    if not upload.filename:
        raise HTTPException(422, "字幕文件名无效")
    if upload.too_large:
        raise HTTPException(413, "单次上传上限为 36 MiB")
    return media.import_subtitles(library.folder, c, upload.filename, upload.data)


def _subtitle_json(library, c, body):
    if body.get("forum_season") or body.get("url") or body.get("attachment_url"):
        raise HTTPException(409, "字幕包已改为整季预览，请刷新页面后选择字幕包并确认匹配")
    _reject_packs(body.get("filename"))
    if body.get("renew_candidate_id"):
        return media.renew_subtitle(library.folder, c, body["renew_candidate_id"])
    if body.get("search_forum"):
        raw_page = body.get("page", 1)
        if isinstance(raw_page, bool):
            raise HTTPException(422, "页码格式无效")
        try:
            page = max(1, int(raw_page))
        except (TypeError, ValueError):
            raise HTTPException(422, "页码格式无效") from None
        with media.network.online_routes(library.config()):
            return media.search_forum(library.folder, c, page)
    # 已弃用：base64 放在 JSON 里的上传，只为已经打开的旧页面保留。
    content = body.get("content_base64", "")
    filename = body.get("filename", "")
    if not isinstance(filename, str) or not filename:
        raise HTTPException(422, "字幕文件名无效")
    if not isinstance(content, str) or len(content) > 48 * 1024 * 1024:
        raise HTTPException(413, "单次上传上限为 36 MiB")
    try:
        raw = base64.b64decode(content, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(422, "字幕内容编码无效") from exc
    return media.import_subtitles(library.folder, c, filename, raw)
