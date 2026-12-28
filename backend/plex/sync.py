"""后台同步与快照：把 Plex 媒体库读进本地索引库，并给出当前状态和作品清单。"""

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..background import track_writer
from ..settings_ui import settings_metadata, settings_path
from .client import PlexError, _machine, _server_id
from .paths import canonical_path
from .reading import _PartialRefresh, _read_library_full
from .store import _meta_get, _meta_set, database
from .watch import _watch_changed, item_revision

log = logging.getLogger(__package__)  # 日志来源保持「backend.plex」


@dataclass
class _SyncRequest:
    config: dict
    cfg_hash: str
    activity: Callable | None
    again: bool = False
    sections: set[str] | None = None
    again_sections: set[str] | None = None


_lock = threading.Lock()
# Each busy server has one slot. Replacing its request supersedes the active read.
_running: dict[tuple[str, str], _SyncRequest] = {}
_works_cache_lock = threading.Lock()
_works_cache: dict[tuple[str, str, float, str], list[dict]] = {}
_interval = 15 * 60
_STREAM_CACHE_REFRESH_AGE = 7 * 86400
# 4: works carry their Plex rating key, and every episode's watch state is stored beside them.
PLEX_SCHEMA_VERSION = 5


def _config_hash(config) -> str:
    if not isinstance(config, dict):
        return ""
    fields = [
        canonical_path(config.get(k) or "")
        for k in (
            "download_root",
            "tv_root",
            "movie_root",
            "tracking_root",
            "plex_tracking_root",
        )
    ]
    fields.extend(canonical_path(path) for path in config.get("extra_tv_roots", []))
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:16]


def _load_stream_caches(
    root, server
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]], set[str]]:
    strict: dict[str, tuple[str, str]] = {}
    fallback: dict[str, tuple[str, str]] = {}
    stale_sigs: set[str] = set()
    cutoff = time.time() - _STREAM_CACHE_REFRESH_AGE
    try:
        with database(root) as conn:
            for row in conn.execute(
                "SELECT part_sig, tier, reason, updated FROM stream_cache WHERE server=?",
                (server,),
            ):
                sig = str(row["part_sig"])
                val = (str(row["tier"]), str(row["reason"]))
                strict[sig] = val
                if float(row["updated"] or 0) < cutoff:
                    stale_sigs.add(sig)
                parts = sig.rsplit("|", 1)
                if len(parts) == 2:
                    fallback.setdefault(parts[0], val)
    except sqlite3.Error:
        pass
    return strict, fallback, stale_sigs


def _load_existing_snapshot(root, server, request: _SyncRequest) -> tuple[_PartialRefresh | None, str]:
    """读取当前可用的已有作品快照和缓存的 machineIdentifier。"""
    try:
        with database(root) as conn:
            machine = _meta_get(conn, "machine:" + server)
            if not request.sections:
                return None, machine
            row = conn.execute(
                """SELECT attempted, sections, works FROM library
                   WHERE server=? AND updated>0 AND error='' AND schema_version=?
                     AND config_hash=? AND attempted>?""",
                (server, PLEX_SCHEMA_VERSION, request.cfg_hash, time.time() - _interval),
            ).fetchone()
            if row:
                works = json.loads(row["works"])
                sections = json.loads(row["sections"])
                if isinstance(works, list) and isinstance(sections, list):
                    return _PartialRefresh(
                        set(request.sections), sections, works, row["attempted"]
                    ), machine
            return None, machine
    except (sqlite3.Error, ValueError, TypeError):
        return None, ""


def _watch_rows(conn, server, scope_keys, new_keys):
    if scope_keys is None:
        yield from conn.execute("SELECT * FROM watch WHERE server=?", (server,))
        return
    # 分开查两个复合索引，避免 OR 使每一批都要扫描整台服务器。跨库移动时也要找到新键原来的记录。
    remaining = scope_keys | new_keys
    for column, keys in (("parent_key", scope_keys), ("rating_key", remaining)):
        ordered = sorted(keys)
        for i in range(0, len(ordered), 400):
            chunk = ordered[i : i + 400]
            marks = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT * FROM watch WHERE server=? AND {column} IN ({marks})", (server, *chunk)
            ):
                remaining.discard(row["rating_key"])
                yield row


def _diff_watch(conn, server, watch, *, scope_keys: set[str] | None = None, since=None) -> bool:
    """增量更新 watch 表，仅增删改有变化的记录，避免每次同步重写全库 3 万+行。"""
    new_map = {
        str(row[0]): (
            str(row[1]),
            int(row[2]),
            int(row[3]),
            int(row[4]),
            int(row[5]),
            int(row[6]),
            int(row[7]),
            int(row[8]),
        )
        for row in watch
    }
    # 读取媒体库期间的单集刷新优先，既能新增已看，也能主动取消已看。
    existing = {}
    newer = set()
    for r in _watch_rows(conn, server, scope_keys, new_map.keys()):
        key = str(r["rating_key"])
        if since is not None and r["item_revision"] > since:
            newer.add(key)
            continue
        existing[key] = (
            str(r["parent_key"]), int(r["season"]), int(r["episode"]), int(r["last"]),
            int(r["view_count"]), int(r["view_offset"]), int(r["duration"]), int(r["last_viewed"]),
        )
    removed = sorted(existing.keys() - new_map.keys())
    upserts = [
        (server, *row)
        for row in watch
        if str(row[0]) not in newer and existing.get(str(row[0])) != new_map[str(row[0])]
    ]
    for i in range(0, len(removed), 400):
        chunk = removed[i : i + 400]
        marks = ",".join("?" for _ in chunk)
        conn.execute(
            f"DELETE FROM watch WHERE server=? AND rating_key IN ({marks})",
            (server, *chunk),
        )
    if upserts:
        conn.executemany(
            """INSERT OR REPLACE INTO watch(
                   server,rating_key,parent_key,season,episode,last,
                   view_count,view_offset,duration,last_viewed
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            upserts,
        )
    return bool(removed or upserts)


def _start_locked(root, server, request):
    key = (str(root), server)
    _running[key] = request
    try:
        thread = threading.Thread(
            target=_sync, args=(root, server, request), daemon=True, name="plex-library"
        )
        thread.start()
        track_writer(root, thread)
    except RuntimeError:
        del _running[key]
        raise


def _sync(root, server, request):
    key = (str(root), server)
    config, activity = request.config, request.activity
    failure = ""
    try:
        strict_cache, fallback_cache, stale_sigs = _load_stream_caches(root, server)
        partial, cached_machine = _load_existing_snapshot(root, server, request)
        with database(root) as conn:
            since = item_revision(conn, server)
        watch: list = []
        works, counts, sections, cache_writes = _read_library_full(
            config,
            stream_cache=strict_cache,
            fallback_cache=fallback_cache,
            stale_sigs=stale_sigs,
            watch=watch,
            partial=partial,
        )
        if partial and not partial.keys:
            partial = None
        scope_keys: set[str] | None = None
        if partial:
            scope_keys = {
                str(w.get("rating_key") or "")
                for w in partial.works
                if str(w.get("section_key") or "") in partial.keys and w.get("rating_key")
            }
            kept = [
                w
                for w in partial.works
                if str(w.get("section_key") or "") not in partial.keys
            ]
            works = kept + works
            episodes = sum(
                sum(len(eps) for eps in (w.get("seasons") or {}).values())
                for w in works
                if w.get("kind") != "movie"
            )
            counts = {"sections": len(sections), "works": len(works), "episodes": episodes}
        machine = cached_machine or _machine(config)
        # Skip writing if a newer configuration already superseded this background sync.
        with _lock:
            if _running[key] is not request:
                return
        now = time.time()
        with database(root) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO library(
                       server,updated,attempted,error,counts,works,sections,schema_version,config_hash
                   ) VALUES(?,?,?,'',?,?,?,?,?)""",
                (
                    server,
                    now,
                    # updated 标识快照版本，attempted 用于全库刷新和失败重试计时。
                    partial.attempted if partial else now,
                    json.dumps(counts),
                    json.dumps(works, ensure_ascii=False),
                    json.dumps(sections, ensure_ascii=False),
                    PLEX_SCHEMA_VERSION,
                    request.cfg_hash,
                ),
            )
            if cache_writes:
                conn.executemany(
                    """INSERT OR REPLACE INTO stream_cache(server, part_sig, tier, reason, updated)
                       VALUES(?,?,?,?,?)""",
                    [(server, sig, t, r, now) for sig, (t, r) in cache_writes.items()],
                )
            if not partial:
                # Prune stream_cache entries older than 30 days for this server.
                conn.execute(
                    "DELETE FROM stream_cache WHERE server=? AND updated < ?",
                    (server, now - 30 * 86400),
                )
            watch_dirty = _diff_watch(conn, server, watch, scope_keys=scope_keys, since=since)
            if machine and machine != cached_machine:
                _meta_set(conn, "machine:" + server, machine)
        if watch_dirty:
            _watch_changed(root, server)
        with _works_cache_lock:
            for k in [k for k in _works_cache if k[0] == str(root) and k[1] == server]:
                _works_cache.pop(k, None)
            _works_cache[(str(root), server, now, request.cfg_hash)] = works
            while len(_works_cache) > 8:
                _works_cache.pop(next(iter(_works_cache)))
        note = f"已从 Plex 同步 {counts['sections']} 个媒体库、{counts['works']} 部作品和 {counts['episodes']} 集剧集"
        _apply_group_orders(root, config, works, sections, activity)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error) as exc:
        with _lock:
            if _running[key] is not request:
                return
        failure = (
            str(exc) if isinstance(exc, PlexError) else "Plex 媒体库同步未完成，请重试"
        )
        with database(root) as conn:
            conn.execute(
                """INSERT INTO library(server,error,attempted) VALUES(?,?,?)
                         ON CONFLICT(server) DO UPDATE SET error=excluded.error, attempted=excluded.attempted""",
                (server, failure, time.time()),
            )
        note = failure
    finally:
        with _lock:
            # Hand off without an idle gap, including on either early return. A new
            # configuration gets its own attempt even if the old read failed.
            latest = _running.pop(key)
            if latest is not request:
                latest.again = False
                _start_locked(root, server, latest)
            elif latest.again and not failure:
                next_req = _SyncRequest(
                    latest.config,
                    latest.cfg_hash,
                    latest.activity,
                    sections=latest.again_sections,
                )
                _start_locked(root, server, next_req)
    if activity:
        activity("plex_error" if failure else "plex_sync", note)


def _apply_group_orders(root, config, works, sections, activity):
    """按 TMDB 剧集组排集的片单，Plex 里的剧也改成同一个剧集组（见 plex_orders）。"""
    from .. import plex_orders

    try:
        plex_orders.apply(root, config, works, sections, activity)
    except Exception:  # 改集序只是顺手的事，出错不能让这次同步失败。
        log.exception("调整 Plex 集序失败")


def _safe_json_list(raw) -> list:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def snapshot(
    root, config, *, force=False, with_works=False, activity=None, cached_only=False, _again=True
):
    if not config.get("plex_url"):
        return {
            "state": "unconfigured",
            "message": f"请先在{settings_path('plex_url')}连接 Plex 媒体服务器",
            **settings_metadata("plex_url"),
        }, []
    server = _server_id(config)
    cfg_hash = _config_hash(config)
    key = (str(root), server)
    now = time.time()
    cols = "updated,attempted,error,counts,sections,schema_version,config_hash"
    with database(root) as conn:
        # works 是整个 Plex 媒体库的清单，可能有好几 MB：先只读小字段，内存里没有这一版时才去读它。
        row = conn.execute(
            f"SELECT {cols} FROM library WHERE server=?",
            (server,),
        ).fetchone()
        with _lock:
            latest = _running.get(key)
            syncing = latest is not None
            stale_schema = bool(
                row
                and row["updated"]
                and not row["error"]
                and int(row["schema_version"] or 0) < PLEX_SCHEMA_VERSION
            )
            stale_config = bool(
                row
                and row["updated"]
                and not row["error"]
                and str(row["config_hash"] or "") != cfg_hash
            )
            due = (
                not row
                or stale_schema
                or stale_config
                or now - row["attempted"] >= (60 if row["error"] else _interval)
            )
            if latest is not None:
                if not cached_only and latest.cfg_hash != cfg_hash:
                    _running[key] = _SyncRequest(dict(config), cfg_hash, activity or latest.activity)
            elif not cached_only and (force or due):
                syncing = True
                _start_locked(root, server, _SyncRequest(dict(config), cfg_hash, activity))
        error = row["error"] if row else ""
        state = "error" if error else "ready" if row and row["updated"] else "syncing"
        updated = float(row["updated"]) if row and row["updated"] else 0
        row_cfg_hash = str(row["config_hash"] or "") if row else ""
        status = {
            "state": state,
            "syncing": syncing,
            "updated": updated,
            "counts": json.loads(row["counts"]) if row else {},
            "sections": _safe_json_list(row["sections"]) if row else [],
            "message": error or ("正在读取 Plex 媒体库" if syncing else ""),
        }
        works = []
        if state == "ready" and with_works and row is not None:
            cache_key = (str(root), server, updated, row_cfg_hash)
            with _works_cache_lock:
                cached = _works_cache.get(cache_key)
            if cached is not None:
                works = cached
            else:
                # 按刚才读到的 updated 和 config_hash 去取，保证 works 和上面的状态出自同一次同步。
                found = conn.execute(
                    "SELECT works FROM library WHERE server=? AND updated=? AND config_hash IS ?",
                    (server, row["updated"], row["config_hash"]),
                ).fetchone()
                if found is None:
                    # 两次读取之间刚好同步完了一版：整个重读一遍。
                    if _again:
                        return snapshot(
                            root,
                            config,
                            with_works=True,
                            activity=activity,
                            cached_only=cached_only,
                            _again=False,
                        )
                    return status, []
                works = json.loads(found["works"])
                with _works_cache_lock:
                    _works_cache[cache_key] = works
                    while len(_works_cache) > 8:
                        _works_cache.pop(next(iter(_works_cache)))
    return status, works


def request_sync(root, config, activity=None, *, sections: set[str] | None = None):
    """Read the library again now, or once more right after the pass already running."""
    if not config.get("plex_url"):
        return
    server = _server_id(config)
    key = (str(root), server)
    target = set(sections) if sections else None
    with _lock:
        latest = _running.get(key)
        if latest is not None:
            # Delayed scan notifications may carry settings older than the latest snapshot.
            if not latest.again:
                latest.again = True
                latest.again_sections = target
            elif latest.again_sections is None or target is None:
                latest.again_sections = None
            else:
                latest.again_sections = latest.again_sections | target
            return
        _start_locked(
            root,
            server,
            _SyncRequest(dict(config), _config_hash(config), activity, sections=target),
        )
