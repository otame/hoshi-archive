"""Bangumi yearly snapshots: incomplete imports never replace a published archive."""

import base64
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import archive as bundled
from . import fixtures
from .common import CatalogError, compact, db_at, fold, http_json, namespace
from .cover_cache import wall_poster

_active = {}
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
        with db_at(root) as con:
            con.execute(
                "INSERT OR REPLACE INTO years VALUES(?,?,?,?,?)",
                (
                    ns,
                    year,
                    _snapshot_prefix + uuid4().hex,
                    time.time(),
                    compact(list(draft.values())),
                ),
            )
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


def refresh(root, config, year, force, bundled_updated=0, *, stop_event=None):
    ns = namespace(config)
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
    if not force and (
        bundled_updated + ttl > now
        or (
            row
            and row["version"].startswith(_snapshot_prefix)
            and row["updated"] + ttl > now
        )
        or (job and job["error"] and job["attempted"] + 60 > now)
    ):
        return
    key = (str(root), ns, year)
    with _state_lock:
        if key in _active:
            return _active[key]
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


def subject(root, config, subject_id):
    if not isinstance(subject_id, int) or not 1 <= subject_id <= 999_999_999_999:
        raise CatalogError("条目 ID 无效", 422)
    with db_at(root) as con:
        row = con.execute(
            """
          SELECT j.value FROM years, json_each(years.cards) j
          WHERE namespace=? AND json_extract(j.value,'$.subject_id')=? ORDER BY updated DESC LIMIT 1
        """,
            (namespace(config), subject_id),
        ).fetchone()
        if not row:
            row = con.execute(
                """SELECT j.value FROM imports, json_each(imports.draft) j
                   WHERE namespace=? AND j.key=? ORDER BY attempted DESC LIMIT 1""",
                (namespace(config), str(subject_id)),
            ).fetchone()
    if row:
        return json.loads(row[0])
    if namespace(config) == "demo":
        for year in {2026, 2025, 2023, 2001, date.today().year}:
            for card in fixtures.cards(year):
                if card["subject_id"] == subject_id:
                    return card
        raise CatalogError("找不到演示条目", 404)
    local = bundled.subject(subject_id)
    if local is not None:
        return local
    card = to_card(
        http_json(f"https://api.bgm.tv/v0/subjects/{subject_id}", config=config)
    )
    if not card:
        raise CatalogError("该条目不属于可浏览的动画类型", 404)
    return card


_LIFECYCLE_PRIORITY = {
    "tracking": 0,
    "aired": 1,
    "collecting": 2,
    "archived": 3,
}
_SOURCE_TIER_FILTERS = ("all", "bd", "web", "unknown", "none")


def _today(library=None) -> date:
    if library is not None and getattr(library, "clock", None) is not None:
        return datetime.fromtimestamp(library.clock.now(), timezone.utc).date()
    return date.today()


def _safe_json_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _safe_json_list(raw) -> list:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _key_to_slot(key):
    if key == "movie":
        return "movie"
    m = re.fullmatch(r"S(\d+)E(\d+)", str(key or ""), re.IGNORECASE)
    if m:
        return (int(m[1]), int(m[2]))
    return str(key or "")


def _parse_subject_link(raw_link):
    if raw_link in (None, "", "null"):
        return None
    try:
        sid_val = json.loads(raw_link) if isinstance(raw_link, str) else raw_link
    except (ValueError, TypeError):
        sid_val = raw_link
    if sid_val is not None and str(sid_val).isdecimal():
        return int(str(sid_val))
    return None


def _load_collection_headers(root, library=None):
    """Lightweight read of non-deleted collections without fetching or decoding reports."""
    query = """SELECT id, kind, lifecycle, state, cancelled, link_source, work, targets, library_root
               FROM collections
               WHERE state<>'deleted'"""
    if library is not None:
        try:
            return library.store.all(query)
        except Exception:
            return []
    db_path = Path(root) / "library.sqlite3"
    if not db_path.is_file():
        return []
    try:
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as con:
            con.row_factory = sqlite3.Row
            return con.execute(query).fetchall()
    except Exception:
        return []


def _load_collection_reports(root, cids, library=None):
    """Fetch raw report blobs ONLY for collections matched to the current card slice."""
    if not cids:
        return {}
    ids = sorted({str(cid) for cid in cids})
    reports = {}
    if library is not None:
        try:
            for offset in range(0, len(ids), 400):
                chunk = ids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for row in library.store.all(
                    f"SELECT id, report FROM collections WHERE id IN ({placeholders})",
                    tuple(chunk),
                ):
                    reports[str(row["id"])] = _safe_json_dict(row["report"])
            return reports
        except Exception:
            return {}
    db_path = Path(root) / "library.sqlite3"
    if not db_path.is_file():
        return {}
    try:
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as con:
            con.row_factory = sqlite3.Row
            for offset in range(0, len(ids), 400):
                chunk = ids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for row in con.execute(
                    f"SELECT id, report FROM collections WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    reports[str(row["id"])] = _safe_json_dict(row["report"])
    except Exception:
        return {}
    return reports


def _card_episode_scopes(root, config, cards):
    """Resolve per-subject episode scopes (split-cour / multi-season) for unbound fallback checks."""
    ns = namespace(config or {"mode": "demo"})
    manual = {}
    community = {}
    with db_at(root) as conn:
        for offset in range(0, len(cards), 400):
            ids = [card["subject_id"] for card in cards[offset : offset + 400]]
            if not ids:
                continue
            params = ",".join("?" for _ in ids)
            for row in conn.execute(
                f"SELECT subject, action, kind, checked FROM decisions WHERE namespace=? AND subject IN ({params})",
                [ns, *ids],
            ):
                manual.setdefault(row["subject"], []).append(row)
            if ns == "live":
                for row in conn.execute(
                    f"SELECT subject, payload FROM community WHERE subject IN ({params})",
                    ids,
                ):
                    community[row["subject"]] = _safe_json_dict(row["payload"]).get(
                        "targets", []
                    )

    scopes = {}
    for card in cards:
        sid = card["subject_id"]
        if card.get("type") == "Movie":
            scopes[sid] = {"restricted": False, "slots": None, "seasons": None}
            continue
        confirmed = [r for r in manual.get(sid, ()) if r["action"] == "confirm"]
        if confirmed:
            slots = set()
            for r in confirmed:
                for entry in _safe_json_list(r["checked"]):
                    if isinstance(entry, list) and entry:
                        slot = _key_to_slot(entry[0])
                        if isinstance(slot, tuple):
                            slots.add(slot)
            if slots:
                scopes[sid] = {"restricted": True, "slots": slots, "seasons": None}
                continue
        proposals = (
            community.get(sid, []) if ns == "live" else fixtures.fixture_map(card)
        )
        if proposals:
            slots = set()
            seasons = set()
            has_ep_range = False
            for target in proposals:
                if not isinstance(target, dict) or target.get("type") == "movie":
                    continue
                season = target.get("season")
                if season is None:
                    continue
                s_int = int(season)
                seasons.add(s_int)
                start = target.get("episode")
                if start is not None:
                    end = target.get("episodeEnd") or start
                    has_ep_range = True
                    for ep in range(int(start), int(end) + 1):
                        slots.add((s_int, ep))
            if has_ep_range and slots:
                scopes[sid] = {"restricted": True, "slots": slots, "seasons": seasons}
                continue
            if seasons and seasons != {1}:
                scopes[sid] = {"restricted": True, "slots": None, "seasons": seasons}
                continue
        scopes[sid] = {"restricted": False, "slots": None, "seasons": None}
    return scopes


def _slot_in_scope(slot, scope) -> bool:
    if not scope or not scope.get("restricted"):
        return True
    slots = scope.get("slots")
    if slots is not None:
        return slot in slots
    seasons = scope.get("seasons")
    if seasons is not None:
        return isinstance(slot, tuple) and slot[0] in seasons
    return True


def _attach_library_state(root, cards, config=None, library=None):
    """Attach archive_badge, in_library, library_source, and proven library_source_count."""
    if not cards:
        return []
    from ..media.ledger import collection_library_summaries, summarize_tier

    headers = _load_collection_headers(root, library)
    by_subject = {}
    unbound_by_key = {}
    meta_by_cid = {}

    for row in headers:
        work = _safe_json_dict(row["work"])
        targets = [t for t in _safe_json_list(row["targets"]) if isinstance(t, dict)]
        work_kind = "movie" if work.get("kind") == "movie" else "tv"
        target_slots = set()
        target_seasons = set()
        for t in targets:
            if t.get("key"):
                target_slots.add(_key_to_slot(t["key"]))
            if t.get("season") not in (None, 0):
                try:
                    target_seasons.add(int(t["season"]))
                except (ValueError, TypeError):
                    pass
        if work_kind == "movie":
            target_slots.add("movie")
        meta = {
            "id": str(row["id"]),
            "kind": row["kind"] or "archive",
            "lifecycle": row["lifecycle"] or "collecting",
            "state": row["state"] or "active",
            "cancelled": bool(row["cancelled"]),
            "work_kind": work_kind,
            "work_identity": (
                str(work.get("provider") or ""),
                work_kind,
                str(work.get("source_id") or "") or fold(work.get("title") or ""),
            ),
            "target_count": len(targets),
            "target_slots": target_slots,
            "target_seasons": target_seasons,
            "library_root": row["library_root"] or "",
        }
        meta_by_cid[meta["id"]] = meta
        bound_sid = _parse_subject_link(row["link_source"])
        if bound_sid is not None:
            # Explicitly bound collections NEVER leak via title/year fallback to other subjects.
            by_subject.setdefault(bound_sid, []).append(meta)
            continue
        allow_fallback = work_kind == "movie" or target_seasons == {1}
        year_str = str(work.get("year") or "")[:4]
        if allow_fallback and year_str:
            for name in (
                work.get("title"),
                work.get("original_title"),
                *(work.get("aliases") or []),
            ):
                folded = fold(name or "")
                if folded:
                    unbound_by_key.setdefault((work_kind, folded, year_str), []).append(
                        meta
                    )

    scopes = _card_episode_scopes(root, config, cards) if unbound_by_key else {}

    # Phase 1: Lightweight identity matching across cards (zero report decoding yet).
    card_matches = []
    matched_cids = set()
    for card in cards:
        sid = card.get("subject_id")
        card_kind = "movie" if card.get("type") == "Movie" else "tv"
        scope = scopes.get(sid)
        matches = []
        seen_cids = set()
        if sid is not None and sid in by_subject:
            for meta in by_subject[sid]:
                if meta["id"] not in seen_cids:
                    seen_cids.add(meta["id"])
                    matches.append((meta, True))
                    matched_cids.add(meta["id"])
        year_str = str(card.get("date") or "")[:4]
        if year_str and unbound_by_key:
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
            if fallback_pool:
                work_identities = {m["work_identity"] for m in fallback_pool.values()}
                if len(work_identities) == 1:
                    for meta in fallback_pool.values():
                        if meta["id"] in seen_cids:
                            continue
                        if scope and scope.get("restricted"):
                            if not any(
                                _slot_in_scope(slot, scope)
                                for slot in meta["target_slots"]
                            ):
                                continue
                        seen_cids.add(meta["id"])
                        matches.append((meta, False))
                        matched_cids.add(meta["id"])
        card_matches.append((card, scope, matches))

    # Phase 2: Batch-fetch reports & ledger ONLY for matched collections.
    summaries = {}
    reports_by_cid = {}
    if matched_cids:
        data_dir = library.folder if library is not None else Path(root)
        reports_by_cid = _load_collection_reports(root, matched_cids, library)
        known_roots = []
        if isinstance(config, dict):
            known_roots = [
                config[k]
                for k in ("download_root", "tv_root", "movie_root", "tracking_tv_root")
                if config.get(k)
            ]
        summaries = collection_library_summaries(
            data_dir,
            [
                {
                    "id": cid,
                    "kind": meta_by_cid[cid]["kind"],
                    "library_root": meta_by_cid[cid]["library_root"],
                    "report": reports_by_cid.get(cid, {}),
                }
                for cid in matched_cids
            ],
            roots=known_roots,
        )

    # Phase 3: Aggregate active badge + unified local/Plex inventory per card.
    enriched = []
    for card, scope, matches in card_matches:
        best_badge = None
        best_rank = None
        local_slot_tiers = {}
        fallback_published_count = 0
        fallback_tiers = []

        for meta, is_direct in matches:
            cid = meta["id"]
            summary = summaries.get(cid) or {
                "installed_keys": [],
                "published_count": 0,
                "source_tier": None,
                "episode_tiers": {},
            }
            ep_tiers = summary.get("episode_tiers") or {}
            if not is_direct and scope and scope.get("restricted"):
                scoped_ep_tiers = {
                    k: t
                    for k, t in ep_tiers.items()
                    if _slot_in_scope(_key_to_slot(k), scope)
                }
                col_published = len(scoped_ep_tiers)
                col_source_tier = (
                    summarize_tier(scoped_ep_tiers.values()) if scoped_ep_tiers else None
                )
            else:
                scoped_ep_tiers = ep_tiers
                col_published = int(summary.get("published_count") or 0)
                col_source_tier = summary.get("source_tier")

            if scoped_ep_tiers:
                for key, tier in scoped_ep_tiers.items():
                    slot = _key_to_slot(key)
                    prev = local_slot_tiers.get(slot)
                    local_slot_tiers[slot] = (
                        summarize_tier([prev, tier]) if prev else tier
                    )
            elif col_published > 0:
                fallback_published_count = max(fallback_published_count, col_published)
                if col_source_tier:
                    fallback_tiers.append(col_source_tier)

            # Cancelled ("停止跟踪") revokes active archive_badge while preserving library inventory.
            if not meta["cancelled"]:
                report = reports_by_cid.get(cid) or {}
                raw_prog = report.get("progress")
                total_targets = (
                    int(raw_prog.get("total", meta["target_count"]))
                    if isinstance(raw_prog, dict)
                    else meta["target_count"]
                )
                badge = {
                    "collection_id": cid,
                    "kind": meta["kind"],
                    "lifecycle": meta["lifecycle"],
                    "published": col_published,
                    "total": total_targets,
                    "source_tier": col_source_tier,
                }
                rank = (_LIFECYCLE_PRIORITY.get(badge["lifecycle"], 99), -badge["published"])
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    best_badge = badge

        app_published_count = max(len(local_slot_tiers), fallback_published_count)
        app_published = app_published_count > 0
        all_local_tiers = [*local_slot_tiers.values(), *fallback_tiers]
        app_tier = (
            summarize_tier(all_local_tiers)
            if all_local_tiers
            else ("unknown" if app_published else None)
        )

        plex_dl = bool(card.get("plex_downloaded"))
        plex_count = int(card.get("plex_count") or 0) if plex_dl else 0
        plex_tier = card.get("plex_source_tier") if plex_dl else None
        plex_slot_tiers = card.get("_plex_slot_tiers") or {}
        in_library = app_published or plex_dl

        # Merge local and Plex evidence: known tiers combine (local bd + Plex mixed -> mixed),
        # while a known tier resolves an unknown tier on the other side.
        known_tiers = [t for t in (app_tier, plex_tier) if t in {"bd", "web", "mixed"}]
        if known_tiers:
            library_source = summarize_tier(known_tiers)
        elif in_library:
            library_source = "unknown"
        else:
            library_source = None

        # Only expose a per-source episode count when every in-library episode is proven
        # to match the single library_source (never pair Plex total count with local tier).
        merged_slots = {}
        for slot in set(plex_slot_tiers.keys()) | set(local_slot_tiers.keys()):
            pt = plex_slot_tiers.get(slot)
            lt = local_slot_tiers.get(slot)
            known_slot = [t for t in (lt, pt) if t in {"bd", "web", "mixed"}]
            merged_slots[slot] = (
                summarize_tier(known_slot) if known_slot else "unknown"
            )
        total_in_library = max(len(merged_slots), plex_count, app_published_count)
        library_source_count = None
        if library_source in {"bd", "web"}:
            if merged_slots:
                proven = sum(1 for t in merged_slots.values() if t == library_source)
                if proven > 0 and proven == total_in_library:
                    library_source_count = proven
            elif fallback_published_count > 0 and plex_count == 0:
                library_source_count = fallback_published_count

        entry = {
            **card,
            "in_library": in_library,
            "library_source": library_source,
            "library_source_count": library_source_count,
        }
        if best_badge is not None:
            entry["archive_badge"] = best_badge
        enriched.append(entry)
    return enriched


def _matches_source_tier(card, source_tier):
    if source_tier == "all":
        return True
    src = card.get("library_source")
    if source_tier == "bd":
        return src in {"bd", "mixed"}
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
    "plex_source_tier",
    "in_library",
    "library_source",
    "library_source_count",
    "archive_badge",
    "weekday",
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


def _visible(ns, page_cards):
    return [
        {k: v for k, v in card.items() if k in _CARD_FIELDS}
        | {"poster": wall_poster(card) if ns == "live" else card.get("poster")}
        for card in page_cards
    ]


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
    activity=None,
    library=None,
):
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
    ns = namespace(config)
    today = _today(library)
    seed = bundled.year(year) if ns == "live" else None
    refresh(root, config, year, force, seed["updated"] if seed else 0)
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
    with _state_lock:
        active = (str(root), ns, year) in _active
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
    rows = (
        (archive["rows"] if archive is seed else json.loads(archive["cards"]))
        if complete
        else []
    )
    preview = (
        (not archive or region_refresh)
        and active
        and bool(job and job["offset"] and not error)
    )
    if preview:
        rows = [card for card in json.loads(job["draft"]).values() if "regions" in card]
    filtered = []
    for card in rows:
        when, score = card["date"], card["score"]
        if picked and (
            not re.match(r"^\d{4}-\d{2}", when) or int(when[5:7]) not in picked
        ):
            continue
        if categories and card["type"].lower() not in categories:
            continue
        areas = card.get("regions", [])
        if region != "ALL" and not (
            region in areas or region == "UNKNOWN" and not areas
        ):
            continue
        if (score_min is not None and (score is None or score < score_min)) or (
            score_max is not None and (score is None or score > score_max)
        ):
            continue
        if card["votes"] < votes_min:
            continue
        filtered.append(card)

    from .plex_matches import annotate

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

    key = _sort_key(sort)
    filtered.sort(key=key)
    local_tier_digest = (
        hashlib.sha256(
            compact([c["subject_id"] for c in filtered]).encode()
        ).hexdigest()[:16]
        if source_tier != "all"
        else None
    )
    signature = hashlib.sha256(
        compact(
            [
                year,
                sorted(picked),
                sorted(categories),
                region,
                score_min,
                score_max,
                votes_min,
                sort,
                version,
                downloaded,
                source_tier,
                plex_status.get("updated")
                if (downloaded != "all" or source_tier != "all")
                else None,
                local_tier_digest,
            ]
        ).encode()
    ).hexdigest()
    total_pages = (len(filtered) + limit - 1) // limit if complete else None
    page_number = min(page, max(1, total_pages or 1))
    index = (page_number - 1) * limit
    if cursor:
        try:
            token = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            if token["signature"] != signature:
                raise ValueError
            index = next(
                i + 1 for i, c in enumerate(filtered) if list(key(c)) == token["key"]
            )
            page_number = index // limit + 1
        except (ValueError, KeyError, TypeError, StopIteration, UnicodeError):
            raise CatalogError("快照或筛选条件已改变，请从第一页继续", 409) from None
    page_cards = filtered[index : index + limit]
    next_cursor = None
    if not preview and page_cards and index + len(page_cards) < len(filtered):
        next_cursor = base64.urlsafe_b64encode(
            compact(dict(signature=signature, key=key(page_cards[-1]))).encode()
        ).decode()
    visible = _visible(ns, page_cards)
    return dict(
        items=[] if preview else visible,
        preview_items=visible if preview else [],
        complete=complete,
        page=page_number,
        total_pages=total_pages,
        total=0 if preview else len(filtered),
        next_cursor=next_cursor,
        snapshot=version,
        status=status,
        plex=plex_status,
        updated_at=datetime.fromtimestamp(archive["updated"], timezone.utc).isoformat()
        if archive
        else None,
        syncing=active,
        message=error
        or (
            "正在补全年度地区资料"
            if region_refresh and active
            else "正在同步年度目录"
            if active
            else ""
        ),
        progress={"read": job["offset"], "total": job["total"]} if job else None,
    )


# --- 当季在播：Bangumi 每日放送 ---

_AIRING_TTL = 1800
_AIRING_WINDOW_DAYS = 365
_airing_cache = {}
_airing_lock = threading.Lock()


def _https_image(url):
    if isinstance(url, str) and url.startswith("http://lain.bgm.tv/"):
        return "https://" + url[len("http://") :]
    return url if isinstance(url, str) and url.startswith("https://") else None


def _snapshot_cards(root, ns, year):
    """Published year cards (local snapshot, else the bundled seed) used to enrich the calendar."""
    with db_at(root) as con:
        row = con.execute(
            "SELECT version, cards FROM years WHERE namespace=? AND year=?", (ns, year)
        ).fetchone()
    if row and row["version"].startswith(_snapshot_prefix):
        return json.loads(row["cards"])
    seed = bundled.year(year) if ns == "live" else None
    if seed:
        return seed["rows"]
    return json.loads(row["cards"]) if row else []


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
    for card in fixtures.cards(today.year):
        try:
            aired = date.fromisoformat(card["date"])
        except ValueError:
            continue
        cards.append({**card, "weekday": aired.isoweekday(), "enriched": True})
    return cards


def _airing_source(root, config, ns, force, *, today=None):
    today = today or date.today()
    cache_key = (str(root), ns, today.isoformat())
    with _airing_lock:
        cached = _airing_cache.get(cache_key)
        if cached and not force and cached[0] > time.time() - _AIRING_TTL:
            return cached[1], cached[0]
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
        _airing_cache[cache_key] = (fetched, merged)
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

    from .plex_matches import annotate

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
    filtered.sort(key=_sort_key(sort))
    total_pages = (len(filtered) + limit - 1) // limit
    page_number = min(page, max(1, total_pages))
    index = (page_number - 1) * limit
    return dict(
        items=_visible(ns, filtered[index : index + limit]),
        preview_items=[],
        complete=True,
        page=page_number,
        total_pages=total_pages,
        total=len(filtered),
        next_cursor=None,
        snapshot=None,
        status="ready",
        plex=plex_status,
        updated_at=datetime.fromtimestamp(fetched, timezone.utc).isoformat(),
        syncing=False,
        message="",
        progress=None,
        today_weekday=today.isoweekday(),
    )
