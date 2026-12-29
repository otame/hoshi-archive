"""Shared collection reads, episode scopes and local/Plex source reconciliation."""

import logging
import re
import threading
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from ..db import readonly_library
from ..logging_setup import log_swallowed
from ..storage import json_dict, json_optional
from .common import db_at
from .scopes import subject_matches

log = logging.getLogger(__name__)


def safe_json_list(raw) -> list:
    value = raw if isinstance(raw, list) else json_optional(raw)
    return value if isinstance(value, list) else []


def key_to_slot(key):
    if key == "movie":
        return "movie"
    m = re.fullmatch(r"S(\d+)E(\d+)", str(key or ""), re.IGNORECASE)
    if m:
        return (int(m[1]), int(m[2]))
    return str(key or "")


def parse_subject_link(raw_link):
    sid_val = json_optional(raw_link, raw_link) if isinstance(raw_link, str) else raw_link
    if sid_val is not None and str(sid_val).isdecimal():
        return int(str(sid_val))
    return None


def identities(provider, source_id, external_ids=None) -> set[str]:
    ids = set()
    if provider in ("tmdb", "tvdb") and str(source_id or "").strip():
        ids.add(f"{provider}:{str(source_id).strip()}")
    if isinstance(external_ids, dict):
        for p, v in external_ids.items():
            if p in ("tmdb", "tvdb") and v:
                ids.add(f"{p}:{v}")
    return ids


def work_identities(work) -> set[str]:
    return identities(
        str(work.get("provider") or ""), work.get("source_id"), work.get("external_ids")
    )


def load_collection_headers(root, library=None):
    """Lightweight read of non-deleted collections without fetching or decoding reports."""
    query = """SELECT id, kind, lifecycle, state, cancelled, link_source, work, ordering, targets, library_root
               FROM collections
               WHERE state<>'deleted'"""
    try:
        if library is not None:
            return library.store.all(query)
        with readonly_library(root, timeout=5) as con:
            return [] if con is None else con.execute(query).fetchall()
    except Exception:
        log_swallowed(log, "读取片单失败，条目会显示成没有片单")
        return []


def load_collection_reports(root, cids, library=None):
    """Fetch raw report blobs ONLY for collections matched to the current card slice."""
    if not cids:
        return {}
    ids = sorted({str(cid) for cid in cids})

    def fetch(query):
        reports = {}
        for offset in range(0, len(ids), 400):
            chunk = tuple(ids[offset : offset + 400])
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT id, report FROM collections WHERE id IN ({placeholders})"
            for row in query(sql, chunk):
                reports[str(row["id"])] = json_dict(row["report"])
        return reports

    try:
        if library is not None:
            return fetch(library.store.all)
        with readonly_library(root, timeout=5) as con:
            return {} if con is None else fetch(con.execute)
    except Exception:
        log_swallowed(log, "读取片单的入库结果失败，条目会显示成没有入库")
        return {}


def paused_subscriptions(root, library=None) -> set[str]:
    """订阅还在、但已经暂停的片单。完结停订的也会关掉订阅，它们的片单不再是追更中，由调用方按 lifecycle 区分。"""
    query = "SELECT collection_id FROM subscriptions WHERE enabled=0 OR status='paused'"
    try:
        if library is not None:
            rows = library.store.all(query)
        else:
            with readonly_library(root, timeout=5) as con:
                rows = [] if con is None else con.execute(query).fetchall()
    except Exception:
        log_swallowed(log, "读取已暂停的订阅失败")
        return set()
    return {str(row["collection_id"]) for row in rows}


_STRONG_PLEX_REASONS = frozenset(
    {
        "plex_section",
        "tracking_root",
        "filename_bd",
        "filename_dvd",
        "filename_web",
        "lossless_audio",
        "bd_audio",
        "pgs_subtitle",
        "bitmap_subtitle",
        "high_bitrate",
        "mkv_external_sub",
    }
)
_MERGED_REASON_PRIORITY = {
    "plex_section": 0,
    "tracking_root": 1,
    "filename_bd": 2,
    "filename_dvd": 2,
    "filename_web": 2,
    "lossless_audio": 3,
    "app_ledger": 4,
    "bd_audio": 5,
    "pgs_subtitle": 6,
    "bitmap_subtitle": 7,
    "high_bitrate": 8,
    "mkv_external_sub": 9,
    "mp4_hardsub": 10,
    "mp4_softsub": 11,
    "mkv_softsub": 12,
    "lossy_stream_web": 13,
    "mixed": 50,
    "unknown": 99,
}


def checked_slots(checked):
    """Read only verified TV episodes from a saved match."""
    for entry in safe_json_list(checked):
        if isinstance(entry, list) and entry:
            slot = key_to_slot(entry[0])
            if isinstance(slot, tuple):
                yield slot


def card_episode_scopes(root, config, cards):
    """Resolve per-subject verified works, orderings, and episode scopes for scope trimming."""
    with db_at(root) as conn:
        matches = subject_matches(conn, config or {}, cards)

    scopes = {}
    for card in cards:
        sid = card["subject_id"]
        confirmed = matches.confirmed.get(sid)
        if confirmed and card.get("type") != "Movie":
            slots = set()
            works = set()
            for r in confirmed:
                works.add(
                    (
                        str(r["provider"] or ""),
                        str(r["kind"] or "tv"),
                        str(r["work_id"] or ""),
                        str(r["ordering"] or "aired"),
                    )
                )
                slots.update(checked_slots(r["checked"]))
            if slots:
                scopes[sid] = {
                    "restricted": True,
                    "slots": slots,
                    "seasons": None,
                    "works": works,
                }
                continue
        proposals = () if card.get("type") == "Movie" else matches.targets.get(sid, ())
        scope = scopes[sid] = _community_scope(proposals)
        if sid in matches.rejections:
            scope["rejections"] = matches.rejections[sid]
        if sid in matches.originals and card.get("type") != "Movie":
            scope["bound"] = _community_scope(matches.originals[sid])
    return scopes


def _community_scope(proposals):
    slots, seasons, works = set(), set(), set()
    for target in proposals:
        if not isinstance(target, dict) or target.get("type") != "tv":
            continue
        if target.get("id") is not None:
            works.add(("tmdb", "tv", str(target["id"]), "aired"))
        if target.get("season") is None:
            continue
        season = int(target["season"])
        seasons.add(season)
        if target.get("episode") is not None:
            start = int(target["episode"])
            end = int(target.get("episodeEnd") or start)
            if 0 <= end - start <= 10000:
                slots.update((season, ep) for ep in range(start, end + 1))
    return {
        "restricted": bool(slots or (seasons and seasons != {1})),
        "slots": slots or None,
        "seasons": seasons or None,
        "works": works,
    }


def bound_scope(scope):
    """明确绑定的片单仍按原始集段统计，人工排除只裁剪自动匹配。"""
    return scope.get("bound", scope) if scope else scope


def slot_in_scope(slot, scope) -> bool:
    if not scope or not scope.get("restricted"):
        return True
    slots = scope.get("slots")
    if slots is not None:
        return slot in slots
    seasons = scope.get("seasons")
    if seasons is not None:
        return isinstance(slot, tuple) and slot[0] in seasons
    return True


def _same_physical_file(local_dest: str, plex_canon: str) -> bool:
    if not local_dest or not plex_canon:
        return False
    from .. import plex as plex_mod

    cloc = plex_mod.canonical_path(local_dest)
    if not cloc:
        return False
    if cloc == plex_canon:
        return True
    # Cross-mount match (e.g. Docker /media/Show/S01/ep.mkv vs local D:/TV/Show/S01/ep.mkv)
    loc_parts = [p for p in cloc.split("/") if p]
    plx_parts = [p for p in plex_canon.split("/") if p]
    if len(loc_parts) >= 2 and len(plx_parts) >= 2:
        if (
            loc_parts[-1].casefold() == plx_parts[-1].casefold()
            and loc_parts[-2].casefold() == plx_parts[-2].casefold()
        ):
            return True
    return False


def _path_tail(path: str) -> tuple[str, ...]:
    """目录名加文件名：同一个文件从不同挂载点看过去，这两段不变。"""
    from .. import plex as plex_mod

    parts = [p for p in (plex_mod.canonical_path(path) or "").split("/") if p]
    return tuple(p.casefold() for p in parts[-2:])


def has_weak_plex_guess(slot_files: dict) -> bool:
    """Plex 有没有哪个文件的片源只是猜的（或认不出来），值得再查入库台账。"""
    return any(
        reason not in _STRONG_PLEX_REASONS
        for files in slot_files.values()
        for _, _, reason in files
    )


def ledger_entries_for_plex_files(
    slot_files: dict, slot_entries: dict, ledger_files: list[tuple[str, str, str]]
) -> dict[object, list[tuple[str, str, str]]]:
    """给 Plex 只能猜片源的文件找出同一作品里别的片单记下的入库记录，按集返回。

    只认同一个物理文件：不新增集，也不替换这一集已有的同文件记录。
    """
    found: dict[object, list[tuple[str, str, str]]] = {}
    if not ledger_files:
        return found
    # 长篇有上千集，先按路径末两段分组，免得逐个文件两两比较。
    by_tail = defaultdict(list)
    for entry in ledger_files:
        by_tail[_path_tail(entry[1])].append(entry)
    for slot, files in slot_files.items():
        for p_file, _, reason in files:
            if reason in _STRONG_PLEX_REASONS or any(
                _same_physical_file(dest, p_file) for _, dest, _ in slot_entries.get(slot, ())
            ):
                continue
            entries = [
                e for e in by_tail.get(_path_tail(p_file), ()) if _same_physical_file(e[1], p_file)
            ]
            if entries:
                found.setdefault(slot, []).extend(entries)
    return found


_stat_local = threading.local()


@contextmanager
def stat_batch():
    """在单次卡片列表计算内缓存目录/文件存在性检查，避免跨集重复 stat。"""
    before = getattr(_stat_local, "cache", None)
    _stat_local.cache = ({}, {})
    try:
        yield
    finally:
        _stat_local.cache = before


def _is_dir_cached(path_str: str) -> bool:
    cache = getattr(_stat_local, "cache", None)
    if cache is not None:
        dirs = cache[0]
        hit = dirs.get(path_str)
        if hit is not None:
            return hit
        val = Path(path_str).is_dir()
        dirs[path_str] = val
        return val
    return Path(path_str).is_dir()


def _is_file_cached(path_str: str) -> bool:
    cache = getattr(_stat_local, "cache", None)
    if cache is not None:
        files = cache[1]
        hit = files.get(path_str)
        if hit is not None:
            return hit
        val = Path(path_str).is_file()
        files[path_str] = val
        return val
    return Path(path_str).is_file()


def _local_dest_missing_on_disk(dest_str: str, lib_root: str, existing_roots: list[str]) -> bool:
    if not dest_str:
        return False
    from .. import plex as plex_mod

    cdest = plex_mod.canonical_path(dest_str)
    if not cdest:
        return False
    roots_to_check = existing_roots
    if lib_root:
        cl = plex_mod.canonical_path(lib_root)
        if cl and cl not in existing_roots and _is_dir_cached(lib_root):
            roots_to_check = [*existing_roots, cl]
    if any(plex_mod.path_under_prefix(cdest, r) for r in roots_to_check):
        return not _is_file_cached(dest_str)
    return False


def reconcile_slot_sources(
    local_entries: list[tuple[str, str, str]],
    plex_files: list[tuple[str, str, str]],
    existing_roots: list[str],
) -> tuple[str, str]:
    """Reconcile local ledger records and Plex files for ONE episode/movie slot.

    - Stale local entries whose dest file was replaced/deleted on disk drop out when Plex has a live file.
    - Local + Plex referring to the same physical file pick the highest-priority evidence (never 'mixed').
    - Only genuinely distinct live files or distinct episodes with opposing tiers yield 'mixed'.
    """
    from ..media.ledger import summarize_tier

    live_local = [
        entry
        for entry in local_entries
        if not (
            plex_files
            and _local_dest_missing_on_disk(entry[1], entry[2], existing_roots)
        )
    ]
    reconciled_local_idx: set[int] = set()
    resolved_pairs: list[tuple[str, str]] = []

    for p_file, p_tier, p_reason in plex_files:
        matched_idx = [
            idx
            for idx, (_, l_dest, _) in enumerate(live_local)
            if _same_physical_file(l_dest, p_file)
        ]
        if matched_idx:
            reconciled_local_idx.update(matched_idx)
            l_tier = summarize_tier([live_local[i][0] for i in matched_idx]) or "unknown"
            if p_tier in {"bd", "dvd", "web"} and p_reason in _STRONG_PLEX_REASONS:
                resolved_pairs.append((p_tier, p_reason))
            elif l_tier in {"bd", "dvd", "web"}:
                # Weak Plex heuristics (e.g. mkv_softsub on AAC BD) never override local ledger.
                resolved_pairs.append((l_tier, "app_ledger"))
            elif p_tier in {"bd", "dvd", "web", "mixed"}:
                resolved_pairs.append((p_tier, p_reason))
            else:
                resolved_pairs.append(("unknown", "unknown"))
        else:
            resolved_pairs.append((p_tier, p_reason))

    for idx, (l_tier, _, _) in enumerate(live_local):
        if idx in reconciled_local_idx:
            continue
        if l_tier in {"bd", "dvd", "web", "mixed"}:
            resolved_pairs.append((l_tier, "app_ledger"))
        else:
            resolved_pairs.append(("unknown", "unknown"))

    return source_from_evidence(resolved_pairs, in_library=True)


def source_from_evidence(pairs, in_library: bool):
    """Choose the combined source and strongest matching reason across files or episodes."""
    from ..media.ledger import summarize_tier

    known = [(t, r) for t, r in pairs if t in {"bd", "dvd", "web", "mixed"}]
    if not known:
        return ("unknown", "unknown") if in_library else (None, None)
    tier = summarize_tier(t for t, _ in known)
    if tier == "mixed":
        return tier, tier
    reasons = (r for t, r in known if t == tier and r and r != "unknown")
    return tier, min(
        reasons, key=lambda r: _MERGED_REASON_PRIORITY.get(r, 90), default=f"filename_{tier}"
    )


def existing_root_prefixes(known_roots: list) -> list:
    """Canonical prefixes of configured media roots that currently exist on disk."""
    from .. import plex as plex_mod

    return [
        prefix
        for r in known_roots
        if r and Path(r).is_dir() and (prefix := plex_mod.canonical_path(r))
    ]


def load_matched_reports_and_summaries(root, library, matched_cids, meta_by_cid, known_roots):
    """Batch-fetch reports & ledger ONLY for matched collections: (reports_by_cid, summaries)."""
    if not matched_cids:
        return {}, {}
    from ..media.ledger import collection_library_summaries

    data_dir = library.folder if library is not None else Path(root)
    reports_by_cid = load_collection_reports(root, matched_cids, library)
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
    return reports_by_cid, summaries
