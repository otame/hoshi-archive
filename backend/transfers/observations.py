"""批量保存下载器观测。这里不拉取清单、不发送下载指令、不接触媒体目录。"""

from . import cloud_jobs, controls, service
from .client import torrent_identity
from .store import db, dumps, load
from .torrents import TransferError


def _failed(conn, tid, code):
    conn.execute("""INSERT INTO transfer_observations(transfer_id,sync_error)
        SELECT id,? FROM transfers WHERE id=? AND status NOT IN ('retired','retiring')
        ON CONFLICT(transfer_id) DO UPDATE SET sync_error=excluded.sync_error,action=NULL""",
        (code, tid))


def sync_failed(root, ids, code):
    with db(root, "live") as conn:
        for tid in ids:
            _failed(conn, tid, code)


def _index(torrents):
    """哈希与标签分别索引。多行命中时仍采用 qB 列表中的第一条。"""
    by_hash, by_tag = {}, {}
    for pos, torrent in enumerate(torrents):
        if not isinstance(torrent, dict):
            continue
        for value in torrent_identity(torrent):
            by_hash.setdefault(value, (pos, torrent))
        for tag in str(torrent.get("tags", "")).split(","):
            if tag.strip():
                by_tag.setdefault(tag.strip(), (pos, torrent))
    return by_hash, by_tag


def _classify(row, index, now):
    hashes = load(row["hashes"])
    by_hash, by_tag = index
    matches = [by_hash[h] for h in hashes if h in by_hash]
    if row["tag"] in by_tag:
        matches.append(by_tag[row["tag"]])
    found = min(matches, key=lambda item: item[0])[1] if matches else None
    if not found:
        if row["status"] == "submitting" and row["submitted"] > now - service.SUBMIT_GRACE:
            return "submitting", row["message"], None
        return "uncertain", "尚未查到下载器记录；核对任务后可重新提交", None
    remote = service._read_remote(found)
    owned = bool(controls.owned_remote(row, [found]))
    if not torrent_identity(found).intersection(hashes) or service._foreign_task(row, found, owned):
        return "conflict", "下载器已有同标识任务，原始来源或私有性质需要核实", None
    return *service._classify_state(remote.state, remote.progress), remote


def remote_info(row, task):
    info = {k: task[k] for k in ("save_path", "content_path", "size") if k in task}
    info["owned"] = bool(controls.owned_remote(row, [task]))
    return info


def _observe(conn, row, status, message, remote, now, cfg, retained):
    tid = row["id"]
    changed = conn.execute("""UPDATE transfers SET status=?,message=?,
        progress=COALESCE(?,progress),remote_hash=COALESCE(?,remote_hash)
        WHERE id=? AND client=? AND status=? AND remote_hash IS ?
          AND NOT EXISTS (SELECT 1 FROM cloud_jobs WHERE transfer_id=?
                          AND phase IN ('installing','checking','restoring'))""",
        (status, message, remote and remote.progress, remote and remote.hash,
         tid, row["client"], row["status"], row["remote_hash"], tid))
    if not changed.rowcount:
        return
    info = {}
    if remote:
        info = remote_info(row, remote.task)
        completed, total = service._byte_counts(remote.task)
        if isinstance(total, int) and total > 0 and isinstance(completed, int):
            conn.execute("INSERT OR REPLACE INTO transfer_stats VALUES(?,?,?)",
                         (tid, max(0, min(total, completed)), total))
    info = dumps(info)
    # 进度和字节数不改变清单。下载器完成、迁移保存路径或文件选择变化时再复核。
    refresh = row["status"] != status or row["info"] != info or row["sync_error"]
    stop = remote and row["exclusive"] and row["collection"] not in retained and service._stops_when_complete(
        {"stop_completed": cfg.get("stop_completed", True)}, row, remote, True, status
    )
    if row["requested"] is not None and status in ("downloading", "ready"):
        # 启动响应丢失后，确认已运行才能核销旧凭据。保留新暂停请求的凭据。
        conn.execute("""DELETE FROM controlled_stops WHERE transfer_id=? AND EXISTS (
            SELECT 1 FROM transfer_observations WHERE transfer_id=? AND requested=?)""",
            (tid, tid, row["requested"]))
    conn.execute("""INSERT INTO transfer_observations(transfer_id,observed,info,action)
        VALUES(?,?,?,?) ON CONFLICT(transfer_id) DO UPDATE SET
        observed=excluded.observed, info=excluded.info,sync_error=NULL,
        review_due=CASE WHEN ? THEN 0 ELSE review_due END,
        requested=CASE WHEN ?='paused_remote' OR requested IS NOT ? THEN requested END,
        action=CASE WHEN excluded.action='stop_ready' THEN
                        CASE WHEN stop_due<=? THEN 'stop_ready' END
                    WHEN ? OR action='stop_ready' THEN NULL ELSE action END,
        stop_due=CASE WHEN excluded.action IS NULL THEN 0 ELSE stop_due END,
        stop_attempts=CASE WHEN excluded.action IS NULL THEN 0 ELSE stop_attempts END""",
        (tid, now, info, "stop_ready" if stop else None, refresh, status, row["requested"], now, refresh))
    if (row["info"] != info or (row["status"] == "ready" and status != "ready")
            or status in ("metadata", "blocked", "conflict", "uncertain")):
        conn.execute("DELETE FROM transfer_reviews WHERE transfer_id=?", (tid,))


def sync(worker):
    active = worker.active()
    with db(worker.root, "live") as conn:
        rows = conn.execute("""SELECT t.id,t.status,t.client,t.tag,t.hashes,t.submitted,
            t.scope,t.remote_hash,t.message,t.retention_mode,l.collection,o.info,o.sync_error,o.requested,
            NOT EXISTS (SELECT 1 FROM links other WHERE other.transfer_id=t.id
                        AND other.collection<>l.collection) AS exclusive
            FROM transfers t JOIN links l ON t.id=l.transfer_id
            LEFT JOIN transfer_observations o ON t.id=o.transfer_id
            LEFT JOIN cloud_jobs j ON t.id=j.transfer_id
            WHERE t.status NOT IN ('queued','retiring','retired','rejected')
              AND t.client<>? AND COALESCE(j.phase,'') NOT IN ('installing','checking','restoring')
            """, (cloud_jobs.DIRECT,)).fetchall()
    linked = {r["id"]: dict(r) for r in rows if r["collection"] in active}
    if not linked:
        return 60
    cfg = worker.library.config()
    try:
        client = service.client_key(cfg)
        changed = [tid for tid, r in linked.items() if r["client"] != client]
        if changed:
            worker.record_error("CLIENT_CHANGED")
            sync_failed(worker.root, changed, "CLIENT_CHANGED")
            for tid in changed:
                del linked[tid]
        if not linked:
            return 60
        torrents = _index(service.QBittorrent(cfg).torrents())
    except TransferError as exc:
        worker.record_error(exc.code)
        sync_failed(worker.root, linked, exc.code)
        return 5
    now = worker.library.now()
    if worker.stopped.is_set() or worker.library.config() != cfg:
        return 2
    active = worker.active()
    results = {}
    errors = {}
    for tid, row in linked.items():
        if row["collection"] not in active:
            continue
        try:
            results[tid] = _classify(row, torrents, now)
        except (ValueError, TypeError, AttributeError, KeyError):
            errors[tid] = "INVALID_RESPONSE"
    if errors:
        worker.record_error("INVALID_RESPONSE")
    # 星轨清理时自己移除的任务不是丢失的下载，不能引导用户重新提交。
    lost = {tid for tid, (status, *_) in results.items() if status == "uncertain"}
    if lost:
        from ..media.retirement import stopped

        for tid in lost & stopped(worker.root):
            results[tid] = "blocked", service.CLEANUP_STOPPED, None
    retained = {r["collection"] for r in worker.library.store.all("SELECT collection FROM retained_downloads")}
    # 一次提交后才通知核对，慢任务不能延迟同批其他任务的进度。
    with db(worker.root, "live") as conn:
        for tid, result in results.items():
            _observe(conn, linked[tid], *result, now, cfg, retained)
        for tid, code in errors.items():
            _failed(conn, tid, code)
        pending = conn.execute(
            "SELECT 1 FROM transfer_observations WHERE action IS NOT NULL LIMIT 1"
        ).fetchone()
    if pending:
        worker.owner.commands.wake_event.set()
    if any(status in ("submitting", "metadata", "paused_remote") for status, *_ in results.values()):
        return 2
    return 5
