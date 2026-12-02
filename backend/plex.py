"""Read a Plex server's accessible movie and TV libraries into an atomic local snapshot."""

import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import requests
from fastapi import APIRouter, Request

from .media.ledger import classify_source_text, summarize_tier

router = APIRouter()
_lock = threading.Lock()
_running = set()
_interval = 15 * 60
_batch = 200
_max_response = 32 * 1024 * 1024


class PlexError(ValueError):
    pass


def _read(session, base, path, params=None):
    try:
        with session.get(
            base + path,
            params=params,
            allow_redirects=False,
            stream=True,
            timeout=(5, 20),
        ) as res:
            if res.status_code in (401, 403):
                raise PlexError("Plex 授权失败，请检查访问令牌和媒体库权限")
            if res.status_code != 200:
                raise PlexError(
                    f"Plex 服务返回 HTTP {res.status_code}，请检查服务器地址"
                )
            data = bytearray()
            for chunk in res.iter_content(65536):
                data.extend(chunk)
                if len(data) > _max_response:
                    raise PlexError("Plex 媒体信息超过单页大小限制")
        container = json.loads(data)["MediaContainer"]
        if not isinstance(container, dict):
            raise TypeError
        return container
    except (requests.RequestException, OSError):
        raise PlexError("无法连接 Plex，请检查地址、网络和服务器状态") from None
    except (ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, PlexError):
            raise
        raise PlexError("Plex 返回的媒体信息格式不正确") from None


def _session(config):
    session = requests.Session()
    session.trust_env = False
    session.headers.update(
        {
            "Accept": "application/json",
            "X-Plex-Product": "Hoshi Archive",
            "X-Plex-Client-Identifier": "hoshi-archive",
        }
    )
    if config.get("plex_token"):
        session.headers["X-Plex-Token"] = config["plex_token"]
    return session


def _sections(session, base):
    sections = _read(session, base, "/library/sections")
    entries = sections.get("Directory", [])
    if not isinstance(entries, list) or (
        not entries and sections.get("size") not in (0, "0")
    ):
        raise PlexError("Plex 未返回有效的媒体库列表")
    if not all(isinstance(row, dict) for row in entries):
        raise PlexError("Plex 媒体库列表含无效条目")
    selected = [row for row in entries if row.get("type") in ("movie", "show")]
    if any(not str(row.get("key", "")).isdecimal() for row in selected):
        raise PlexError("Plex 返回了无效的媒体库标识")
    return selected


def test_connection(config):
    if not config.get("plex_url"):
        return {"ok": False, "message": "请填写 Plex 服务器地址"}
    try:
        with _session(config) as session:
            sections = _sections(session, config["plex_url"].rstrip("/"))
        return {
            "ok": True,
            "message": f"Plex 连接成功，可读取 {len(sections)} 个电影和剧集库",
        }
    except PlexError as exc:
        return {"ok": False, "message": str(exc)}


def _items(session, base, section, kind):
    offset = 0
    seen = set()
    while True:
        page = _read(
            session,
            base,
            f"/library/sections/{section}/all",
            {
                "type": kind,
                "includeGuids": 1,
                "includeMedia": 1,
                "X-Plex-Container-Start": offset,
                "X-Plex-Container-Size": _batch,
            },
        )
        rows = page.get("Metadata", [])
        if not isinstance(rows, list) or int(page.get("size", len(rows))) != len(rows):
            raise PlexError("Plex 媒体库分页响应不完整")
        total = page.get("totalSize")
        if int(page.get("offset", offset)) != offset or (
            not rows and total is not None and offset < int(total)
        ):
            raise PlexError("Plex 媒体库分页发生变化，请重新同步")
        for row in rows:
            key = str(row.get("ratingKey") or "")
            if not key or key in seen:
                raise PlexError("Plex 媒体库分页含重复或缺失的条目，请重新同步")
            seen.add(key)
            yield row
        offset += len(rows)
        if not rows or (
            offset >= int(total) if total is not None else len(rows) < _batch
        ):
            return


def _ids(row):
    values = [row.get("guid"), *(entry.get("id") for entry in row.get("Guid", []))]
    ids = set()
    for value in values:
        match = re.fullmatch(
            r"(?:com\.plexapp\.agents\.)?(tmdb|themoviedb|tvdb|thetvdb)://(\d+)(?:\?[^\s]*)?",
            str(value),
        )
        if match:
            provider = "tmdb" if match[1] in ("tmdb", "themoviedb") else "tvdb"
            ids.add(f"{provider}:{match[2]}")
    return sorted(ids)


def _part_available(part):
    return (
        isinstance(part, dict)
        and str(part.get("exists", "1")).lower() not in ("0", "false")
        and str(part.get("accessible", "1")).lower() not in ("0", "false")
    )


def _accessible_parts(row):
    media_list = row.get("Media") if isinstance(row, dict) else None
    if not isinstance(media_list, list):
        return
    for media in media_list:
        if not isinstance(media, dict):
            continue
        parts = media.get("Part")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if _part_available(part):
                yield part


def _available(row):
    return any(True for _ in _accessible_parts(row))


def _item_source_tier(row, *, roots=()):
    tiers = []
    for part in _accessible_parts(row):
        raw_file = part.get("file")
        if isinstance(raw_file, str) and raw_file.strip():
            tiers.append(classify_source_text(raw_file, roots=roots))
    return summarize_tier(tiers) or "unknown"


def _parse_end_episode(start_num: int, raw_last) -> int:
    if raw_last in (None, "") or isinstance(raw_last, bool):
        return start_num
    try:
        last = int(raw_last)
    except (ValueError, TypeError):
        return start_num
    return last if start_num <= last <= start_num + 100 else start_num


def read_library(config):
    base = config["plex_url"].rstrip("/")
    roots = [
        config[k]
        for k in ("download_root", "tv_root", "movie_root", "tracking_tv_root")
        if config.get(k)
    ]
    works = []
    episodes = 0
    with _session(config) as session:
        sections = _sections(session, base)
        for section in sections:
            movie = section["type"] == "movie"
            shows = {}
            for meta in _items(session, base, section["key"], 1 if movie else 2):
                if movie and not _available(meta):
                    continue
                work = {
                    "kind": "movie" if movie else "tv",
                    "ids": _ids(meta),
                    "titles": [
                        t for t in [meta.get("title"), meta.get("originalTitle")] if t
                    ],
                    "year": str(meta.get("year") or "")[:4],
                    "seasons": {},
                    "episode_ids": {},
                }
                if movie:
                    work["source_tier"] = _item_source_tier(meta, roots=roots)
                    works.append(work)
                else:
                    work["season_tiers"] = {}
                    shows[str(meta["ratingKey"])] = work
            if not movie:
                for item in _items(session, base, section["key"], 4):
                    show = shows.get(str(item.get("grandparentRatingKey")))
                    if not show or not _available(item):
                        continue
                    season = str(item.get("parentIndex", ""))
                    number = str(item.get("index", ""))
                    if not season.isdecimal() or not number.isdecimal():
                        continue
                    start_num = int(number)
                    last = _parse_end_episode(start_num, item.get("index2"))
                    parts = show["seasons"].setdefault(season, set())
                    parts.update(range(start_num, last + 1))
                    ep_tier = _item_source_tier(item, roots=roots)
                    tier_map = show["season_tiers"].setdefault(season, {})
                    for ep_num in range(start_num, last + 1):
                        ep_key = str(ep_num)
                        prev = tier_map.get(ep_key)
                        tier_map[ep_key] = (
                            summarize_tier([prev, ep_tier]) if prev else ep_tier
                        )
                    pos = (
                        [int(season), start_num, last]
                        if last > start_num
                        else [int(season), start_num]
                    )
                    for guid in _ids(item):
                        show["episode_ids"][guid] = pos
                    if last > start_num:
                        show.setdefault("multi_episodes", []).append(
                            [int(season), start_num, last]
                        )
                for show in shows.values():
                    show["seasons"] = {
                        s: sorted(eps) for s, eps in show["seasons"].items()
                    }
                    if show["seasons"]:
                        episodes += sum(map(len, show["seasons"].values()))
                        works.append(show)
    return works, {"sections": len(sections), "works": len(works), "episodes": episodes}


def _db(root):
    conn = sqlite3.connect(Path(root) / "plex.sqlite3", timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("""CREATE TABLE IF NOT EXISTS library (
        server TEXT PRIMARY KEY, updated REAL DEFAULT 0, attempted REAL DEFAULT 0,
        error TEXT DEFAULT '', counts TEXT DEFAULT '{}', works TEXT DEFAULT '[]')""")
    return conn


def _sync(root, config, server, activity):
    failure = ""
    try:
        works, counts = read_library(config)
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """INSERT OR REPLACE INTO library(server,updated,attempted,counts,works)
                       VALUES(?,?,?,?,?)""",
                (
                    server,
                    time.time(),
                    time.time(),
                    json.dumps(counts),
                    json.dumps(works, ensure_ascii=False),
                ),
            )
        note = f"已从 Plex 同步 {counts['sections']} 个媒体库、{counts['works']} 部作品和 {counts['episodes']} 集剧集"
    except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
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
    if activity:
        activity("plex_error" if failure else "plex_sync", note)


def snapshot(root, config, *, force=False, with_works=False, activity=None):
    if not config.get("plex_url"):
        return {
            "state": "unconfigured",
            "message": "请先在设置中连接 Plex 媒体服务器",
        }, []
    server = hashlib.sha256(
        json.dumps(
            [config["plex_url"].rstrip("/"), config.get("plex_token", "")]
        ).encode()
    ).hexdigest()
    key = (str(root), server)
    now = time.time()
    with closing(_db(root)) as conn:
        row = conn.execute(
            "SELECT updated,attempted,error,counts FROM library WHERE server=?",
            (server,),
        ).fetchone()
        with _lock:
            syncing = key in _running
            due = not row or now - row["attempted"] >= (
                60 if row["error"] else _interval
            )
            if not syncing and (force or due):
                syncing = True
                _running.add(key)
                threading.Thread(
                    target=_sync,
                    args=(root, dict(config), server, activity),
                    daemon=True,
                    name="plex-library",
                ).start()
        error = row["error"] if row else ""
        state = "error" if error else "ready" if row and row["updated"] else "syncing"
        status = {
            "state": state,
            "syncing": syncing,
            "updated": row["updated"] if row else 0,
            "counts": json.loads(row["counts"]) if row else {},
            "message": error or ("正在读取 Plex 媒体库" if syncing else ""),
        }
        works = []
        if state == "ready" and with_works:
            works_row = conn.execute(
                "SELECT works FROM library WHERE server=?", (server,)
            ).fetchone()
            works = json.loads(works_row[0]) if works_row else []
    return status, works


@router.get("/plex/status")
def current(request: Request):
    lib = request.app.state.library
    return snapshot(lib.folder, lib.config(), activity=lib.record_activity)[0]


@router.post("/plex/sync")
def resync(request: Request):
    lib = request.app.state.library
    return snapshot(lib.folder, lib.config(), force=True, activity=lib.record_activity)[
        0
    ]
