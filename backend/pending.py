"""等人处理的事：订阅拉取出错、片单卡住、洗版没换完、外部服务连不上，合成一张清单。

每一条只看现在的状态，问题解决了就不再出现；日志里的「待处理」标记是同一批问题留下的历史记录。
"""

from fastapi import APIRouter, Request

from . import activity, listing
from .schemas import responses as rs
from .schemas.base import returns
from .storage import needs_preview
from .upgrade.scanner import UpgradeScanner

router = APIRouter()

# 过一会儿会自己恢复，不用人管。
TRANSIENT_ISSUES = frozenset({"SUBTITLE_RATE_LIMIT"})
# 不属于某张片单的出错，去设置的哪个分区看。
SERVICES = {
    "plex_error": "plex",
    "plex_scan_error": "plex",
    "plex_order_error": "plex",
    "catalog_error": "bangumi",
    "bangumi_error": "bangumi",
}


def _collection_problem(c) -> tuple[str, str] | None:
    """``(说明, 动作)``：片单现在卡在哪一步；没有要人处理的事时为 None。"""
    if c["cancelled"] or c["state"] != "active":
        return None
    if c.get("failure"):
        return "后台任务待重试：" + c["failure"], "retry"
    report = c.get("report") or {}
    if candidates := report.get("scope_candidates"):
        return f"下载里另有 {len(candidates)} 个视频不在片单范围内，等你决定是否收录", "open"
    issues = [
        i for i in activity.distinct_issues(report.get("issues")).values()
        if i.get("code") not in TRANSIENT_ISSUES
    ]
    if issues:
        return activity.issue_message(issues), "open"
    if needs_preview(c) and any(
        r.get("status") == "ready" and not r.get("published") for r in report.get("rows") or ()
    ):
        return "文件已经备好，等你确认入库预览", "open"
    return None


def items(library, scanner: UpgradeScanner | None) -> list[dict]:
    found = []

    def add(kind, key, message, action, collection=None, **more):
        work = collection["work"] if collection else {}
        found.append(
            {
                "id": f"{kind}:{key}",
                "kind": kind,
                "collection_id": collection["id"] if collection else None,
                "title": work.get("title") or more.pop("title", ""),
                "poster": work.get("poster"),
                "message": message or "请打开片单核对处理",
                "action": action,
                "settings_section": more.get("settings_section"),
            }
        )

    # 每个页面都隔十几秒问一次：用 listed()，没变的片单不重新解析。
    collections = {c["id"]: c for c in library.listed("updated")}
    subscriptions = library.store.all(
        "SELECT collection_id, enabled, status, last_error FROM subscriptions"
    )
    for sub in subscriptions:
        c = collections.get(sub["collection_id"])
        if not c or c["cancelled"] or c["state"] != "active" or not sub["enabled"]:
            continue
        if sub["status"] == "error" or sub["last_error"]:
            message = "订阅拉取出错：" + (sub["last_error"] or "请检查追更规则")
            add("subscription", c["id"], message, "poll", c)

    # 已经并进 BD 收藏片单的追更片单只是记录，片库不再单列它，这里也不算它。
    merged = listing.merged_into(collections.values(), listing.following(subscriptions))
    for cid, c in collections.items():
        if cid not in merged and (problem := _collection_problem(c)):
            add("collection", cid, *problem, c)

    for cid, reason in scanner.needing_attention() if scanner else ():
        if cid in collections:
            add("upgrade", cid, reason, "open", collections[cid])

    for row in activity.open_error_rows(library.store):
        c = collections.get(row["collection_id"])
        text = activity.description(row)
        if row["action"] == "subtitle_error" and c:
            add("subtitle", row["seq"], text["message"] or text["label"], "open", c)
        elif row["action"] in SERVICES:
            add(
                "service", row["seq"], text["message"], "settings", c,
                title=text["label"], settings_section=SERVICES[row["action"]],
            )
    return found


@router.get("/pending", responses=returns(rs.PendingList))
def pending(request: Request):
    state = request.app.state
    found = items(state.library, getattr(state.library, "upgrade_scanner", None))
    return {"items": found, "total": len(found)}
