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
                if isinstance(f, dict)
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
