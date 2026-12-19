"""后台同步与快照：把 Plex 媒体库读进本地索引库，并给出当前状态和作品清单。"""

import hashlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing

from ..settings_ui import settings_metadata, settings_path
from .client import PlexError, _machine, _server_id
from .paths import canonical_path
from .reading import _read_library_full
from .store import _db, _meta_set
from .watch import _watch_changed

log = logging.getLogger(__package__)  # 日志来源保持「backend.plex」

_lock = threading.Lock()
_running = set()
_latest_config_hash: dict[tuple[str, str], str] = {}
_works_cache_lock = threading.Lock()
_works_cache: dict[tuple[str, str, float, str], list[dict]] = {}
_interval = 15 * 60
# 4: works carry their Plex rating key, and every episode's watch state is stored beside them.
PLEX_SCHEMA_VERSION = 4
_again: set[tuple[str, str]] = set()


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
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:16]


def _load_stream_caches(root, server) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    strict: dict[str, tuple[str, str]] = {}
    fallback: dict[str, tuple[str, str]] = {}
    try:
        with closing(_db(root)) as conn:
            for row in conn.execute(
                "SELECT part_sig, tier, reason FROM stream_cache WHERE server=?",
                (server,),
            ):
                sig = str(row["part_sig"])
                val = (str(row["tier"]), str(row["reason"]))
                strict[sig] = val
                parts = sig.rsplit("|", 1)
                if len(parts) == 2:
                    fallback.setdefault(parts[0], val)
    except sqlite3.Error:
        pass
    return strict, fallback


def _sync(root, config, server, cfg_hash, activity):
    failure = ""
    try:
        strict_cache, fallback_cache = _load_stream_caches(root, server)
        watch: list = []
        works, counts, sections, cache_writes = _read_library_full(
            config, stream_cache=strict_cache, fallback_cache=fallback_cache, watch=watch
        )
        machine = _machine(config)
        # Skip writing if a newer configuration already superseded this background sync.
        with _lock:
            latest = _latest_config_hash.get((str(root), server))
            if latest and latest != cfg_hash:
                return
        now = time.time()
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """INSERT OR REPLACE INTO library(
                       server,updated,attempted,error,counts,works,sections,schema_version,config_hash
                   ) VALUES(?,?,?,'',?,?,?,?,?)""",
                (
                    server,
                    now,
                    now,
                    json.dumps(counts),
                    json.dumps(works, ensure_ascii=False),
                    json.dumps(sections, ensure_ascii=False),
                    PLEX_SCHEMA_VERSION,
                    cfg_hash,
                ),
            )
            if cache_writes:
                conn.executemany(
                    """INSERT OR REPLACE INTO stream_cache(server, part_sig, tier, reason, updated)
                       VALUES(?,?,?,?,?)""",
                    [(server, sig, t, r, now) for sig, (t, r) in cache_writes.items()],
                )
            # Prune stream_cache entries older than 30 days for this server.
            conn.execute(
                "DELETE FROM stream_cache WHERE server=? AND updated < ?",
                (server, now - 30 * 86400),
            )
            conn.execute("DELETE FROM watch WHERE server=?", (server,))
            conn.executemany(
                """INSERT OR REPLACE INTO watch(
                       server,rating_key,parent_key,season,episode,last,
                       view_count,view_offset,duration,last_viewed
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                [(server, *row) for row in watch],
            )
            if machine:
                _meta_set(conn, "machine:" + server, machine)
        _watch_changed(root, server)
        with _works_cache_lock:
            for k in [k for k in _works_cache if k[0] == str(root) and k[1] == server]:
                _works_cache.pop(k, None)
            _works_cache[(str(root), server, now, cfg_hash)] = works
            while len(_works_cache) > 8:
                _works_cache.pop(next(iter(_works_cache)))
        note = f"已从 Plex 同步 {counts['sections']} 个媒体库、{counts['works']} 部作品和 {counts['episodes']} 集剧集"
        _apply_group_orders(root, config, works, sections, activity)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error) as exc:
        failure = (
            str(exc) if isinstance(exc, PlexError) else "Plex 媒体库同步未完成，请重试"
        )
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """INSERT INTO library(server,error,attempted) VALUES(?,?,?)
                         ON CONFLICT(server) DO UPDATE SET error=excluded.error, attempted=excluded.attempted""",
                (server, failure, time.time()),
            )
        note = failure
    finally:
        with _lock:
            _running.discard((str(root), server))
            again = (str(root), server) in _again
            _again.discard((str(root), server))
    if activity:
        activity("plex_error" if failure else "plex_sync", note)
    if again and not failure:
        # Something reached Plex while this pass was already reading it.
        snapshot(root, config, force=True, activity=activity)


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


def snapshot(root, config, *, force=False, with_works=False, activity=None, _again=True):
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
    with closing(_db(root)) as conn:
        # works 是整个 Plex 媒体库的清单，可能有好几 MB：先只读小字段，内存里没有这一版时才去读它。
        row = conn.execute(
            f"SELECT {cols} FROM library WHERE server=?",
            (server,),
        ).fetchone()
        with _lock:
            _latest_config_hash[key] = cfg_hash
            syncing = key in _running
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
            if not syncing and (force or due):
                syncing = True
                _running.add(key)
                threading.Thread(
                    target=_sync,
                    args=(root, dict(config), server, cfg_hash, activity),
                    daemon=True,
                    name="plex-library",
                ).start()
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
                            root, config, with_works=True, activity=activity, _again=False
                        )
                    return status, []
                works = json.loads(found["works"])
                with _works_cache_lock:
                    _works_cache[cache_key] = works
                    while len(_works_cache) > 8:
                        _works_cache.pop(next(iter(_works_cache)))
    return status, works


def request_sync(root, config, activity=None):
    """Read the library again now, or once more right after the pass already running."""
    if not config.get("plex_url"):
        return
    key = (str(root), _server_id(config))
    with _lock:
        if key in _running:
            _again.add(key)
            return
    snapshot(root, config, force=True, activity=activity)
