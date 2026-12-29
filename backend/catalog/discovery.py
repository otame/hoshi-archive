"""Bangumi yearly snapshots: incomplete imports never replace a published archive."""

import base64
import hashlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from typing import NamedTuple
from uuid import uuid4
from weakref import WeakValueDictionary

from ..clock import local_today
from ..db import readonly_library
from ..logging_setup import log_swallowed
from ..orders import aired_keys
from ..settings import known_media_roots
from ..storage import json_dict
from . import archive as bundled
from . import fixtures, inventory, metadata
from .common import (
    CatalogError,
    compact,
    db_at,
    fold,
    http_json,
    index_year_cards,
    namespace,
)
from .scopes import allowed_keys, episode_keys, excluded_keys, target_groups

log = logging.getLogger(__name__)

_active = {}
_refresh_locks = WeakValueDictionary()
_state_lock = threading.Lock()
_year_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bangumi-year")
_page_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="bangumi-page")
_page_size = 100
_snapshot_prefix = "regions1-"
_formats = {
    "TV": "TV",
    "WEB": "WEB",
    "OVA": "OVA",
    "剧场版": "Movie",
    "劇場版": "Movie",
    "Movie": "Movie",
    1: "TV",
    2: "OVA",
    3: "Movie",
    5: "WEB",
}

_area_names = {
    "JP": ("日本", "日本国", "日本國", "japan", "jp"),
    "CN": ("中国", "中國", "中国大陆", "中國大陸", "大陆", "china", "cn"),
    "HK": ("香港", "中国香港", "中國香港", "hong kong", "hk"),
    "TW": ("台湾", "臺灣", "台灣", "中国台湾", "中國臺灣", "taiwan", "tw"),
    "KR": ("韩国", "韓國", "韓国", "南韩", "大韩民国", "south korea", "korea", "kr"),
    "US": (
        "美国",
        "美國",
        "美国动画",
        "united states",
        "united states of america",
        "usa",
        "us",
    ),
    "GB": ("英国", "英國", "united kingdom", "britain", "uk", "gb"),
    "FR": ("法国", "法國", "france", "fr"),
    "CA": ("加拿大", "canada", "ca"),
    "OTHER": (
        "德国",
        "德國",
        "意大利",
        "西班牙",
        "比利时",
        "比利時",
        "印度",
        "印度尼西亚",
        "巴西",
        "俄罗斯",
        "俄羅斯",
        "苏联",
        "蘇聯",
        "澳大利亚",
        "澳大利亞",
        "澳洲",
        "新西兰",
        "捷克",
        "墨西哥",
        "爱尔兰",
        "波兰",
        "荷兰",
        "瑞典",
        "丹麦",
        "芬兰",
        "泰国",
        "马来西亚",
        "新加坡",
        "germany",
        "italy",
        "spain",
        "belgium",
        "india",
        "indonesia",
        "brazil",
        "russia",
        "australia",
        "new zealand",
        "czechia",
        "mexico",
        "ireland",
        "poland",
        "netherlands",
        "sweden",
        "denmark",
        "finland",
        "thailand",
        "malaysia",
        "singapore",
    ),
}
_region_codes = {name: code for code, names in _area_names.items() for name in names}
_country_fields = {
    "制片国家/地区",
    "製片國家/地區",
    "国家/地区",
    "國家/地區",
    "制作国家",
    "制作国家/地区",
    "製作國家/地區",
    "制作地区",
    "製作國家",
    "製作地區",
    "地区",
    "地區",
    "製作国",
    "制作国",
    "country of origin",
    "country",
    "countries of origin",
}


def production_regions(raw):
    """Use production-country fields first, then Bangumi's curated public tags."""
    regions = set()
    for field in raw.get("infobox") or []:
        if str(field.get("key", "")).strip().casefold() not in _country_fields:
            continue
        values = field.get("value") or []
        for value in values if isinstance(values, list) else [values]:
            text = value.get("v", "") if isinstance(value, dict) else value
            if isinstance(text, str):
                for word in re.split(r"[/／、,，;；&＆+・|]", text):
                    name = word.strip().casefold()
                    if name in _region_codes:
                        regions.add(_region_codes[name])
    if not regions:
        regions = {
            _region_codes[tag]
            for value in raw.get("meta_tags") or []
            if isinstance(value, str)
            and (tag := value.strip().casefold()) in _region_codes
        }
        if not regions and any(
            tag in ("欧美", "歐美", "欧洲", "歐洲")
            for tag in raw.get("meta_tags") or []
        ):
            regions.add("OTHER")
    return sorted(regions)


def to_card(raw):
    if raw.get("type") != 2 or raw.get("nsfw"):
        return None
    kind = _formats.get(raw.get("platform")) or _formats.get(raw.get("cat"))
    if not kind:
        return None
    rate = raw.get("rating") or {}
    votes = int(rate.get("total") or 0)
    score = rate.get("score") if votes else None
    images = raw.get("images") or {}
    image = images.get("common") or images.get("medium")
    if image and not image.startswith(("https://", "http://")):
        image = None
    alias = []
    for field in raw.get("infobox") or []:
        if field.get("key") not in ("别名", "別名", "英文名"):
            continue
        value = field.get("value", [])
        if isinstance(value, str):
            alias.append(value)
        elif isinstance(value, list):
            alias.extend(
                a["v"]
                for a in value
                if isinstance(a, dict) and isinstance(a.get("v"), str)
            )
    return dict(
        subject_id=int(raw["id"]),
        title=raw.get("name_cn") or raw.get("name") or str(raw["id"]),
        original_title=raw.get("name") or "",
        date=raw.get("date") or "",
        type=kind,
        regions=production_regions(raw),
        poster=image,
        score=float(score)
        if isinstance(score, (float, int)) and 0 < score <= 10
        else None,
        votes=votes,
        url=f"https://bgm.tv/subject/{int(raw['id'])}",
        aliases=alias,
        summary=raw.get("summary") or "",
        episode_count=raw.get("eps") or raw.get("total_episodes") or None,
    )


def year_page(config, year, offset):
    if namespace(config) == "demo":
        entries = fixtures.cards(year)
        return (
            entries[offset : offset + 50],
            len(entries),
            min(50, max(0, len(entries) - offset)),
        )
    result = http_json(
        "https://api.bgm.tv/v0/subjects",
        dict(type=2, year=year, limit=_page_size, offset=offset, sort="date"),
        config=config,
    )
    rows = result.get("data")
    if not isinstance(rows, list) or not isinstance(result.get("total"), int):
        raise CatalogError("Bangumi 年度条目响应格式有误", 502)
    parsed = [to_card(item) for item in rows]
    return (
        [card for card in parsed if card and card["date"][:4] == str(year)],
        result["total"],
        len(rows),
    )


def _pages(config, year, offset):
    # Commit contiguous results even when later pages finish out of order. A
    # short page or a changing total reanchors offsets to the actual response.
    pending = {}
    try:
        while True:
            future = pending.pop(offset, None)
            page = future.result() if future else year_page(config, year, offset)
            yield page
            _, total, count = page
            offset += count
            if offset >= total:
                return
            if not count:
                raise CatalogError("年度目录在分页完成前返回空页", 502)
            if count == _page_size and namespace(config) == "live":
                for page_offset in range(
                    offset, min(total, offset + 3 * _page_size), _page_size
                ):
                    if page_offset not in pending:
                        pending[page_offset] = _page_workers.submit(
                            year_page, config, year, page_offset
                        )
    finally:
        for future in pending.values():
            future.cancel()


def sync_year(root, config, year, stop_event=None):
    ns = namespace(config)
    with db_at(root) as con:
        prior = con.execute(
            "SELECT * FROM imports WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
    resumable = prior and prior["offset"] and prior["attempted"] > time.time() - 86400
    offset = prior["offset"] if resumable else 0
    total = prior["total"] if resumable else 0
    draft = json.loads(prior["draft"]) if resumable else {}
    if any("regions" not in card for card in draft.values()):
        offset, total, draft = 0, 0, {}
    try:
        for cards, total, count in _pages(config, year, offset):
            if stop_event is not None and stop_event.is_set():
                return
            for card in cards:
                draft[str(card["subject_id"])] = card
            offset += count
            if offset >= total:
                break
            if not count:
                raise CatalogError("年度目录在分页完成前返回空页", 502)
            with db_at(root) as con:
                con.execute(
                    "INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?,?,?)",
                    (ns, year, offset, total, compact(draft), "", time.time()),
                )
        now = time.time()
        values = list(draft.values())
        with db_at(root) as con:
            con.execute(
                "INSERT OR REPLACE INTO years VALUES(?,?,?,?,?)",
                (
                    ns,
                    year,
                    _snapshot_prefix + uuid4().hex,
                    now,
                    compact(values),
                ),
            )
            index_year_cards(con, ns, year, now, values)
            con.execute("DELETE FROM imports WHERE namespace=? AND year=?", (ns, year))
    except Exception as exc:
        message = (
            str(exc) if isinstance(exc, CatalogError) else "年度目录未完成，请稍后刷新"
        )
        with db_at(root) as con:
            con.execute(
                "INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?,?,?)",
                (ns, year, offset, total, compact(draft), message, time.time()),
            )


def _year_is_current(root, ns, year, bundled_updated):
    now = time.time()
    with db_at(root) as con:
        row = con.execute(
            "SELECT updated,version FROM years WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
        job = con.execute(
            "SELECT error,attempted FROM imports WHERE namespace=? AND year=?",
            (ns, year),
        ).fetchone()
        schedule = con.execute(
            "SELECT interval_days FROM catalog_schedule WHERE namespace=?", (ns,)
        ).fetchone()
    ttl = (schedule["interval_days"] if schedule else 7) * 86400
    return bool(
        bundled_updated + ttl > now
        or (
            row
            and row["version"].startswith(_snapshot_prefix)
            and row["updated"] + ttl > now
        )
        or (job and job["error"] and job["attempted"] + 60 > now)
    )


def refresh(root, config, year, force, bundled_updated=0, *, stop_event=None):
    ns = namespace(config)
    key = (str(root), ns, year)
    with _state_lock:
        gate = _refresh_locks.setdefault(key, threading.Lock())
    # 同一年的查缓存和登记任务必须连续，否则刚完成的同步可能被旧快照再次触发。
    with gate:
        with _state_lock:
            if key in _active:
                return _active[key]
        if not force and _year_is_current(root, ns, year, bundled_updated):
            return
        with _state_lock:
            done = _active[key] = threading.Event()

    def run():
        try:
            if stop_event is None:
                sync_year(root, config, year)
            else:
                sync_year(root, config, year, stop_event=stop_event)
        finally:
            with _state_lock:
                _active.pop(key, None)
                done.set()

    if ns == "demo":
        run()
    else:
        _year_workers.submit(run)
    return done


_SUBJECT_TTL = 24 * 3600


def subject(root, config, subject_id, *, offline=False):
    """One Bangumi card. ``offline`` only reads local caches and never asks Bangumi."""
    if not isinstance(subject_id, int) or not 1 <= subject_id <= 999_999_999_999:
        raise CatalogError("条目 ID 无效", 422)
    ns = namespace(config)
    with db_at(root) as con:
        row = con.execute(
            "SELECT card FROM subjects WHERE namespace=? AND subject_id=?",
            (ns, subject_id),
        ).fetchone()
        if not row:
            # 兼容测试或外部直接写入 years 表而未维护 subjects 索引的场景。
            unindexed = con.execute(
                """SELECT 1 FROM years y
                   WHERE y.namespace=? AND y.cards NOT IN ('', '[]')
                     AND NOT EXISTS(
                         SELECT 1 FROM subjects s
                         WHERE s.namespace=y.namespace AND s.year=y.year
                     )
                   LIMIT 1""",
                (ns,),
            ).fetchone()
            if unindexed:
                row = con.execute(
                    """
                  SELECT j.value FROM years, json_each(years.cards) j
                  WHERE namespace=? AND json_extract(j.value,'$.subject_id')=? ORDER BY updated DESC LIMIT 1
                """,
                    (ns, subject_id),
                ).fetchone()
        if not row:
            row = con.execute(
                """SELECT j.value FROM imports, json_each(imports.draft) j
                   WHERE namespace=? AND j.key=? ORDER BY attempted DESC LIMIT 1""",
                (ns, str(subject_id)),
            ).fetchone()
    if row:
        return json.loads(row[0])
    if namespace(config) == "demo":
        card = fixtures.subject(subject_id)
        if card:
            return card
        raise CatalogError("找不到演示条目", 404)
    local = bundled.subject(subject_id)
    if local is not None:
        return local
    # 往季番、续作这类不在本地海报墙里的条目：问过 Bangumi 一次就记一天，
    # 点进一部作品要读好几次条目，不必每次都现场去问。
    key = ["bangumi:subject-v1", subject_id]
    if offline:
        cached = metadata.memo_peek(config, key, _SUBJECT_TTL)
        if cached is None:
            raise CatalogError("本地没有该条目", 404)
        return cached

    def fetch():
        card = to_card(
            http_json(f"https://api.bgm.tv/v0/subjects/{subject_id}", config=config)
        )
        if not card:
            raise CatalogError("该条目不属于可浏览的动画类型", 404)
        return card

    return metadata.memo(config, key, fetch, ttl=_SUBJECT_TTL)


_LIFECYCLE_PRIORITY = {
    "tracking": 0,
    "aired": 1,
    "collecting": 2,
    "archived": 3,
}
_SOURCE_TIER_FILTERS = ("all", "bd", "dvd", "web", "unknown", "none")


def _today(library=None) -> date:
    # Local date, like the tracking schedule: right after midnight UTC+8 the UTC date
    # is still yesterday, and the airing wall would filter and highlight the wrong day.
    return local_today(getattr(library, "clock", None))


def get_source_overrides(root, ns: str, subject_ids) -> dict[int, str]:
    """Batch-read manual per-subject source overrides without N+1 queries."""
    ids = sorted({int(sid) for sid in subject_ids if sid is not None})
    if not ids:
        return {}
    found: dict[int, str] = {}
    with db_at(root) as conn:
        for offset in range(0, len(ids), 400):
            chunk = ids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT subject, tier FROM source_overrides WHERE namespace=? AND subject IN ({placeholders})",
                [ns, *chunk],
            ):
                tier = str(row["tier"] or "").strip().lower()
                if tier in {"bd", "dvd", "web"}:
                    found[int(row["subject"])] = tier
    return found


def _format_subject_library_state(enriched: dict, plex_status: dict) -> dict:
    data = {
        "subject_id": int(enriched["subject_id"]),
        "subject_title": str(enriched.get("title") or ""),
        "in_library": bool(enriched.get("in_library")),
        "plex_downloaded": bool(enriched.get("plex_downloaded")),
        "plex_count": int(enriched.get("plex_count") or 0),
        "plex_state": str(plex_status.get("state") or "unconfigured"),
        "plex_syncing": bool(plex_status.get("syncing")),
        "plex_source_tier": enriched.get("plex_source_tier"),
        "plex_source_reason": enriched.get("plex_source_reason"),
        "library_source": enriched.get("library_source"),
        "library_source_auto": enriched.get("library_source_auto"),
        "library_source_override": enriched.get("library_source_override"),
        "library_source_reason": enriched.get("library_source_reason"),
        "library_source_count": enriched.get("library_source_count"),
    }
    if enriched.get("_cross_entry"):
        data["cross_entry"] = enriched["_cross_entry"]
    if enriched.get("_episode_renumbering"):
        data["episode_renumbering"] = enriched["_episode_renumbering"]
    return data


def subject_library_state(
    root, config, subject_id, *, activity=None, library=None, card=None
) -> dict:
    """Resolve authoritative in-library & source-tier state for a single Bangumi subject."""
    target_card = card if card is not None else subject(root, config, subject_id)
    from .plex_matches import annotate

    plex_status, marked = annotate(root, config, [target_card], activity)
    enriched = _attach_library_state(root, marked, config, library)[0]
    return _format_subject_library_state(enriched, plex_status)


def linked_subjects_for_work(
    root,
    config,
    provider: str,
    kind: str,
    source_id: str,
    order: str = "aired",
    *,
    items=None,
    activity=None,
    library=None,
) -> list[dict]:
    """Read-only local reverse lookup of Bangumi subjects mapped to a TMDB/TVDB work."""
    ns = namespace(config)
    source_id = str(source_id)
    available = {it["key"] for it in items or ()} if ns == "demo" else set()
    candidates = {}
    manual = {}
    with db_at(root) as conn:
        for row in conn.execute(
            """SELECT subject, action, provider, ordering, kind, work_id, scope, checked
               FROM decisions WHERE namespace=? AND provider=? AND ordering=?
               AND (action='confirm' OR (kind=? AND work_id=?))""",
            (ns, provider, order, kind, source_id),
        ):
            sid = row["subject"]
            manual.setdefault(sid, []).append(row)
            if row["action"] == "confirm" and (row["kind"], row["work_id"]) == (kind, source_id):
                keys = [
                    str(e[0]) for e in inventory.safe_json_list(row["checked"]) if isinstance(e, list) and e
                ]
                if keys:
                    candidates[sid] = keys

        def add_mapping(sid, targets):
            rows = manual.get(sid, ())
            # 这个来源与集序已有人工选择，不能再从社区表补回另一个作品。
            if any(r["action"] == "confirm" for r in rows):
                return
            declared = target_groups(targets).get((kind, source_id))
            if not declared:
                return
            keys, _ = episode_keys(declared, items or ())
            keys = allowed_keys(rows, provider, order, kind, source_id, keys)
            if keys:
                candidates[sid] = [k for k in keys if k in available] if available else keys

        cards = {}
        if ns == "demo":
            for year in fixtures.years():
                for card in fixtures.cards(year):
                    cards[card["subject_id"]] = card
            if provider == "tmdb" and order == "aired":
                for sid, card in cards.items():
                    add_mapping(sid, fixtures.fixture_map(card))
        else:
            # In live mode, resolve titles/cards from local indexed tables without upstream calls.
            if provider == "tmdb" and order == "aired" and source_id.isdecimal():
                has_index = conn.execute("SELECT 1 FROM community_targets LIMIT 1").fetchone()
                if has_index:
                    for row in conn.execute(
                        """SELECT c.subject, c.payload
                           FROM community_targets t
                           JOIN community c ON c.subject = t.subject
                           WHERE t.kind=? AND t.target_id=?""",
                        (kind, source_id),
                    ):
                        add_mapping(row["subject"], json_dict(row["payload"]).get("targets") or ())
                else:
                    needle, needle_num = f'"{source_id}"', f":{source_id}"
                    for row in conn.execute("SELECT subject, payload FROM community"):
                        raw = row["payload"] or ""
                        if needle in raw or needle_num in raw:
                            add_mapping(row["subject"], json_dict(raw).get("targets") or ())
            if candidates:
                needed = set(candidates)
                ids = sorted(needed)
                for offset in range(0, len(ids), 400):
                    chunk = ids[offset : offset + 400]
                    marks = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT subject_id, card FROM subjects WHERE namespace=? AND subject_id IN ({marks})",
                        [ns, *chunk],
                    ):
                        card = json_dict(row["card"])
                        if card:
                            sid = int(row["subject_id"])
                            cards[sid] = card
                            needed.discard(sid)
                if needed and conn.execute(
                    """SELECT 1 FROM years y
                       WHERE y.namespace=? AND y.cards NOT IN ('', '[]')
                         AND NOT EXISTS(
                             SELECT 1 FROM subjects s
                             WHERE s.namespace=y.namespace AND s.year=y.year
                         )
                       LIMIT 1""",
                    (ns,),
                ).fetchone():
                    for row in conn.execute("SELECT cards FROM years WHERE namespace=?", (ns,)):
                        for card in inventory.safe_json_list(row["cards"]):
                            if isinstance(card, dict) and card.get("subject_id") in needed:
                                sid = card["subject_id"]
                                cards[sid] = card
                                needed.discard(sid)
                        if not needed:
                            break

    usable = [
        (sid, cards[sid], keys)
        for sid, keys in sorted(candidates.items())
        if keys and cards.get(sid, {}).get("title")
    ][:6]
    if not usable:
        return []
    from .plex_matches import annotate

    plex_status, marked = annotate(root, config, [c for _, c, _ in usable], activity)
    enriched = _attach_library_state(root, marked, config, library)
    return [
        {
            "subject_id": sid,
            "title": str(card.get("title") or ""),
            "keys": keys,
            "library_state": _format_subject_library_state(enr, plex_status),
        }
        for (sid, card, keys), enr in zip(usable, enriched)
    ]


def set_source_override(
    root, config, subject_id, tier: str, *, activity=None, library=None
) -> dict:
    """Persist or clear a manual BD/WEB override for a Bangumi subject (idempotent on same value)."""
    if not isinstance(subject_id, int) or not 1 <= subject_id <= 999_999_999_999:
        raise CatalogError("条目 ID 无效", 422)
    clean_tier = str(tier or "").strip().lower()
    if clean_tier not in {"auto", "bd", "dvd", "web"}:
        raise CatalogError("片源标注仅支持 auto、bd、dvd 或 web", 422)
    card = subject(root, config, subject_id)
    ns = namespace(config)
    changed = False
    with db_at(root) as conn:
        prev_row = conn.execute(
            "SELECT tier FROM source_overrides WHERE namespace=? AND subject=?",
            (ns, subject_id),
        ).fetchone()
        prev_tier = str(prev_row["tier"]).strip().lower() if prev_row else "auto"
        if prev_tier != clean_tier:
            changed = True
            if clean_tier == "auto":
                conn.execute(
                    "DELETE FROM source_overrides WHERE namespace=? AND subject=?",
                    (ns, subject_id),
                )
            else:
                conn.execute(
                    """INSERT OR REPLACE INTO source_overrides(namespace, subject, tier, updated)
                       VALUES(?,?,?,?)""",
                    (ns, subject_id, clean_tier, time.time()),
                )
    if changed and activity:
        note = (
            f"已将《{card.get('title', subject_id)}》片源恢复为自动识别"
            if clean_tier == "auto"
            else f"已将《{card.get('title', subject_id)}》片源手动标注为 {clean_tier.upper()}"
        )
        try:
            activity("source_override", note)
        except Exception:
            log_swallowed(log, "无法写入片源标注记录")
    state = subject_library_state(
        root, config, subject_id, activity=activity, library=library, card=card
    )
    # Pin returned override view consistently to this write in case of concurrent PUTs.
    written_override = None if clean_tier == "auto" else clean_tier
    state["library_source_override"] = written_override
    if state["in_library"] and written_override in {"bd", "dvd", "web"}:
        state["library_source"] = written_override
        state["library_source_reason"] = "manual"
        state["library_source_count"] = None
    return state


class _CollectionIndex(NamedTuple):
    """Non-deleted collections indexed for matching against wall cards."""

    by_subject: dict  # Bangumi subject id -> metas explicitly bound via link_source
    unbound_by_key: dict  # (work_kind, folded title, year) -> unbound metas
    by_work: dict  # (work_kind, "tmdb:<id>" / "tvdb:<id>") -> metas, bound or not
    meta_by_cid: dict


class _ScopedCollection(NamedTuple):
    """One matched collection's ledger summary, trimmed to the card's episode scope if needed."""

    trimmed: bool
    episode_tiers: dict
    episode_dests: dict
    published: int
    source_tier: str | None
    has_scoped_targets: bool


class _LocalInventory(NamedTuple):
    """App-ledger evidence a card gathers from all of its matched collections."""

    slot_entries: dict  # slot -> [(tier, dest, library_root)]
    fallback_published_count: int
    fallback_tiers: list
    best_badge: dict | None

    @property
    def published_count(self) -> int:
        return max(len(self.slot_entries), self.fallback_published_count)


class _PlexEvidence(NamedTuple):
    """Plex inventory annotated on a card; tier/count only count when Plex has the show."""

    downloaded: bool
    count: int
    tier: str | None
    reason: str | None
    slot_tiers: dict
    slot_files: dict


class _LibraryEvidence(NamedTuple):
    """Batch-loaded inputs shared by every card of one wall slice."""

    overrides: dict
    summaries: dict
    reports_by_cid: dict
    existing_roots: list
    paused: set  # 订阅已暂停的片单
    ready_slots: object  # meta -> 这张片单已就绪的集（播出集序）


def _collection_meta(row, work: dict) -> dict:
    """Decode one collection header into the identity and target facts used for matching."""
    targets = [t for t in inventory.safe_json_list(row["targets"]) if isinstance(t, dict)]
    work_kind = "movie" if work.get("kind") == "movie" else "tv"
    # 海报条目的范围和 Plex 的集都按播出集序数：剧集组片单的集换成它在播出集序里的集号再比。
    aired = aired_keys(targets)
    target_slots = set()
    target_seasons = set()
    for t in targets:
        key = t.get("key")
        if key:
            target_slots.add(inventory.key_to_slot(aired.get(key, key)))
        season = inventory.key_to_slot(aired[key])[0] if key in aired else t.get("season")
        if season not in (None, 0):
            try:
                target_seasons.add(int(season))
            except (ValueError, TypeError):
                pass
    if work_kind == "movie":
        target_slots.add("movie")
    col_ordering = (
        str(row["ordering"] or "aired") if "ordering" in row.keys() else "aired"
    )
    work_provider = str(work.get("provider") or "")
    work_sid = str(work.get("source_id") or "")
    return {
        "id": str(row["id"]),
        "kind": row["kind"] or "archive",
        "lifecycle": row["lifecycle"] or "collecting",
        "state": row["state"] or "active",
        "cancelled": bool(row["cancelled"]),
        "work_kind": work_kind,
        "ordering": col_ordering,
        "work_identity": (
            work_provider,
            work_kind,
            work_sid or fold(work.get("title") or ""),
        ),
        "work_order_identity": (
            work_provider,
            work_kind,
            work_sid,
            "aired" if targets and len(aired) == len(targets) else col_ordering,
        ),
        "aired_keys": aired,
        "work": work,
        "targets": targets,
        "target_count": len(targets),
        "target_slots": target_slots,
        "target_seasons": target_seasons,
        "library_root": row["library_root"] or "",
    }


def _unbound_fallback_keys(work: dict, meta: dict) -> list:
    """Title/year keys an unbound collection may match by; only movies and pure Season 1 qualify."""
    work_kind = meta["work_kind"]
    allow_fallback = work_kind == "movie" or meta["target_seasons"] == {1}
    year_str = str(work.get("year") or "")[:4]
    if not (allow_fallback and year_str):
        return []
    keys = []
    for name in (
        work.get("title"),
        work.get("original_title"),
        *(work.get("aliases") or []),
    ):
        folded = fold(name or "")
        if folded:
            keys.append((work_kind, folded, year_str))
    return keys


def _index_collection_headers(headers) -> _CollectionIndex:
    """Split collections into explicitly bound ones and title/year-indexed unbound ones."""
    by_subject = {}
    unbound_by_key = {}
    by_work = {}
    meta_by_cid = {}
    for row in headers:
        work = json_dict(row["work"])
        meta = _collection_meta(row, work)
        bound_sid = inventory.parse_subject_link(row["link_source"])
        meta["bound"] = bound_sid is not None
        meta_by_cid[meta["id"]] = meta
        for ident in inventory.work_identities(work):
            by_work.setdefault((meta["work_kind"], ident), []).append(meta)
        if bound_sid is not None:
            # Explicitly bound collections NEVER leak via title/year fallback to other subjects.
            by_subject.setdefault(bound_sid, []).append(meta)
            continue
        for key in _unbound_fallback_keys(work, meta):
            unbound_by_key.setdefault(key, []).append(meta)
    return _CollectionIndex(by_subject, unbound_by_key, by_work, meta_by_cid)


def _fallback_candidates(card: dict, year_str: str, unbound_by_key: dict) -> dict:
    """Unbound collections sharing the card's kind, release year and any folded title/alias."""
    card_kind = "movie" if card.get("type") == "Movie" else "tv"
    fallback_pool = {}
    for name in (
        card.get("title"),
        card.get("original_title"),
        *(card.get("aliases") or []),
    ):
        folded = fold(name or "")
        if not folded:
            continue
        for meta in unbound_by_key.get((card_kind, folded, year_str), ()):
            fallback_pool[meta["id"]] = meta
    return fallback_pool


def _match_card_collections(card: dict, scope, index: _CollectionIndex) -> list:
    """Collections a card may claim: its own first, else those of the same work covering its episodes."""
    return _own_collections(card, scope, index) or _covering_collections(card, scope, index)


def _covering_collections(card: dict, scope, index: _CollectionIndex) -> list:
    """同一作品里收了这个条目那几集的片单，哪怕绑在作品的另一季上。

    元数据站把几季并成一季时，一张片单就覆盖了几个 Bangumi 条目，却只能绑一个。只在条目的
    集段明确时才认，且之后只统计这一段（``_scoped_collection_view``）。绑了别的条目、又正好
    只收这几集的片单归那个条目，不算覆盖了几季。
    """
    if not scope or not scope.get("restricted"):
        return []
    kind = "movie" if card.get("type") == "Movie" else "tv"
    found = {}
    for provider, _, work_id, _ in scope["works"]:
        for meta in index.by_work.get((kind, f"{provider}:{work_id}"), ()):
            if meta["work_order_identity"] not in scope["works"]:
                continue
            covered = sum(inventory.slot_in_scope(slot, scope) for slot in meta["target_slots"])
            if covered and (not meta["bound"] or covered < len(meta["target_slots"])):
                found[meta["id"]] = meta
    return [(meta, False) for meta in found.values()]


def _own_collections(card: dict, scope, index: _CollectionIndex) -> list:
    """Bound collections first, then unambiguous title/year matches that touch the card's scope."""
    sid = card.get("subject_id")
    matches = []
    seen_cids = set()
    if sid is not None and sid in index.by_subject:
        for meta in index.by_subject[sid]:
            if meta["id"] not in seen_cids:
                seen_cids.add(meta["id"])
                matches.append((meta, True))
    year_str = str(card.get("date") or "")[:4]
    if not (year_str and index.unbound_by_key):
        return matches
    fallback_pool = _fallback_candidates(card, year_str, index.unbound_by_key)
    if scope and scope.get("rejections"):
        for cid, meta in list(fallback_pool.items()):
            provider, kind, work_id, order = meta["work_order_identity"]
            blocked = excluded_keys(scope["rejections"], provider, order, kind, work_id)
            # 只有同一作品已核实的剩余集段可以继续认领，不能凭同名恢复排除范围。
            verified = scope.get("slots") and meta["work_order_identity"] in scope["works"]
            if blocked is None or (blocked and not verified):
                del fallback_pool[cid]
    # Different works sharing a title and year are ambiguous: none of them match.
    if len({m["work_identity"] for m in fallback_pool.values()}) != 1:
        return matches
    for meta in fallback_pool.values():
        if meta["id"] in seen_cids:
            continue
        if scope and scope.get("restricted"):
            if not any(inventory.slot_in_scope(slot, scope) for slot in meta["target_slots"]):
                continue
        seen_cids.add(meta["id"])
        matches.append((meta, False))
    return matches


def _same_work_collections(card: dict, matches, index: _CollectionIndex) -> list:
    """同一作品里没有认领这个条目的片单，只用来核对 Plex 猜的片源。

    片单可能没绑定条目，或绑在作品的另一个条目上，但它记下的入库文件是什么片源不会因此改变。
    """
    if not inventory.has_weak_plex_guess(card.get("_plex_slot_files") or {}):
        return []
    claimed = {meta["id"] for meta, _ in matches}
    found = {
        meta["id"]: meta
        for key in card.get("_plex_ids") or ()
        for meta in index.by_work.get(key, ())
        if meta["id"] not in claimed
    }
    return list(found.values())


def _scoped_collection_view(meta: dict, is_direct: bool, scope, summary: dict) -> _ScopedCollection:
    """Trim a collection's ledger summary to the card's verified episode scope when it applies."""
    from ..media.ledger import summarize_tier

    aired = meta.get("aired_keys") or {}
    ep_tiers = {aired.get(k, k): t for k, t in (summary.get("episode_tiers") or {}).items()}
    ep_dests = {aired.get(k, k): d for k, d in (summary.get("episode_dests") or {}).items()}
    # Apply verified episode-scope trimming to both unbound collections AND direct-bound
    # collections on the same work+ordering (prevents whole-S01 / S02 bleed into Cour 1).
    trim_to_scope = bool(
        scope
        and scope.get("restricted")
        and (
            not is_direct
            or meta["work_order_identity"] in scope.get("works", ())
        )
    )
    if not trim_to_scope:
        return _ScopedCollection(
            False,
            ep_tiers,
            ep_dests,
            int(summary.get("published_count") or 0),
            summary.get("source_tier"),
            True,
        )
    scoped_ep_tiers = {
        k: t
        for k, t in ep_tiers.items()
        if inventory.slot_in_scope(inventory.key_to_slot(k), scope)
    }
    col_published = len(scoped_ep_tiers)
    col_source_tier = (
        summarize_tier(scoped_ep_tiers.values()) if scoped_ep_tiers else None
    )
    has_scoped_targets = any(
        inventory.slot_in_scope(slot, scope) for slot in meta["target_slots"]
    )
    return _ScopedCollection(
        True, scoped_ep_tiers, ep_dests, col_published, col_source_tier, has_scoped_targets
    )


def _collection_badge(meta: dict, view: _ScopedCollection, scope, reports_by_cid: dict):
    """Active archive_badge for one matched collection, or None when it cannot claim one."""
    # Cancelled ("停止跟踪") revokes active archive_badge while preserving library inventory.
    if meta["cancelled"] or not view.has_scoped_targets:
        return None
    report = reports_by_cid.get(meta["id"]) or {}
    raw_prog = report.get("progress")
    in_scope = sum(inventory.slot_in_scope(slot, scope) for slot in meta["target_slots"])
    if view.trimmed and (scope.get("slots") or in_scope < len(meta["target_slots"])):
        total_targets = in_scope
    else:
        total_targets = (
            int(raw_prog.get("total", meta["target_count"]))
            if isinstance(raw_prog, dict)
            else meta["target_count"]
        )
    return {
        "collection_id": meta["id"],
        "kind": meta["kind"],
        "lifecycle": meta["lifecycle"],
        "published": view.published,
        "total": total_targets,
        "source_tier": view.source_tier,
    }


def _ready_slots(root, config, reports_by_cid: dict):
    """按需算出一张片单已就绪的集，口径和片库的进度（readiness）相同；同一次请求里只算一遍。"""
    from .. import readiness

    known = {}
    index = []

    def ready_slots(meta: dict) -> list:
        if meta["id"] not in known:
            if not index:
                # 卡片刚按这份 Plex 快照标记过，这里只读现成的，不再触发同步。
                index.append(readiness.plex_index(root, config, cached_only=True))
            state = readiness.describe(
                {**meta, "report": reports_by_cid.get(meta["id"])}, by_id=index[0]
            )
            aired = meta["aired_keys"]
            known[meta["id"]] = [
                inventory.key_to_slot(aired.get(episode["key"], episode["key"]))
                for episode in state["episodes"]
                if episode["stage"] == "ready"
            ]
        return known[meta["id"]]

    return ready_slots


def _card_local_inventory(matches, scope, evidence: _LibraryEvidence) -> _LocalInventory:
    """Fold a card's matched collections into per-slot ledger entries, fallbacks and best badge."""
    summaries, reports_by_cid = evidence.summaries, evidence.reports_by_cid
    local_slot_entries: dict[object, list[tuple[str, str, str]]] = {}
    fallback_published_count = 0
    fallback_tiers = []
    best_badge = None
    best_rank = None
    best_match = None
    for meta, is_direct in matches:
        summary = summaries.get(meta["id"]) or {
            "installed_keys": [],
            "published_count": 0,
            "source_tier": None,
            "episode_tiers": {},
            "episode_dests": {},
        }
        effective = inventory.bound_scope(scope) if is_direct else scope
        view = _scoped_collection_view(meta, is_direct, effective, summary)
        if view.episode_tiers:
            for key, tier in view.episode_tiers.items():
                local_slot_entries.setdefault(inventory.key_to_slot(key), []).append(
                    (tier, str(view.episode_dests.get(key) or ""), meta["library_root"])
                )
        elif view.published > 0 and view.has_scoped_targets:
            fallback_published_count = max(fallback_published_count, view.published)
            if view.source_tier:
                fallback_tiers.append(view.source_tier)

        badge = _collection_badge(meta, view, effective, reports_by_cid)
        if badge is not None:
            rank = (_LIFECYCLE_PRIORITY.get(badge["lifecycle"], 99), -badge["published"])
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_badge = badge
                best_match = (meta, view, effective)
    if best_badge is not None:
        meta, view, effective = best_match
        best_badge["ready"] = sum(
            not view.trimmed or inventory.slot_in_scope(slot, effective)
            for slot in evidence.ready_slots(meta)
        )
        best_badge["paused"] = meta["lifecycle"] == "tracking" and meta["id"] in evidence.paused
    return _LocalInventory(
        local_slot_entries, fallback_published_count, fallback_tiers, best_badge
    )


def _plex_evidence(card: dict) -> _PlexEvidence:
    plex_dl = bool(card.get("plex_downloaded"))
    return _PlexEvidence(
        downloaded=plex_dl,
        count=int(card.get("plex_count") or 0) if plex_dl else 0,
        tier=card.get("plex_source_tier") if plex_dl else None,
        reason=card.get("plex_source_reason") if plex_dl else None,
        slot_tiers=card.get("_plex_slot_tiers") or {},
        slot_files=card.get("_plex_slot_files") or {},
    )


def _plex_slot_candidates(slot, plex: _PlexEvidence) -> list:
    """Plex (file, tier, reason) rows for one slot; tier-only slots get a synthetic reason."""
    if slot in plex.slot_files:
        return plex.slot_files[slot]
    if slot in plex.slot_tiers:
        p_t = plex.slot_tiers[slot]
        p_r = plex.reason if p_t in {"bd", "dvd", "web"} and plex.reason else (
            f"filename_{p_t}" if p_t in {"bd", "dvd", "web"} else "unknown"
        )
        return [("", p_t, p_r)]
    return []


def _merge_slot_sources(
    local_slot_entries: dict, plex: _PlexEvidence, existing_roots: list, ledger_files: list
):
    """Reconcile local ledger and Plex evidence for each episode or movie."""
    known_files = inventory.ledger_entries_for_plex_files(
        plex.slot_files, local_slot_entries, ledger_files
    )
    return {
        slot: inventory.reconcile_slot_sources(
            [*local_slot_entries.get(slot, ()), *known_files.get(slot, ())],
            _plex_slot_candidates(slot, plex),
            existing_roots,
        )
        for slot in plex.slot_tiers.keys() | local_slot_entries.keys()
    }


def _proven_source_count(library_source, library_source_reason, merged_slots, local, plex):
    """Per-source episode count, exposed only when every in-library episode is proven to match."""
    # Never pair the Plex total count with a local tier.
    total_in_library = max(len(merged_slots), plex.count, local.published_count)
    if library_source not in {"bd", "dvd", "web"} or library_source_reason == "manual":
        return None
    if merged_slots:
        proven = sum(1 for t, _ in merged_slots.values() if t == library_source)
        return proven if proven > 0 and proven == total_in_library else None
    if local.fallback_published_count > 0 and plex.count == 0:
        return local.fallback_published_count
    return None


def _ledger_files(metas, summaries: dict) -> list[tuple[str, str, str]]:
    """Every published file these collections recorded, as (tier, dest, library_root)."""
    files = []
    for meta in metas:
        summary = summaries.get(meta["id"]) or {}
        dests = summary.get("episode_dests") or {}
        files.extend(
            (tier, str(dests[key]), meta["library_root"])
            for key, tier in (summary.get("episode_tiers") or {}).items()
            if dests.get(key)
        )
    return files


def _card_library_entry(
    card: dict, scope, matches, same_work, evidence: _LibraryEvidence
) -> dict:
    """Aggregate active badge + file-reconciled local/Plex inventory for one card."""
    local = _card_local_inventory(matches, scope, evidence)
    plex = _plex_evidence(card)
    in_library = local.published_count > 0 or plex.downloaded
    merged_slots = _merge_slot_sources(
        local.slot_entries,
        plex,
        evidence.existing_roots,
        _ledger_files(same_work, evidence.summaries),
    )
    reasons = list(merged_slots.values())
    reasons.extend((tier, "app_ledger") for tier in local.fallback_tiers)
    if not merged_slots and plex.tier in {"bd", "dvd", "web", "mixed"}:
        reasons.append((plex.tier, plex.reason or f"filename_{plex.tier}"))
    auto_source, auto_reason = inventory.source_from_evidence(reasons, in_library)

    manual_override = evidence.overrides.get(card.get("subject_id"))
    if in_library and manual_override in {"bd", "dvd", "web"}:
        library_source = manual_override
        library_source_reason = "manual"
    else:
        library_source = auto_source
        library_source_reason = auto_reason

    entry = {
        **card,
        "in_library": in_library,
        "library_source": library_source,
        "library_source_auto": auto_source,
        "library_source_override": manual_override,
        "library_source_reason": library_source_reason,
        "library_source_count": _proven_source_count(
            library_source, library_source_reason, merged_slots, local, plex
        ),
    }
    if local.best_badge is not None:
        entry["archive_badge"] = local.best_badge
    return entry


def _attach_library_state(root, cards, config=None, library=None):
    """Attach archive_badge, in_library, library_source, override, reason, and proven count."""
    if not cards:
        return []
    overrides = get_source_overrides(
        root,
        namespace(config or {}),
        [c.get("subject_id") for c in cards if c.get("subject_id") is not None],
    )
    index = _index_collection_headers(inventory.load_collection_headers(root, library))
    scopes = (
        inventory.card_episode_scopes(root, config, cards)
        if (index.by_subject or index.unbound_by_key)
        else {}
    )

    # Phase 1: Lightweight identity matching across cards (zero report decoding yet).
    card_matches = []
    matched_cids = set()
    for card in cards:
        scope = scopes.get(card.get("subject_id"))
        matches = _match_card_collections(card, scope, index)
        same_work = _same_work_collections(card, matches, index)
        matched_cids.update(meta["id"] for meta, _ in matches)
        matched_cids.update(meta["id"] for meta in same_work)
        card_matches.append((card, scope, matches, same_work))

    # Phase 2: Batch-fetch reports & ledger ONLY for matched collections.
    known_roots = known_media_roots(config)
    existing_roots = inventory.existing_root_prefixes(known_roots)
    reports_by_cid, summaries = inventory.load_matched_reports_and_summaries(
        root, library, matched_cids, index.meta_by_cid, known_roots
    )
    evidence = _LibraryEvidence(
        overrides,
        summaries,
        reports_by_cid,
        existing_roots,
        inventory.paused_subscriptions(root, library) if matched_cids else set(),
        _ready_slots(root, config or {}, reports_by_cid),
    )

    # Phase 3: Aggregate active badge + file-reconciled local/Plex inventory per card.
    with inventory.stat_batch():
        return [
            _card_library_entry(card, scope, matches, same_work, evidence)
            for card, scope, matches, same_work in card_matches
        ]


def _matches_source_tier(card, source_tier):
    if source_tier == "all":
        return True
    src = card.get("library_source")
    if source_tier == "bd":
        return src in {"bd", "mixed"}
    if source_tier == "dvd":
        return src == "dvd"
    if source_tier == "web":
        return src in {"web", "mixed"}
    if source_tier == "unknown":
        return src == "unknown"
    if source_tier == "none":
        return not card.get("in_library")
    return True


_CARD_FIELDS = (
    "subject_id",
    "title",
    "original_title",
    "date",
    "type",
    "score",
    "votes",
    "regions",
    "plex_downloaded",
    "plex_count",
    "plex_watched",
    "plex_open",
    "plex_source_tier",
    "plex_source_reason",
    "in_library",
    "library_source",
    "library_source_auto",
    "library_source_override",
    "library_source_reason",
    "library_source_count",
    "archive_badge",
    "weekday",
    "bangumi",
    "favorited_at",
)


def _sort_key(sort):
    def key(c):
        if sort.startswith("score"):
            sign = -1 if sort == "score_desc" else 1
            return (
                c["score"] is None,
                sign * (c["score"] or 0),
                -c["votes"],
                c["subject_id"],
            )
        if sort == "votes_desc":
            return (-c["votes"], c["subject_id"])
        digits = "".join(ch for ch in str(c.get("date") or "") if ch.isdigit())
        numeric_date = int(digits.ljust(8, "0")[:8]) if digits else 0
        return (-numeric_date if sort == "date_desc" else numeric_date, c["subject_id"])

    return key


def _visible(page_cards):
    return [
        {k: v for k, v in card.items() if k in _CARD_FIELDS}
        | {"poster": card.get("poster")}
        for card in page_cards
    ]


class _WallQuery(NamedTuple):
    """Validated, normalised poster-wall filters."""

    year: int
    picked: set  # months 1-12; empty means all
    categories: set  # lower-case tv/web/movie/ova; empty means all
    region: str
    score_min: float | None
    score_max: float | None
    votes_min: int
    sort: str
    downloaded: str
    source_tier: str
    bangumi: str  # Bangumi 收藏筛选，由 bangumi.mark_cards 校验
    favorite: str


class _WallSnapshot(NamedTuple):
    """The archive a wall request reads from, and how complete and fresh it is."""

    archive: object  # bundled seed dict, local `years` row, or None
    version: str | None
    status: str
    error: str
    region_refresh: bool
    complete: bool
    preview: bool
    rows: list


def _parse_wall_query(
    *,
    year,
    months,
    types,
    score_min,
    score_max,
    votes_min,
    sort,
    cursor,
    region,
    page,
    downloaded,
    source_tier,
    bangumi,
    favorite,
) -> _WallQuery:
    """Validate and normalise wall filters, reporting the first invalid one in a fixed order."""
    if downloaded not in ("all", "yes", "no"):
        raise CatalogError("Plex 下载状态筛选无效")
    if source_tier not in _SOURCE_TIER_FILTERS:
        raise CatalogError("入库片源筛选无效")
    try:
        picked = {int(m) for m in months.split(",") if m}
    except ValueError:
        raise CatalogError("月份必须为 1 至 12 的整数") from None
    categories = {v.strip().lower() for v in types.split(",") if v.strip()}
    region = region.upper()
    if region not in {*_area_names, "ALL", "UNKNOWN"}:
        raise CatalogError("动画地区无效")
    if not picked.issubset(range(1, 13)) or not categories.issubset(
        {"tv", "web", "movie", "ova"}
    ):
        raise CatalogError("月份或动画类型无效")
    if score_max is not None and score_min is not None and score_min > score_max:
        raise CatalogError("最低评分不能高于最高评分")
    if sort not in ("score_desc", "score_asc", "date_desc", "date_asc", "votes_desc"):
        raise CatalogError("排序方式无效")
    if page < 1 or (cursor and page != 1):
        raise CatalogError("页码必须为正数，且不能与游标同时指定")
    return _WallQuery(
        year,
        picked,
        categories,
        region,
        score_min,
        score_max,
        votes_min,
        sort,
        downloaded,
        source_tier,
        bangumi,
        favorite,
    )


def _read_year_state(root, ns, year, today):
    """Mark recent years as watched, then read the year's local archive row and import job."""
    with db_at(root) as con:
        if year >= today.year - 1 and not con.execute(
            "SELECT 1 FROM catalog_watched WHERE namespace=? AND year=?", (ns, year)
        ).fetchone():
            con.execute("INSERT OR IGNORE INTO catalog_watched VALUES(?,?)", (ns, year))
        archive = con.execute(
            "SELECT * FROM years WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
        job = con.execute(
            "SELECT * FROM imports WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
    return archive, job


_YEAR_ROWS_CACHE: dict[tuple, list] = {}
_YEAR_ROWS_LOCK = threading.Lock()


def _cached_year_rows(root, ns, year, archive) -> list:
    key = (str(root), ns, int(year), archive["version"], archive["updated"])
    with _YEAR_ROWS_LOCK:
        cached = _YEAR_ROWS_CACHE.get(key)
        if cached is not None:
            return cached
    rows = json.loads(archive["cards"])
    with _YEAR_ROWS_LOCK:
        _YEAR_ROWS_CACHE[key] = rows
        if len(_YEAR_ROWS_CACHE) > 32:
            _YEAR_ROWS_CACHE.pop(next(iter(_YEAR_ROWS_CACHE)))
    return rows


def _resolve_wall_snapshot(seed, archive, job, active, region, *, root=None, ns=None, year=None) -> _WallSnapshot:
    """Prefer a newer bundled seed, then derive status, completeness and preview rows."""
    error = (job["error"] if job else "") or ""
    if seed and (
        not archive
        or not archive["version"].startswith(_snapshot_prefix)
        or seed["updated"] > archive["updated"]
    ):
        archive = seed
    version = archive["version"] if archive else None
    status = (
        ("stale" if error or active else "ready")
        if archive
        else ("syncing" if active or not error else "error")
    )
    legacy = bool(archive and not version.startswith(_snapshot_prefix))
    region_refresh = legacy and region != "ALL"
    if region_refresh:
        status = "stale" if error else "syncing"
    # Retain the old archive for “全部”; legacy rows have no region evidence.
    complete = bool(archive and not region_refresh)
    if not complete:
        rows = []
    elif archive is seed:
        rows = archive["rows"]
    elif root is not None and ns is not None and year is not None:
        rows = _cached_year_rows(root, ns, year, archive)
    else:
        rows = json.loads(archive["cards"])
    preview = (
        (not archive or region_refresh)
        and active
        and bool(job and job["offset"] and not error)
    )
    if preview:
        rows = [card for card in json.loads(job["draft"]).values() if "regions" in card]
    return _WallSnapshot(
        archive, version, status, error, region_refresh, complete, preview, rows
    )


def _wall_row_matches(card, query: _WallQuery) -> bool:
    """Month, type, region, score and vote filters for one snapshot row."""
    when, score = card["date"], card["score"]
    if query.picked and (
        not re.match(r"^\d{4}-\d{2}", when) or int(when[5:7]) not in query.picked
    ):
        return False
    if query.categories and card["type"].lower() not in query.categories:
        return False
    areas = card.get("regions", [])
    if query.region != "ALL" and not (
        query.region in areas or query.region == "UNKNOWN" and not areas
    ):
        return False
    if (query.score_min is not None and (score is None or score < query.score_min)) or (
        query.score_max is not None and (score is None or score > query.score_max)
    ):
        return False
    if card["votes"] < query.votes_min:
        return False
    return True


def set_favorite(root, config, subject_id, favorite, library):
    """只认本地目录、同步预览或放送日历中已知的条目，收藏无需访问 Bangumi。"""
    if favorite:
        with _airing_lock:
            cached = _airing_cache.get((str(root), namespace(config)))
        if not cached or not any(c["subject_id"] == subject_id for c in cached[1]):
            subject(root, config, subject_id, offline=True)
    with library.store.tx() as run:
        if favorite:
            run(
                "INSERT OR IGNORE INTO subject_favorites(subject_id, favorited_at) VALUES (?, ?)",
                (subject_id, library.utcnow()),
            )
            stamp = run(
                "SELECT favorited_at FROM subject_favorites WHERE subject_id=?", (subject_id,)
            ).scalar_one()
        else:
            run("DELETE FROM subject_favorites WHERE subject_id=?", (subject_id,))
            stamp = None
    return {"subject_id": subject_id, "favorited_at": stamp}


def _mark_favorites(root, library, cards, favorite):
    """分页前批量读取本地收藏，不修改年度快照和放送日历的共享卡片。"""
    if not cards:
        return []
    sql = """SELECT subject_id, favorited_at FROM subject_favorites
             WHERE subject_id IN (SELECT value FROM json_each(?))"""
    args = (compact([card["subject_id"] for card in cards]),)
    if library is not None:
        rows = library.store.all(sql, args)
    else:
        with readonly_library(root) as conn:
            rows = conn.execute(sql, args).fetchall() if conn else []
    stamps = {row["subject_id"]: row["favorited_at"] for row in rows}
    return [
        {**card, "favorited_at": stamps.get(card["subject_id"])}
        for card in cards
        if favorite == "all" or (card["subject_id"] in stamps) == (favorite == "yes")
    ]


def _annotate_wall_cards(root, config, cards, query: _WallQuery, activity, library):
    """Mark Plex, library and Bangumi collection state, applying each one's filter after it."""
    from .plex_matches import annotate

    cards = _mark_favorites(root, library, cards, query.favorite)
    plex_status, cards = annotate(root, config, cards, activity)
    if query.downloaded != "all":
        cards = [
            card for card in cards if card.get("plex_downloaded") is (query.downloaded == "yes")
        ]
    cards = _attach_library_state(root, cards, config, library)
    if query.source_tier != "all":
        cards = [
            card for card in cards if _matches_source_tier(card, query.source_tier)
        ]
    from ..bangumi import mark_cards

    cards = mark_cards(root, config, cards, query.bangumi)
    return plex_status, cards


def _wall_signature(query: _WallQuery, version, plex_status, config, cards) -> str:
    """Fingerprint of everything that shapes the sorted result; cursors expire when it changes."""
    membership_digest = (
        hashlib.sha256(
            compact([c["subject_id"] for c in cards]).encode()
        ).hexdigest()[:16]
        if query.source_tier != "all" or query.favorite != "all" or query.bangumi != "all"
        else None
    )
    return hashlib.sha256(
        compact(
            [
                query.year,
                sorted(query.picked),
                sorted(query.categories),
                query.region,
                query.score_min,
                query.score_max,
                query.votes_min,
                query.sort,
                version,
                query.downloaded,
                query.source_tier,
                query.bangumi,
                query.favorite,
                plex_status.get("updated")
                if (query.downloaded != "all" or query.source_tier != "all")
                else None,
                sorted((config.get("plex_section_tiers") or {}).items())
                if (query.source_tier != "all" and isinstance(config, dict))
                else None,
                membership_digest,
            ]
        ).encode()
    ).hexdigest()


def _cursor_position(cursor, signature, cards, key, limit):
    """(index, page) just after the cursor's card; any mismatch means the result changed."""
    try:
        token = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if token["signature"] != signature:
            raise ValueError
        index = next(
            i + 1 for i, c in enumerate(cards) if list(key(c)) == token["key"]
        )
        return index, index // limit + 1
    except (ValueError, KeyError, TypeError, StopIteration, UnicodeError):
        raise CatalogError("快照或筛选条件已改变，请从第一页继续", 409) from None


def _encode_cursor(signature, last_key) -> str:
    return base64.urlsafe_b64encode(
        compact(dict(signature=signature, key=last_key)).encode()
    ).decode()


def _wall_message(error, region_refresh, active) -> str:
    return error or (
        "正在补全年度地区资料"
        if region_refresh and active
        else "正在同步年度目录"
        if active
        else ""
    )


def listed(
    root,
    config,
    *,
    year,
    months,
    types,
    score_min,
    score_max,
    votes_min,
    sort,
    limit,
    cursor,
    force,
    region="JP",
    page=1,
    downloaded="all",
    source_tier="all",
    bangumi="all",
    favorite="all",
    activity=None,
    library=None,
):
    """One page of a year's poster wall, filtered, library-annotated and cursor-paginated."""
    query = _parse_wall_query(
        year=year,
        months=months,
        types=types,
        score_min=score_min,
        score_max=score_max,
        votes_min=votes_min,
        sort=sort,
        cursor=cursor,
        region=region,
        page=page,
        downloaded=downloaded,
        source_tier=source_tier,
        bangumi=bangumi,
        favorite=favorite,
    )
    ns = namespace(config)
    today = _today(library)
    seed = bundled.year(year) if ns == "live" else None
    refresh(root, config, year, force, seed["updated"] if seed else 0)
    archive, job = _read_year_state(root, ns, year, today)
    with _state_lock:
        active = (str(root), ns, year) in _active
    snap = _resolve_wall_snapshot(
        seed, archive, job, active, query.region, root=root, ns=ns, year=year
    )

    filtered = [card for card in snap.rows if _wall_row_matches(card, query)]
    key = _sort_key(sort)
    defer_annotate = (
        query.downloaded == "all"
        and query.source_tier == "all"
        and query.bangumi == "all"
        and query.favorite == "all"
    )
    if defer_annotate:
        filtered.sort(key=key)
        signature = _wall_signature(query, snap.version, {}, config, filtered)
    else:
        plex_status, filtered = _annotate_wall_cards(
            root, config, filtered, query, activity, library
        )
        filtered.sort(key=key)
        signature = _wall_signature(query, snap.version, plex_status, config, filtered)

    total_pages = (len(filtered) + limit - 1) // limit if snap.complete else None
    page_number = min(page, max(1, total_pages or 1))
    index = (page_number - 1) * limit
    if cursor:
        index, page_number = _cursor_position(cursor, signature, filtered, key, limit)
    page_cards = filtered[index : index + limit]
    next_cursor = None
    if not snap.preview and page_cards and index + len(page_cards) < len(filtered):
        next_cursor = _encode_cursor(signature, key(page_cards[-1]))
    if defer_annotate:
        plex_status, page_cards = _annotate_wall_cards(
            root, config, page_cards, query, activity, library
        )
    visible = _visible(page_cards)
    return dict(
        items=[] if snap.preview else visible,
        preview_items=visible if snap.preview else [],
        complete=snap.complete,
        page=page_number,
        total_pages=total_pages,
        total=0 if snap.preview else len(filtered),
        next_cursor=next_cursor,
        snapshot=snap.version,
        status=snap.status,
        plex=plex_status,
        bangumi_linked=bool(str(config.get("bangumi_token") or "").strip()),
        updated_at=datetime.fromtimestamp(snap.archive["updated"], UTC).isoformat()
        if snap.archive
        else None,
        syncing=active,
        message=_wall_message(snap.error, snap.region_refresh, active),
        progress={"read": job["offset"], "total": job["total"]} if job else None,
    )


# --- 当季在播：Bangumi 每日放送 ---

_AIRING_TTL = 1800
_AIRING_WINDOW_DAYS = 365
_airing_cache = {}
_airing_lock = threading.Lock()
_airing_refreshing = set()
_airing_inflight = {}


def _https_image(url):
    if isinstance(url, str) and url.startswith("http://lain.bgm.tv/"):
        return "https://" + url[len("http://") :]
    return url if isinstance(url, str) and url.startswith("https://") else None


def _snapshot_cards(root, ns, year):
    """Published year cards (local snapshot, else the bundled seed) used to enrich the calendar."""
    with db_at(root) as con:
        row = con.execute(
            "SELECT version, updated, cards FROM years WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
    if row and row["version"].startswith(_snapshot_prefix):
        return _cached_year_rows(root, ns, year, row)
    seed = bundled.year(year) if ns == "live" else None
    if seed:
        return seed["rows"]
    return _cached_year_rows(root, ns, year, row) if row else []


def _calendar_cards(config):
    rows = http_json("https://api.bgm.tv/calendar", config=config, timeout=15)
    if not isinstance(rows, list):
        raise CatalogError("Bangumi 每日放送响应格式有误", 502)
    cards = {}
    for day in rows:
        for item in (day or {}).get("items") or []:
            if not isinstance(item, dict) or item.get("type") != 2 or not item.get("id"):
                continue
            rate = item.get("rating") or {}
            votes = int(rate.get("total") or 0)
            score = rate.get("score") if votes else None
            images = item.get("images") or {}
            cards[int(item["id"])] = dict(
                subject_id=int(item["id"]),
                title=item.get("name_cn") or item.get("name") or str(item["id"]),
                original_title=item.get("name") or "",
                date=item.get("air_date") or "",
                weekday=item.get("air_weekday"),
                type="TV",
                regions=[],
                poster=_https_image(images.get("common") or images.get("large")),
                score=float(score)
                if isinstance(score, (int, float)) and 0 < score <= 10
                else None,
                votes=votes,
                aliases=[],
                enriched=False,
            )
    return list(cards.values())


def _demo_calendar_cards(today):
    cards = []
    for card in fixtures.calendar(today):
        try:
            aired = date.fromisoformat(card["date"])
        except ValueError:
            continue
        cards.append({**card, "weekday": aired.isoweekday(), "enriched": True})
    return cards


def _airing_source(root, config, ns, force, *, today=None):
    """The calendar, enriched. An outdated one is served while a fresh one is fetched:
    the home page and 当季在播 should not wait on Bangumi every half hour."""
    today = today or local_today()
    cache_key = (str(root), ns)
    waiter = None
    leader = None
    with _airing_lock:
        cached = _airing_cache.get(cache_key)
        fresh = bool(
            cached and cached[2] == today and cached[0] > time.time() - _AIRING_TTL
        )
        # The demo calendar is built locally and follows the day, so it is never served old.
        if cached and not force and (fresh or ns == "live"):
            if not fresh and cache_key not in _airing_refreshing:
                _airing_refreshing.add(cache_key)
                threading.Thread(
                    target=_refresh_airing,
                    args=(root, dict(config), ns, today),
                    daemon=True,
                    name="airing-calendar",
                ).start()
            return cached[1], cached[0]
        if not force and cache_key in _airing_inflight:
            waiter = _airing_inflight[cache_key]
        else:
            leader = _airing_inflight[cache_key] = threading.Event()
    if waiter is not None:
        waiter.wait(timeout=20)
        with _airing_lock:
            cached = _airing_cache.get(cache_key)
            if cached and (cached[2] == today or ns == "live"):
                return cached[1], cached[0]
        return _read_airing(root, config, ns, today)
    try:
        return _read_airing(root, config, ns, today)
    finally:
        with _airing_lock:
            if _airing_inflight.get(cache_key) is leader:
                _airing_inflight.pop(cache_key, None)
            leader.set()


def airing_now(root, config, *, library=None):
    """Shows on the broadcast calendar that are still airing, from what has been read already.

    For pages that are polled (订阅): a calendar not read yet is fetched in the background
    and this call returns nothing, instead of waiting on Bangumi.
    """
    ns = namespace(config)
    today = _today(library)
    key = (str(root), ns)
    if ns != "demo":
        with _airing_lock:
            start = key not in _airing_cache and key not in _airing_refreshing
            if start:
                _airing_refreshing.add(key)
            missing = key not in _airing_cache
        if start:
            threading.Thread(
                target=_refresh_airing,
                args=(root, dict(config), ns, today),
                daemon=True,
                name="airing-calendar",
            ).start()
        if missing:
            return []
    cards, _ = _airing_source(root, config, ns, False, today=today)
    oldest = date.fromordinal(today.toordinal() - _AIRING_WINDOW_DAYS).isoformat()
    newest = date.fromordinal(today.toordinal() + 14).isoformat()
    return [
        card
        for card in cards
        if re.match(r"^\d{4}-\d{2}-\d{2}$", card.get("date") or "")
        and oldest <= card["date"] <= newest
    ]


def _refresh_airing(root, config, ns, today):
    try:
        _read_airing(root, config, ns, today)
    except CatalogError:
        pass  # The old calendar stays; the next request tries again.
    finally:
        with _airing_lock:
            _airing_refreshing.discard((str(root), ns))


def _read_airing(root, config, ns, today):
    cards = _demo_calendar_cards(today) if ns == "demo" else _calendar_cards(config)
    # Region, format and the regular poster come from the year snapshots, which the
    # calendar endpoint does not carry. Shows that began last year are still airing.
    known = {}
    for year in (today.year - 1, today.year):
        for card in _snapshot_cards(root, ns, year):
            known[card["subject_id"]] = card
    merged = []
    for card in cards:
        base = known.get(card["subject_id"])
        if base is not None:
            card = {
                **card,
                "type": base.get("type") or card["type"],
                "regions": base.get("regions") or [],
                "poster": base.get("poster") or card["poster"],
                "aliases": base.get("aliases") or [],
                "episode_count": base.get("episode_count"),
                "enriched": True,
            }
        merged.append(card)
    fetched = time.time()
    with _airing_lock:
        _airing_cache[(str(root), ns)] = (fetched, merged, today)
    return merged, fetched


def airing(
    root,
    config,
    *,
    types,
    region,
    score_min,
    score_max,
    votes_min,
    sort,
    limit,
    page=1,
    weekday=None,
    downloaded="all",
    source_tier="all",
    bangumi="all",
    favorite="all",
    force=False,
    activity=None,
    library=None,
    today=None,
):
    """Anime on Bangumi's daily broadcast calendar that started within the last year."""
    if downloaded not in ("all", "yes", "no"):
        raise CatalogError("Plex 下载状态筛选无效")
    if source_tier not in _SOURCE_TIER_FILTERS:
        raise CatalogError("入库片源筛选无效")
    categories = {v.strip().lower() for v in types.split(",") if v.strip()}
    region = region.upper()
    if region not in {*_area_names, "ALL", "UNKNOWN"}:
        raise CatalogError("动画地区无效")
    if not categories.issubset({"tv", "web", "movie", "ova"}):
        raise CatalogError("动画类型无效")
    if weekday is not None and weekday not in range(1, 8):
        raise CatalogError("放送星期须为 1 至 7")
    if score_max is not None and score_min is not None and score_min > score_max:
        raise CatalogError("最低评分不能高于最高评分")
    if sort not in ("score_desc", "score_asc", "date_desc", "date_asc", "votes_desc"):
        raise CatalogError("排序方式无效")
    ns = namespace(config)
    today = today or _today(library)
    cards, fetched = _airing_source(root, config, ns, force, today=today)
    oldest = date.fromordinal(today.toordinal() - _AIRING_WINDOW_DAYS).isoformat()
    # The calendar also lists shows premiering later this week.
    newest = date.fromordinal(today.toordinal() + 14).isoformat()
    filtered = []
    for card in cards:
        when, score = card["date"], card["score"]
        # Long-running shows such as decades-old weeklies are not 新番.
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", when) or not oldest <= when <= newest:
            continue
        if weekday is not None and card.get("weekday") != weekday:
            continue
        if categories and card["type"].lower() not in categories:
            continue
        areas = card.get("regions", [])
        if region != "ALL" and not (region in areas or region == "UNKNOWN" and not areas):
            continue
        if (score_min is not None and (score is None or score < score_min)) or (
            score_max is not None and (score is None or score > score_max)
        ):
            continue
        if card["votes"] < votes_min:
            continue
        filtered.append(card)

    from ..bangumi import mark_cards
    from .plex_matches import annotate

    defer_annotate = (
        downloaded == "all"
        and source_tier == "all"
        and bangumi == "all"
        and favorite == "all"
    )
    if defer_annotate:
        filtered.sort(key=_sort_key(sort))
        total_pages = (len(filtered) + limit - 1) // limit
        page_number = min(page, max(1, total_pages))
        index = (page_number - 1) * limit
        page_cards = filtered[index : index + limit]
        page_cards = _mark_favorites(root, library, page_cards, favorite)
        plex_status, page_cards = annotate(root, config, page_cards, activity)
        page_cards = _attach_library_state(root, page_cards, config, library)
        page_cards = mark_cards(root, config, page_cards, bangumi)
    else:
        filtered = _mark_favorites(root, library, filtered, favorite)
        plex_status, filtered = annotate(root, config, filtered, activity)
        if downloaded != "all":
            filtered = [
                card for card in filtered if card.get("plex_downloaded") is (downloaded == "yes")
            ]
        filtered = _attach_library_state(root, filtered, config, library)
        if source_tier != "all":
            filtered = [
                card for card in filtered if _matches_source_tier(card, source_tier)
            ]
        filtered = mark_cards(root, config, filtered, bangumi)
        filtered.sort(key=_sort_key(sort))
        total_pages = (len(filtered) + limit - 1) // limit
        page_number = min(page, max(1, total_pages))
        index = (page_number - 1) * limit
        page_cards = filtered[index : index + limit]
    return dict(
        items=_visible(page_cards),
        preview_items=[],
        complete=True,
        page=page_number,
        total_pages=total_pages,
        total=len(filtered),
        next_cursor=None,
        snapshot=None,
        status="ready",
        plex=plex_status,
        bangumi_linked=bool(str(config.get("bangumi_token") or "").strip()),
        updated_at=datetime.fromtimestamp(fetched, UTC).isoformat(),
        syncing=False,
        message="",
        progress=None,
        today_weekday=today.isoweekday(),
    )
