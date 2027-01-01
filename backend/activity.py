"""Translate historical audit rows into the user-facing activity feed."""

import json
import re
from typing import Literal

from fastapi import APIRouter, Query, Request

from .schemas.base import returns
from .schemas.responses import ActivityPage

router = APIRouter()

# 只有明确列出的过程动作才隐藏，新增动作默认出现在关键动态里。
DETAIL = {
    "transfer", "progress", "plex_scan", "plex_sync", "catalog_sync", "bangumi_sync",
    "fonts", "local_subtitles", "startup", "reconcile", "tracking_hit",
}

LABELS = {
    "published": "入库完成",
    "swapped": "修订版替换完成",
    "manifest": "补取文件清单",
    "relinked": "重新关联视频",
    "transfers_removed": "批量移除下载",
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
    "subtitle_notice": "字幕查询提示",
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
        "manifest", "transfers_removed", "transfer", "retry", "reconcile", "transfer_removed", "issue", "upgrade_hit",
        "upgrade_stalled", "upgrade_mismatch",
    },
    "subtitle": {
        "local_subtitles", "fonts", "waive", "hard_sub", "subtitle", "subtitle_chosen",
        "subtitle_preview", "subtitle_confirm", "subtitle_notice", "subtitle_error",
        "subtitle_autofill", "subtitle_waive_lifted", "subtitle_only",
    },
    "library": {
        "published", "swapped", "relinked", "progress", "plan_unapplied", "cleanup", "source_cleanup", "map",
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


def is_subtitle_notice(issue):
    """字幕站限流、搜索还在进行或原帖没有可读附件，只记在历史里。"""
    code = issue.get("code")
    if code == "SUBTITLE_REQUEST_PENDING":
        # 单集下载的回执未确认时，用户可以在片单里重新授权。
        return not issue.get("key")
    return code in {
        "SUBTITLE_RATE_LIMIT", "SUBTITLE_QUOTA", "SUBTITLE_SEARCH_BUSY",
        "FORUM_SEARCH_LIMIT", "FORUM_SEARCH_WAIT", "FORUM_MANUAL",
    }


def _legacy_subtitle_notice(detail):
    # 旧版搜索只存了消息，没有错误码。只匹配已知提示，避免误消其他字幕错误。
    return detail in {
        "已提交请求，结果待核对",
        "未发现可直接读取的字幕附件，请打开原帖或上传字幕",
        "同一个搜索正在进行，请稍后再看结果",
    } or re.fullmatch(
        r"目标站点 \S+ 请求过于频繁，请稍后重试|"
        r"字幕站点暂时限流，请在 \d+ 秒后重试|"
        r"(?:论坛已要求暂停搜索|为避免连续向论坛提交搜索)，\d+ 秒后可重试|"
        r"(?:抱歉，)?您在\s*\d+\s*(?:秒|分钟|小时)内只能进行一次搜索|"
        r"每天最多搜索\s*\d+\s*次",
        detail,
    ) is not None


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


KEY_ACTION = f"action NOT IN ({_marks(DETAIL)})"


def repeated_error(run, action, detail, entity=""):
    if action not in RECOVERED_BY:
        return False
    actions = (action, *RECOVERED_BY[action])
    last = run(
        f"SELECT action,detail FROM audit WHERE action IN ({_marks(actions)}) "
        "AND entity=? ORDER BY seq DESC LIMIT 1",
        (*actions, entity),
    ).first()
    return last == (action, detail)


def _reports_with(store, field):
    # 与迁移 0019 的部分索引同一条件。只为有问题的片单取 issues，不取整份报告。
    where = (
        " FROM collections WHERE CASE WHEN json_valid(report) "
        f"THEN json_array_length(report,'$.{field}')>0 END"
    )
    if field == "issues":
        return {
            row["id"] for row in store.all("SELECT id,json_extract(report,'$.issues') AS issues" + where)
            if attention_issues(json.loads(row["issues"]))
        }
    return {row["id"] for row in store.all("SELECT id" + where)}


def _still_open(row, latest, collections, subscriptions, subtitled):
    action, seq = row["action"], row["seq"]
    if action in RECOVERED_BY:
        return all(latest.get((done, row["entity"]), 0) < seq for done in RECOVERED_BY[action])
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
        return c["state"] == "active"
    return True


def unresolved(store, rows):
    """这一页里仍待处理的出错记录（seq）：看之后有没有成功记录，以及片单和订阅现在的状态。"""
    active = {}
    errors = []
    for row in rows:
        action, cid = row["action"], row["collection_id"]
        if action not in ERRORS:
            continue
        # 升级前的集序记录没有服务器与剧的标识，无法安全匹配恢复事件，仅保留历史。
        if action == "plex_order_error" and not row["entity"]:
            continue
        if action == "subtitle_error" and _legacy_subtitle_notice(row["detail"]):
            continue
        if cid and action in {"issue", "scope_review"}:
            if action not in active:
                active[action] = _reports_with(store, "issues" if action == "issue" else "scope_candidates")
            if cid not in active[action]:
                continue
        errors.append(row)
    if not errors:
        return set()
    # 只需看比本页最早一条出错更晚的记录，按主键范围读，不扫整张表
    since = min(r["seq"] for r in errors)
    done = tuple(sorted({a for actions in RECOVERED_BY.values() for a in actions}))
    latest = {
        (r["action"], r["entity"]): r["seq"]
        for r in store.all(
            "SELECT action, entity, MAX(seq) AS seq FROM audit "
            f"WHERE seq > ? AND action IN ({_marks(done)}) GROUP BY action,entity",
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
                f"SELECT id,state,cancelled,failure FROM collections WHERE id IN ({marks})",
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
    if row.get("current_issues"):
        # 旧版的历史记录只保留一条新增问题。待处理页展示当前的摘要，历史页保持原文。
        issues = attention_issues(json.loads(row["current_issues"]))
        if issues:
            text["message"] = issue_message(issues)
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


def _latest_errors(store, collection_id=None, *, actions=ERRORS):
    # 先在全部历史中确定每个问题的最后一条，再分页，否则旧错误会在后页重新出现。
    return store.all(
        "SELECT MAX(seq) AS seq,action,collection_id,entity,detail FROM audit "
        f"WHERE action IN ({_marks(actions)}) "
        + ("AND collection_id=? " if collection_id is not None else "")
        + "GROUP BY action,collection_id,entity",
        tuple(actions) + ((collection_id,) if collection_id is not None else ()),
    )


def open_error_rows(store, *, actions=ERRORS):
    """每个还没恢复的问题各自的最后一条记录，新的在前。"""
    rows = _latest_errors(store, actions=actions)
    still = unresolved(store, rows)
    return sorted((r for r in rows if r["seq"] in still), key=lambda r: -r["seq"])


@router.get("/activity", responses=returns(ActivityPage))
def activity(
    request: Request,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=100),
    scope: Literal["all", "key"] = Query("all", description="全部过程或仅关键动态"),
    category: Literal["all", "tracking", "download", "subtitle", "library", "system", "attention"] = Query(
        "all", description="按类别筛选，attention 只返回各类尚未恢复的最新问题"
    ),
    collection_id: str | None = Query(None, description="只看指定片单的活动"),
):
    store = request.app.state.library.store
    open_errors = unresolved(store, _latest_errors(store, collection_id))
    conditions, args = [], []
    if collection_id is not None:
        conditions.append("a.collection_id=?")
        args.append(collection_id)
    if scope == "key":
        conditions.append("a." + KEY_ACTION)
        args.extend(DETAIL)
    if category == "attention":
        ids = sorted((seq for seq in open_errors if before is None or seq < before), reverse=True)
        ids = ids[:limit + 1]
        if not ids:
            return {"items": [], "next_before": None, "attention_count": len(open_errors)}
        conditions.append(f"a.seq IN ({_marks(ids)})")
        args.extend(ids)
    else:
        if before is not None:
            conditions.append("a.seq < ?")
            args.append(before)
        if category != "all":
            # system 与 category() 一样，兜底接住所有未分类动作。
            system = category == "system"
            actions = set.union(*CATEGORIES.values()) if system else CATEGORIES[category]
            operator = "NOT IN" if system else "IN"
            conditions.append(f"a.action {operator} ({_marks(actions)})")
            args.extend(actions)
    rows = store.all(
        """SELECT a.seq,a.time,a.action,a.detail,a.collection_id,
                  CASE WHEN ? AND a.action='issue' AND json_valid(c.report)
                       THEN json_extract(c.report,'$.issues') END AS current_issues,
                  json_extract(c.work, '$.title') AS title,c.state
           FROM audit a LEFT JOIN collections c ON c.id=a.collection_id """
        + ("WHERE " + " AND ".join(conditions) if conditions else "")
        + " ORDER BY a.seq DESC LIMIT ?",
        (category == "attention", *args, limit + 1),
    )
    return {
        "items": [event(r, open_errors) for r in rows[:limit]],
        "next_before": rows[limit - 1]["seq"] if len(rows) > limit else None,
        "attention_count": len(open_errors),
    }


# 异常和片单问题可能带路径、下载地址或凭据。日志只取固定的领域摘要。
REASONS = {
    "LAYOUT_CONFLICT": "媒体库命名迁移遇到冲突",
    "LAYOUT_PREVIEW": "已入库文件需要在预览中确认新命名",
    "LIBRARY_UNMOUNTED": "媒体库目录未挂载",
    "LIBRARY_ROOT": "媒体库目录不可用",
    "ROOT_OVERLAP": "媒体库和下载目录重叠",
    "RELOCATE_CONFLICT": "移动入库文件时遇到冲突",
    "TARGET_CONFLICT": "入库目标已有其他文件",
    "ORDER_CONFLICT": "片单集序与媒体库不一致",
    "PREVIEW_CHANGED": "入库计划已变化，请重新预览",
    "NO_SPACE": "磁盘空间不足",
    "WRITE_FAILED": "写入媒体库失败",
    "FILE_UNAVAILABLE": "无法读取源文件",
    "SOURCE_CHANGED": "源文件已变化",
    "COPY_VERIFY": "复制后文件校验失败",
    "PROBE_FAILED": "无法识别媒体文件",
    "PROBE_UNAVAILABLE": "媒体检测工具不可用",
    "AUDIO_MUX_FAILED": "合并音轨失败",
    "MAPPING_CONFLICT": "多个文件对应同一集，请核对集号",
    "MAPPING_REQUIRED": "无法确定文件集号，请手动核对",
    "PACK_OUTSIDE": "下载的文件不在片单范围内",
    "PACK_INCOMPLETE": "下载文件清单里缺集",
    "CLIENT_STATE": "请检查下载器中的任务状态",
    "CLIENT_REJECTED": "下载器拒绝了任务",
    "SUBMISSION_UNCERTAIN": "尚未查到下载器中的任务",
    "PRIVATE_SCOPE_CONFLICT": "下载任务的共享范围冲突",
    "CLOUD115": "请检查 115 下载任务",
    "SUBTITLE_REQUIRED": "缺少所需字幕",
    "SUBTITLE_AUTH": "字幕服务认证失败",
    "SUBTITLE_QUOTA": "字幕下载额度已用完",
    "SUBTITLE_RATE_LIMIT": "字幕服务请求过于频繁",
    "SUBTITLE_NETWORK": "无法连接字幕服务",
    "SUBTITLE_TITLE_CONFLICT": "字幕标题与视频不匹配",
}


def distinct_issues(issues):
    found = {}
    for issue in issues or ():
        if isinstance(issue, dict):
            key = tuple(str(issue.get(name) or "") for name in ("code", "transfer_id", "key"))
            found.setdefault(key, issue)
    return found


def attention_issues(issues):
    return [i for i in distinct_issues(issues).values() if not is_subtitle_notice(i)]


def issue_message(issues):
    first = issues[0]
    reason = REASONS.get(str(first.get("code")))
    if not reason:
        message = str(first.get("message") or "")
        # 仅保留简短的中文提示，其他内容留在片单中核对。
        reason = message if re.fullmatch(r"[一-鿿，。！？、：；（） ]{2,80}", message) else "请打开片单核对处理问题"
    key = str(first.get("key") or "")
    prefix = f"{key} · " if re.fullmatch(r"S[0-9]+E[0-9]+", key) else ""
    suffix = f"等 {len(issues)} 项" if len(issues) > 1 else ""
    return prefix + reason + suffix


def log_issues(log, run, cid, old, new):
    previous = distinct_issues(old.get("issues"))
    current = distinct_issues(new["issues"])
    if not current or previous.keys() == current.keys():
        return
    # 部分问题恢复后，让最新的待处理记录对应留下来的问题。
    added = [issue for key, issue in current.items() if key not in previous]
    changed = added or list(current.values())
    if problems := [i for i in changed if not is_subtitle_notice(i)]:
        log(run, cid, "issue", issue_message(problems))
    else:
        log(run, cid, "subtitle_notice", issue_message(changed))


def publication_message(keys, report):
    progress = report["progress"]
    missing = sum(
        row["published"] and not (row["subtitle_satisfied"] or row["waived"])
        for row in report["rows"]
    )
    if keys == {"movie"}:
        return "电影已入库" + ("；还缺字幕" if missing else "")
    episodes = sorted(keys, key=lambda k: tuple(map(int, re.findall(r"\d+", k))))
    span = episodes[0] if len(keys) == 1 else f"{episodes[0]}–{episodes[-1]}（{len(keys)} 集）"
    message = f"新入库 {span}，片单 {progress['published']}/{progress['total']}"
    return message + (f"；{missing} 集还缺字幕" if missing else "")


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
    log_issues(log, run, cid, old, new)
    candidates = new.get("scope_candidates") or []
    if candidates and not old.get("scope_candidates"):
        log(run, cid, "scope_review", f"有 {len(candidates)} 个视频待核对，请在片单中确认入库范围")
    if old.get("progress") != new["progress"] and (
        old.get("progress")
        or any(new["progress"].get(k) for k in ("published", "downloaded", "subtitled"))
    ):
        log(run, cid, "progress", json.dumps(new["progress"]))
