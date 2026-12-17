import logging
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import Path as FastAPIPath
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..clock import local_today
from ..schemas import responses as rs
from ..schemas import uploads
from ..schemas.base import returns
from ..schemas.errors import SettingsError
from . import artwork, discovery, matching, posters, spotlight, work_library
from .common import CatalogError
from .metadata import get_episodes, get_work, search_page

router = APIRouter()
log = logging.getLogger(__name__)


def _state(request):
    root = request.app.state.data_dir
    config = {**request.app.state.config(), "data_dir": root}
    return root, config


def _with_posters(root, config, page):
    """A poster wall page with its posters in the preferred language (see ``posters``)."""
    try:
        pending = posters.apply_cards(
            root, config, [*page.get("items", []), *page.get("preview_items", [])]
        )
    except (CatalogError, sqlite3.Error, KeyError, TypeError, ValueError):
        # The posters it had are still good ones.
        log.warning("海报墙换海报语言失败", exc_info=True)
        pending = False
    return {**page, "posters_pending": pending}


def _call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except CatalogError as exc:
        if exc.field:
            raise SettingsError(str(exc), exc.field, status_code=exc.status) from None
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    except (KeyError, TypeError):
        raise HTTPException(status_code=502, detail="上游元数据格式有误") from None


@router.get("/works")
def works(
    request: Request,
    q: str = "",
    provider: str = "tmdb",
    kind: str | None = None,
    year: int | None = None,
    page: int = Query(1, ge=1, le=500),
):
    root, config = _state(request)
    result = _call(search_page, config, provider, q, kind or None, year, page)
    items = result.get("items") or []
    if not items:
        return result
    lib_obj = getattr(request.app.state, "library", None)
    try:
        states = work_library.works_library_states(
            root,
            config,
            items,
            activity=getattr(lib_obj, "record_activity", None),
            library=lib_obj,
        )
    except Exception:
        # 片源角标只是附加信息，读取本地片库出错时仍照常返回搜索结果。
        log.exception("搜索结果片源状态读取失败")
        return result
    # search_page 的结果可能来自缓存，复制后再附加，避免把片库状态写进缓存。
    return {
        **result,
        "items": [
            {**item, "library_state": state} for item, state in zip(items, states)
        ],
    }


@router.get("/works/{provider}/{kind}/{source_id}/episodes")
def episodes(
    request: Request,
    provider: str,
    kind: str,
    source_id: str,
    order: str = "aired",
    subject_id: int | None = Query(None, ge=1, le=999_999_999_999),
):
    root, config = _state(request)
    work = _call(get_work, config, provider, kind, source_id)
    items = _call(get_episodes, config, provider, kind, source_id, order)
    mapped, mapping_notice = [], ""
    suggestion = None
    subject_library = None
    linked_subjects = []
    lib_obj = getattr(request.app.state, "library", None)
    activity_fn = getattr(lib_obj, "record_activity", None)
    card = None
    if subject_id:
        try:
            card = discovery.subject(root, config, subject_id)
        except CatalogError:
            card = None
    if subject_id and kind == "tv":
        try:
            mapped = matching.season_mapping(
                root, config, subject_id, provider, kind, source_id, order
            )
        except CatalogError:
            mapping_notice = "暂时无法核实该番的独立播出季，可选择元数据来源的完整季。"
        if not mapped:
            suggestion = matching.suggest_download_season(
                card or {}, items, local_today(getattr(lib_obj, "clock", None))
            )
    if subject_id and card is not None:
        try:
            subject_library = discovery.subject_library_state(
                root,
                config,
                subject_id,
                activity=activity_fn,
                library=lib_obj,
                card=card,
            )
        except CatalogError:
            subject_library = None
    elif not subject_id:
        linked_subjects = discovery.linked_subjects_for_work(
            root,
            config,
            provider,
            kind,
            source_id,
            order,
            items=items,
            activity=activity_fn,
            library=lib_obj,
        )
    return {
        "work": work,
        "orders": work["orders"],
        "items": items,
        "mapped_season_keys": mapped,
        "suggested_season": suggestion,
        "mapping_notice": mapping_notice,
        "subject_library": subject_library,
        "linked_subjects": linked_subjects,
    }


class ArtworkChoice(BaseModel):
    logo_mode: Literal["auto", "image", "text", "inherit"] | None = Field(
        None, description="inherit 只用于某一季：这一季的 Logo 改回跟着整部作品"
    )
    logo_url: str | None = Field(None, max_length=2000)
    backdrop_url: str | None = Field(None, max_length=2000)


class ArtworkUpload(BaseModel):
    """已弃用：旧页面把图片 base64 编码后放进 JSON。请用 multipart/form-data 上传。"""

    content_base64: str = Field(..., max_length=artwork.UPLOAD_LIMIT * 4 // 3 + 8)


Season = Annotated[
    int | None,
    Query(ge=0, le=999, description="只说剧集的这一季（0 是特别篇）；不给就是整部作品"),
]


@router.get("/works/{provider}/{kind}/{source_id}/artwork")
def work_artwork(
    request: Request,
    provider: str,
    kind: str,
    source_id: str,
    detail: bool = False,
    season: Season = None,
):
    """作品的标题 Logo 和横幅。带 season 时是那一季的：多一张这一季自己的海报（poster，
    元数据源没有时为 null），Logo 和横幅在为这一季单独选过时用选的，否则跟着整部作品。"""
    root, config = _state(request)
    return _call(
        artwork.resolve, root, config, provider, kind, source_id, detail=detail, season=season
    )


@router.put("/works/{provider}/{kind}/{source_id}/artwork")
def choose_artwork(
    request: Request,
    provider: str,
    kind: str,
    source_id: str,
    body: ArtworkChoice,
    season: Season = None,
):
    """手动选标题 Logo 和横幅。带 season 时只改这一季的，整部作品和其他季不变。"""
    root, config = _state(request)
    return _call(
        artwork.choose,
        root,
        config,
        provider,
        kind,
        source_id,
        logo_mode=body.logo_mode,
        logo_url=body.logo_url,
        backdrop_url=body.backdrop_url,
        season=season,
    )


class StoredArtwork(BaseModel):
    url: str = Field(description="图片的地址，用作 logo_url 或 backdrop_url")


@router.post(
    "/artwork/custom",
    responses=returns(StoredArtwork),
    openapi_extra=uploads.request_body(ArtworkUpload, "PNG、WebP 或 JPEG 图片，不超过 4 MiB"),
)
def upload_artwork(
    request: Request,
    payload: Annotated[
        uploads.Upload | ArtworkUpload,
        Depends(uploads.file_or_json(ArtworkUpload, artwork.UPLOAD_LIMIT)),
    ],
):
    """上传自定义标题 Logo 或横幅图（multipart 的 file 字段）。"""
    root, _ = _state(request)
    if isinstance(payload, uploads.Upload):
        return _call(artwork.save_upload, root, payload.data)
    return _call(artwork.save_upload, root, payload.content_base64)


@router.get("/artwork/custom/{name}")
def custom_artwork(request: Request, name: str):
    root, _ = _state(request)
    path, media = _call(artwork.upload_path, root, name)
    return FileResponse(
        path,
        media_type=media,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/spotlight", responses=returns(rs.Spotlight))
def home_spotlight(request: Request):
    root, config = _state(request)
    library = getattr(request.app.state, "library", None)
    page = _call(
        spotlight.build,
        root,
        config,
        library=library,
        activity=getattr(library, "record_activity", None),
    )
    try:
        return posters.apply_spotlight(root, config, page)
    except (CatalogError, sqlite3.Error, KeyError, TypeError, ValueError):
        log.warning("首页换海报语言失败", exc_info=True)
        return page


@router.get("/discovery", responses=returns(rs.WallPage))
def catalog(
    request: Request,
    year: int | None = Query(None, ge=1850, le=2200),
    months: str | None = None,
    types: str = "TV",
    region: str = "JP",
    score_min: float | None = Query(None, ge=0, le=10),
    score_max: float | None = Query(None, ge=0, le=10),
    votes_min: int = Query(0, ge=0),
    sort: str = "date_desc",
    limit: int = Query(24, ge=1, le=100),
    cursor: str | None = None,
    page: int = Query(1, ge=1),
    refresh: bool = False,
    downloaded: str = "all",
    source_tier: str = "all",
    bangumi: str = "all",
):
    root, config = _state(request)
    today = local_today(getattr(getattr(request.app.state, "library", None), "clock", None))
    if months is None and year is None:
        start = ((today.month - 1) // 3) * 3 + 1
        months = ",".join(str(m) for m in range(start, start + 3))
    found = _call(
        discovery.listed,
        root,
        config,
        year=year or today.year,
        months=months or "",
        types=types,
        region=region,
        score_min=score_min,
        score_max=score_max,
        votes_min=votes_min,
        sort=sort,
        limit=limit,
        cursor=cursor,
        page=page,
        force=refresh,
        downloaded=downloaded,
        source_tier=source_tier,
        bangumi=bangumi,
        activity=getattr(getattr(request.app.state, "library", None), "record_activity", None),
        library=getattr(request.app.state, "library", None),
    )
    return _with_posters(root, config, found)


@router.get("/discovery/airing", responses=returns(rs.AiringPage))
def airing(
    request: Request,
    types: str = "TV",
    region: str = "JP",
    score_min: float | None = Query(None, ge=0, le=10),
    score_max: float | None = Query(None, ge=0, le=10),
    votes_min: int = Query(0, ge=0),
    sort: str = "date_desc",
    limit: int = Query(24, ge=1, le=100),
    page: int = Query(1, ge=1),
    weekday: int | None = Query(None, ge=1, le=7),
    refresh: bool = False,
    downloaded: str = "all",
    source_tier: str = "all",
    bangumi: str = "all",
):
    root, config = _state(request)
    found = _call(
        discovery.airing,
        root,
        config,
        types=types,
        region=region,
        score_min=score_min,
        score_max=score_max,
        votes_min=votes_min,
        sort=sort,
        limit=limit,
        page=page,
        weekday=weekday,
        downloaded=downloaded,
        source_tier=source_tier,
        bangumi=bangumi,
        force=refresh,
        activity=getattr(getattr(request.app.state, "library", None), "record_activity", None),
        library=getattr(request.app.state, "library", None),
    )
    return _with_posters(root, config, found)


@router.get("/discovery/{subject_id}")
def detail(request: Request, subject_id: int = FastAPIPath(..., ge=1, le=999_999_999_999)):
    root, config = _state(request)
    card = _call(discovery.subject, root, config, subject_id)
    library_state = _call(
        discovery.subject_library_state,
        root,
        config,
        subject_id,
        activity=getattr(
            getattr(request.app.state, "library", None), "record_activity", None
        ),
        library=getattr(request.app.state, "library", None),
        card=card,
    )
    return {**card, "library_state": library_state}


class SourceTierOverride(BaseModel):
    tier: Literal["auto", "bd", "web"]


@router.put("/discovery/{subject_id}/source-tier")
def set_source_tier(
    request: Request,
    body: SourceTierOverride,
    subject_id: int = FastAPIPath(..., ge=1, le=999_999_999_999),
):
    root, config = _state(request)
    return _call(
        discovery.set_source_override,
        root,
        config,
        subject_id,
        body.tier,
        activity=getattr(
            getattr(request.app.state, "library", None), "record_activity", None
        ),
        library=getattr(request.app.state, "library", None),
    )


@router.get("/discovery/{subject_id}/matches")
def matches(
    request: Request,
    subject_id: int = FastAPIPath(..., ge=1, le=999_999_999_999),
    provider: str = "tmdb",
    order: str = "aired",
    q: str | None = None,
    kind: str | None = None,
    source_id: str | None = None,
):
    return _call(
        matching.choices,
        *_state(request),
        subject_id,
        provider,
        order,
        q,
        kind,
        source_id,
    )


class MatchDecision(BaseModel):
    provider: Literal["tmdb", "tvdb"]
    kind: Literal["tv", "movie"]
    source_id: str
    order: Literal["aired", "dvd"] = "aired"
    keys: list[str] = Field(default_factory=list)
    action: Literal["confirm", "reject"]


@router.put("/discovery/{subject_id}/matches")
def decision(
    request: Request,
    body: MatchDecision,
    subject_id: int = FastAPIPath(..., ge=1, le=999_999_999_999),
):
    return _call(
        matching.decide,
        *_state(request),
        subject_id,
        body.provider,
        body.kind,
        body.source_id,
        body.order,
        body.keys,
        body.action,
    )
