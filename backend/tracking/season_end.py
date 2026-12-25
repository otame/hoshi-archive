"""追番的季度完结处理（设置 → 新番追更 → 季度完结处理，默认关闭）。

开启后，下完最后一集的追番取消订阅，文件从追番目录移到剧集库目录。什么时候处理：

- 每部番算在它开播的那一季（提前一两周开播的算下一季）；
- 这一季结束前就下完最后一集的，等到下一季开始（1、4、7、10 月 1 日）再处理，
  免得刚下完的最后一集马上换了地方，看的人找不到；
- 新的一季开始后才下完最后一集的（跨季的半年番、延期、字幕组出得慢），下完 7 天后处理；
- 没下完的（缺集、还在播）不处理。

「下完」指片单的每一集都已入库，而且集数不少于订阅里的总集数。处理在片库的后台
线程里做：搬文件要拿片库的 work 锁，和入库、洗版、清理排队，不会同时动同一批文件。
"""

import logging
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .. import plex
from ..clock import local_time
from ..media import MediaError
from ..media.ledger import library_versions, library_versions_by_collection
from ..media.relocation import BUSY_CODES
from . import service

log = logging.getLogger(__name__)

SETTING = "tracking_season_end"
# 新番常在季度开始前一两周先播一集：开播日加上这几天再看落在哪一季。
EARLY_PREMIERE_DAYS = 14
GRACE_SECONDS = service.GRACE_PERIOD_SECONDS


def quarter_start(day: date) -> date:
    return date(day.year, (day.month - 1) // 3 * 3 + 1, 1)


def next_quarter(day: date) -> date:
    start = quarter_start(day)
    if start.month == 10:
        return date(start.year + 1, 1, 1)
    return date(start.year, start.month + 3, 1)


def _midnight(day: date) -> float:
    """当地时间这一天零点的时间戳。"""
    return datetime.combine(day, time()).astimezone().timestamp()


def _premiere(targets) -> date | None:
    dates = []
    for t in targets or ():
        raw = str((t or {}).get("date") or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                dates.append(date.fromisoformat(raw))
            except ValueError:
                continue
    return min(dates) if dates else None


def _epoch(raw) -> float:
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def season_close(collection: dict, installed: dict, sub: dict, now: float) -> date:
    """这部番所在那一季的下一季开始的日子。"""
    first = _premiere(collection.get("targets"))
    if first is None:
        # 没有播出日期时，用第一集入库（或建订阅）的日子代替开播日。
        times = [float(v.get("created") or 0) for v in installed.values()]
        times = [t for t in [*times, _epoch(sub.get("created"))] if t > 0]
        first = local_time(min(times) if times else now).date()
    return next_quarter(first + timedelta(days=EARLY_PREMIERE_DAYS))


def in_tracking_root(config: dict, collection: dict) -> bool:
    """片单在单独设置的追番目录里（这时完结处理会把文件移到剧集库目录）。"""
    tracking = str(config.get("tracking_root") or "").strip()
    tv = str(config.get("tv_root") or "").strip()
    if not tracking or not tv or not collection.get("library_root"):
        return False
    tracking_path = Path(tracking).resolve()
    return (
        tracking_path != Path(tv).resolve()
        and Path(collection["library_root"]).resolve() == tracking_path
    )


def assess(config: dict, collection: dict, sub: dict, installed: dict, now: float) -> dict:
    """一部追番现在处于哪一步：due 到时间了，waiting 下完了在等日子，unfinished 还没下完。"""
    keys = [t["key"] for t in collection.get("targets") or () if isinstance(t, dict) and t.get("key")]
    rows = (collection.get("report") or {}).get("rows") or ()
    published = {r.get("key") for r in rows if r.get("published")} | set(installed)
    missing = [k for k in keys if k not in published]
    expected = int(sub.get("expected_total") or 0)
    item = {
        "collection_id": collection["id"],
        "title": (collection.get("work") or {}).get("title") or "",
        "poster": (collection.get("work") or {}).get("poster"),
        "state": "unfinished",
        "due": None,
        "last": None,
        "total": max(len(keys), expected),
        "missing": max(len(missing), expected - len(keys), 0),
        "moves": in_tracking_root(config, collection),
    }
    if not keys or missing or len(keys) < expected:
        return item
    arrivals = [
        float(v.get("created") or 0)
        for key, v in installed.items()
        if key in keys and v.get("created")
    ]
    last = max(arrivals) if arrivals else float(sub.get("last_item_at") or 0)
    close = _midnight(season_close(collection, installed, sub, now))
    due = close if last < close else last + GRACE_SECONDS
    item.update(
        state="due" if now >= due else "waiting",
        due=due,
        last=last or None,
    )
    return item


def _subscribed(library, cid=None) -> list[tuple[dict, dict]]:
    """还挂着订阅、没有停止跟踪的剧集片单和它们的订阅。"""
    rows = library.store.all(
        """SELECT c.*, s.id AS sub_id, s.created AS subscribed, s.last_item_at, s.expected_total, s.enabled
           FROM subscriptions s JOIN collections c ON c.id=s.collection_id
           WHERE c.cancelled=0 AND c.state='active' AND (? IS NULL OR c.id=?) ORDER BY s.collection_id""",
        (cid, cid),
    )
    return [
        (collection, {
            "id": row["sub_id"],
            "revision": row["media_revision"],
            "created": row["subscribed"],
            "last_item_at": row["last_item_at"],
            "expected_total": row["expected_total"],
            "enabled": row["enabled"],
        })
        for row in rows
        if (collection := library.from_row(row))["work"].get("kind") == "tv"
    ]


def overview(library) -> dict:
    """设置页用：开关、会不会搬文件，以及每部追番什么时候处理。"""
    config = library.config()
    now = library.clock.now()
    subscribed = _subscribed(library)
    versions = library_versions_by_collection(library.folder, (c["id"] for c, _ in subscribed))
    items = [
        assess(config, collection, sub, versions[collection["id"]], now)
        for collection, sub in subscribed
    ]
    order = {"due": 0, "waiting": 1, "unfinished": 2}
    items.sort(key=lambda i: (order[i["state"]], i["due"] or 0, i["title"]))
    tracking = str(config.get("tracking_root") or "").strip()
    tv = str(config.get("tv_root") or "").strip()
    return {
        "enabled": bool(config.get(SETTING)),
        "moves": bool(tracking and tv and Path(tracking).resolve() != Path(tv).resolve()),
        "next_quarter": next_quarter(local_time(now).date()).isoformat(),
        "items": items,
    }


def step(library) -> bool:
    """处理一部到时间的追番；返回这次有没有处理掉一部。"""
    config = library.config()
    if not config.get(SETTING):
        return False
    now = library.clock.now()
    subscribed = _subscribed(library)
    if not subscribed:
        return False
    versions = library_versions_by_collection(library.folder, (c["id"] for c, _ in subscribed))
    for collection, sub in subscribed:
        item = assess(config, collection, sub, versions[collection["id"]], now)
        if item["state"] != "due":
            continue
        try:
            if _process(library, collection, sub):
                return True
        except Exception:  # noqa: BLE001 — 一部出错不能挡住其他的，下一轮再试。
            log.exception("季度完结处理失败：%s", collection["id"])
    return False


def _process(library, collection: dict, sub: dict) -> bool:
    cid = collection["id"]
    if collection.get("target_mode") == "dynamic" and sub.get("enabled"):
        # 订阅还开着：先看元数据里这一季有没有新列出的集，有就是还没播完。
        if service.adopt_appended_targets(library, collection):
            return False
    # 获取元数据期间不占用文件锁。等到可以移动时，RSS 或用户可能已经改了片单。
    with library.work:
        config = library.config()
        current = _subscribed(library, cid)
        if not config.get(SETTING) or not current:
            return False
        collection, fresh_sub = current[0]
        if fresh_sub != sub:
            return False
        installed = library_versions(library.folder, cid)
        if assess(config, collection, sub, installed, library.clock.now())["state"] != "due":
            return False
        detail, folders = _move(library, config, collection)
        if detail is None:
            return False
        # 迁移自己只改一次 library_root。其余版本变更都应保留订阅，下一轮再评估。
        root = library.store.one("SELECT library_root FROM collections WHERE id=?", (cid,))
        moved = root is not None and root["library_root"] != collection["library_root"]
        result = service.delete_subscription(
            library, cid, action="tracking_season_end", detail=detail,
            expected=(sub["id"], sub["revision"] + int(moved)),
        )
    if folders:
        plex.request_scan(library.folder, library.config(), folders, library.record_activity)
    return result["deleted"]


def _move(library, config: dict, collection: dict) -> tuple[str | None, list[str]]:
    """把文件移到剧集库目录。返回动态里的说明和要请 Plex 扫描的目录；None 表示下次再试。"""
    root = collection.get("library_root") or ""
    if not in_tracking_root(config, collection):
        if root and Path(root).resolve() == Path(config["tv_root"]).resolve():
            return "季度完结处理：已取消订阅，文件本来就在剧集库目录", []
        return f"季度完结处理：已取消订阅，文件留在 {root}", []
    try:
        moved = library.relocate(collection["id"], config["tv_root"])
    except MediaError as exc:
        if exc.code in BUSY_CODES:
            return None, []
        return f"季度完结处理：已取消订阅；文件没有移动，留在追番目录：{exc.message}", []
    except OSError as exc:
        # 移到一半：日志表记着，下次接着移完。
        log.warning("季度完结处理移动文件中断（%s）：%s", exc.errno, collection["id"])
        return None, []
    if not moved["files"]:
        return "季度完结处理：已取消订阅（追番目录里没有这部的文件）", []
    copied = "，跨盘复制后已删除原文件" if moved["copied"] else ""
    detail = f"季度完结处理：{moved['files']} 个文件已移到剧集库目录{copied}，并取消订阅"
    old = moved["old_show"]
    folders = [old if old and Path(old).exists() else moved["old_root"], moved["new_show"]]
    return detail, [f for f in folders if f]
