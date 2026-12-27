"""A linked Bangumi account: its anime collection on the wall, and Plex progress sent back.

The account is reached with a personal access token. Its anime collection (在看、想看 and
so on) is mirrored here so the wall can mark and filter by it and the home page can show
what is being watched. When the user opts in, episodes the Plex account has finished are
marked 看过 on Bangumi.

Marking only ever adds 看过: nothing is unmarked, and only entries the user already keeps
as 在看、想看 or 搁置 are touched. An entry is matched to Plex the same way the wall
matches it, and its episode 1 is found where the entry begins in Plex (a second cour that
Plex files as S01E13–E24 starts at S01E13). An entry spread over several Plex seasons is
left alone rather than guessed.
"""

import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Request

from .background import BackgroundService
from .catalog.common import CatalogError, read_url
from .db import transaction as db_transaction
from .schemas import responses as rs
from .schemas.base import returns
from .schemas.errors import SettingsError
from .settings_ui import settings_metadata, settings_path
from .sqlite_schema import migrate_schema

log = logging.getLogger(__name__)
router = APIRouter()

API = "https://api.bgm.tv"
TOKEN_PAGE = "https://next.bgm.tv/demo/access-token"
_TOKEN_REQUIRED = f"请先在{settings_path('bangumi_token')}填写 Bangumi 个人令牌"
# Bangumi asks API clients to name the developer, the app and its homepage.
USER_AGENT = "otame/hoshi-archive (https://github.com/otame/hoshi-archive)"

TYPES = {1: "wish", 2: "done", 3: "watching", 4: "on_hold", 5: "dropped"}
CODES = {name: code for code, name in TYPES.items()}
LABELS = {
    "wish": "想看",
    "done": "看过",
    "watching": "在看",
    "on_hold": "搁置",
    "dropped": "抛弃",
}
# Entries whose progress follows Plex: the ones being (or about to be) watched.
FOLLOWED = (CODES["watching"], CODES["wish"], CODES["on_hold"])

SYNC_INTERVAL = 6 * 3600
TICK = 30
# After a failed write, wait this long before asking Bangumi again.
PUSH_RETRY = 600
_PAGE = 50
_MAX_PAGES = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection(
    account TEXT NOT NULL, subject INTEGER NOT NULL, type INTEGER NOT NULL,
    updated TEXT NOT NULL DEFAULT '', subject_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(account, subject));
CREATE TABLE IF NOT EXISTS pushed(
    account TEXT NOT NULL, subject INTEGER NOT NULL, slot TEXT NOT NULL,
    episode INTEGER NOT NULL, at REAL NOT NULL,
    PRIMARY KEY(account, subject, slot));
"""

_cache_lock = threading.Lock()
_cache: dict[str, tuple[str, dict[int, str]]] = {}


class BangumiError(ValueError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _migrate_v2(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS finishing(
            account TEXT NOT NULL, subject INTEGER NOT NULL,
            PRIMARY KEY(account, subject))"""
    )


_MIGRATIONS = {2: _migrate_v2}


def _db(root):
    conn = sqlite3.connect(Path(root) / "bangumi.sqlite3", timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    migrate_schema(conn, _SCHEMA, _MIGRATIONS)
    return conn


def _database(root):
    return db_transaction(Path(root) / "bangumi.sqlite3", _SCHEMA, _MIGRATIONS, timeout=15)


def _meta(conn, key, default=""):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def _set_meta(conn, **values):
    conn.executemany(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
        [(k, str(v)) for k, v in values.items()],
    )


def _token_id(config):
    token = str(config.get("bangumi_token") or "").strip()
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _account(conn, config):
    """只有凭据与最近成功读取的收藏一致时才可读取或回写。"""
    key = _token_id(config)
    return _meta(conn, "account") if key and key == _meta(conn, "token_id") else ""


def _call(config, method, path, *, params=None, data=None, timeout=None):
    token = str(config.get("bangumi_token") or "").strip()
    if not token:
        raise BangumiError(_TOKEN_REQUIRED, 409)
    url = API + path
    if params:
        url += "?" + urlencode(params)
    try:
        raw = read_url(
            url,
            headers={"Authorization": "Bearer " + token, "User-Agent": USER_AGENT},
            data=data,
            method=method,
            config=config,
            timeout=timeout if timeout is not None else int(config.get("probe_timeout") or 15),
        )
    except CatalogError as exc:
        if exc.status == 401:
            raise BangumiError(
                f"Bangumi 令牌无效或已过期，请重新生成后在{settings_path('bangumi_token')}填写", 401
            ) from None
        if exc.status == 403:
            raise BangumiError("Bangumi 令牌没有修改收藏的权限", 403) from None
        raise BangumiError(str(exc), exc.status) from None
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError):
        raise BangumiError("Bangumi 返回的数据格式不正确") from None


def me(config):
    row = _call(config, "GET", "/v0/me")
    if not isinstance(row, dict) or not row.get("id") or not row.get("username"):
        raise BangumiError("Bangumi 没有返回账号信息")
    return row


def test_connection(config):
    try:
        user = me(config)
    except BangumiError as exc:
        return {"ok": False, "message": str(exc), **settings_metadata("bangumi_token")}
    name = user.get("nickname") or user["username"]
    return {"ok": True, "message": f"已连接 Bangumi 账号 {name}（@{user['username']}）"}


def _slim(subject):
    """Keep only what a card needs from Bangumi's SlimSubject."""
    if not isinstance(subject, dict):
        return {}
    images = subject.get("images") or {}
    poster = images.get("common") or images.get("medium") or images.get("large")
    return {
        "name": subject.get("name") or "",
        "name_cn": subject.get("name_cn") or "",
        "date": subject.get("date") or "",
        "eps": subject.get("eps") or subject.get("total_episodes") or None,
        "poster": poster if isinstance(poster, str) and poster.startswith("https://") else None,
        "score": subject.get("score"),
        "votes": subject.get("collection_total") or 0,
    }


def sync(root, config, activity=None):
    """Mirror the account's anime collection. Returns the counts by type."""
    user = me(config)
    account = str(user["id"])
    rows, offset = [], 0
    for _ in range(_MAX_PAGES):
        page = _call(
            config,
            "GET",
            f"/v0/users/{user['username']}/collections",
            params={"subject_type": 2, "limit": _PAGE, "offset": offset},
            timeout=45,
        )
        items = page.get("data") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise BangumiError("Bangumi 收藏列表格式不正确")
        for item in items:
            try:
                subject, kind = int(item["subject_id"]), int(item["type"])
            except (KeyError, TypeError, ValueError):
                continue
            if kind in TYPES:
                rows.append(
                    (
                        account,
                        subject,
                        kind,
                        str(item.get("updated_at") or ""),
                        json.dumps(_slim(item.get("subject")), ensure_ascii=False),
                    )
                )
        offset += len(items)
        if not items or offset >= int(page.get("total") or 0):
            break
    counts = {name: 0 for name in TYPES.values()}
    for row in rows:
        counts[TYPES[row[2]]] += 1
    with _database(root) as conn:
        # Another account's collection never mixes in, and an entry removed there goes.
        conn.execute("DELETE FROM collection")
        conn.executemany("INSERT OR REPLACE INTO collection VALUES(?,?,?,?,?)", rows)
        conn.execute("DELETE FROM pushed WHERE account<>?", (account,))
        # 已改为其他状态、取消收藏或切换账号，均不再继续先前的整部标记。
        conn.execute(
            """DELETE FROM finishing WHERE account<>? OR subject NOT IN
               (SELECT subject FROM collection WHERE account=? AND type=?)""",
            (account, account, CODES["watching"]),
        )
        if _meta(conn, "account") != account:
            _set_meta(conn, pushed=0)
        _set_meta(
            conn,
            token_id=_token_id(config),
            account=account,
            username=user["username"],
            nickname=user.get("nickname") or user["username"],
            synced=time.time(),
            error="",
            push_error="",
        )
    with _cache_lock:
        _cache.pop(str(root), None)
    if activity:
        activity(
            "bangumi_sync",
            "已同步 Bangumi 收藏："
            + "、".join(f"{LABELS[k]} {v} 部" for k, v in counts.items() if v)
            if rows
            else "已同步 Bangumi 收藏：还没有收藏动画",
        )
    return counts


def _record_error(root, config, message, *, writing=False):
    with _database(root) as conn:
        if writing:
            _set_meta(conn, push_error=message)
        else:
            _set_meta(conn, error=message, error_token=_token_id(config), attempted=time.time())


def collection_map(root, config) -> dict[int, str]:
    """Bangumi subject → its collection type name, for the linked account only."""
    if not str(config.get("bangumi_token") or "").strip():
        return {}
    try:
        with _database(root) as conn:
            conn.execute("BEGIN")
            account = _account(conn, config)
            if not account:
                return {}
            stamp = account + ":" + _meta(conn, "synced")
            with _cache_lock:
                cached = _cache.get(str(root))
            if cached and cached[0] == stamp:
                return cached[1]
            found = {
                int(row["subject"]): TYPES[int(row["type"])]
                for row in conn.execute(
                    "SELECT subject, type FROM collection WHERE account=?", (account,)
                )
            }
    except sqlite3.Error:
        return {}
    with _cache_lock:
        _cache[str(root)] = (stamp, found)
    return found


BANGUMI_FILTERS = ("all", "any", "watching", "wish", "done", "on_hold", "dropped", "none")


def mark_cards(root, config, cards, wanted="all"):
    """Add `bangumi` (the collection type) to each card and keep those `wanted` asks for."""
    if wanted not in BANGUMI_FILTERS:
        raise CatalogError("Bangumi 收藏筛选无效")
    found = collection_map(root, config)
    out = []
    for card in cards:
        kind = found.get(int(card["subject_id"]))
        if (
            wanted == "all"
            or (wanted == "any" and kind)
            or (wanted == "none" and not kind)
            or kind == wanted
        ):
            out.append({**card, "bangumi": kind} if kind else card)
    return out


def _card(root, config, subject, slim):
    """A wall card for a collected entry, from the local catalog where it is known."""
    from .catalog import discovery

    try:
        return discovery.subject(root, config, subject, offline=True)
    except CatalogError:
        pass
    return {
        "subject_id": subject,
        "title": slim.get("name_cn") or slim.get("name") or str(subject),
        "original_title": slim.get("name") or "",
        "date": slim.get("date") or "",
        "type": "TV",
        "regions": [],
        "poster": slim.get("poster"),
        "score": slim.get("score") if isinstance(slim.get("score"), (int, float)) and slim.get("score") else None,
        "votes": int(slim.get("votes") or 0),
        "url": f"https://bgm.tv/subject/{subject}",
        "aliases": [],
        "summary": "",
        "episode_count": slim.get("eps"),
    }


def collected_cards(root, config, kinds=(CODES["watching"],), limit=None):
    """Cards for the account's entries of the given types, most recently changed first."""
    if not str(config.get("bangumi_token") or "").strip():
        return []
    try:
        with _database(root) as conn:
            conn.execute("BEGIN")
            account = _account(conn, config)
            if not account:
                return []
            marks = ",".join("?" * len(kinds))
            rows = conn.execute(
                f"""SELECT subject, type, subject_json FROM collection
                    WHERE account=? AND type IN ({marks}) ORDER BY updated DESC, subject DESC"""
                + (" LIMIT ?" if limit else ""),
                (account, *kinds, *((limit,) if limit else ())),
            ).fetchall()
    except sqlite3.Error:
        return []
    cards = []
    for row in rows:
        try:
            slim = json.loads(row["subject_json"])
        except ValueError:
            slim = {}
        card = _card(root, config, int(row["subject"]), slim if isinstance(slim, dict) else {})
        cards.append({**card, "bangumi": TYPES[int(row["type"])]})
    return cards


def _slot_key(slot):
    return "movie" if slot == "movie" else f"S{int(slot[0])}E{int(slot[1])}"


def _episodes(config, subject):
    rows, offset = [], 0
    while True:
        page = _call(
            config,
            "GET",
            f"/v0/users/-/collections/{subject}/episodes",
            params={"episode_type": 0, "limit": 1000, "offset": offset},
        )
        items = page.get("data") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise BangumiError("Bangumi 章节收藏格式不正确")
        rows.extend(
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("episode"), dict)
            and item["episode"].get("type", 0) == 0
            and item["episode"].get("id")
        )
        offset += len(items)
        if not items or offset >= int(page.get("total") or 0):
            return rows


def _numbered(episodes):
    """Main episodes by their number within the entry (Bangumi `ep`, else position)."""
    ordered = sorted(episodes, key=lambda e: (float(e["episode"].get("sort") or 0), e["episode"]["id"]))
    out = {}
    for position, entry in enumerate(ordered, 1):
        number = entry["episode"].get("ep")
        try:
            number = int(number) if number and float(number) == int(number) else position
        except (TypeError, ValueError):
            number = position
        out.setdefault(number, entry)
    return out


def plan_marks(card, episodes, done_slots):
    """Which Bangumi episodes the Plex progress on `card` marks 看过.

    Returns (episode ids to mark, slots settled with the episode each one matched,
    or 0 when it has no Bangumi counterpart). Empty when the entry is ambiguous."""
    slots = [s for s in card.get("_plex_watched_slots") or () if _slot_key(s) not in done_slots]
    if not slots:
        return [], []
    starts = card.get("_plex_starts") or {}
    if any(s != "movie" for s in slots) and len(starts) != 1:
        return [], []
    by_number = _numbered(episodes)
    mark, settled = [], []
    for slot in slots:
        if slot == "movie":
            number = 1
        else:
            season, episode = slot
            if season not in starts or episode < starts[season]:
                settled.append((slot, 0))
                continue
            number = episode - starts[season] + 1
        entry = by_number.get(number)
        if entry is None:
            settled.append((slot, 0))
            continue
        if int(entry.get("type") or 0) != 2:
            mark.append(int(entry["episode"]["id"]))
        settled.append((slot, int(entry["episode"]["id"])))
    return sorted(set(mark)), settled


def push(root, config, activity=None):
    """Mark the episodes the Plex account has finished as 看过 on Bangumi."""
    if not config.get("bangumi_sync_watched") or not config.get("plex_url"):
        return {"marked": 0}
    with _database(root) as conn:
        conn.execute("BEGIN")
        account = _account(conn, config)
        if not account:
            return {"marked": 0}
        finishing = {
            int(row["subject"]) for row in conn.execute(
                "SELECT subject FROM finishing WHERE account=?", (account,)
            )
        }
        rows = conn.execute(
            f"SELECT subject, type, subject_json FROM collection WHERE account=? AND type IN ({','.join('?' * len(FOLLOWED))})",
            (account, *FOLLOWED),
        ).fetchall()
        done = {}
        for row in conn.execute("SELECT subject, slot FROM pushed WHERE account=?", (account,)):
            done.setdefault(int(row["subject"]), set()).add(row["slot"])
    if not rows:
        return {"marked": 0}
    kinds = {int(r["subject"]): int(r["type"]) for r in rows}
    cards = []
    for row in rows:
        try:
            slim = json.loads(row["subject_json"])
        except ValueError:
            slim = {}
        cards.append(_card(root, config, int(row["subject"]), slim if isinstance(slim, dict) else {}))
    from .catalog.plex_matches import annotate

    status, cards = annotate(root, config, cards)
    if status.get("state") != "ready":
        return {"marked": 0}
    marked_total = 0
    for card in cards:
        subject = int(card["subject_id"])
        pending = [
            s for s in card.get("_plex_watched_slots") or ()
            if _slot_key(s) not in done.get(subject, set())
        ]
        if not pending:
            continue
        starts = card.get("_plex_starts") or {}
        if any(s != "movie" for s in pending) and len(starts) != 1:
            continue
        episodes = _episodes(config, subject)
        mark, settled = plan_marks(card, episodes, done.get(subject, set()))
        if not settled:
            continue
        finished = bool(mark or subject in finishing) and bool(episodes) and all(
            int(e.get("type") or 0) == 2 or int(e["episode"]["id"]) in mark for e in episodes
        )
        if mark:
            if kinds[subject] != CODES["watching"]:
                # Bangumi only keeps episode progress on an entry being watched.
                _call(config, "POST", f"/v0/users/-/collections/{subject}", data={"type": CODES["watching"]})
                kinds[subject] = CODES["watching"]
            if finished:
                # 最后一集写入成功后，即使进程退出或整部请求失败也要能继续。
                with _database(root) as conn:
                    conn.execute("INSERT OR IGNORE INTO finishing VALUES(?,?)", (account, subject))
            _call(
                config,
                "PATCH",
                f"/v0/users/-/collections/{subject}/episodes",
                data={"episode_id": mark, "type": 2},
            )
            marked_total += len(mark)
        if finished:
            _call(config, "POST", f"/v0/users/-/collections/{subject}", data={"type": CODES["done"]})
            kinds[subject] = CODES["done"]
        if activity and mark:
            numbers = sorted(
                int(n) for n, e in _numbered(episodes).items() if int(e["episode"]["id"]) in mark
            )
            shown = "、".join(str(n) for n in numbers[:6]) + ("…" if len(numbers) > 6 else "")
            activity(
                "bangumi_watch",
                f"《{card.get('title') or subject}》第 {shown} 集已在 Bangumi 标为看过"
                + ("，整部标为看过" if finished else ""),
            )
        now = time.time()
        with _database(root) as conn:
            conn.execute("DELETE FROM finishing WHERE account=? AND subject=?", (account, subject))
            conn.executemany(
                "INSERT OR REPLACE INTO pushed VALUES(?,?,?,?,?)",
                [(account, subject, _slot_key(slot), episode, now) for slot, episode in settled],
            )
            conn.execute(
                "UPDATE collection SET type=? WHERE account=? AND subject=?",
                (kinds[subject], account, subject),
            )
            _set_meta(conn, pushed=now, push_error="")
        with _cache_lock:
            _cache.pop(str(root), None)
    return {"marked": marked_total}


def status(root, config, worker=None):
    configured = bool(str(config.get("bangumi_token") or "").strip())
    out = {
        "configured": configured,
        "token_page": TOKEN_PAGE,
        "sync_watched": bool(config.get("bangumi_sync_watched")),
        "plex": bool(config.get("plex_url")),
        "syncing": bool(worker and worker.busy),
    }
    if not configured:
        return {**out, "account": None, "counts": {}, "synced": 0, "error": ""}
    with _database(root) as conn:
        conn.execute("BEGIN")
        account = _account(conn, config)
        if not account:
            error = _meta(conn, "error") if _meta(conn, "error_token") == _token_id(config) else ""
            return {**out, "account": None, "counts": {}, "synced": 0, "error": error}
        counts = {name: 0 for name in TYPES.values()}
        for row in conn.execute(
            "SELECT type, COUNT(*) AS n FROM collection WHERE account=? GROUP BY type", (account,)
        ):
            counts[TYPES[int(row["type"])]] = int(row["n"])
        marked = conn.execute(
            "SELECT COUNT(*) FROM pushed WHERE account=? AND episode>0", (account,)
        ).fetchone()[0]
        return {
            **out,
            "account": {
                "username": _meta(conn, "username"),
                "nickname": _meta(conn, "nickname"),
            }
            if account
            else None,
            "counts": counts,
            "synced": float(_meta(conn, "synced", "0") or 0),
            "pushed": float(_meta(conn, "pushed", "0") or 0),
            "matched": int(marked),
            "error": _meta(conn, "error") or _meta(conn, "push_error"),
        }


class BangumiWorker(BackgroundService):
    """Re-reads the collection every few hours and follows Plex progress as it changes."""

    thread_name = "bangumi"
    failure_message = "Bangumi 同步失败"
    logger = log

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.busy = False
        self._sync_now = False
        self._plex_seen = None
        self._token_seen = None
        self._push_retry_at = 0.0
        self._push_error = ""

    def request(self):
        """Read the collection again now (after the token changed, or on request)."""
        self._sync_now = True
        # Shown as "syncing" only when a thread will actually pick the request up.
        self.busy = bool(self.thread and self.thread.is_alive())
        self.wake_event.set()

    def _step(self):
        self.run_once()
        return TICK

    def _failure_delay(self, failures):
        return TICK * min(1 + failures, 20)

    def _note(self, exc):
        """Count a handled failure for /api/health/scheduling."""
        if isinstance(exc, sqlite3.Error):
            self.record_error("DATABASE_ERROR")
        else:
            denied = getattr(exc, "status", 0) in (401, 403)
            self.record_error("AUTH_REQUIRED" if denied else "UPSTREAM_UNAVAILABLE")

    def run_once(self):
        from . import plex

        config = self.library.config()
        root = self.library.folder
        token = str(config.get("bangumi_token") or "").strip()
        if not token:
            self._token_seen = None
            self._sync_now = self.busy = False
            return
        with _database(root) as conn:
            synced = float(_meta(conn, "synced", "0") or 0)
            attempted = float(_meta(conn, "attempted", "0") or 0)
            failed = bool(_meta(conn, "error"))
        changed_token = token != self._token_seen
        now = time.time()
        # A failed read is tried again after ten minutes, a good one every few hours.
        due = now - attempted >= 600 if failed else now - synced >= SYNC_INTERVAL
        # 写入失败后先重读收藏，以免把用户已经取消的条目标为整部看过。
        retry_write = self._push_retry_at and now >= self._push_retry_at
        if self._sync_now or changed_token or due or (retry_write and not failed):
            self._sync_now = False
            self._token_seen = token
            self.busy = True
            try:
                sync(root, config, self.library.record_activity)
            except (BangumiError, CatalogError, sqlite3.Error) as exc:
                self._note(exc)
                _record_error(root, config, str(exc))
                self.library.record_activity("bangumi_error", str(exc))
                return
            except Exception:
                # Nothing was noted for this attempt, so it must not count as done.
                self._sync_now = True
                raise
            finally:
                self.busy = False
            self._plex_seen = None
            self._push_retry_at = 0.0
        elif failed:
            return
        if not config.get("bangumi_sync_watched") or not config.get("plex_url"):
            return
        if self._sync_now or self.library.config().get("bangumi_token") != config.get("bangumi_token"):
            return
        seen = plex.watch_generation(root, config)
        if seen == self._plex_seen or time.time() < self._push_retry_at:
            return
        try:
            push(root, config, self.library.record_activity)
            self._plex_seen = seen
            self._push_error = ""
        except (BangumiError, CatalogError) as exc:
            self._note(exc)
            message = f"未能在 Bangumi 标记看过：{exc}"
            _record_error(root, config, message, writing=True)
            if message != self._push_error:
                # One entry per problem, not one every half minute while it lasts.
                self.library.record_activity("bangumi_error", message)
                self._push_error = message
            if getattr(exc, "status", 0) in (401, 403):
                # A token that cannot write is not retried until it changes.
                self._plex_seen = seen
            else:
                self._push_retry_at = time.time() + PUSH_RETRY


@router.get("/bangumi/status", responses=returns(rs.BangumiStatus))
def current(request: Request):
    lib = request.app.state.library
    return status(lib.folder, lib.config(), getattr(request.app.state, "bangumi", None))


@router.post("/bangumi/sync", responses=returns(rs.BangumiStatus))
def sync_now(request: Request):
    lib = request.app.state.library
    worker = getattr(request.app.state, "bangumi", None)
    config = lib.config()
    if not str(config.get("bangumi_token") or "").strip():
        raise SettingsError(_TOKEN_REQUIRED, "bangumi_token", status_code=409)
    if worker is not None and worker.thread is not None:
        worker.request()
        return {**status(lib.folder, config, worker), "syncing": True}
    try:
        sync(lib.folder, config, lib.record_activity)
    except BangumiError as exc:
        _record_error(lib.folder, config, str(exc))
    return status(lib.folder, config, worker)
