"""片库列表里的一项：片单本身，加上片源、下载进度、订阅和 Plex 就绪状态，不带逐集明细。

片库页一次要全部片单，订阅页只要它提到的那几张。两边用这里的同一套算法，
同一部作品在两页上的数字才对得上。
"""

import json

from . import readiness
from .media.ledger import collection_source_tiers
from .settings import known_media_roots
from .transfers import controls

# 列表不画逐集明细：这几项按集、按文件或按任务展开，占了片单数据的大半，只在详情里给。
_DETAIL_ONLY_REPORT = ("rows", "transfers", "extras", "videos")


def _awaiting_preview(col):
    """开了「入库前预览」、有整理好但还没放进媒体库的集：要有人来核对。"""
    if not (col.get("policy") or {}).get("preview"):
        return False
    rows = (col.get("report") or {}).get("rows") or []
    return any(
        isinstance(r, dict) and r.get("status") == "ready" and not r.get("published")
        for r in rows
    )


def _subscriptions(library):
    found = {}
    for row in library.store.all(
        "SELECT collection_id, enabled, status, feeds, air_weekday, last_polled_at, last_error"
        " FROM subscriptions"
    ):
        feeds = json.loads(row["feeds"] or "[]")
        subgroup = next(
            (
                f.get("subgroup_name") or f.get("keyword") or f.get("type")
                for f in feeds
                if isinstance(f, dict) and not f.get("backup")
            ),
            "",
        )
        found[row["collection_id"]] = {
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "subgroup": subgroup,
            "air_weekday": row["air_weekday"],
            "last_polled_at": float(row["last_polled_at"] or 0),
            "last_error": row["last_error"] or "",
        }
    return found


def entries(library, mode, cols):
    """`cols` 来自 library.listed() 或 from_row()；只读它们，不改。"""
    cols = list(cols)
    if not cols:
        return []
    cfg = library.config()
    subs = _subscriptions(library)
    sizes = controls.summaries(library.folder, mode)
    empty = controls.summary([])
    tiers = collection_source_tiers(library.folder, cols, roots=known_media_roots(cfg))
    items = [
        {
            **col,
            "source_tier": tiers.get(col["id"]),
            "download_progress": sizes.get(col["id"], empty),
            "subscription": subs.get(col["id"]),
        }
        for col in cols
    ]
    readiness.annotate(library.folder, cfg, items, activity=library.record_activity)
    for item in items:
        report = item.get("report") or {}
        item["awaiting_preview"] = _awaiting_preview(item)
        item["report"] = {k: v for k, v in report.items() if k not in _DETAIL_ONLY_REPORT}
    return items


def scope(targets):
    """片单收的是哪几季；只收一季时再说从第几集到第几集（分割放送的后半是 13–24）。

    界面用它拼「第 2 季」「第 1 季 13–24 集」这样的叫法。0 是特别篇，电影没有季。
    """
    targets = [t for t in targets or () if isinstance(t, dict)]
    seasons = sorted({int(t["season"]) for t in targets if t.get("season") is not None})
    first = last = None
    if len(seasons) == 1:
        episodes = [int(t["episode"]) for t in targets if t.get("episode") is not None]
        if episodes:
            first, last = min(episodes), max(episodes)
    return {"seasons": seasons, "first_episode": first, "last_episode": last}


def siblings(library, col):
    """同一部作品的全部片单（含这一张），按季排好；只有这一张时为空。

    片单按季建，片库的海报墙把同一部作品的几季合成一张海报，片单页就靠这个在几季之间切换。
    只读编号、类型和目标集这几列：片单页每隔几秒读一次，不为它把整个片库解析一遍。
    """
    work = col["work"]
    rows = library.store.all(
        "SELECT id,created,kind,ordering,targets FROM collections WHERE state<>'deleted' "
        "AND json_extract(work,'$.provider')=? AND json_extract(work,'$.kind')=? "
        "AND CAST(json_extract(work,'$.source_id') AS TEXT)=?",
        (work["provider"], work["kind"], str(work["source_id"])),
    )
    if len(rows) < 2:
        return []
    found = []
    for row in rows:
        try:
            targets = json.loads(row["targets"] or "[]")
        except ValueError:
            targets = []
        found.append(
            {
                "id": row["id"],
                "kind": row["kind"],
                "order": row["ordering"] or "aired",
                "created": row["created"],
                **scope(targets if isinstance(targets, list) else []),
            }
        )

    def position(item):
        # 正片季在前，只有特别篇的排最后；同一季里先播的在前，再按建片单的先后。
        regular = [s for s in item["seasons"] if s > 0]
        return (
            regular[0] if regular else float("inf"),
            item["first_episode"] or 0,
            item["created"],
        )

    found.sort(key=position)
    return [{k: v for k, v in item.items() if k != "created"} for item in found]
