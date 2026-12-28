"""调度诊断只读本地排期和上次观测，不执行迁移、媒体检查或下载器请求。"""

import sqlite3
import time
from collections import Counter

from .. import db
from ..activity import TRANSFER_STATES
from ..background import error_code
from ..transfers.cloud_jobs import DIRECT, FINISHED, LOCKED
from ..transfers.review import _CHECKABLE
from .worker import UNTIL_WOKEN


def _queue():
    return {"due": 0, "immediate": 0, "oldest_wait_seconds": None}


def _add(queue, now, due, count=1):
    if due > now:
        return
    queue["due"] += count
    # 0 是立即唤醒，-1 是中断后重新领取。两者都没有可信的入队时间。
    if due <= 0:
        queue["immediate"] += count
    else:
        queue["oldest_wait_seconds"] = max(queue["oldest_wait_seconds"] or 0, round(now - due, 3))


def _due(conn, now, sql):
    queue = _queue()
    count, timestamp, immediate = conn.execute(
        f"""SELECT count(*), min(due) FILTER (WHERE due>0), count(*) FILTER (WHERE due<=0)
            FROM ({sql}) WHERE due<=:now""", {"now": now, "until": UNTIL_WOKEN},
    ).fetchone()
    if timestamp is not None:
        _add(queue, now, timestamp, count - immediate)
    _add(queue, now, 0, immediate)
    return queue


def _downloads(conn, now, mode, result):
    # 同一种子关联多张片单时，应只计一次远端任务。未核对的关联仍需要清单。
    rows = conn.execute("""
        SELECT t.status,t.client=? AS direct,j.phase,j.due,j.verify_local,o.observed,o.sync_error,
               o.review_due,o.action IS NOT NULL AS command,min(r.fingerprint IS NOT NULL) AS reviewed
        FROM downloads.links l JOIN collections c ON c.id=l.collection
        JOIN downloads.transfers t ON t.id=l.transfer_id
        LEFT JOIN downloads.transfer_observations o ON o.transfer_id=t.id
        LEFT JOIN downloads.transfer_reviews r ON r.collection=c.id AND r.transfer_id=t.id
        LEFT JOIN downloads.cloud_jobs j ON j.transfer_id=t.id
        WHERE c.state='active' AND c.cancelled=0 AND t.status NOT IN ('retired','retiring')
        GROUP BY t.id""", (DIRECT,))
    waiting, qb = result["waiting"], result["qb"]
    tasks = 0
    for row in rows:
        phase, status = row["phase"], row["status"]
        result["transfers"][status if status in TRANSFER_STATES else "unknown"] += 1
        if (phase and phase not in (*FINISHED, "review") and status != "ready") or (
            row["direct"] and phase == status == "ready" and row["verify_local"]
        ):
            _add(result["cloud_worker"], now, row["due"])
        if phase in LOCKED:
            continue
        if mode == "live" and not row["direct"] and status != "rejected":
            tasks += 1
            if row["observed"]:
                qb["last_observed_at"] = max(qb["last_observed_at"] or 0, row["observed"])
            if row["sync_error"]:
                qb["errors"][error_code(row["sync_error"])] += 1
            if row["sync_error"] or not row["observed"] or status in ("queued", "submitting", "bound"):
                waiting["qb"] += 1
            if row["command"] or status == "queued":
                _add(result["download_commands"], now, 0)
        if status == "metadata" or phase == "review" or (status in _CHECKABLE and not row["reviewed"]):
            waiting["manifest"] += 1
        if mode == "demo" or row["direct"] or (
            status in _CHECKABLE and row["observed"] and not row["sync_error"]
        ):
            _add(result["download_review"], now, row["review_due"] or 0)
    if tasks:
        failed = sum(qb["errors"].values())
        if failed:
            qb["status"] = "unavailable" if failed == tasks else "degraded"
        else:
            qb["status"] = "ok" if qb["last_observed_at"] else "pending"
    result["download_events"] = _due(conn, now, "SELECT min(created,:now) AS due FROM downloads.transfer_events")
    # 每张片单最多展开一次报告。旧报告中的已移除任务或待清单任务不算等待落盘。
    waiting["files"] = conn.execute("""
        SELECT count(DISTINCT t.id)
        FROM collections c CROSS JOIN json_each(c.report,'$.transfers') f
        CROSS JOIN downloads.links l ON l.collection=c.id AND l.transfer_id=f.value->>'id'
        CROSS JOIN downloads.transfers t ON t.id=l.transfer_id AND t.status='ready'
        CROSS JOIN downloads.transfer_reviews r ON r.transfer_id=t.id AND r.collection=c.id
        WHERE c.cancelled=0 AND c.state='active' AND c.next_run<?
          AND EXISTS (SELECT 1 FROM downloads.links WHERE collection=c.id)
          AND f.value->>'status'='waiting_files' AND r.issue IS NULL""",
        (UNTIL_WOKEN,),
    ).fetchone()[0]


def _snapshot(conn, library):
    now = library.now()
    mode = library.default["mode"]
    result = {
        "worker": _due(conn, now, """SELECT next_run AS due FROM collections
            WHERE cancelled=0 AND state='active' AND lease_until<=:now AND lifecycle<>'archived'"""),
        "archive_review": _due(conn, now, """SELECT next_run AS due FROM collections
            WHERE cancelled=0 AND state='active' AND lease_until<=:now AND lifecycle='archived'"""),
        "archive_inspection": _due(conn, now, """SELECT inspect_at AS due FROM collections
            WHERE cancelled=0 AND state='active' AND lease_until<=:now
              AND lifecycle='archived' AND next_run=:until"""),
        "online_subtitles": _due(conn, now, """SELECT s.next_run AS due FROM online_subtitles s
            JOIN collections c ON s.collection_id=c.id WHERE c.media_revision=s.media_revision
            AND c.state='active' AND c.cancelled=0"""),
        "download_commands": _due(conn, now, """SELECT control_due AS due FROM collections
            WHERE state IN ('pausing','resuming','deleting')"""),
        "download_review": _queue(),
        "download_events": _queue(),
        "cloud_worker": _queue(),
        "source_cleanup": _queue(),
        "media_staging": _queue(),
        "qb": {"status": "idle", "errors": Counter(), "last_observed_at": None},
        "transfers": Counter(),
        "waiting": {"qb": 0, "manifest": 0, "files": 0, "publication": 0},
    }
    result["waiting"]["publication"] = result["worker"]["due"]
    transfers = db.transfer_path(library.folder, mode)
    if transfers.is_file():
        conn.execute("ATTACH DATABASE ? AS downloads", (transfers.as_uri() + "?mode=ro",))
        _downloads(conn, now, mode, result)
        # 状态没变时同步不写库，库里只有上次变化的时间。
        seen = library.downloads.sync.observed_at
        if seen and result["qb"]["last_observed_at"]:
            result["qb"]["last_observed_at"] = max(seen, result["qb"]["last_observed_at"])
    operations = db.operations_path(library.folder)
    if operations.is_file():
        conn.execute("ATTACH DATABASE ? AS media", (operations.as_uri() + "?mode=ro",))
        if conn.execute("PRAGMA media.user_version").fetchone()[0] >= 6:
            # 写好等入库的不算积压。
            result["media_staging"] = _due(conn, now, """SELECT due FROM media.staging_jobs j
                WHERE state<>'ready' AND EXISTS (
                    SELECT 1 FROM media.staging_wants WHERE job=j.id AND done=0)""")
        if mode == "live" and transfers.is_file():
            result["source_cleanup"] = _due(conn, now, """
                SELECT coalesce(r.result->>'due',r.updated,0) AS due FROM downloads.transfers t
                LEFT JOIN media.requests r ON r.collection='source-schedule' AND r.id=t.id
                WHERE t.status='retiring' OR (t.status='ready' AND r.state<>'manual')""")
    return result


def queues(library):
    # 不争用应用的连接池。库繁忙或超出查询预算时，保留线程诊断。
    deadline = time.monotonic() + 0.1
    try:
        with db.readonly_library(library.folder, timeout=0) as conn:
            if conn is not None:
                conn.set_progress_handler(lambda: time.monotonic() >= deadline, 5000)
                return _snapshot(conn, library)
    except (sqlite3.Error, OSError):
        pass
    return {"error_code": "DATABASE_ERROR"}
