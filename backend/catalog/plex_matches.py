"""Match Bangumi subjects against the last complete Plex inventory before pagination."""

import hashlib
import json
import logging
import re
import threading
import time
from collections import defaultdict
from queue import Queue

from .. import plex
from ..media.ledger import normalize_source_tier, summarize_tier
from . import matching, metadata
from .common import CatalogError, compact, db_at, fold, namespace
from .scopes import episode_keys, subject_matches, target_groups

log = logging.getLogger(__name__)

_index_lock = threading.Lock()
_index_cache: dict[tuple[int, float], tuple[dict, dict, dict]] = {}
_s0_index_cache: dict[tuple[int, float], dict[str, list[tuple[dict, int, str]]]] = {}

# A show Plex numbers by TheTVDB is matched through each episode's own tmdb:// GUID, which
# needs TMDB's episode list. A page only reads the cached list; a missing or day-old one is
# fetched in the background and shows up on the next request.
_EPISODES_STALE = 24 * 3600
_WARM_RETRY = 600
# The test suite turns this off: nothing may reach a metadata source behind a test's back.
BACKGROUND = True
_warm_lock = threading.Lock()
_warm_queue: Queue = Queue()
_warm_threads: list[threading.Thread] = []
_warm_inflight: set[tuple[str, str]] = set()
_warm_failed: dict[tuple[str, str], float] = {}


def _warm_work():
    while True:
        config, job = _warm_queue.get()
        try:
            metadata.get_episodes(config, "tmdb", "tv", job[1], "aired")
        except (CatalogError, KeyError, TypeError, ValueError):
            with _warm_lock:
                _warm_failed[job] = time.monotonic() + _WARM_RETRY
        except Exception:  # A background lookup must never take its thread down.
            log.exception("TMDB 集表预取失败")
            with _warm_lock:
                _warm_failed[job] = time.monotonic() + _WARM_RETRY
        finally:
            with _warm_lock:
                _warm_inflight.discard(job)


def _warm_tmdb_episodes(config, tmdb_ids):
    """Fetch TMDB's episode lists for ``tmdb_ids`` in the background, once at a time each."""
    if not BACKGROUND or not tmdb_ids or not isinstance(config, dict):
        return
    scope = str(config.get("data_dir") or "")
    if not scope or not str(config.get("tmdb_token") or "").strip():
        return
    now = time.monotonic()
    with _warm_lock:
        for job in [job for job, until in _warm_failed.items() if until <= now]:
            del _warm_failed[job]
        for tmdb_id in sorted(tmdb_ids):
            job = (scope, str(tmdb_id))
            if job in _warm_inflight or _warm_failed.get(job, 0) > now:
                continue
            _warm_inflight.add(job)
            _warm_queue.put((config, job))
        _warm_threads[:] = [t for t in _warm_threads if t.is_alive()]
        if _warm_inflight and not _warm_threads:
            thread = threading.Thread(target=_warm_work, daemon=True, name="tmdb-episodes")
            thread.start()
            _warm_threads.append(thread)


def _cached_tmdb_episodes(conn, cred_hash: str, tmdb_id: str) -> tuple[list | None, float]:
    """TMDB's aired episode rows for a series as last cached, and when (zero network)."""
    row = conn.execute(
        "SELECT value, updated FROM metadata_cache WHERE namespace=? AND cache_key=?",
        (cred_hash, compact(["episodes", "tmdb", "tv", str(tmdb_id), "aired"])),
    ).fetchone()
    if not row:
        return None, 0.0
    try:
        episodes = json.loads(row["value"])
    except (ValueError, TypeError):
        return None, 0.0
    if not isinstance(episodes, list):
        return None, 0.0
    return episodes, float(row["updated"] or 0)


def _guid_bridge(work, episodes, season: int, start, end) -> dict:
    """``{TMDB slot: Plex slot}`` for the target's episodes, through each Plex episode's tmdb:// GUID.

    Plex's own numbering is ignored: under TheTVDB ordering it can differ from TMDB's."""
    positions = work.get("episode_ids") or {}
    bridged = {}
    for e in episodes:
        if not isinstance(e, dict) or e.get("season") != season or e.get("episode") is None:
            continue
        number = int(e["episode"])
        if start is not None and not (start <= number <= end):
            continue
        pos = positions.get(f"tmdb:{e.get('provider_episode_id')}")
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            bridged[(season, number)] = (int(pos[0]), int(pos[1]))
    return bridged


def detect_renumbered_episodes(
    work: dict, episodes: list[dict], provider: str = "tmdb"
) -> list[dict]:
    """H58：比对 Plex 单集 GUID 现用集号与元数据提供方当前集号，识别改号与旧号被新内容占用。"""
    positions = work.get("episode_ids") or {}
    if not positions or not episodes:
        return []
    by_ep_id = {
        str(e["provider_episode_id"]): e
        for e in episodes
        if isinstance(e, dict) and e.get("provider_episode_id")
    }
    by_slot = {
        (int(e["season"]), int(e["episode"])): e
        for e in episodes
        if isinstance(e, dict)
        and e.get("season") is not None
        and e.get("episode") is not None
    }
    prefix = provider + ":"
    found: list[dict] = []
    for guid, pos in sorted(positions.items()):
        if not str(guid).startswith(prefix) or not isinstance(pos, (list, tuple)) or len(pos) < 2:
            continue
        ep_id = str(guid).split(":", 1)[1]
        current = by_ep_id.get(ep_id)
        if not current or current.get("season") is None or current.get("episode") is None:
            continue
        plex_slot = (int(pos[0]), int(pos[1]))
        provider_slot = (int(current["season"]), int(current["episode"]))
        if plex_slot == provider_slot:
            continue
        occupying = by_slot.get(plex_slot)
        occ_id = str(occupying.get("provider_episode_id") or "") if occupying else ""
        ep_parts = ((work.get("season_ep_parts") or {}).get(str(plex_slot[0])) or {}).get(
            str(plex_slot[1])
        ) or []
        plex_file = str(ep_parts[0][0]) if ep_parts and ep_parts[0] else ""
        found.append(
            {
                "provider": provider,
                "provider_episode_id": ep_id,
                "plex_key": f"S{plex_slot[0]:02d}E{plex_slot[1]:02d}",
                "plex_slot": plex_slot,
                "provider_key": str(current.get("key") or f"S{provider_slot[0]:02d}E{provider_slot[1]:02d}"),
                "provider_slot": provider_slot,
                "provider_title": str(current.get("title") or ""),
                "provider_date": str(current.get("date") or ""),
                "occupying_episode_id": occ_id,
                "occupying_title": str(occupying.get("title") or "") if occupying else "",
                "occupying_date": str(occupying.get("date") or "") if occupying else "",
                "occupied_by_new_content": bool(occupying and occ_id and occ_id != ep_id),
                "plex_file": plex_file,
                "requires_confirmation": True,
            }
        )
    return found


def _public_renumbering(entries: list[dict]) -> list[dict]:
    return [
        {k: v for k, v in item.items() if k not in ("plex_slot", "provider_slot")}
        for item in entries
    ]


def _standalone_special_match(
    card: dict,
    proposals: list[dict],
    by_name: dict,
    season_sets: dict,
    rejections: list,
    section_tiers: dict,
):
    """H57：主系列特别篇映射在主系列缺文件或存在同名独立短剧时，按精确片名+首播年查找独立条目。

    严格要求规范化片名与首播年同时匹配，绝不把同日同系列的其他短片误认或自动去重。
    """
    if card.get("type") == "Movie":
        return None
    special_targets = [
        t
        for t in proposals
        if isinstance(t, dict) and t.get("type") == "tv" and t.get("season") == 0
    ]
    if not special_targets:
        return None
    main_ids = {f"tmdb:{t['id']}" for t in special_targets if t.get("id") is not None}
    year = str(card.get("date") or "")[:4]
    if not year:
        return None
    names = [
        n
        for n in (card.get("title"), card.get("original_title"), *(card.get("aliases") or ()))
        if n
    ]
    candidates = {}
    for name in names:
        for work in by_name.get(("tv", fold(name), year), ()):
            work_ids = set(work.get("ids") or ())
            if work_ids & main_ids:
                continue
            if _fallback_rejected(work, rejections):
                continue
            candidates[id(work)] = work
    if not candidates:
        return None
    groups: dict[object, list[dict]] = defaultdict(list)
    for work in candidates.values():
        ext_ids = tuple(sorted(work.get("ids") or ()))
        gkey = ("ids", ext_ids) if ext_ids else ("anon", id(work))
        groups[gkey].append(work)
    if len(groups) != 1:
        return None

    standalone_works = next(iter(groups.values()))
    expected_count = card.get("episode_count")
    if not isinstance(expected_count, int) or expected_count <= 0:
        span = 0
        for t in special_targets:
            if t.get("episode") is not None:
                s = int(t["episode"])
                e = int(t.get("episodeEnd") or s)
                span += max(0, e - s + 1)
        expected_count = span or None

    matched_slots: dict[tuple[int, int], list[dict]] = defaultdict(list)
    existing_files: list[str] = []
    title_date_matched = 0
    for work in standalone_works:
        s_map = season_sets.get(id(work))
        s1_eps = sorted(
            s_map.get("1") if s_map is not None else set((work.get("seasons") or {}).get("1", ()))
        )
        if expected_count and s1_eps:
            s1_eps = [e for e in s1_eps if 1 <= e <= expected_count]
        ep_meta = (work.get("season_ep_meta") or {}).get("1") or {}
        for ep in s1_eps:
            slot = (1, int(ep))
            obs = _work_slot_observations(work, slot, section_tiers)
            matched_slots[slot].extend(obs)
            for o in obs:
                if o["canon_file"] and o["canon_file"] not in existing_files:
                    existing_files.append(o["canon_file"])
            meta_row = ep_meta.get(str(ep))
            if meta_row and (meta_row.get("title") or meta_row.get("date")):
                title_date_matched += 1

    if not matched_slots:
        return None

    present_nums = {ep for _, ep in matched_slots}
    missing = (
        [f"S01E{ep:02d}" for ep in range(1, expected_count + 1) if ep not in present_nums]
        if expected_count
        else []
    )
    rep = standalone_works[0]
    return {
        "slot_obs": matched_slots,
        "info": {
            "standalone_title": (rep.get("titles") or [""])[0],
            "standalone_ids": list(rep.get("ids") or ()),
            "standalone_year": str(rep.get("year") or ""),
            "section_title": str(rep.get("section_title") or ""),
            "existing_count": len(matched_slots),
            "expected_count": expected_count or len(matched_slots),
            "missing_count": len(missing),
            "missing_episodes": missing,
            "title_date_matched": title_date_matched,
            "existing_files": existing_files[:20],
            "shared_coverage": True,
            "preserved_main_mapping": True,
        },
    }


def _cross_kind_story_match(
    card: dict,
    proposals: list[dict],
    plex_works: list[dict],
    by_name: dict,
    season_sets: dict,
    rejections: list,
    section_tiers: dict,
    s0_by_title: dict | None = None,
):
    """H66：电影条目与 TV 特别篇（S00）关联同一故事时，互查两库已有文件并提示已收录。"""
    is_movie = card.get("type") == "Movie"
    year = str(card.get("date") or "")[:4]
    names = {
        fold(n)
        for n in (card.get("title"), card.get("original_title"), *(card.get("aliases") or ()))
        if isinstance(n, str) and len(fold(n)) >= 2
    }
    if not names:
        return None
    matched_slots: dict[tuple[int, int], list[dict]] = defaultdict(list)
    existing_files: list[str] = []
    episode_keys: list[str] = []
    rep = None
    if is_movie:
        if s0_by_title is not None:
            candidates = []
            seen_hits: set[tuple[int, int]] = set()
            for name in names:
                for work, ep, ep_year in s0_by_title.get(name, ()):
                    hit = (id(work), ep)
                    if hit in seen_hits:
                        continue
                    seen_hits.add(hit)
                    candidates.append((work, ep, ep_year))
        else:
            candidates = []
            for work in plex_works:
                if work.get("kind") != "tv":
                    continue
                s0_meta = (work.get("season_ep_meta") or {}).get("0") or {}
                s0_eps = set((work.get("seasons") or {}).get("0", ()))
                for ep in sorted(s0_eps):
                    meta = s0_meta.get(str(ep)) or {}
                    ep_title = fold(meta.get("title") or "")
                    if ep_title and ep_title in names:
                        candidates.append((work, int(ep), str(meta.get("date") or "")[:4]))
        for work, ep, ep_year in candidates:
            if _fallback_rejected(work, rejections):
                continue
            if year and ep_year and ep_year != year:
                continue
            slot = (0, int(ep))
            obs = _work_slot_observations(work, slot, section_tiers)
            if not obs:
                continue
            matched_slots[slot].extend(obs)
            key = f"S00E{int(ep):02d}"
            if key not in episode_keys:
                episode_keys.append(key)
            for o in obs:
                if o["canon_file"] and o["canon_file"] not in existing_files:
                    existing_files.append(o["canon_file"])
            rep = rep or work
    else:
        special_targets = [
            t
            for t in proposals
            if isinstance(t, dict) and t.get("type") == "tv" and t.get("season") == 0
        ]
        if not special_targets or not year:
            return None
        for name in names:
            for work in by_name.get(("movie", name, year), ()):
                if _fallback_rejected(work, rejections):
                    continue
                obs = _work_slot_observations(work, "movie", section_tiers)
                if not obs:
                    continue
                matched_slots["movie"].extend(obs)
                for o in obs:
                    if o["canon_file"] and o["canon_file"] not in existing_files:
                        existing_files.append(o["canon_file"])
                rep = rep or work
    if not matched_slots or rep is None:
        return None
    return {
        "slot_obs": matched_slots,
        "info": {
            "standalone_title": (rep.get("titles") or [""])[0],
            "standalone_ids": list(rep.get("ids") or ()),
            "standalone_year": str(rep.get("year") or ""),
            "section_title": str(rep.get("section_title") or ""),
            "other_kind": "tv" if is_movie else "movie",
            "episode_keys": episode_keys,
            "existing_count": len(matched_slots),
            "expected_count": len(matched_slots),
            "missing_count": 0,
            "missing_episodes": [],
            "title_date_matched": len(matched_slots),
            "existing_files": existing_files[:20],
            "shared_coverage": True,
            "preserved_main_mapping": True,
        },
    }


def _section_tier(work, section_tiers):
    if not isinstance(section_tiers, dict) or not section_tiers:
        return None
    sec_key = str(work.get("section_key") or "").strip()
    if not sec_key:
        return None
    val = section_tiers.get(sec_key)
    return val if val in ("bd", "dvd", "web") else None


def _legacy_work_slot_tier_reason(work, slot):
    """Fallback tier/reason extractor for legacy v2 snapshots or minimal unit-test mocks."""
    if slot == "movie":
        tier = normalize_source_tier(work.get("source_tier"))
        reason = str(work.get("source_reason") or "")
        if not reason or (tier in {"bd", "dvd", "web"} and reason == "unknown"):
            reason = f"filename_{tier}" if tier in {"bd", "dvd", "web"} else tier
        return tier, reason
    season, ep = slot
    tier = "unknown"
    season_tiers = work.get("season_tiers")
    if isinstance(season_tiers, dict):
        per_season = season_tiers.get(str(season))
        if isinstance(per_season, dict):
            tier = normalize_source_tier(per_season.get(str(ep)))
    reason = "unknown"
    if tier == "mixed":
        reason = "mixed"
    elif tier in {"bd", "dvd", "web"}:
        season_reasons = work.get("season_reasons")
        if isinstance(season_reasons, dict):
            per_reason = season_reasons.get(str(season))
            if isinstance(per_reason, dict) and per_reason.get(tier):
                reason = str(per_reason[tier])
            elif isinstance(per_reason, str) and per_reason:
                reason = per_reason
        if reason == "unknown":
            reason = f"filename_{tier}"
    return tier, reason


def _section_specificity(work, canon_file: str) -> int:
    if not canon_file:
        return 0
    best = 0
    for loc in work.get("section_locations") or ():
        cloc = plex.canonical_path(str(loc))
        if cloc and plex.path_under_prefix(canon_file, cloc):
            if len(cloc) > best:
                best = len(cloc)
    return best


def _work_slot_observations(work, slot, section_tiers=None) -> list[dict]:
    """Return physical-file-aware observations for one (work, slot) in Plex."""
    sec_tier = _section_tier(work, section_tiers)
    sec_key = str(work.get("section_key") or "").strip()
    raw_parts = None
    if slot == "movie":
        mp = work.get("movie_parts")
        if isinstance(mp, list) and mp:
            raw_parts = mp
    else:
        season, ep = slot
        ep_parts = work.get("season_ep_parts")
        if isinstance(ep_parts, dict):
            per_s = ep_parts.get(str(season))
            if isinstance(per_s, dict):
                cand = per_s.get(str(ep))
                if isinstance(cand, list) and cand:
                    raw_parts = cand

    obs: list[dict] = []
    if raw_parts:
        for idx, item in enumerate(raw_parts):
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            cfile = plex.canonical_path(str(item[0] or ""))
            auto_tier = normalize_source_tier(item[1])
            auto_reason = str(item[2] or "unknown")
            if auto_tier in {"bd", "dvd", "web"} and (not auto_reason or auto_reason == "unknown"):
                auto_reason = f"filename_{auto_tier}"
            file_key = cfile or f"virtual:{id(work)}:{slot}:{idx}"
            obs.append(
                {
                    "file_key": file_key,
                    "canon_file": cfile,
                    "auto_tier": auto_tier,
                    "auto_reason": auto_reason,
                    "sec_tier": sec_tier,
                    "sec_spec": _section_specificity(work, cfile),
                    "sec_key": sec_key,
                    "rating_key": str(work.get("rating_key") or ""),
                    "work_ids": work.get("ids") or (),
                    "plex_slot": slot,
                }
            )
    if not obs:
        auto_tier, auto_reason = _legacy_work_slot_tier_reason(work, slot)
        obs.append(
            {
                "file_key": f"virtual:{id(work)}:{slot}:0",
                "canon_file": "",
                "auto_tier": auto_tier,
                "auto_reason": auto_reason,
                "sec_tier": sec_tier,
                "sec_spec": 0,
                "sec_key": sec_key,
                "rating_key": str(work.get("rating_key") or ""),
                "work_ids": work.get("ids") or (),
                "plex_slot": slot,
            }
        )
    return obs


def _resolve_single_file_obs(file_obs: list[dict]) -> tuple[str, str, str]:
    """Deduplicate observations pointing to ONE physical file across overlapping libraries.

    A single physical file NEVER produces 'mixed' — conflicting library overrides resolve by
    most specific section location prefix, then agreement with auto detection, then section key.
    """
    canon_file = next((o["canon_file"] for o in file_obs if o["canon_file"]), "")
    known_autos = [
        (o["auto_tier"], o["auto_reason"])
        for o in file_obs
        if o["auto_tier"] in {"bd", "dvd", "web", "mixed"}
    ]
    if known_autos:
        best_auto_tier, best_auto_reason = min(
            known_autos, key=lambda pair: plex._REASON_PRIORITY.get(pair[1], 90)
        )
    else:
        best_auto_tier, best_auto_reason = "unknown", "unknown"

    sec_overrides = [o for o in file_obs if o["sec_tier"] in {"bd", "dvd", "web"}]
    if sec_overrides:
        unique_tiers = {o["sec_tier"] for o in sec_overrides}
        if len(unique_tiers) == 1:
            return canon_file, next(iter(unique_tiers)), "plex_section"
        max_spec = max(o["sec_spec"] for o in sec_overrides)
        most_specific = [o for o in sec_overrides if o["sec_spec"] == max_spec]
        spec_tiers = {o["sec_tier"] for o in most_specific}
        if len(spec_tiers) == 1:
            return canon_file, next(iter(spec_tiers)), "plex_section"
        if best_auto_tier in spec_tiers:
            return canon_file, best_auto_tier, "plex_section"
        # Deterministic tie-break on lowest numeric section key so a single file is never mixed.
        chosen = min(
            most_specific,
            key=lambda o: (
                int(o["sec_key"]) if o["sec_key"].isdecimal() else 999999,
                {"bd": 0, "dvd": 1, "web": 2}.get(o["sec_tier"], 9),
            ),
        )
        return canon_file, chosen["sec_tier"], "plex_section"

    return canon_file, best_auto_tier, best_auto_reason


def _resolve_slot_observations(
    obs_list: list[dict],
) -> tuple[str, str, list[tuple[str, str, str]]]:
    """Resolve one slot's Plex observations into (tier, reason, [(canon_file, tier, reason), ...])."""
    if not obs_list:
        return "unknown", "unknown", []
    by_file: dict[str, list[dict]] = defaultdict(list)
    for item in obs_list:
        by_file[item["file_key"]].append(item)
    resolved_files: list[tuple[str, str, str]] = [
        _resolve_single_file_obs(group) for group in by_file.values()
    ]
    slot_tier = summarize_tier([t for _, t, _ in resolved_files]) or "unknown"
    if slot_tier == "mixed":
        slot_reason = "mixed"
    elif slot_tier in {"bd", "dvd", "web"}:
        matching_reasons = [
            r for _, t, r in resolved_files if t == slot_tier and r and r != "unknown"
        ]
        slot_reason = (
            min(matching_reasons, key=lambda r: plex._REASON_PRIORITY.get(r, 90))
            if matching_reasons
            else f"filename_{slot_tier}"
        )
    else:
        slot_reason = "unknown"
    return slot_tier, slot_reason, resolved_files


def _summarize_plex_reason(slot_reasons, summary_tier):
    if summary_tier is None:
        return None
    if summary_tier == "mixed":
        return "mixed"
    if summary_tier not in {"bd", "dvd", "web"}:
        return "unknown"
    matching = [
        r for t, r in slot_reasons if t == summary_tier and r and r != "unknown"
    ]
    if not matching:
        return f"filename_{summary_tier}"
    return min(matching, key=lambda r: plex._REASON_PRIORITY.get(r, 90))


def _matches(work, season, start=None, end=None, season_set_map=None):
    if work["kind"] == "movie":
        return {"movie"}
    if season is None:
        return set()
    s_key = str(season)
    s_int = int(season)
    if season_set_map is not None:
        eps_set = season_set_map.get(s_key)
        if not eps_set:
            return set()
        if start is None:
            return {(s_int, e) for e in eps_set}
        if end is None or end == start:
            return {(s_int, start)} if start in eps_set else set()
        if end - start < len(eps_set):
            return {(s_int, e) for e in range(start, end + 1) if e in eps_set}
        return {(s_int, e) for e in eps_set if start <= e <= end}
    episodes = work["seasons"].get(s_key, [])
    return {(s_int, e) for e in episodes if start is None or start <= e <= end}


def _work_multi_spans(work):
    spans = []
    seen = set()
    for raw in work.get("multi_episodes") or ():
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            span = (int(raw[0]), int(raw[1]), int(raw[2]))
            if span[2] > span[1] and span not in seen:
                seen.add(span)
                spans.append(span)
    for raw in (work.get("episode_ids") or {}).values():
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            span = (int(raw[0]), int(raw[1]), int(raw[2]))
            if span[2] > span[1] and span not in seen:
                seen.add(span)
                spans.append(span)
    return spans


def _plex_ordering_compatible(
    work: dict, provider: str, ordering: str, *, season: int | None = None
) -> bool:
    """Verify whether a Plex show's episode ordering allows safe episode-number fallback."""
    show_ord = str(work.get("show_ordering") or "").strip().lower()
    group = metadata.group_of(ordering)
    if group:
        # TMDB 剧集组：Plex 这部剧选的必须正是这个剧集组，才能按集号对上。
        return provider == "tmdb" and group in show_ord
    if re.search(r"[0-9a-f]{24}", show_ord):
        # H74：Plex 选用了不含特别篇的 TMDB 剧集组时，S00 仍按默认集号落盘，可按号识别但不改动整剧排序。
        if season == 0 and provider == "tmdb" and ordering == "aired":
            return True
        # Plex 这部剧选的是某个 TMDB 剧集组，正片集号不是播出集序的。
        return False
    if ordering == "dvd":
        if "dvd" not in show_ord:
            return False
        if provider == "tmdb" and "tvdb" in show_ord:
            return False
        if provider == "tvdb" and "tmdb" in show_ord:
            return False
        return True
    # Aired ordering
    if not show_ord:
        return True
    if "dvd" in show_ord or "absolute" in show_ord:
        return False
    if provider == "tmdb" and "tvdb" in show_ord:
        return False
    if provider == "tvdb" and "tmdb" in show_ord:
        return False
    return True


def _confirmed_matches(row, by_id, season_sets=None, section_tiers=None, slot_obs=None):
    saved = json.loads(row["work"])
    identity = f"{row['provider']}:{row['work_id']}"
    identities = {
        identity,
        *(
            f"{p}:{v}"
            for p, v in (saved.get("external_ids") or {}).items()
            if p in ("tmdb", "tvdb") and v
        ),
    }
    works = {
        id(work): work for ref in identities for work in by_id.get((row["kind"], ref), ())
    }
    checked = json.loads(row["checked"])
    checked_slots = set()
    for key, _, _ in checked:
        ep = re.fullmatch(r"S(\d+)E(\d+)", str(key))
        if ep:
            checked_slots.add((int(ep[1]), int(ep[2])))
    if slot_obs is None:
        slot_obs = defaultdict(list)
    for work in works.values():
        if row["kind"] == "movie":
            slot_obs["movie"].extend(
                _work_slot_observations(work, "movie", section_tiers)
            )
            continue
        episode_ids = work.get("episode_ids", {})
        provider = row["provider"]
        ordering = row["ordering"]
        same_order = (
            identity in work["ids"]
            and _plex_ordering_compatible(work, provider, ordering)
        )
        specials_fallback = (
            not same_order
            and identity in work["ids"]
            and _plex_ordering_compatible(work, provider, ordering, season=0)
        )
        same_aired = ordering == "aired" and same_order
        multi_spans = _work_multi_spans(work) if same_aired else []
        s_map = season_sets.get(id(work)) if season_sets is not None else None
        # Track ONLY the specific Plex slots already bound to a provider episode GUID, so
        # episodes lacking GUIDs can still safely fall back by number when ordering matches.
        slots_with_provider_guid = set()
        for guid, pos in episode_ids.items():
            if (
                guid.startswith(provider + ":")
                and isinstance(pos, (list, tuple))
                and len(pos) >= 2
            ):
                s_i, ep_s = int(pos[0]), int(pos[1])
                ep_e = int(pos[2]) if len(pos) >= 3 else ep_s
                for ep_n in range(ep_s, ep_e + 1):
                    slots_with_provider_guid.add((s_i, ep_n))
        for key, source_id, _ in checked:
            ep_match = re.fullmatch(r"S(\d+)E(\d+)", str(key))
            canonical_slot = (
                (int(ep_match[1]), int(ep_match[2])) if ep_match else None
            )
            # Episode GUIDs remain stable when DVD and broadcast numbering differ.
            match = episode_ids.get(f"{provider}:{source_id}")
            if match:
                if len(match) >= 3:
                    s_num, start_num, end_num = (
                        int(match[0]),
                        int(match[1]),
                        int(match[2]),
                    )
                    target_slot = canonical_slot or (s_num, start_num)
                    slot_obs[target_slot].extend(
                        _work_slot_observations(work, (s_num, start_num), section_tiers)
                    )
                    if same_aired and end_num > start_num:
                        for ep_num in range(start_num + 1, end_num + 1):
                            if (s_num, ep_num) in checked_slots:
                                slot_obs[(s_num, ep_num)].extend(
                                    _work_slot_observations(
                                        work, (s_num, ep_num), section_tiers
                                    )
                                )
                else:
                    plex_slot = (int(match[0]), int(match[1]))
                    target_slot = canonical_slot or plex_slot
                    slot_obs[target_slot].extend(
                        _work_slot_observations(work, plex_slot, section_tiers)
                    )
            elif (same_aired or (specials_fallback and canonical_slot is not None and canonical_slot[0] == 0)) and canonical_slot is not None:
                s_num, ep_num = canonical_slot
                if any(
                    span_s == s_num and span_start < ep_num <= span_end
                    for span_s, span_start, span_end in multi_spans
                ):
                    slot_obs[(s_num, ep_num)].extend(
                        _work_slot_observations(work, (s_num, ep_num), section_tiers)
                    )
                elif (s_num, ep_num) not in slots_with_provider_guid:
                    for p_slot in _matches(work, s_num, ep_num, ep_num, s_map):
                        slot_obs[(s_num, ep_num)].extend(
                            _work_slot_observations(work, p_slot, section_tiers)
                        )
    return slot_obs


def _s0_title_index(status: dict, works: list[dict]) -> dict[str, list[tuple[dict, int, str]]]:
    """Folded S00 episode title -> [(work, episode, year)] index for O(1) movie-to-special lookup."""
    updated = float(status.get("updated") or 0)
    if updated > 0:
        cache_key = (id(works), updated)
        with _index_lock:
            cached = _s0_index_cache.get(cache_key)
        if cached is not None:
            return cached
    s0_by_title: dict[str, list[tuple[dict, int, str]]] = {}
    for work in works:
        if work.get("kind") != "tv":
            continue
        s0_meta = (work.get("season_ep_meta") or {}).get("0")
        if not s0_meta:
            continue
        s0_eps = set((work.get("seasons") or {}).get("0", ()))
        for ep in sorted(s0_eps):
            meta = s0_meta.get(str(ep))
            if not isinstance(meta, dict):
                continue
            ep_title = fold(meta.get("title") or "")
            if len(ep_title) >= 2:
                s0_by_title.setdefault(ep_title, []).append(
                    (work, int(ep), str(meta.get("date") or "")[:4])
                )
    if updated > 0:
        with _index_lock:
            _s0_index_cache[cache_key] = s0_by_title
            while len(_s0_index_cache) > 8:
                _s0_index_cache.pop(next(iter(_s0_index_cache)))
    return s0_by_title


def _build_or_get_index(status: dict, works: list[dict]):
    updated = float(status.get("updated") or 0)
    if updated > 0:
        cache_key = (id(works), updated)
        with _index_lock:
            cached = _index_cache.get(cache_key)
        if cached is not None:
            return cached
    # 索引由多个请求共用，查询片库里没有的作品时不应留下空条目。
    by_id, by_name = {}, {}
    season_sets = {}
    for work in works:
        if work.get("kind") != "movie":
            season_sets[id(work)] = {
                str(s): set(eps) for s, eps in (work.get("seasons") or {}).items()
            }
        for identity in work["ids"]:
            by_id.setdefault((work["kind"], identity), []).append(work)
        for title in {fold(s) for s in work["titles"]}:
            by_name.setdefault((work["kind"], title, work["year"]), []).append(work)
    if updated > 0:
        with _index_lock:
            _index_cache[cache_key] = (by_id, by_name, season_sets)
            while len(_index_cache) > 8:
                _index_cache.pop(next(iter(_index_cache)))
    return by_id, by_name, season_sets


def _cached_tmdb_cour_range(
    conn, cred_hash: str, tmdb_id: str, season: int, card: dict
) -> tuple[int, int] | None:
    """Use cached TMDB episodes (zero network) to verify exact split-cour range by premiere date + count."""
    ep_count = card.get("episode_count")
    year_day = str(card.get("date") or "")
    if not isinstance(ep_count, int) or ep_count <= 0 or len(year_day) != 10:
        return None
    episodes, _ = _cached_tmdb_episodes(conn, cred_hash, tmdb_id)
    if episodes is None:
        return None
    season_eps = sorted(
        (
            (int(e["episode"]), str(e.get("date") or ""))
            for e in episodes
            if isinstance(e, dict)
            and e.get("season") == season
            and e.get("episode") is not None
        ),
        key=lambda pair: pair[0],
    )
    if not season_eps:
        return None
    if len(season_eps) == ep_count and season_eps[0][1] == year_day:
        return season_eps[0][0], season_eps[-1][0]
    for idx, (ep_num, air_date) in enumerate(season_eps):
        if air_date == year_day and idx + ep_count <= len(season_eps):
            end_ep = season_eps[idx + ep_count - 1][0]
            return ep_num, end_ep
    return None


def _credential_hash(config) -> str:
    if not isinstance(config, dict):
        return ""
    return hashlib.sha256(
        compact(
            [config.get(k) for k in ("tmdb_token", "tvdb_key", "tvdb_pin")]
        ).encode()
    ).hexdigest()[:24]


def _resolve_unbounded_season_range(
    conn,
    ns: str,
    cred_hash: str,
    tmdb_id: str,
    season: int,
    work: dict,
    card: dict,
    s_map,
    *,
    peer_starts: dict[tuple[str, int], list[int]] | None = None,
) -> tuple[int | None, int | None, bool]:
    """Return (start, end, allowed) for a whole-season mapping without explicit episode/episodeEnd.

    Guards split-cour anime in live mode so Cour 1 (e.g. 12 eps) does not absorb Cour 2 (E13-E24)
    and Cour 2 without verified offset does not inherit Cour 1's tier.
    """
    if ns != "live" or work.get("kind") == "movie":
        return None, None, True
    eps_set = s_map.get(str(season)) if s_map is not None else set(work["seasons"].get(str(season), ()))
    if not eps_set:
        return None, None, False
    # 1. If TMDB episode metadata is locally cached, check exact premiere-date + episode_count verification.
    verified = _cached_tmdb_cour_range(conn, cred_hash, tmdb_id, season, card)
    if verified is not None:
        return verified[0], verified[1], True
    ep_count = card.get("episode_count")
    if isinstance(ep_count, int) and ep_count > 0:
        max_ep = max(eps_set)
        if max_ep > ep_count or len(eps_set) > ep_count:
            # Plex season clearly has more episodes than this Bangumi entry -> split cour!
            card_year = str(card.get("date") or "")[:4]
            work_year = str(work.get("year") or "")[:4]
            if season == 1 and card_year and work_year and card_year == work_year:
                upper = ep_count
                if peer_starts:
                    later = [p for p in peer_starts.get((str(tmdb_id), season), ()) if p > 1]
                    if later:
                        upper = min(upper, min(later) - 1)
                return 1, max(1, upper), True
            # Later cour or different year without explicit range or cached air-date proof:
            # keep at series level (do not bleed Cour 1 episodes into Cour 2).
            return None, None, False
    return None, None, True


def _original_starts(card, targets):
    """裁剪后只有能核实原始单季连续范围时，才允许按原始起点回写观看进度。"""
    groups = target_groups(targets)
    if len(groups) != 1:
        return {}
    (kind, _), group = next(iter(groups.items()))
    if kind != "tv" or len(group) != len(targets):
        return {}
    keys, exact = episode_keys(group)
    if not exact or not keys or len(keys) != card.get("episode_count"):
        return {}
    seasons = {int(t["season"]) for t in group}
    if len(seasons) != 1:
        return {}
    start = min(int(t["episode"]) for t in group)
    end = max(int(t.get("episodeEnd") or t["episode"]) for t in group)
    if end - start + 1 != len(keys):
        return {}
    return {seasons.pop(): start}


def _fallback_rejected(work, rows):
    """同名回退只检查当前作品的播出集序。缺少 ID 时不能证明它与已排除的作品不同。"""
    ids = set(work.get("ids") or ())
    for row in rows:
        if row["kind"] != work["kind"] or row["ordering"] != "aired":
            continue
        if not ids or f"{row['provider']}:{row['work_id']}" in ids:
            return True
    return False


def annotate(root, config, cards, activity=None):
    status, works = plex.snapshot(root, config, with_works=True, activity=activity)
    if status["state"] != "ready":
        return status, cards
    section_tiers = (
        config.get("plex_section_tiers") if isinstance(config, dict) else None
    ) or {}
    by_id, by_name, season_sets = _build_or_get_index(status, works)
    s0_by_title = _s0_title_index(status, works)
    watch = plex.watch_index(root, config)
    machine = plex.machine(root, config)
    web = plex.web_base(config)

    ns = namespace(config)
    cred_hash = _credential_hash(config) if ns == "live" else ""
    if ns == "live":
        # 带上设置：对照表的下载要按设置里的代理走。
        matching._update_background(root, config)
    peer_starts: dict[tuple[str, int], list[int]] = defaultdict(list)
    with db_at(root) as conn:
        matches = subject_matches(conn, ns, [row["subject_id"] for row in cards])
        if ns == "live":
            for sid, targets in matches.targets.items():
                for t in matches.originals.get(sid, targets):
                    if (
                        isinstance(t, dict)
                        and t.get("type") == "tv"
                        and t.get("season") is not None
                        and t.get("episode") is not None
                    ):
                        peer_starts[(str(t["id"]), int(t["season"]))].append(int(t["episode"]))

        episode_lists: dict[str, list | None] = {}
        to_warm: set[str] = set()

        def tmdb_episodes(tmdb_id):
            """TMDB's cached episode list for a series; a missing or stale one is fetched later."""
            if tmdb_id not in episode_lists:
                if ns == "demo":
                    try:
                        episodes = metadata.get_episodes(config, "tmdb", "tv", str(tmdb_id), "aired")
                    except CatalogError:
                        episodes = None
                else:
                    episodes, updated = _cached_tmdb_episodes(conn, cred_hash, tmdb_id)
                    if episodes is None or time.time() - updated > _EPISODES_STALE:
                        to_warm.add(tmdb_id)
                episode_lists[tmdb_id] = episodes
            return episode_lists[tmdb_id]

        marked = []
        for card in cards:
            sid = card["subject_id"]
            slot_obs: dict[object, list[dict]] = defaultdict(list)
            card_cross_entry = None
            card_renumbering: list[dict] = []
            seen_renum: set[tuple[str, str, str]] = set()
            # Where this Bangumi entry begins in each Plex season, so that its episode
            # 1 can be found again (a second cour starts at S01E13, not S01E01).
            starts: dict[int, int] = {}

            def begins(season, episode):
                if season is not None:
                    season, episode = int(season), int(episode or 1)
                    starts[season] = min(starts.get(season, episode), episode)  # noqa: B023 — begins 只在本轮迭代内调用
            confirmed = matches.confirmed.get(sid)
            proposals = matches.targets.get(sid)
            if confirmed:
                for row in confirmed:
                    _confirmed_matches(
                        row, by_id, season_sets, section_tiers, slot_obs=slot_obs
                    )
                    if row["kind"] != "movie":
                        for key, _, _ in json.loads(row["checked"]):
                            if ep := re.fullmatch(r"S(\d+)E(\d+)", str(key)):
                                begins(ep[1], ep[2])
            elif proposals:
                for target in proposals:
                    ref = (target["type"], "tmdb:" + str(target["id"]))
                    start = target.get("episode")
                    end = target.get("episodeEnd") or start
                    season_val = target.get("season")
                    for work in by_id.get(ref, ()):
                        if work["kind"] != "movie" and not _plex_ordering_compatible(
                            work, "tmdb", "aired", season=season_val
                        ):
                            # Plex numbers this show by another ordering (TheTVDB), so its
                            # episode numbers say nothing about TMDB's; each episode's own
                            # tmdb:// GUID still does.
                            episodes = (
                                tmdb_episodes(str(target["id"]))
                                if ns == "live" and season_val is not None
                                else None
                            )
                            if episodes is None:
                                continue
                            s_num = int(season_val)
                            eff_start, eff_end = start, end
                            if eff_start is None:
                                # A whole-season target: guard split cours by TMDB's own
                                # episode list, not by Plex's differently numbered season.
                                tmdb_map = {
                                    str(s_num): {
                                        int(e["episode"])
                                        for e in episodes
                                        if isinstance(e, dict)
                                        and e.get("season") == s_num
                                        and e.get("episode") is not None
                                    }
                                }
                                eff_start, eff_end, allowed = _resolve_unbounded_season_range(
                                    conn,
                                    ns,
                                    cred_hash,
                                    str(target["id"]),
                                    s_num,
                                    work,
                                    card,
                                    tmdb_map,
                                    peer_starts=peer_starts,
                                )
                                if not allowed:
                                    continue
                            begins(s_num, eff_start)
                            for tmdb_slot, plex_slot in _guid_bridge(
                                work, episodes, s_num, eff_start, eff_end
                            ).items():
                                slot_obs[tmdb_slot].extend(
                                    _work_slot_observations(work, plex_slot, section_tiers)
                                )
                            continue
                        s_map = season_sets.get(id(work))
                        eff_start, eff_end = start, end
                        if (
                            work["kind"] != "movie"
                            and season_val is not None
                            and eff_start is None
                        ):
                            eff_start, eff_end, allowed = _resolve_unbounded_season_range(
                                conn,
                                ns,
                                cred_hash,
                                str(target["id"]),
                                int(season_val),
                                work,
                                card,
                                s_map,
                                peer_starts=peer_starts,
                            )
                            if not allowed:
                                continue
                        if work["kind"] != "movie":
                            begins(season_val, eff_start)
                        # H58：当 Plex 携带单集 TMDB GUID 且已缓存分集表时，先按单集 ID 对照，
                        # 避免旧集号被新内容占用后误算覆盖或重复计数。
                        renumbered = []
                        episodes_for_work = None
                        if (
                            work["kind"] != "movie"
                            and season_val is not None
                            and work.get("episode_ids")
                        ):
                            episodes_for_work = tmdb_episodes(str(target["id"]))
                            if episodes_for_work:
                                renumbered = detect_renumbered_episodes(
                                    work, episodes_for_work, "tmdb"
                                )
                        if renumbered and episodes_for_work:
                            s_num = int(season_val)
                            bridged = _guid_bridge(
                                work, episodes_for_work, s_num, eff_start, eff_end
                            )
                            blocked_plex_slots = {
                                item["plex_slot"]
                                for item in renumbered
                                if item["occupied_by_new_content"]
                            }
                            for item in renumbered:
                                target_in_range = (
                                    (
                                        item["plex_slot"][0] == s_num
                                        and (eff_start is None or eff_start <= item["plex_slot"][1] <= (eff_end or eff_start))
                                    )
                                    or (
                                        item["provider_slot"][0] == s_num
                                        and (eff_start is None or eff_start <= item["provider_slot"][1] <= (eff_end or eff_start))
                                    )
                                )
                                if target_in_range:
                                    rkey = (
                                        item["provider_episode_id"],
                                        item["plex_key"],
                                        item["provider_key"],
                                    )
                                    if rkey not in seen_renum:
                                        seen_renum.add(rkey)
                                        card_renumbering.append(item)
                            for tmdb_slot, plex_slot in bridged.items():
                                slot_obs[tmdb_slot].extend(
                                    _work_slot_observations(work, plex_slot, section_tiers)
                                )
                            # 仅对未被单集 GUID 改号占用的槽位保留按号回退。
                            for slot in _matches(
                                work, season_val, eff_start, eff_end, s_map
                            ):
                                if slot in bridged or slot in blocked_plex_slots:
                                    continue
                                slot_obs[slot].extend(
                                    _work_slot_observations(work, slot, section_tiers)
                                )
                        else:
                            for slot in _matches(
                                work, season_val, eff_start, eff_end, s_map
                            ):
                                slot_obs[slot].extend(
                                    _work_slot_observations(work, slot, section_tiers)
                                )
                # H57：同名独立短剧在 Plex 已有独立条目时，与主系列特别篇映射共享覆盖状态。
                if not slot_obs:
                    standalone = _standalone_special_match(
                        card,
                        proposals,
                        by_name,
                        season_sets,
                        matches.rejections.get(sid, ()),
                        section_tiers,
                    )
                    if standalone is not None:
                        for st_slot, st_obs in standalone["slot_obs"].items():
                            slot_obs[st_slot].extend(st_obs)
                        card_cross_entry = standalone["info"]
                # H66：电影与 TV S00 特别篇对应同一故事时，互查另一媒体库已有文件。
                if not slot_obs:
                    cross_kind = _cross_kind_story_match(
                        card,
                        proposals,
                        works,
                        by_name,
                        season_sets,
                        matches.rejections.get(sid, ()),
                        section_tiers,
                        s0_by_title=s0_by_title,
                    )
                    if cross_kind is not None:
                        for ck_slot, ck_obs in cross_kind["slot_obs"].items():
                            slot_obs[ck_slot].extend(ck_obs)
                        card_cross_entry = cross_kind["info"]
                if sid in matches.originals:
                    starts = _original_starts(card, matches.originals[sid])
            else:
                # A unique exact title, work type and premiere year can identify a movie
                # or the first season. Deduplicate works sharing identical external IDs
                # across overlapping Plex libraries while keeping anonymous duplicates ambiguous.
                kind = "movie" if card["type"] == "Movie" else "tv"
                candidates = {}
                for name in (card.get("title"), card.get("original_title")):
                    if name:
                        for work in by_name.get((kind, fold(name), card["date"][:4]), ()):
                            if _fallback_rejected(work, matches.rejections.get(sid, ())):
                                continue
                            candidates[id(work)] = work
                groups: dict[object, list[dict]] = defaultdict(list)
                for work in candidates.values():
                    ext_ids = tuple(sorted(work.get("ids") or ()))
                    gkey = ("ids", ext_ids) if ext_ids else ("anon", id(work))
                    groups[gkey].append(work)
                if len(groups) == 1:
                    ep_count = card.get("episode_count")
                    for work in next(iter(groups.values())):
                        if work["kind"] != "movie" and not _plex_ordering_compatible(
                            work, "tmdb", "aired", season=1
                        ):
                            continue
                        s_map = season_sets.get(id(work))
                        start_ep = None
                        end_ep = None
                        if (
                            work["kind"] != "movie"
                            and isinstance(ep_count, int)
                            and ep_count > 0
                        ):
                            s1_eps = (
                                s_map.get("1")
                                if s_map is not None
                                else set(work["seasons"].get("1", ()))
                            )
                            if s1_eps and max(s1_eps) > ep_count:
                                start_ep, end_ep = 1, ep_count
                        if work["kind"] != "movie":
                            begins(1, 1)
                        for slot in _matches(
                            work, 1, start_ep, end_ep, season_set_map=s_map
                        ):
                            slot_obs[slot].extend(
                                _work_slot_observations(work, slot, section_tiers)
                            )
                if not slot_obs:
                    cross_kind = _cross_kind_story_match(
                        card,
                        [],
                        works,
                        by_name,
                        season_sets,
                        matches.rejections.get(sid, ()),
                        section_tiers,
                        s0_by_title=s0_by_title,
                    )
                    if cross_kind is not None:
                        for ck_slot, ck_obs in cross_kind["slot_obs"].items():
                            slot_obs[ck_slot].extend(ck_obs)
                        card_cross_entry = cross_kind["info"]

            slot_tiers: dict[object, str] = {}
            slot_files: dict[object, list[tuple[str, str, str]]] = {}
            slot_reasons: list[tuple[str, str]] = []
            for slot, obs_list in slot_obs.items():
                stier, sreason, resolved_files = _resolve_slot_observations(obs_list)
                slot_tiers[slot] = stier
                slot_files[slot] = resolved_files
                if stier in {"bd", "dvd", "web", "mixed"} and sreason:
                    slot_reasons.append((stier, sreason))

            summary_tier = summarize_tier(slot_tiers.values()) if slot_tiers else None
            plex_ids = {
                ("movie" if slot == "movie" else "tv", ident)
                for slot, obs_list in slot_obs.items()
                for o in obs_list
                for ident in o["work_ids"]
            }
            # What the Plex account has already seen of this card's episodes.
            watched, plex_key, watched_slots = 0, "", []
            for slot, obs_list in slot_obs.items():
                for seen_in in obs_list:
                    plex_key = plex_key or seen_in.get("rating_key") or ""
                    # Plex keeps watch state under its own numbering, which can differ.
                    state = (watch.get(seen_in.get("rating_key") or "") or {}).get(
                        seen_in.get("plex_slot", slot)
                    )
                    if state and state["watched"]:
                        watched += 1
                        watched_slots.append(slot)
                        break
            marked.append(
                {
                    **card,
                    "plex_downloaded": bool(slot_tiers),
                    "plex_count": len(slot_tiers),
                    "plex_watched": watched,
                    "plex_open": plex.open_url(machine, plex_key, web) if slot_tiers else "",
                    "plex_source_tier": summary_tier,
                    "plex_source_reason": _summarize_plex_reason(
                        slot_reasons, summary_tier
                    ),
                    "_plex_slot_tiers": slot_tiers,
                    "_plex_slot_files": slot_files,
                    "_plex_ids": plex_ids,
                    "_plex_watched_slots": watched_slots,
                    "_plex_starts": starts,
                    **({"_cross_entry": card_cross_entry} if card_cross_entry else {}),
                    **(
                        {"_episode_renumbering": _public_renumbering(card_renumbering)}
                        if card_renumbering
                        else {}
                    ),
                }
            )
    _warm_tmdb_episodes(config, to_warm)
    return status, marked
