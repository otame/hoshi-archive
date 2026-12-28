"""让 Plex 里的剧跟着片单用同一个 TMDB 剧集组排集。

片单的集序是 TMDB 剧集组时，入库的文件按剧集组的季集号命名，Plex 里这部剧也得选同一个
剧集组（Plex Media Server 1.43.6 起，在剧的「高级 → 集序」里），集才对得上位置。每次读完
Plex 媒体库后，找出放着这种片单的剧：集序不是这个剧集组的，替用户改过去，再请 Plex 刷新
这部剧的元数据。

Plex 没有公开剧集组在设置里怎么写，所以不猜：读这部剧的设置，在 Plex 给出的集序选项里找
写着这个剧集组编号（或唯一写着它名字）的那一项。找不到时先请 Plex 刷新一次这部剧（新建的
剧集组要刷新后才列出来），仍然没有就在日志里写明 Plex 给了哪些选项，不改。
"""

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import requests

from . import plex
from .db import readonly_library

log = logging.getLogger(__name__)

# 改过以后 Plex 要重新读一会儿元数据；这期间同步看到的还是旧集序，不再动它。
_SETTLE = 10 * 60
# Plex 没列出这个剧集组、拒绝修改时，隔这么久再试一次。
_RETRY = 6 * 3600
# 这些是 Plex 自己的几种集序，不会是某个剧集组。
_BUILTIN = {"", "aired", "dvd", "absolute", "tmdbairing", "tvdbairing", "tvdbdvd", "tvdbabsolute"}


def wanted(root, config):
    """按剧集组排集、已经有文件入库的剧：``[{tmdb, group, title, folders}]``。

    ``folders`` 是本机上放这部剧的目录（媒体库目录下的第一层），同一部剧、同一个剧集组的
    几张片单合在一起。"""
    from .catalog import metadata

    query = """SELECT work, ordering, library_root, report FROM collections
               WHERE state<>'deleted' AND cancelled=0 AND ordering LIKE 'group:%'"""
    try:
        with readonly_library(root, timeout=5) as con:
            rows = [] if con is None else con.execute(query).fetchall()
    except sqlite3.Error:
        log.warning("读取剧集组片单失败", exc_info=True)
        return []
    found = {}
    for row in rows:
        group = metadata.group_of(row["ordering"])
        try:
            work = json.loads(row["work"])
            report = json.loads(row["report"] or "{}")
        except ValueError:
            continue
        if not group or work.get("provider") != "tmdb" or work.get("kind") != "tv":
            continue
        roots = [Path(row["library_root"])] if row["library_root"] else []
        roots += [Path(config[k]) for k in ("tv_root", "tracking_root") if config.get(k)]
        roots.extend(Path(p) for p in config.get("extra_tv_roots", []))
        roots.sort(key=lambda r: len(r.parts), reverse=True)
        folders = set()
        for item in report.get("rows") or ():
            if not isinstance(item, dict) or not item.get("published") or not item.get("destination"):
                continue
            path = Path(str(item["destination"]))
            for base in roots:
                if path.is_relative_to(base) and len(path.relative_to(base).parts) > 1:
                    folders.add(str(base / path.relative_to(base).parts[0]))
                    break
        if not folders:
            continue
        entry = found.setdefault(
            (str(work.get("source_id")), group),
            {
                "tmdb": str(work.get("source_id")),
                "group": group,
                "title": str(work.get("title") or work.get("original_title") or ""),
                "folders": set(),
            },
        )
        entry["folders"] |= folders
    return list(found.values())


def shows_for(want, works, sections, config, mounts=()):
    """Plex 里放着这些目录的那部剧（按 TMDB 编号认，按目录分清是哪个媒体库里的）。

    目录能换成 Plex 看到的路径时，只认那个路径下的剧；换不出来时，Plex 里只有一部这个
    TMDB 编号的剧才认它，有几部就不动，免得改到别的媒体库里同名的剧。"""
    key = "tmdb:" + want["tmdb"]
    candidates = [
        w
        for w in works or ()
        if w.get("kind") == "tv" and key in (w.get("ids") or ()) and w.get("rating_key")
    ]
    if not candidates:
        return []
    chosen = {}
    for section, path in plex.scan_targets(config, sorted(want["folders"]), sections, mounts):
        if path is None:
            continue
        for show in candidates:
            first = plex._work_file(show)
            if str(show.get("section_key")) == section and first and plex.path_under_prefix(first, path):
                chosen[show["rating_key"]] = show
    if chosen:
        return list(chosen.values())
    return candidates if len(candidates) == 1 else []


def choice_for(setting, group, name):
    """Plex 集序选项里代表这个剧集组的那一项的值；认不出时为 None。

    选项写成 ``值:名称|值:名称``。先找值或名称里带剧集组编号的；没有时找名称里带剧集组
    名字、又不是 Plex 自带集序的，只有一项才算。"""
    options = []
    for entry in str((setting or {}).get("enumValues") or "").split("|"):
        value, _, label = entry.partition(":")
        if value:
            options.append((value, label))
    by_id = [v for v, label in options if group in v.lower() or group in label.lower()]
    if len(by_id) == 1:
        return by_id[0]
    if by_id:
        return None
    name = (name or "").strip().lower()
    by_name = [
        v
        for v, label in options
        if name and v.lower() not in _BUILTIN and name in label.lower()
    ]
    return by_name[0] if len(by_name) == 1 else None


def _put(session, base, path, params=None):
    try:
        with session.put(base + path, params=params, allow_redirects=False, timeout=(5, 20)) as res:
            if res.status_code in (401, 403):
                raise plex.PlexError("Plex 拒绝了修改，访问令牌需要是服务器管理员的令牌")
            if res.status_code not in (200, 204):
                raise plex.PlexError(f"Plex 返回 HTTP {res.status_code}")
    except (requests.RequestException, OSError):
        raise plex.PlexError("无法连接 Plex") from None


def _ordering_setting(session, base, rating_key):
    prefs = plex._read(session, base, f"/library/metadata/{rating_key}/prefs")
    settings = prefs.get("Setting") or []
    return next(
        (s for s in settings if isinstance(s, dict) and s.get("id") == "showOrdering"), None
    )


def _group_name(config, want):
    from .catalog import metadata
    from .catalog.common import CatalogError

    try:
        return metadata.episode_group(config, want["tmdb"], want["group"])["summary"]["name"]
    except (CatalogError, KeyError, TypeError, ValueError):
        return ""


def _note_recoveries(root, corrected, activity):
    """Plex 已显示目标集序时，也能结清曾经调整失败的记录。"""
    if not activity or not corrected:
        return
    with readonly_library(root) as con:
        if con is None:
            return
        pending = con.execute(
            """SELECT entity FROM audit
               WHERE action IN ('plex_order_error', 'plex_order') AND collection_id IS NULL
               GROUP BY entity
               HAVING MAX(CASE WHEN action='plex_order_error' THEN seq ELSE 0 END)
                    > MAX(CASE WHEN action='plex_order' THEN seq ELSE 0 END)"""
        ).fetchall()
    for (entity,) in pending:
        if entity in corrected:
            activity("plex_order", f"Plex 里「{corrected[entity]}」的集序已与片单一致", entity=entity)


def apply(root, config, works, sections, activity=None, *, now=None):
    """读完 Plex 媒体库之后调用：把放着剧集组片单的剧改成同一个剧集组。

    返回改过的剧的 ratingKey。出错只记日志，不影响同步本身。"""
    if not config.get("plex_url"):
        return []
    targets = wanted(root, config)
    if not targets:
        return []
    mounts = plex.library_mounts(config, works)
    server = plex._server_id(config)
    plans, corrected = [], {}
    for want in targets:
        for show in shows_for(want, works, sections, config, mounts):
            title = (show.get("titles") or [want["title"]])[0] or want["title"]
            memo_key = f"group_order:{server}:{show['rating_key']}"
            if want["group"] in str(show.get("show_ordering") or "").lower():
                corrected[memo_key] = title
            else:
                plans.append((want, show, title, memo_key))
    _note_recoveries(root, corrected, activity)
    if not plans:
        return []
    now = time.time() if now is None else now
    base = config["plex_url"].rstrip("/")
    changed = []
    with closing(plex._db(root)) as conn, plex._session(config) as session:
        for want, show, title, memo_key in plans:
            rating_key = show["rating_key"]
            try:
                last = json.loads(plex._meta_get(conn, memo_key) or "{}")
            except ValueError:
                last = {}
            if last.get("group") == want["group"]:
                if last.get("value") and last["value"] == show.get("show_ordering"):
                    continue  # 已经是改过去的那一项，只是它的写法里不带剧集组编号。
                wait = _SETTLE if last.get("result") == "refreshed" else _RETRY
                if now - float(last.get("at") or 0) < wait:
                    continue
            name = _group_name(config, want)
            shown = f"「{name}」" if name else want["group"]
            path = f"/library/metadata/{rating_key}"
            memo = {"group": want["group"], "at": now, "result": "failed"}
            note = ""
            try:
                setting = _ordering_setting(session, base, rating_key)
                value = choice_for(setting, want["group"], name)
                if value is not None:
                    _put(session, base, path + "/prefs", {"showOrdering": value})
                    _put(session, base, path + "/refresh")
                    memo.update(result="switched", value=value)
                    note = f"已把 Plex 里「{title}」的集序改成 TMDB 剧集组{shown}，并请 Plex 刷新这部剧"
                    changed.append(rating_key)
                elif last.get("group") != want["group"] or last.get("result") != "refreshed":
                    # 新建的剧集组要刷新元数据后才出现在选项里：先刷新一次，下次同步再找。
                    _put(session, base, path + "/refresh")
                    memo["result"] = "refreshed"
                else:
                    labels = [
                        entry.partition(":")[2] or entry
                        for entry in str((setting or {}).get("enumValues") or "").split("|")
                        if entry
                    ]
                    memo["result"] = "missing"
                    note = (
                        f"Plex 没有为「{title}」列出 TMDB 剧集组{shown}，集序未改"
                        + (f"（可选：{'、'.join(labels[:8])}）" if labels else "")
                        + "。请确认 Plex Media Server 不低于 1.43.6、这部剧用的是 Plex TV Series 代理"
                    )
            except plex.PlexError as exc:
                note = f"未能修改 Plex 里「{title}」的集序：{exc}"
            plex._meta_set(conn, memo_key, json.dumps(memo))
            conn.commit()
            if note and activity:
                activity(
                    "plex_order" if memo["result"] == "switched" else "plex_order_error",
                    note, entity=memo_key,
                )
    return changed
