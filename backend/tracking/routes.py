"""REST endpoints for anime RSS tracking, Mikan search, live preview, and demo controls."""

import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .. import selection
from ..catalog import spotlight
from ..catalog.common import CatalogError
from ..media.ledger import library_versions
from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns
from ..transfers.torrents import TransferError
from . import feeds, rules, season_end, service

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/tracking/dashboard", responses=returns(rs.TrackingDashboard))
def tracking_dashboard(request: Request):
    library = request.app.state.library
    root = request.app.state.data_dir
    config = {**request.app.state.config(), "data_dir": root}

    # 订阅卡片和首页「今日更新」一样，用所订那一季的片名、评分和海报；查不到就用作品的。
    def faces(wanted):
        try:
            return spotlight.season_faces(root, config, wanted, library=library)
        except (CatalogError, sqlite3.Error, KeyError, TypeError, ValueError):
            log.warning("订阅卡片读取当季条目失败", exc_info=True)
            return {}

    return JSONResponse(service.dashboard(library, config, faces=faces))


@router.get("/tracking/season-end", responses=returns(rs.SeasonEndOverview))
def tracking_season_end(request: Request):
    """设置页用：季度完结处理开没开，每部追番什么时候处理。"""
    return season_end.overview(request.app.state.library)


@router.get("/tracking/badges", responses=returns(rs.NavBadges))
def tracking_badges(request: Request):
    return service.nav_badges(request.app.state.library)


@router.get("/tracking/mikan/search")
def mikan_search(request: Request, q: str = Query("", max_length=200)):
    library = request.app.state.library
    config = library.config()
    return {"items": feeds.search_mikan(q, config, mode=config.get("mode", "live"))}


@router.get("/tracking/mikan/{bangumi_id}/subgroups")
def mikan_subgroups(request: Request, bangumi_id: str):
    library = request.app.state.library
    config = library.config()
    return {
        "items": feeds.mikan_subgroups(
            bangumi_id, config, mode=config.get("mode", "live")
        )
    }


@router.get("/tracking/mikan/{bangumi_id}/subgroups/{subgroup_id}")
def mikan_subgroup_releases(request: Request, bangumi_id: str, subgroup_id: str):
    library = request.app.state.library
    config = library.config()
    return feeds.mikan_subgroup_releases(
        bangumi_id, subgroup_id, config, mode=config.get("mode", "live")
    )


@router.post("/subscriptions/preview")
def subscription_preview(request: Request, payload: rq.SubscriptionPreviewRequest):
    body = payload.raw()
    library = request.app.state.library
    config = library.config()
    mode = config.get("mode", "live")
    # 给了 feeds（主订阅源加备用字幕组）就一起预览；只给 feed 时只看这一个源。
    feed_specs = body.get("feeds")
    if not (isinstance(feed_specs, list) and feed_specs):
        feed_specs = [body.get("feed")] if isinstance(body.get("feed"), dict) else []
    if not feed_specs:
        raise HTTPException(422, "预览需要提供至少一个订阅源")

    cid = body.get("collection_id")
    installed = {}
    in_flight = {}
    existing_feeds = []
    sub_id = None
    if cid:
        collection = library.collection(str(cid))
        if len({t.get("season") for t in collection["targets"]}) > 1:
            raise HTTPException(422, "RSS 追番请单独选择一季")
        existing_sub = service.get_subscription(
            library, str(cid), include_items=False, include_secrets=True
        )
        sub_id = existing_sub["id"] if existing_sub else None
        if existing_sub:
            existing_feeds = list(existing_sub["feeds"])
        installed = library_versions(library.folder, str(cid))
    elif body.get("work_ref") or body.get("work"):
        resolved = selection.resolve(library, body)
        collection = {
            "id": "",
            "work": resolved["work"],
            "order": resolved["order"],
            "targets": resolved["targets"],
            "target_mode": "dynamic",
        }
    else:
        raise HTTPException(422, "预览需要提供 collection_id 或作品选季参数")

    # Normalize & validate feed spec without mutating any state (preserving stored secret if masked).
    merged_feeds = service._merge_preserved_feed_secrets(feed_specs, existing_feeds)
    validated_feeds = service._normalize_feeds(merged_feeds, config, mode=mode)
    validated_rules = service._normalize_rules(body.get("rules"))
    service.require_target_season(validated_rules, collection["targets"])
    if cid:
        # 按草稿里的主字幕组判断哪些已下的集会被换掉（例如刚换了主字幕组还没保存）。
        drafted = {"feeds": validated_feeds, "rules": validated_rules}
        installed = service.marked_versions(library, sub_id, installed, **drafted)
        in_flight = service.collect_in_flight(library, sub_id, str(cid), **drafted)
    draft = {
        "rules": validated_rules,
        "episode_offset": service._int_field(body, "episode_offset", 0, -200, 2000),
        "start_episode": service._int_field(body, "start_episode", 1, 1, 2000),
        "skip_specials": bool(body.get("skip_specials", True)),
        "allow_v2_replace": bool(body.get("allow_v2_replace", False)),
    }
    return rules.preview_feeds(
        validated_feeds,
        draft,
        collection,
        config,
        installed_versions=installed,
        in_flight=in_flight,
        mode=mode,
        data_dir=library.folder,
    )


@router.post("/subscriptions")
def create_subscription(request: Request, payload: rq.SubscriptionUpsert):
    return service.upsert_subscription(request.app.state.library, payload.raw())


@router.get(
    "/collections/{cid}/subscription", responses=returns(rs.CollectionSubscription)
)
def get_collection_subscription(request: Request, cid: str):
    library = request.app.state.library
    collection = library.collection(cid)
    sub = service.get_subscription(library, cid, include_items=True)
    return {
        "collection_id": cid,
        "subscription": sub,
        "suggested_offset": service.suggest_episode_offset(collection.get("targets") or []),
    }


@router.put("/collections/{cid}/subscription")
def update_collection_subscription(
    request: Request, cid: str, payload: rq.SubscriptionUpsert
):
    return service.upsert_subscription(
        request.app.state.library, payload.raw(), collection_id=cid
    )


@router.delete("/collections/{cid}/subscription")
def remove_collection_subscription(request: Request, cid: str):
    return service.delete_subscription(request.app.state.library, cid)


@router.post("/collections/{cid}/subscription/poll")
def poll_one_subscription(request: Request, cid: str):
    poller = request.app.state.rss_poller
    return poller.poll_now(cid)


@router.post("/tracking/poll-all")
def poll_all_subscriptions(request: Request):
    poller = request.app.state.rss_poller
    return poller.poll_now(None)


@router.post("/demo/tracking/advance")
def demo_tracking_advance(request: Request, payload: rq.DemoTrackingAdvance):
    body = payload.raw()
    library = request.app.state.library
    if library.config().get("mode") != "demo":
        raise HTTPException(404, "仅演示模式可用")
    action = str(body.get("action") or "next_episode").strip()
    cid = body.get("collection_id")
    result: dict = {"action": action}

    if action == "reset_clock":
        if hasattr(library.clock, "reset"):
            library.clock.reset()
        elif hasattr(library.clock, "advance"):
            pass
        result["now"] = library.clock.now()
        result["utcnow"] = library.clock.utcnow()
        return result

    if action == "advance_clock":
        seconds = float(body.get("seconds") or 0) + float(body.get("days") or 0) * 86400.0
        if not hasattr(library.clock, "advance"):
            raise HTTPException(409, "当前时钟不支持时间推演")
        library.clock.advance(seconds)
        result["now"] = library.clock.now()
        result["utcnow"] = library.clock.utcnow()
        if cid:
            sub = service.get_subscription(library, str(cid), include_items=False)
            if sub:
                result["completion"] = service.evaluate_completion(
                    library, sub, library.collection(str(cid))
                )
        return result

    if not cid:
        raise HTTPException(422, "需要指定 collection_id")
    collection = library.collection(str(cid))
    sub = service.get_subscription(library, str(cid), include_items=False)
    group = str(body.get("group") or "").strip()
    if not group and sub and sub.get("feeds"):
        group = str(sub["feeds"][0].get("subgroup_name") or "").strip()
    group = group or "喵萌奶茶屋"

    try:
        entries = feeds.mutate_demo_feed(
            library.folder,
            collection,
            action=action,
            group=group,
            episode=body.get("episode"),
            fin=bool(body.get("fin", False)),
            custom_entries=body.get("entries"),
        )
    except TransferError as exc:
        raise HTTPException(exc.status, exc.message) from None

    result["entries_count"] = len(entries)
    if body.get("poll", True) and sub:
        result["poll"] = request.app.state.rss_poller.poll_now(str(cid))
    if body.get("run_worker"):
        library._work_once()
        result["collection"] = library.collection(str(cid))
    return result
