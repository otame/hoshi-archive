"""Subscription lifecycle, split-cour offset suggestion, dynamic target adoption, and dashboard."""

import json
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import date

from fastapi import HTTPException

from .. import catalog, listing, selection, uncounted
from ..catalog.common import namespace
from ..clock import local_time
from ..media.ledger import active_versions, library_versions, tier_rank
from ..release_groups import group_members, preferred_name
from ..settings import (
    feed_url_has_secret,
    library_root_for,
    mask_feed_url,
    validate_safe_regex,
)
from ..settings_ui import settings_path
from ..storage import compute_owner_key, dump, needs_preview
from ..transfers import service as transfer_service
from ..transfers.torrents import TransferError
from .feeds import (
    FEED_TYPES,
    KEYWORD_FEEDS,
    build_mikan_rss_url,
    validate_custom_rss_url,
    validate_mikan_url,
)
from .rules import STUCK_SECONDS, SUBMIT_VERDICTS_SQL, feed_key

SUBTITLE_ASSUMPTIONS = frozenset({"hardsub_zh_hans", "hardsub_zh_hant", "detect"})
RESOLUTIONS = frozenset({"", "2160p", "1080p", "720p"})
WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
GRACE_PERIOD_SECONDS = 7 * 86400
_TERMINAL_TRANSFER_STATES = frozenset({"retired", "rejected", "blocked", "conflict"})
_TRANSIENT_ISSUE_CODES = frozenset({"SUBTITLE_RATE_LIMIT"})


def suggest_episode_offset(targets: list[dict]) -> int:
    """For single-season split-cour selections starting after E01, suggest min_ep - 1."""
    regular = [
        t
        for t in (targets or [])
        if isinstance(t, dict)
        and t.get("season") not in (None, 0)
        and t.get("episode") is not None
    ]
    seasons = {int(t["season"]) for t in regular}
    if len(seasons) != 1 or not regular:
        return 0
    min_ep = min(int(t["episode"]) for t in regular)
    return min_ep - 1 if min_ep > 1 else 0


def _infer_air_weekday(targets: list[dict]) -> int | None:
    for item in targets or []:
        raw = str(item.get("date") or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                return date.fromisoformat(raw).weekday()
            except ValueError:
                continue
    return None


def _match_existing_feed(incoming: dict, idx: int, existing_feeds: list[dict]) -> dict | None:
    ftype = str(incoming.get("type") or "").strip().lower()
    in_url = str(incoming.get("url") or "").strip()
    if in_url:
        for old in existing_feeds:
            old_url = str(old.get("url") or "").strip()
            if old_url and (old_url == in_url or mask_feed_url(old_url) == in_url):
                return old
    if ftype == "mikan":
        bid = str(incoming.get("bangumi_id") or "").strip()
        sid = str(incoming.get("subgroup_id") or "").strip()
        if bid:
            for old in existing_feeds:
                if (
                    old.get("type") == "mikan"
                    and str(old.get("bangumi_id") or "").strip() == bid
                    and str(old.get("subgroup_id") or "").strip() == sid
                ):
                    return old
    if 0 <= idx < len(existing_feeds) and existing_feeds[idx].get("type") == ftype:
        return existing_feeds[idx]
    return None


def _merge_preserved_feed_secrets(raw_feeds, existing_feeds: list[dict]):
    """Preserve stored unmasked feed URLs when incoming edits send empty or masked placeholders."""
    if not isinstance(raw_feeds, list) or not existing_feeds:
        return raw_feeds
    merged = []
    for idx, item in enumerate(raw_feeds):
        if not isinstance(item, dict):
            merged.append(item)
            continue
        copy = dict(item)
        ftype = str(copy.get("type") or "").strip().lower()
        if ftype in ("mikan", "custom_rss"):
            old = _match_existing_feed(copy, idx, existing_feeds)
            old_url = str((old or {}).get("url") or "").strip()
            in_url = str(copy.get("url") or "").strip()
            if old_url and (
                not in_url
                or in_url == mask_feed_url(old_url)
                or "***" in in_url
            ):
                copy["url"] = old_url
        merged.append(copy)
    return merged


def _normalize_feeds(raw_feeds, config: dict, *, mode: str) -> list[dict]:
    if not isinstance(raw_feeds, list) or not raw_feeds:
        raise HTTPException(422, "请至少配置一个订阅来源（Mikan / AniBT / AnimeGarden / 自定义 RSS）")
    if len(raw_feeds) > 8:
        raise HTTPException(422, "单部番剧最多配置 8 个订阅源")
    normalized = []
    for raw in raw_feeds:
        if not isinstance(raw, dict):
            raise HTTPException(422, "订阅源格式无效")
        ftype = str(raw.get("type") or "").strip().lower()
        if ftype not in FEED_TYPES:
            raise HTTPException(422, f"不支持的订阅源类型：{ftype}")
        entry: dict = {
            "type": ftype,
            "etag": str(raw.get("etag") or ""),
            "last_modified": str(raw.get("last_modified") or ""),
        }
        if ftype == "mikan":
            bid = str(raw.get("bangumi_id") or "").strip()
            sid = str(raw.get("subgroup_id") or "").strip()
            url = str(raw.get("url") or "").strip()
            if not url and bid:
                try:
                    url = build_mikan_rss_url(bid, sid, config)
                except TransferError as exc:
                    raise HTTPException(exc.status, exc.message) from None
            try:
                url = validate_mikan_url(url, config)
            except TransferError as exc:
                raise HTTPException(exc.status, exc.message) from None
            entry.update(
                url=url,
                bangumi_id=bid,
                subgroup_id=sid,
                subgroup_name=str(raw.get("subgroup_name") or "").strip()[:120],
            )
        elif ftype in KEYWORD_FEEDS:
            keyword = str(raw.get("keyword") or "").strip()
            if not keyword or len(keyword) > 200:
                raise HTTPException(422, "关键词订阅需要 1–200 字符的搜索词")
            entry["keyword"] = keyword
        else:
            url = str(raw.get("url") or "").strip()
            resolver = (
                (lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port))])
                if mode == "demo"
                else None
            )
            try:
                url = validate_custom_rss_url(url, resolver=resolver)
            except TransferError as exc:
                raise HTTPException(exc.status, exc.message) from None
            entry["url"] = url
        backup = raw.get("backup", False)
        if not isinstance(backup, bool):
            raise HTTPException(422, "backup 需要布尔值")
        if backup:
            entry["backup"] = True
        normalized.append(entry)
    normalized = _dedupe_feeds(normalized)
    if all(f.get("backup") for f in normalized):
        raise HTTPException(422, "请选一个主字幕组：备用字幕组只在主字幕组还没更新时补位")
    return normalized


def _feed_identity(feed: dict) -> tuple:
    return (feed["type"], feed.get("url") or "", feed.get("keyword") or "")


def _dedupe_feeds(feeds: list[dict]) -> list[dict]:
    """同一个源只留一份；既是主订阅源又被选成备用时按主订阅源算。"""
    kept: dict[tuple, dict] = {}
    for feed in feeds:
        identity = _feed_identity(feed)
        if identity not in kept:
            kept[identity] = feed
        elif not feed.get("backup"):
            kept[identity].pop("backup", None)
    return list(kept.values())


def primary_feed_label(feeds: list[dict]) -> str:
    """订阅卡片上显示的字幕组：第一个主订阅源的字幕组名、关键词或类型。"""
    return next(
        (
            f.get("subgroup_name") or f.get("keyword") or f.get("type") or ""
            for f in feeds or []
            if isinstance(f, dict) and not f.get("backup")
        ),
        "",
    )


def backup_groups(feeds: list[dict]) -> list[str]:
    return [
        str(f.get("subgroup_name") or f.get("keyword") or f.get("type") or "")
        for f in feeds or []
        if isinstance(f, dict) and f.get("backup")
    ]


def _normalize_rules(raw_rules) -> dict:
    rules = raw_rules if isinstance(raw_rules, dict) else {}
    out = {}
    for field in ("include_regex", "exclude_regex"):
        val = str(rules.get(field) or "").strip()
        if val:
            try:
                validate_safe_regex(val, max_len=500)
            except ValueError as exc:
                raise HTTPException(422, f"{field} 无效：{exc}") from None
        out[field] = val
    resolution = str(rules.get("resolution") or "").strip()
    if resolution not in RESOLUTIONS:
        raise HTTPException(422, "分辨率过滤仅支持 2160p / 1080p / 720p 或不限")
    out["resolution"] = resolution
    out["release_group"] = str(rules.get("release_group") or "").strip()[:128]
    skip_batches = rules.get("skip_batches", True)
    if not isinstance(skip_batches, bool):
        raise HTTPException(422, "skip_batches 需要布尔值")
    out["skip_batches"] = skip_batches
    out["season"] = _int_field(rules, "season", None, 0, 999)
    return out


def require_target_season(rules: dict, targets: list[dict]) -> None:
    """手动指定的季号只能是所订的那一季，否则下载的集入不了这张片单。"""
    season = rules.get("season")
    seasons = sorted({int(t["season"]) for t in targets or [] if t.get("season") is not None})
    if season is not None and season not in seasons:
        own = "、".join(f"第 {n} 季" for n in seasons)
        raise HTTPException(422, f"季号须是所订的{own}，不能填第 {season} 季")


def _int_field(body: dict, key: str, default: int | None, low: int, high: int) -> int | None:
    raw = body.get(key, default)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise HTTPException(422, f"{key} 需要整数")
    if raw < low or raw > high:
        raise HTTPException(422, f"{key} 须在 {low} 至 {high} 之间")
    return raw


def _public_feed_entry(feed: dict) -> dict:
    raw_url = str(feed.get("url") or "")
    has_secret = feed_url_has_secret(raw_url)
    out = dict(feed)
    if raw_url:
        out["url"] = mask_feed_url(raw_url)
    out["has_secret"] = has_secret
    return out


def _sub_from_row(row, *, include_secrets: bool = False) -> dict:
    raw_feeds = json.loads(row["feeds"] or "[]")
    masked_feeds = [_public_feed_entry(f) for f in raw_feeds]
    rules = json.loads(row["rules"] or "{}")
    return {
        "id": row["id"],
        "collection_id": row["collection_id"],
        "enabled": bool(row["enabled"]),
        "status": row["status"],
        "feeds": raw_feeds if include_secrets else masked_feeds,
        **({"config_revision": row["config_revision"]} if include_secrets else {}),
        "feeds_masked": masked_feeds,
        "has_secret": any(f.get("has_secret") for f in masked_feeds),
        "rules": rules,
        "episode_offset": int(row["episode_offset"] or 0),
        "start_episode": int(row["start_episode"] or 1),
        "expected_total": row["expected_total"],
        "air_weekday": row["air_weekday"],
        "subtitle_assumption": row["subtitle_assumption"] or "hardsub_zh_hans",
        "allow_v2_replace": bool(row["allow_v2_replace"]),
        "skip_specials": bool(row["skip_specials"]),
        "auto_complete_days": int(row["auto_complete_days"] or 21),
        "last_polled_at": float(row["last_polled_at"] or 0),
        "next_poll_at": float(row["next_poll_at"] or 0),
        "last_item_at": float(row["last_item_at"] or 0),
        "last_error": row["last_error"] or "",
        "created": row["created"],
        "updated": row["updated"],
    }


def _feed_item_from_row(row) -> dict:
    try:
        parsed = json.loads(row["parsed"] or "{}")
    except (ValueError, TypeError):
        parsed = {}
    return {
        "subscription_id": row["subscription_id"],
        "guid": row["guid"],
        "infohash": row["infohash"] or "",
        "title": row["title"],
        "download_url": mask_feed_url(row["download_url"] or ""),
        "detail_url": mask_feed_url(row["detail_url"] or ""),
        "size_bytes": row["size_bytes"],
        "published_at": row["published_at"],
        "parsed": parsed,
        "verdict": row["verdict"],
        "reason": row["reason"] or "",
        "transfer_id": row["transfer_id"],
        "seen_at": float(row["seen_at"] or 0),
    }


def get_subscription(
    library,
    collection_id: str,
    *,
    include_items: bool = True,
    items_limit: int = 50,
    include_secrets: bool = False,
) -> dict | None:
    row = library.store.one(
        "SELECT * FROM subscriptions WHERE collection_id=?", (collection_id,)
    )
    if not row:
        return None
    sub = _sub_from_row(row, include_secrets=include_secrets)
    if include_items:
        item_rows = library.store.all(
            "SELECT * FROM feed_items WHERE subscription_id=? ORDER BY seen_at DESC LIMIT ?",
            (sub["id"], int(items_limit)),
        )
        sub["items"] = [_feed_item_from_row(r) for r in item_rows]
    return sub


def _submitted_items(library, sub_id: str | None) -> list[tuple[str, dict]]:
    """本订阅交给下载器的条目：(下载任务 ID, 解析结果)。"""
    if not sub_id:
        return []
    rows = library.store.all(
        f"""SELECT parsed, transfer_id FROM feed_items
            WHERE subscription_id=? AND verdict IN {SUBMIT_VERDICTS_SQL}
              AND transfer_id IS NOT NULL""",
        (sub_id,),
    )
    found = []
    for row in rows:
        try:
            parsed = json.loads(row["parsed"] or "{}")
        except (ValueError, TypeError):
            parsed = {}
        found.append((str(row["transfer_id"] or ""), parsed if isinstance(parsed, dict) else {}))
    return found


def primary_groups(feeds: list[dict], rules: dict | None) -> frozenset[str] | None:
    """现在的主字幕组（规范化后的组名）。有不限字幕组的主订阅源（关键词、自定义 RSS、
    不分字幕组的蜜柑源，又没设「限定字幕组」）时为 None：说不出哪个组算主字幕组。"""
    restricted = preferred_name(str((rules or {}).get("release_group") or "").strip())
    names: set[str] = {restricted} if restricted else set()
    for feed in feeds or []:
        if not isinstance(feed, dict) or feed.get("backup"):
            continue
        name = preferred_name(str(feed.get("subgroup_name") or "").strip())
        if name:
            names.add(name)
        elif not restricted:
            return None
    return frozenset(names) or None


class _Roles:
    """按订阅现在的设置判断它下过的每个下载是不是主字幕组的。"""

    def __init__(self, feeds: list[dict], rules: dict | None):
        self.primary_feeds = frozenset(
            feed_key(f) for f in feeds or [] if isinstance(f, dict) and not f.get("backup")
        )
        self.names = primary_groups(feeds, rules)

    def replaceable(self, parsed: dict) -> bool:
        """不是现在的主字幕组下的：主字幕组发布同一集时可以换掉它。

        记着来源的按来源判断：来自现在的主订阅源就是主字幕组的，否则（备用字幕组、
        换下来的旧主字幕组）可以换。主订阅源不限字幕组时说不出谁是主字幕组，只换备用
        字幕组的。这个功能之前下的没记来源，按组名对照现在的主字幕组。
        """
        members = group_members(parsed.get("group"))
        source = parsed.get("feed_key")
        if source:
            if source in self.primary_feeds:
                return False
            if self.names is None:
                return bool(parsed.get("backup"))
            return not (members & self.names)
        if self.names is None or not members:
            return bool(parsed.get("backup"))
        return not (members & self.names)


def _roles_for(library, sub_id: str | None, feeds=None, rules=None) -> _Roles:
    if (feeds is None or rules is None) and sub_id:
        row = library.store.one("SELECT feeds, rules FROM subscriptions WHERE id=?", (sub_id,))
        if row:
            feeds = json.loads(row["feeds"] or "[]") if feeds is None else feeds
            rules = json.loads(row["rules"] or "{}") if rules is None else rules
    return _Roles(feeds or [], rules or {})


def transfer_roles(library, sub_id: str | None, *, feeds=None, rules=None) -> dict[str, bool]:
    """本订阅下过的每个下载能不能被主字幕组换掉（下载任务 ID → 不是现在的主字幕组的）。

    不给 feeds/rules 时按已保存的订阅设置判断；试匹配预览传入尚未保存的草稿。
    """
    roles = _roles_for(library, sub_id, feeds, rules)
    return {
        tid: roles.replaceable(parsed) for tid, parsed in _submitted_items(library, sub_id)
    }


def marked_versions(
    library, sub_id: str | None, installed: dict, *, feeds=None, rules=None
) -> dict:
    """已入库版本加上 backup 标记：不是现在的主字幕组下的，主字幕组发布后要换掉。"""
    roles = transfer_roles(library, sub_id, feeds=feeds, rules=rules)
    return {
        key: {**version, "backup": roles.get(str(version.get("transfer_id") or ""), False)}
        for key, version in (installed or {}).items()
    }


def link_keys(transfer: dict) -> list[str]:
    """下载任务关联的目标集（片单链接里存的是 JSON 文本）。"""
    raw = transfer.get("link_target_keys")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return []
    return [str(k) for k in raw or [] if k]


def _stuck(transfer: dict) -> bool:
    """交给下载器超过 STUCK_SECONDS 还没下完。"""
    submitted = float(transfer.get("submitted") or 0)
    return bool(
        submitted > 0
        and transfer.get("status") != "ready"
        and float(transfer.get("progress") or 0) < 1
        and time.time() - submitted >= STUCK_SECONDS
    )


def collect_in_flight(
    library, sub_id: str | None, collection_id: str, *, feeds=None, rules=None
) -> dict[str, dict]:
    """Build per-target_key map of active (non-terminal) transfers to prevent duplicate submits.

    ``backup`` marks a download not from the current primary subgroup, and ``stuck`` one
    handed to the downloader over STUCK_SECONDS ago and still unfinished. When such a
    download and the primary one's are both active for an episode, the primary one is
    listed.
    """
    config = library.config()
    transfers = transfer_service.list_transfers(
        library.folder, config, collection_id, compact=True
    )
    submitted = _submitted_items(library, sub_id)
    judge = _roles_for(library, sub_id, feeds, rules)
    roles = {tid: judge.replaceable(parsed) for tid, parsed in submitted}
    active_by_tid: dict[str, dict] = {}
    in_flight: dict[str, dict] = {}

    def _rank(entry: dict):
        return (tier_rank(entry["tier"]), not entry["backup"], entry["revision"])

    def _record(tkey: str, entry: dict):
        if not tkey:
            return
        prev = in_flight.get(tkey)
        if prev is None or _rank(entry) >= _rank(prev):
            in_flight[tkey] = entry

    for t in transfers:
        if t.get("status") in _TERMINAL_TRANSFER_STATES:
            continue
        tid = str(t.get("id") or "")
        active_by_tid[tid] = t
        entry = {
            "transfer_id": tid,
            "tier": str(t.get("tier") or "web").lower(),
            "revision": max(1, int(t.get("revision") or 1)),
            "release_group": str(t.get("release_group") or ""),
            "status": str(t.get("status") or ""),
            "backup": roles.get(tid, False),
            "stuck": _stuck(t),
        }
        for key in link_keys(t):
            _record(key, entry)

    for tid, parsed in submitted:
        t = active_by_tid.get(tid)
        if not t:
            continue
        tkey = str(parsed.get("target_key") or "")
        if not tkey:
            continue
        _record(
            tkey,
            {
                "transfer_id": tid,
                "tier": str(t.get("tier") or "web").lower(),
                "revision": max(
                    1,
                    int(t.get("revision") or 1),
                    int(parsed.get("revision") or 1),
                ),
                "release_group": str(
                    t.get("release_group") or parsed.get("group") or ""
                ),
                "status": str(t.get("status") or ""),
                "backup": roles.get(tid, False),
                "stuck": _stuck(t),
            },
        )
    return in_flight


def _guard_archive_owner_conflict(library, existing_col: dict, config: dict) -> None:
    """Refuse silently converting an archive collection with BD tasks or installed BD into RSS."""
    if existing_col.get("kind") != "archive":
        return
    cid = existing_col["id"]
    installed = active_versions(library.folder, cid)
    has_bd_installed = any(
        tier_rank(str(v.get("tier") or "")) >= tier_rank("bdrip")
        for v in installed.values()
    )
    transfers = transfer_service.list_transfers(library.folder, config, cid)
    has_active_bd_transfer = any(
        t.get("status") not in _TERMINAL_TRANSFER_STATES
        and (
            t.get("link_role") != "episode"
            or tier_rank(str(t.get("tier") or "")) >= tier_rank("bdrip")
        )
        for t in transfers
    )
    if has_bd_installed or has_active_bd_transfer:
        raise HTTPException(
            409,
            "该季已存在进行中或已入库的 BD 归档片单，无法直接转为 RSS 追更订阅",
        )


@dataclass(frozen=True)
class _UpsertTarget:
    """一次保存落到哪里：已有片单，或尚待创建片单的选集解析结果。"""

    collection: dict | None
    existing_sub: dict | None
    resolved: dict | None = None
    lib_root: str | None = None


@dataclass(frozen=True)
class _SubscriptionSettings:
    """校验后待写入 subscriptions 的字段。"""

    enabled: bool
    feeds: list[dict]
    rules: dict
    episode_offset: int
    start_episode: int
    expected_total: int | None
    air_weekday: int | None
    subtitle_assumption: str
    allow_v2_replace: bool
    skip_specials: bool
    auto_complete_days: int


def _find_owner_collection(library, config: dict, resolved: dict) -> tuple:
    """找出这一季已有的片单；返回新片单应放的库根目录和已有片单的行（没有则为 None）。"""
    kind = resolved["work"]["kind"]
    # New subscriptions go to 追番目录; a season that already has a collection in the
    # Plex library keeps it (and its files) there instead of starting a second copy.
    lib_root = library_root_for(config, kind, tracking=True)
    owner_row = None
    for candidate in dict.fromkeys([lib_root, library_root_for(config, kind)]):
        owner_row = library.store.one(
            "SELECT * FROM collections WHERE owner_key=? AND state<>'deleted' AND cancelled=0",
            (
                compute_owner_key(
                    candidate, resolved["work"], resolved["order"], resolved["targets"]
                ),
            ),
        )
        if owner_row:
            lib_root = owner_row["library_root"]
            break
    return lib_root, owner_row


def _resolve_upsert_target(
    library, body: dict, config: dict, collection_id: str | None
) -> _UpsertTarget:
    """定位保存对象和已有订阅；片单还没有订阅时先拦下 BD 归档片单。"""
    if collection_id is not None:
        collection = library.collection(collection_id)
        if len({t.get("season") for t in collection["targets"]}) > 1:
            raise HTTPException(422, "RSS 追番请单独选择一季")
        existing_sub = get_subscription(
            library, collection_id, include_items=False, include_secrets=True
        )
        if not existing_sub:
            _guard_archive_owner_conflict(library, collection, config)
        return _UpsertTarget(collection, existing_sub)

    resolved = selection.resolve(library, body)
    lib_root, owner_row = _find_owner_collection(library, config, resolved)
    existing_sub = None
    if owner_row:
        existing_col = library.from_row(owner_row)
        _guard_archive_owner_conflict(library, existing_col, config)
        existing_sub = get_subscription(
            library, existing_col["id"], include_items=False, include_secrets=True
        )
    return _UpsertTarget(None, existing_sub, resolved, lib_root)


def _rules_setting(body: dict, existing_sub: dict | None) -> dict:
    if "rules" in body:
        return _normalize_rules(body.get("rules"))
    if existing_sub:
        return dict(existing_sub["rules"])
    return _normalize_rules(None)


def _int_setting(
    body: dict,
    existing_sub: dict | None,
    key: str,
    default: int | None,
    low: int,
    high: int,
    *,
    nullable: bool = False,
) -> int | None:
    """请求里给了就校验后采用，否则沿用已存值，再否则取默认值。"""
    if key in body:
        return _int_field(body, key, default, low, high)
    if not existing_sub:
        return default
    return existing_sub[key] if nullable else int(existing_sub[key])


def _subtitle_setting(body: dict, existing_sub: dict | None) -> str:
    if "subtitle_assumption" in body:
        value = str(body.get("subtitle_assumption") or "hardsub_zh_hans").strip()
    elif existing_sub:
        value = existing_sub["subtitle_assumption"]
    else:
        value = "hardsub_zh_hans"
    if value not in SUBTITLE_ASSUMPTIONS:
        raise HTTPException(422, "字幕形态声明无效")
    return value


def _flag_setting(body: dict, existing_sub: dict | None, key: str, default: bool):
    """开关字段：请求值原样返回（由调用方校验类型），否则沿用已存值或默认值。"""
    if key in body:
        return body[key]
    return bool(existing_sub[key]) if existing_sub else default


def _feeds_setting(body: dict, existing_sub: dict | None, config: dict, mode: str) -> list[dict]:
    """规范化请求里的订阅源（掩码占位沿用已存的真实地址）；没给时沿用已存的源。"""
    stored_feeds = list(existing_sub["feeds"]) if existing_sub else []
    if "feeds" in body:
        merged_raw_feeds = _merge_preserved_feed_secrets(body.get("feeds"), stored_feeds)
        return _normalize_feeds(merged_raw_feeds, config, mode=mode)
    if stored_feeds:
        return list(stored_feeds)
    return _normalize_feeds(body.get("feeds"), config, mode=mode)


def _subscription_settings(
    body: dict, existing_sub: dict | None, config: dict, mode: str
) -> _SubscriptionSettings:
    """按固定顺序逐项校验请求字段，未给出的沿用已存订阅，再否则取默认值。"""
    rules = _rules_setting(body, existing_sub)
    episode_offset = _int_setting(body, existing_sub, "episode_offset", 0, -200, 2000)
    start_episode = _int_setting(body, existing_sub, "start_episode", 1, 1, 2000)
    expected_total = _int_setting(
        body, existing_sub, "expected_total", None, 1, 2000, nullable=True
    )
    air_weekday = _int_setting(body, existing_sub, "air_weekday", None, 0, 6, nullable=True)
    auto_complete_days = _int_setting(body, existing_sub, "auto_complete_days", 21, 3, 180)
    subtitle_assumption = _subtitle_setting(body, existing_sub)

    allow_v2_replace = _flag_setting(body, existing_sub, "allow_v2_replace", False)
    skip_specials = _flag_setting(body, existing_sub, "skip_specials", True)
    enabled = _flag_setting(body, existing_sub, "enabled", True)
    for flag_name, flag_val in (
        ("allow_v2_replace", allow_v2_replace),
        ("skip_specials", skip_specials),
        ("enabled", enabled),
    ):
        if not isinstance(flag_val, bool):
            raise HTTPException(422, f"{flag_name} 需要布尔值")

    feeds = _feeds_setting(body, existing_sub, config, mode)
    return _SubscriptionSettings(
        enabled=enabled,
        feeds=feeds,
        rules=rules,
        episode_offset=episode_offset,
        start_episode=start_episode,
        expected_total=expected_total,
        air_weekday=air_weekday,
        subtitle_assumption=subtitle_assumption,
        allow_v2_replace=allow_v2_replace,
        skip_specials=skip_specials,
        auto_complete_days=auto_complete_days,
    )


def _with_target_defaults(
    settings: _SubscriptionSettings, targets: list[dict]
) -> _SubscriptionSettings:
    """没设播出日和总集数时，按片单目标集推断。"""
    air_weekday = settings.air_weekday
    if air_weekday is None:
        air_weekday = _infer_air_weekday(targets)
    expected_total = settings.expected_total
    if expected_total is None and targets:
        expected_total = len(targets)
    return replace(settings, air_weekday=air_weekday, expected_total=expected_total)


def _write_subscription_row(run, cid: str, settings: _SubscriptionSettings, stamp: str) -> bool:
    """更新或插入片单的订阅行（重置轮询时间和错误）；返回是否新建。"""
    existing = run(
        "SELECT id, status, last_polled_at, last_item_at, created FROM subscriptions WHERE collection_id=?",
        (cid,),
    ).mappings().first()
    sub_status = "active" if settings.enabled else "paused"
    columns = (
        int(settings.enabled),
        sub_status,
        dump(settings.feeds),
        dump(settings.rules),
        settings.episode_offset,
        settings.start_episode,
        settings.expected_total,
        settings.air_weekday,
        settings.subtitle_assumption,
        int(settings.allow_v2_replace),
        int(settings.skip_specials),
        settings.auto_complete_days,
    )
    if existing:
        run(
            """UPDATE subscriptions
               SET enabled=?, status=?, feeds=?, rules=?, episode_offset=?,
                   start_episode=?, expected_total=?, air_weekday=?,
                   subtitle_assumption=?, allow_v2_replace=?, skip_specials=?,
                   auto_complete_days=?, next_poll_at=0, last_error='', updated=?,
                   config_revision=config_revision+1
               WHERE id=?""",
            (*columns, stamp, existing["id"]),
        )
        return False
    sub_id = uuid.uuid4().hex
    run(
        """INSERT INTO subscriptions(
               id, collection_id, enabled, status, feeds, rules,
               episode_offset, start_episode, expected_total, air_weekday,
               subtitle_assumption, allow_v2_replace, skip_specials,
               auto_complete_days, last_polled_at, next_poll_at, last_item_at,
               last_error, created, updated
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,'',?,?)""",
        (sub_id, cid, *columns, stamp, stamp),
    )
    return True


def _tracking_lifecycle(collection: dict, enabled: bool) -> tuple[str, str]:
    """分段播出的前半季可能已归档。启用订阅后，复用的片单也要继续追更。"""
    if enabled:
        return "tracking", "dynamic"
    next_lifecycle = collection.get("lifecycle") or "tracking"
    next_target_mode = collection.get("target_mode") or "dynamic"
    if next_lifecycle not in {"tracking", "aired", "collecting", "archived"}:
        next_lifecycle = "aired"
    return next_lifecycle, next_target_mode


def _feed_summary_detail(feeds: list[dict]) -> str:
    """审计里描述订阅源的文案（字幕组名、关键词、掩码后的地址或类型），备用字幕组另列。"""

    def label(f: dict) -> str:
        return (
            f.get("subgroup_name")
            or f.get("keyword")
            or mask_feed_url(f.get("url", ""))
            or f["type"]
        )

    feed_summary = ", ".join(label(f) for f in feeds if not f.get("backup"))
    backups = "、".join(label(f) for f in feeds if f.get("backup"))
    if backups:
        feed_summary += f"；备用字幕组：{backups}"
    return f"订阅源：{feed_summary}" if feed_summary else "已保存追番订阅规则"


def subscription_lock(library, cid):
    """仅串行化同一片单的订阅变更与轮询提交。须在 library.guard 之前获取。"""
    return library.download_commands.lock(("subscription", cid))


def upsert_subscription(library, body: dict, *, collection_id: str | None = None) -> dict:
    """Create or update an RSS subscription bound 1:1 to its unique season archive."""
    if not isinstance(body, dict):
        raise HTTPException(422, "订阅请求格式无效")
    config = library.config()
    mode = config.get("mode", "live")

    target = _resolve_upsert_target(library, body, config, collection_id)
    settings = _subscription_settings(body, target.existing_sub, config, mode)
    collection = target.collection
    require_target_season(settings.rules, (collection or target.resolved)["targets"])
    if collection_id is None:
        collection = library.create(
            **target.resolved,
            kind="tracking",
            lifecycle="tracking",
            target_mode="dynamic",
            reuse_owner=True,
            root=target.lib_root,
        )
    cid = collection["id"]
    settings = _with_target_defaults(settings, collection["targets"])

    stamp = library.utcnow()
    with subscription_lock(library, cid), library.guard, library.store.tx() as run:
        created_new = _write_subscription_row(run, cid, settings, stamp)
        next_lifecycle, next_target_mode = _tracking_lifecycle(collection, settings.enabled)
        # 字幕假设、替换许可和字幕组顺序保存在订阅表，片单触发器看不到这些变更。
        run(
            """UPDATE collections
               SET kind='tracking', lifecycle=?, target_mode=?, next_run=0, updated=?,
                   media_revision=media_revision+1
               WHERE id=?""",
            (next_lifecycle, next_target_mode, stamp, cid),
        )
        library.log(
            run,
            cid,
            "tracking_created" if created_new else "tracking_updated",
            _feed_summary_detail(settings.feeds),
            now=stamp,
        )
    library.changed.set()
    poller = getattr(library, "rss_poller", None)
    if poller is not None:
        poller.wake.set()
    return {
        "collection": library.collection(cid),
        "subscription": get_subscription(library, cid, include_secrets=False),
    }


def delete_subscription(
    library,
    collection_id: str,
    *,
    action: str = "tracking_deleted",
    detail: str = "已手动取消追番订阅",
    expected: tuple[str, int] | None = None,
) -> dict:
    """取消订阅：删掉订阅规则和抓取记录，片单留着（播完的可以洗版）。"""
    stamp = library.utcnow()
    with subscription_lock(library, collection_id), library.guard, library.store.tx() as run:
        col_row = run(
            "SELECT * FROM collections WHERE id=? AND state<>'deleted'",
            (collection_id,),
        ).mappings().first()
        row = run(
            "SELECT id FROM subscriptions WHERE collection_id=?", (collection_id,)
        ).mappings().first()
        if expected is not None and (
            not col_row or col_row["state"] != "active" or col_row["cancelled"] or not row
            or (row["id"], col_row["media_revision"]) != expected
        ):
            return {"deleted": False, "collection_id": collection_id}
        if not col_row:
            raise HTTPException(404, "找不到片单")
        if not row:
            raise HTTPException(404, "该片单未配置追番订阅")
        collection = library.from_row(col_row)
        run("DELETE FROM feed_items WHERE subscription_id=?", (row["id"],))
        run("DELETE FROM subscriptions WHERE id=?", (row["id"],))
        published = int(collection.get("progress", {}).get("published", 0))
        cur_lifecycle = collection.get("lifecycle") or "collecting"
        if cur_lifecycle in {"aired", "collecting", "archived"}:
            next_lifecycle = cur_lifecycle
        else:
            next_lifecycle = "aired" if published > 0 else "collecting"
        run(
            """UPDATE collections SET lifecycle=?, target_mode='frozen', updated=?,
                      media_revision=media_revision+1, next_run=0 WHERE id=?""",
            (next_lifecycle, stamp, collection_id),
        )
        library.log(run, collection_id, action, detail, now=stamp)
    library.changed.set()
    scanner = getattr(library, "upgrade_scanner", None)
    if scanner is not None:
        scanner.wake.set()
    return {"deleted": True, "collection_id": collection_id}


def adopt_appended_targets(library, collection: dict, *, available: list[dict] | None = None) -> list[str]:
    """Append newly aired same-season tail episodes to a dynamic tracking archive atomically.

    Returns the episodes that became targets, including left-out ones that came back."""
    if (
        collection.get("target_mode") != "dynamic"
        or (collection.get("work") or {}).get("kind") != "tv"
    ):
        return []
    cid = collection["id"]
    if available is None:
        work = collection["work"]
        config = {**library.config(), "data_dir": library.folder}
        try:
            available = catalog.get_episodes(
                config, work["provider"], work["kind"], str(work["source_id"]), collection["order"]
            )
        except Exception:
            return []

    # 先移出季终后面的占位集，或把补了播出日期的加回来，再收编新列出的集。
    restored = uncounted.reconcile(library, cid, available)
    # 先只读检查是否存在可追加的尾集，无新增时不占 guard 与写事务。
    today = local_time(library.clock.now()).date()
    placeholder_keys = uncounted.placeholders(available, today)
    snap_row = library.store.one(
        "SELECT * FROM collections WHERE id=? AND state<>'deleted'", (cid,)
    )
    if not snap_row:
        return restored
    snap = library.from_row(snap_row)
    snap_existing = list(snap.get("targets") or [])
    snap_seasons = {
        int(t["season"])
        for t in snap_existing
        if isinstance(t, dict) and t.get("season") is not None
    }
    snap_eps = [int(t["episode"]) for t in snap_existing if t.get("episode") is not None]
    if len(snap_seasons) != 1 or not snap_eps:
        return restored
    snap_season, snap_max = next(iter(snap_seasons)), max(snap_eps)
    snap_existing_keys = {t["key"] for t in snap_existing if t.get("key")}
    snap_left_out = uncounted.entries(snap).keys() | placeholder_keys
    if not any(
        isinstance(t, dict)
        and t.get("season") == snap_season
        and t.get("episode") is not None
        and int(t["episode"]) > snap_max
        and t.get("key") not in snap_existing_keys
        and t.get("key") not in snap_left_out
        for t in (available or [])
    ):
        return restored

    added_keys: list[str] = []
    stamp = library.utcnow()
    with library.guard, library.store.tx() as run:
        row = run(
            "SELECT * FROM collections WHERE id=? AND state<>'deleted'", (cid,)
        ).mappings().first()
        if not row:
            return restored
        fresh = library.from_row(row)
        if fresh.get("target_mode") != "dynamic" or (fresh.get("work") or {}).get("kind") != "tv":
            return restored
        existing = list(fresh.get("targets") or [])
        left_out = uncounted.entries(fresh).keys() | uncounted.placeholders(
            available, local_time(library.clock.now()).date()
        )
        seasons = {
            int(t["season"])
            for t in existing
            if isinstance(t, dict) and t.get("season") is not None
        }
        if len(seasons) != 1:
            return restored
        season = next(iter(seasons))
        episodes = [int(t["episode"]) for t in existing if t.get("episode") is not None]
        if not episodes:
            return restored
        max_ep = max(episodes)
        existing_keys = {t["key"] for t in existing if t.get("key")}
        additions = sorted(
            [
                t
                for t in (available or [])
                if isinstance(t, dict)
                and t.get("season") == season
                and t.get("episode") is not None
                and int(t["episode"]) > max_ep
                and t.get("key") not in existing_keys
                and t.get("key") not in left_out
            ],
            key=lambda t: int(t["episode"]),
        )
        if not additions:
            return restored

        merged = [*existing, *additions]
        # Invariant: owner_key must never drift when appending tail episodes.
        expected_owner = compute_owner_key(
            fresh["library_root"], fresh["work"], fresh["order"],
            uncounted.whole({**fresh, "targets": merged}),
        )
        if fresh.get("owner_key") and expected_owner != fresh["owner_key"]:
            return restored

        run(
            "UPDATE collections SET targets=?, updated=?, next_run=0 WHERE id=?",
            (dump(merged), stamp, cid),
        )
        run(
            """UPDATE subscriptions
               SET expected_total = CASE
                   WHEN expected_total IS NULL OR expected_total < ? THEN ?
                   ELSE expected_total
               END,
               updated=?
               WHERE collection_id=?""",
            (len(merged), len(merged), stamp, cid),
        )
        added_keys = [t["key"] for t in additions]
    if added_keys:
        library.changed.set()
        library.invalidate_reviews(cid)
    return [*restored, *added_keys]


def _has_upcoming_air_date(targets: list[dict], published_keys: set[str], now_epoch: float) -> bool:
    """Return True if any unpublished target has a known air_date within/after now - 7d (hiatus guard)."""
    cutoff = local_time(now_epoch - GRACE_PERIOD_SECONDS).date()
    for t in targets or []:
        if not isinstance(t, dict):
            continue
        key = t.get("key")
        if not key or key in published_keys:
            continue
        raw = str(t.get("date") or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                if date.fromisoformat(raw) >= cutoff:
                    return True
            except ValueError:
                continue
    return False


def evaluate_completion(library, sub: dict, collection: dict) -> dict:
    """Auto-stop an active RSS subscription once airing finishes (grace/FIN/inactivity)."""
    if (
        not sub.get("enabled")
        or sub.get("status") != "active"
        or collection.get("state") != "active"
        or collection.get("cancelled")
    ):
        return {"completed": False, "reason": ""}

    now = library.clock.now()
    cid = collection["id"]
    rows = (collection.get("report") or {}).get("rows") or []
    installed = library_versions(library.folder, cid)
    published_keys = {r["key"] for r in rows if r.get("published")} | set(installed.keys())
    if not published_keys:
        return {"completed": False, "reason": ""}

    item_rows = library.store.all(
        f"SELECT verdict, parsed, seen_at FROM feed_items WHERE subscription_id=? AND verdict IN {SUBMIT_VERDICTS_SQL}",
        (sub["id"],),
    )
    submitted_seen = [float(r["seen_at"] or 0) for r in item_rows if r["seen_at"]]
    installed_created = [
        float(v.get("created") or 0)
        for v in installed.values()
        if isinstance(v, dict) and v.get("created")
    ]
    # Deliberately exclude collection.updated (refreshed periodically by archive-worker).
    last_activity = max(
        [
            float(sub.get("last_item_at") or 0),
            *submitted_seen,
            *installed_created,
        ],
        default=0.0,
    )
    targets = collection.get("targets") or []
    target_keys = {t["key"] for t in targets if isinstance(t, dict) and t.get("key")}
    expected = int(sub.get("expected_total") or len(target_keys) or 0)

    reason = ""
    # Rule 1: All targets published and grace period (7 days) elapsed since last submit/install.
    if (
        target_keys
        and target_keys <= published_keys
        and len(published_keys) >= expected
        and last_activity > 0
        and (now - last_activity) >= GRACE_PERIOD_SECONDS
    ):
        reason = "全季目标集已入库且满 7 天宽限期，已自动停订"

    # Rule 2: [FIN]/[END]/[完] final episode published and 7 days elapsed.
    if not reason:
        for row in item_rows:
            try:
                parsed = json.loads(row["parsed"] or "{}")
            except (ValueError, TypeError):
                parsed = {}
            tkey = parsed.get("target_key")
            seen_at = float(row["seen_at"] or 0)
            if (
                parsed.get("is_fin")
                and tkey in published_keys
                and seen_at > 0
                and (now - seen_at) >= GRACE_PERIOD_SECONDS
            ):
                reason = f"末集 {tkey} 含完结标记且满 7 天宽限期，已自动停订"
                break

    # Rule 3: No new items for auto_complete_days (default 21) with >= 1 published episode,
    # guarded against mid-season hiatuses when upcoming air_dates exist.
    if not reason:
        auto_days = int(sub.get("auto_complete_days") or 21)
        if (
            last_activity > 0
            and (now - last_activity) >= auto_days * 86400
            and not _has_upcoming_air_date(targets, published_keys, now)
        ):
            reason = f"连续 {auto_days} 天无新集发布，已自动停订"

    if not reason:
        return {"completed": False, "reason": ""}

    stamp = library.utcnow()
    with subscription_lock(library, cid), library.guard, library.store.tx() as run:
        run(
            """UPDATE subscriptions SET status='completed', enabled=0, updated=?,
                      config_revision=config_revision+1 WHERE id=?""",
            (stamp, sub["id"]),
        )
        next_lifecycle = (
            "archived" if collection.get("lifecycle") == "archived" else "aired"
        )
        run(
            "UPDATE collections SET lifecycle=?, target_mode='frozen', updated=? WHERE id=?",
            (next_lifecycle, stamp, cid),
        )
        library.log(run, cid, "tracking_completed", reason, now=stamp)
    scanner = getattr(library, "upgrade_scanner", None)
    if scanner is not None:
        scanner.wake.set()
    return {"completed": True, "reason": reason}


def _has_collection_fault(c: dict) -> bool:
    if c.get("cancelled") or c.get("state") != "active":
        return False
    if c.get("failure"):
        return True
    report = c.get("report") or {}
    if report.get("scope_candidates"):
        return True
    if any(
        i.get("code") not in _TRANSIENT_ISSUE_CODES
        for i in (report.get("issues") or [])
    ):
        return True
    if needs_preview(c) and any(
        r.get("status") == "ready" and not r.get("published")
        for r in (report.get("rows") or [])
    ):
        return True
    return False


def nav_badges(library, collections=None, sub_rows=None) -> dict:
    """Compute strictly mutually exclusive badges: tracking decisions vs collection faults."""
    # 每个页面都隔十几秒问一次：用 listed()，没变的片单不重新解析。
    if collections is None:
        collections = {c["id"]: c for c in library.listed()}

    # 1. Tracking decisions (user decisions: broken subscription feeds)
    decision_ids: set[str] = set()
    if sub_rows is None:
        sub_rows = library.store.all(
            "SELECT collection_id, enabled, status, last_error FROM subscriptions"
        )
    for sr in sub_rows:
        cid = sr["collection_id"]
        c = collections.get(cid)
        if not c or c["cancelled"] or c["state"] != "active":
            continue
        if sr["enabled"] and (sr["status"] == "error" or bool(sr["last_error"])):
            decision_ids.add(cid)

    # 2. Collection faults (system/file/mapping/subtitle/storage errors)
    # 已经并进 BD 收藏片单的追更片单只是记录，片库不再单列它，红点也不算它。
    merged = listing.merged_into(collections.values(), listing.following(sub_rows))
    fault_ids: set[str] = {
        cid
        for cid, c in collections.items()
        if cid not in merged and _has_collection_fault(c)
    }

    return {
        "tracking_decisions": len(decision_ids),
        "collections_issues": len(fault_ids),
    }


def _is_active_tracking(c: dict | None, sub: dict | None) -> bool:
    return bool(
        c
        and not c.get("cancelled")
        and c.get("state") == "active"
        and c.get("lifecycle") == "tracking"
        and sub
        and sub.get("enabled")
        and sub.get("status") in {"active", "error"}
    )


def _season_faces(cards, collections, faces):
    """订阅卡片换成所订那一季的片名、评分和海报（见 ``catalog.spotlight.season_faces``）。"""
    wanted = {}
    for card in cards:
        work = collections[card["collection_id"]]["work"]
        if str(work.get("source_id") or "").isdigit():
            seasons = {
                t.get("season")
                for t in collections[card["collection_id"]].get("targets") or []
                if isinstance(t.get("season"), int)
            }
            wanted[card["collection_id"]] = (
                work.get("provider"), work.get("kind"), str(work["source_id"]), frozenset(seasons),
            )
    found = faces(wanted) if wanted else {}
    for card in cards:
        face = found.get(card["collection_id"]) or {}
        card["season_title"] = face.get("title") or ""
        card["score"] = face.get("score")
        poster = face.get("poster")
        if poster and poster != card["poster"]:
            card["poster_fallback"] = face.get("poster_fallback") or card["poster"]
            card["poster"] = poster


def dashboard(library, config, faces=None) -> dict:
    """Aggregate personal tracking schedule, recent arrivals, decisions inbox, and summary.

    ``faces``：给订阅卡片找所订那一季的片名、评分和海报；不给时卡片用作品的。
    """
    now = library.clock.now()
    today_weekday = local_time(now).weekday()
    collections = {c["id"]: c for c in library.listed("updated")}
    sub_rows = library.store.all("SELECT * FROM subscriptions ORDER BY updated DESC")
    subs_by_cid = {r["collection_id"]: _sub_from_row(r) for r in sub_rows}

    schedule = [
        {"weekday": day, "label": WEEKDAY_LABELS[day], "is_today": day == today_weekday, "items": []}
        for day in range(7)
    ]
    unscheduled = []
    decisions_needed = []

    for cid, sub in subs_by_cid.items():
        c = collections.get(cid)
        if not c:
            continue
        rows = (c.get("report") or {}).get("rows") or []
        published_keys = [r["key"] for r in rows if r.get("published")]
        subgroup = primary_feed_label(sub["feeds"])
        card = {
            "collection_id": cid,
            "title": c["work"]["title"],
            "original_title": c["work"].get("original_title", ""),
            "poster": c["work"].get("poster"),
            "lifecycle": c.get("lifecycle", "tracking"),
            "status": sub["status"],
            "enabled": sub["enabled"],
            "subgroup": subgroup,
            "backup_groups": backup_groups(sub["feeds"]),
            "published": len(published_keys),
            "total": len(c.get("targets") or []),
            "latest_key": published_keys[-1] if published_keys else "",
            "last_polled_at": sub["last_polled_at"],
            "last_item_at": sub["last_item_at"],
            "last_error": sub["last_error"],
        }
        if _is_active_tracking(c, sub):
            wd = sub["air_weekday"]
            if wd is not None and 0 <= int(wd) <= 6:
                schedule[int(wd)]["items"].append(card)
            else:
                unscheduled.append(card)
        if (
            not c["cancelled"]
            and c["state"] == "active"
            and sub["enabled"]
            and (sub["status"] == "error" or bool(sub["last_error"]))
        ):
            decisions_needed.append(
                {
                    "id": f"sub-err:{sub['id']}",
                    "kind": "subscription_error",
                    "collection_id": cid,
                    "title": c["work"]["title"],
                    "poster": c["work"].get("poster"),
                    "summary": sub["last_error"]
                    or f"订阅拉取异常，请检查订阅规则或{settings_path('proxy_services')}中的服务选择",
                    "action_label": "查看追更规则",
                }
            )

    cutoff = now - 7 * 86400
    arrival_rows = library.store.all(
        f"""SELECT f.*, s.collection_id
           FROM feed_items f
           JOIN subscriptions s ON s.id = f.subscription_id
           WHERE f.verdict IN {SUBMIT_VERDICTS_SQL} AND f.seen_at >= ?
           ORDER BY f.seen_at DESC
           LIMIT 30""",
        (cutoff,),
    )
    recent_arrivals = []
    for row in arrival_rows:
        c = collections.get(row["collection_id"])
        if not c:
            continue
        try:
            parsed = json.loads(row["parsed"] or "{}")
        except (ValueError, TypeError):
            parsed = {}
        recent_arrivals.append(
            {
                "collection_id": c["id"],
                "title": c["work"]["title"],
                "poster": c["work"].get("poster"),
                "target_key": parsed.get("target_key") or "",
                "revision": int(parsed.get("revision") or 1),
                "group": parsed.get("group") or "",
                "item_title": row["title"],
                "verdict": row["verdict"],
                "seen_at": float(row["seen_at"] or 0),
            }
        )

    if faces is not None:
        _season_faces(
            [card for day in schedule for card in day["items"]] + unscheduled, collections, faces
        )

    # 页面上提到的片单各自走到哪一步（Plex 就绪、观看进度）一并给出，
    # 订阅页不用为了这几张再把整个片库读一遍。
    shown = dict.fromkeys(
        [card["collection_id"] for day in schedule for card in day["items"]]
        + [card["collection_id"] for card in unscheduled]
        + [arrival["collection_id"] for arrival in recent_arrivals]
    )
    mentioned = listing.entries(
        library, namespace(config), [collections[cid] for cid in shown],
        config=config, sub_rows=sub_rows,
    )
    aired_items = []
    tracking_count = 0
    archived_count = 0
    for c in collections.values():
        lc = c.get("lifecycle", "collecting")
        sub = subs_by_cid.get(c["id"])
        if _is_active_tracking(c, sub):
            tracking_count += 1
        elif lc == "aired":
            aired_items.append(
                {
                    "collection_id": c["id"],
                    "title": c["work"]["title"],
                    "poster": c["work"].get("poster"),
                    "lifecycle": lc,
                    "published": c.get("progress", {}).get("published", 0),
                    "total": c.get("progress", {}).get("total", 0),
                }
            )
        elif lc == "archived":
            archived_count += 1

    return {
        "mode": config.get("mode", "live"),
        "today_weekday": today_weekday,
        "schedule": schedule,
        "unscheduled": unscheduled,
        "recent_arrivals": recent_arrivals,
        "decisions_needed": decisions_needed,
        "tracking_summary": {
            "tracking_count": tracking_count,
            "aired_count": len(aired_items),
            "archived_count": archived_count,
            "aired_items": aired_items[:12],
        },
        "collections": mentioned,
        "collections_total": len(collections),
        "nav_badges": nav_badges(library, collections, sub_rows),
    }
