"""观看记录索引：按作品查每一集看没看、看到哪，以及单个条目的重读。"""

import sqlite3
import threading
from collections import defaultdict

from . import client
from .client import PlexError, _server_id, _session
from .rows import _watch_fields
from .store import _meta_get, _meta_set, database

_watch_lock = threading.Lock()
_watch_cache: dict[tuple[str, str], tuple[int, dict]] = {}
_watch_generation: dict[tuple[str, str], int] = defaultdict(int)


def _watch_changed(root, server):
    with _watch_lock:
        _watch_generation[(str(root), server)] += 1


def watch_generation(root, config) -> int:
    """Changes whenever the stored watch state does; for followers of Plex progress."""
    if not config.get("plex_url"):
        return 0
    with _watch_lock:
        return _watch_generation[(str(root), _server_id(config))]


def _watch_entry(row) -> dict:
    duration = int(row["duration"])
    offset = int(row["view_offset"])
    return {
        "key": str(row["rating_key"]),
        "watched": int(row["view_count"]) > 0,
        # Plex keeps an offset only while an item is part-way through.
        "progress": round(min(offset / duration, 1), 3) if duration > 0 and offset > 0 else 0,
        "viewed": int(row["last_viewed"]),
    }


def watch_index(root, config) -> dict[str, dict]:
    """Watch state by Plex show or movie key: `{show: {(season, episode): entry}}`, and
    `{movie: {"movie": entry}}`. It belongs to the account whose token is configured."""
    if not config.get("plex_url"):
        return {}
    key = (str(root), _server_id(config))
    with _watch_lock:
        generation = _watch_generation[key]
        cached = _watch_cache.get(key)
    if cached and cached[0] == generation:
        return cached[1]
    index: dict[str, dict] = defaultdict(dict)
    try:
        with database(root) as conn:
            for row in conn.execute("SELECT * FROM watch WHERE server=?", (key[1],)):
                entry = _watch_entry(row)
                if not row["parent_key"]:
                    index[str(row["rating_key"])]["movie"] = entry
                    continue
                first, last = int(row["episode"]), max(int(row["last"]), int(row["episode"]))
                for number in range(first, min(last, first + 50) + 1):
                    index[str(row["parent_key"])][(int(row["season"]), number)] = entry
    except sqlite3.Error:
        return {}
    index = dict(index)
    with _watch_lock:
        if _watch_generation[key] == generation:
            _watch_cache[key] = (generation, index)
            while len(_watch_cache) > 4:
                _watch_cache.pop(next(iter(_watch_cache)))
    return index


def item_durations(root, config) -> dict[tuple, float]:
    """Plex 记录的片长（秒）：``{(剧或电影的编号, "movie" 或 (季, 集)): 秒}``，只列单集条目。"""
    if not config.get("plex_url"):
        return {}
    try:
        with database(root) as conn:
            rows = conn.execute(
                "SELECT * FROM watch WHERE server=? AND duration>0", (_server_id(config),)
            ).fetchall()
    except sqlite3.Error:
        return {}
    return {
        (str(r["parent_key"]), (int(r["season"]), int(r["episode"])))
        if r["parent_key"] else (str(r["rating_key"]), "movie"): int(r["duration"]) / 1000
        for r in rows
        if int(r["last"]) <= int(r["episode"])
    }


def item_revision(conn, server):
    """按服务器递增的单项刷新序号。与观看状态在同一事务中写入。"""
    return int(_meta_get(conn, "watch:" + server) or 0)


def refresh_item(root, config, rating_key: str) -> str:
    """Re-read one item's watch state. Returns "updated", "unknown" or "unavailable"."""
    if not config.get("plex_url") or not str(rating_key).isdecimal():
        return "unavailable"
    server = _server_id(config)
    try:
        with database(root) as conn:
            known = conn.execute(
                "SELECT 1 FROM watch WHERE server=? AND rating_key=?", (server, rating_key)
            ).fetchone()
        if not known:
            return "unknown"
        with _session(config) as session:
            found = client._read(
                session, config["plex_url"].rstrip("/"), f"/library/metadata/{rating_key}"
            )
        rows = found.get("Metadata")
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if not row or str(row.get("ratingKey") or "") != rating_key:
            return "unavailable"
        with database(root) as conn:
            conn.execute("BEGIN IMMEDIATE")
            revision = item_revision(conn, server) + 1
            updated = conn.execute(
                """UPDATE watch SET view_count=?, view_offset=?, duration=?, last_viewed=?, item_revision=?
                   WHERE server=? AND rating_key=?""",
                (*_watch_fields(row), revision, server, rating_key),
            )
            if not updated.rowcount:
                return "unknown"
            _meta_set(conn, "watch:" + server, revision)
    except (PlexError, sqlite3.Error):
        return "unavailable"
    _watch_changed(root, server)
    return "updated"
