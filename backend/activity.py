"""Translate historical audit rows into the user-facing activity feed."""

import json
import re

from fastapi import APIRouter, Query, Request

from .schemas.base import returns
from .schemas.responses import ActivityPage

router = APIRouter()

LABELS = {
    "startup": "服务启动",
    "settings": "设置已保存",
    "token_created": "创建访问令牌",
    "token_revoked": "撤销访问令牌",
    "created": "创建片单",
    "scope": "调整入库范围",
    "scope_review": "入库范围待核对",
    "uncounted": "调整计入的集数",
    "cancelled": "停止跟踪",
    "paused": "暂停下载",
    "active": "继续下载",
    "control": "暂停或继续待完成",
    "plan_unapplied": "入库确认未执行",
    "deleted": "删除片单",
    "progress": "处理进度",
    "local_subtitles": "发现已有简中字幕",
    "fonts": "收集字体",
    "cleanup": "清理下载源文件",
    "source_cleanup": "清理下载源文件",
    "transfer": "下载器状态",
    "issue": "片单待处理",
    "retry": "重新检查片单",
    "reconcile": "核对下载器任务",
    "transfer_removed": "移除下载",
    "worker_error": "处理失败",
    "waive": "放行字幕要求",
    "hard_sub": "确认硬字幕",
    "subtitle": "选定字幕",
    "map": "调整文件集号",
    "subtitle_preview": "生成字幕预览",
    "subtitle_confirm": "确认整季字幕",
    "subtitle_error": "字幕处理失败",
    "subtitle_autofill": "自动补全整季字幕",
    "subtitle_waive_lifted": "认领作品恢复补字幕",
    "subtitle_only": "单独补写字幕",
    "plex_sync": "Plex 媒体库同步",
    "plex_error": "Plex 同步失败",
    "plex_scan": "通知 Plex 扫描",
    "plex_scan_error": "Plex 扫描请求失败",
    "plex_order": "调整 Plex 集序",
    "plex_order_error": "Plex 集序未能调整",
    "source_override": "调整片源标注",
    "replaced": "BD 替换旧版本",
    "relocated": "调整入库位置",
    "inventory_paired": "调整库存视频与字幕的集号",
    "group_swapped": "换成主字幕组版本",
    "version_chosen": "选定入库版本",
    "subtitle_chosen": "选定同名字幕",
    "extras_chosen": "处理旧版特典",
    "preview_once": "这次先预览",
    "audio_note": "记下音轨语言",
    "adopted": "从 Plex 认领",
    "catalog_sync": "海报墙更新",
    "catalog_error": "海报墙更新失败",
    "tracking_created": "新建追番订阅",
    "tracking_updated": "更新追番规则",
    "tracking_deleted": "删除追番订阅",
    "tracking_hit": "RSS 命中新集",
    "tracking_v2": "洗集修订更新",
    "tracking_primary": "主字幕组洗版",
    "tracking_completed": "追番完结停订",
    "tracking_season_end": "季度完结处理",
    "tracking_error": "订阅拉取异常",
    "upgrade_hit": "洗版命中新版本",
    "upgrade_stalled": "洗版换掉卡住的下载",
    "upgrade_mismatch": "洗版换掉对不上的发行包",
    "bangumi_sync": "Bangumi 收藏同步",
    "bangumi_watch": "Bangumi 标记看过",
    "bangumi_error": "Bangumi 同步失败",
}

# 日志页按类别配色和筛选；没列出的动作归入「系统」
CATEGORIES = {
    "tracking": {
        "tracking_created", "tracking_updated", "tracking_deleted", "tracking_hit",
        "tracking_v2", "tracking_primary", "tracking_completed", "tracking_season_end",
        "tracking_error",
        "bangumi_sync", "bangumi_watch", "bangumi_error",
    },
    "download": {
        "created", "scope", "scope_review", "uncounted", "cancelled", "paused", "active", "control", "deleted",
        "transfer", "retry", "reconcile", "transfer_removed", "issue", "upgrade_hit",
        "upgrade_stalled", "upgrade_mismatch",
    },
    "subtitle": {
        "local_subtitles", "fonts", "waive", "hard_sub", "subtitle", "subtitle_chosen",
        "subtitle_preview", "subtitle_confirm", "subtitle_error",
        "subtitle_autofill", "subtitle_waive_lifted", "subtitle_only",
    },
    "library": {
        "progress", "plan_unapplied", "cleanup", "source_cleanup", "map",
        "plex_sync", "plex_error", "plex_scan", "plex_scan_error",
        "plex_order", "plex_order_error",
        "source_override", "replaced", "relocated", "inventory_paired", "group_swapped",
        "version_chosen", "extras_chosen", "adopted", "preview_once", "audio_note",
    },
}


# 出错类动作：日志页标成「待处理」，问题恢复后不再标（记录本身照样保留）
ERRORS = {
    "issue",
    "scope_review",
    "worker_error",
    "plex_error",
    "plex_scan_error",
    "plex_order_error",
    "catalog_error",
    "subtitle_error",
    "tracking_error",
    "bangumi_error",
}

# 不属于某张片单的出错：之后出现对应的成功记录就算恢复了
RECOVERED_BY = {
    "plex_error": ("plex_sync",),
    "plex_scan_error": ("plex_scan",),
    "plex_order_error": ("plex_order",),
    "catalog_error": ("catalog_sync",),
    "bangumi_error": ("bangumi_sync",),
}

# 找字幕包出错：同一张片单之后生成了预览、确认或选定了字幕，就算恢复了
SUBTITLE_RECOVERY = (
    "subtitle_preview",
    "subtitle_confirm",
    "subtitle_autofill",
    "subtitle",
    "hard_sub",
    "waive",
    "local_subtitles",
)


def category(action):
    return next((name for name, actions in CATEGORIES.items() if action in actions), "system")


TRANSFER_STATES = {
    "queued": "等待提交",
    "submitting": "正在提交",
    "uncertain": "尚未查到下载器记录",
    "metadata": "正在获取种子元数据",
    "downloading": "正在下载",
    "paused_remote": "下载器已暂停",
    "checking": "正在校验文件",
    "waiting_files": "等待文件",
    "ready": "下载完成，可整理",
    "retiring": "正在清理下载源文件",
    "retired": "已入库并清理下载源文件",
    "conflict": "下载来源有冲突",
    "rejected": "下载器拒绝了任务",
    "blocked": "任务需要处理",
    "demo_manual": "演示模式已登记种子",
    "bound": "已绑定已有任务",
    "pack_review": "文件清单需要核对",
    "pack_incomplete": "文件清单里缺集",
}


def description(row):
    action = row["action"]
    detail = row["detail"]
    if action == "progress":
        try:
            p = json.loads(detail)
            total = int(p["total"])
            detail = " · ".join(
                f"{label} {int(p.get(key, 0))}/{total}"
                for key, label in (
                    ("downloaded", "已下载"),
                    ("subtitled", "字幕齐备"),
                    ("published", "已入库"),
                )
            )
        except (ValueError, TypeError, KeyError):
            detail = "片单进度已更新"
    elif action in {"subtitle", "hard_sub", "waive"}:
        detail = detail if re.fullmatch(r"(?:S\d+E\d+|movie)", detail) else ""
        if detail == "movie":
            detail = "电影"
    elif action == "map":
        detail = "已保存文件与集号的对应关系"
    elif action not in LABELS:
        detail = ""
    return {"label": LABELS.get(action, "片库活动"), "message": detail}


def _marks(values):
    return ",".join("?" * len(values))


def _has_issues(report, field="issues"):
    try:
        return bool((json.loads(report or "{}") or {}).get(field))
    except (ValueError, TypeError, AttributeError):
        return False


def _still_open(row, latest, collections, subscriptions, subtitled):
    action, seq = row["action"], row["seq"]
    if action in RECOVERED_BY:
        return all(latest.get(done, 0) < seq for done in RECOVERED_BY[action])
    if not row["collection_id"]:
        return True
    c = collections.get(row["collection_id"])
    # 片单删了或停止跟踪了，它的问题也就不用再处理
    if not c or c["state"] == "deleted" or c["cancelled"]:
        return False
    if action == "subtitle_error":
        return subtitled.get(c["id"], 0) < seq
    if action == "tracking_error":
        sub = subscriptions.get(c["id"])
        return bool(sub and sub["enabled"] and (sub["status"] == "error" or sub["last_error"]))
    if action == "worker_error":
        return bool(c["failure"])
    if action == "scope_review":
        return c["state"] == "active" and _has_issues(c["report"], "scope_candidates")
    return _has_issues(c["report"])


def unresolved(store, rows):
    """这一页里仍待处理的出错记录（seq）：看之后有没有成功记录，以及片单和订阅现在的状态。"""
    errors = [r for r in rows if r["action"] in ERRORS]
    if not errors:
        return set()
    # 只需看比本页最早一条出错更晚的记录，按主键范围读，不扫整张表
    since = min(r["seq"] for r in errors)
    done = tuple(sorted({a for actions in RECOVERED_BY.values() for a in actions}))
    latest = {
        r["action"]: r["seq"]
        for r in store.all(
            "SELECT action, MAX(seq) AS seq FROM audit "
            f"WHERE seq > ? AND action IN ({_marks(done)}) GROUP BY action",
            (since, *done),
        )
    }
    cids = tuple(sorted({r["collection_id"] for r in errors if r["collection_id"]}))
    collections, subscriptions, subtitled = {}, {}, {}
    if cids:
        marks = _marks(cids)
        collections = {
            r["id"]: r
            for r in store.all(
                f"SELECT id,state,cancelled,failure,report FROM collections WHERE id IN ({marks})",
                cids,
            )
        }
        subscriptions = {
            r["collection_id"]: r
            for r in store.all(
                "SELECT collection_id,enabled,status,last_error FROM subscriptions "
                f"WHERE collection_id IN ({marks})",
                cids,
            )
        }
        subtitled = {
            r["collection_id"]: r["seq"]
            for r in store.all(
                "SELECT collection_id, MAX(seq) AS seq FROM audit WHERE seq > ? "
                f"AND collection_id IN ({marks}) AND action IN ({_marks(SUBTITLE_RECOVERY)}) "
                "GROUP BY collection_id",
                (since, *cids, *SUBTITLE_RECOVERY),
            )
        }
    return {
        r["seq"] for r in errors if _still_open(r, latest, collections, subscriptions, subtitled)
    }


def event(row, open_errors=frozenset()):
    text = description(row)
    return {
        "id": row["seq"],
        "time": row["time"],
        "label": text["label"],
        "category": category(row["action"]),
        "detail": text["message"],
        "title": row["title"],
        "collection_id": row["collection_id"] if row["state"] != "deleted" else None,
        "attention": row["seq"] in open_errors,
    }


@router.get("/activity", responses=returns(ActivityPage))
def activity(
    request: Request,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=100),
):
    store = request.app.state.library.store
    rows = store.all(
        """SELECT a.seq,a.time,a.action,a.detail,a.collection_id,
                  json_extract(c.work, '$.title') AS title,c.state
           FROM audit a LEFT JOIN collections c ON c.id=a.collection_id """
        + ("WHERE a.seq < ? " if before is not None else "")
        + "ORDER BY a.seq DESC LIMIT ?",
        ((before,) if before is not None else ()) + (limit + 1,),
    )
    page = rows[:limit]
    open_errors = unresolved(store, page)
    return {
        "items": [event(r, open_errors) for r in page],
        "next_before": rows[limit - 1]["seq"] if len(rows) > limit else None,
    }


def log_changes(log, run, cid, old, new):
    cleanup = new.get("source_cleanup") or {}
    previous_cleanup = old.get("source_cleanup") or {}
    if cleanup.get("status") == "completed" and cleanup != previous_cleanup:
        kept = str(cleanup.get("message") or "").partition("下载源文件")[2]
        log(
            run,
            cid,
            "source_cleanup",
            f"已停止做种并清理 {cleanup['files']} 个下载源文件{kept}",
        )
    previous_subs = {r["key"] for r in old.get("rows", []) if r.get("local_simplified")}
    present_subs = {r["key"] for r in new.get("rows", []) if r.get("local_simplified")}
    if present_subs - previous_subs:
        log(
            run,
            cid,
            "local_subtitles",
            f"已有 {len(present_subs)} 集带简中对白字幕，可直接播放",
        )
    # 下载变化由 DownloadEvents 按观测时间写入。入库报告可能晚到几小时。
    old_codes = {i.get("code") for i in old.get("issues", [])}
    codes = {i.get("code") for i in new["issues"]}
    if codes - old_codes:
        log(run, cid, "issue", "有新的待处理事项，可打开片单查看详情")
    candidates = new.get("scope_candidates") or []
    if candidates and not old.get("scope_candidates"):
        log(run, cid, "scope_review", f"有 {len(candidates)} 个视频待核对，请在片单中确认入库范围")
    if old.get("progress") != new["progress"] and (
        old.get("progress")
        or any(new["progress"].get(k) for k in ("published", "downloaded", "subtitled"))
    ):
        log(run, cid, "progress", json.dumps(new["progress"]))
