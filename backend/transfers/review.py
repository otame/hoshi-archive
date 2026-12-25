"""按下载任务领取清单，按片单核对。网络和文件工作全部在写事务外。"""

from fastapi import HTTPException

from . import cloud_jobs, demo, season_pack, service
from .sources import digest
from .store import db, dumps, load, review_status
from .torrents import TransferError

_CHECKABLE = {"ready", "downloading", "paused_remote"}
# 已完成的任务核对通过后的复核间隔。结论不变就逐次加倍，最长半小时。
_READY_RECHECK, _READY_RECHECK_MAX = 60, 1800


def candidates(worker, recheck):
    active = worker.active()
    with db(worker.root, worker.mode) as conn:
        rows = conn.execute("""SELECT t.id,l.collection,t.status,t.client,j.phase,o.info,
                o.review_due,o.sync_error,o.version
            FROM transfers t JOIN links l ON l.transfer_id=t.id
            LEFT JOIN cloud_jobs j ON t.id=j.transfer_id
            LEFT JOIN transfer_observations o ON t.id=o.transfer_id
            WHERE t.status NOT IN ('retired','retiring')
            ORDER BY t.status='ready',o.version IS NOT NULL, o.review_due, t.rowid""").fetchall()
    now = worker.library.now()
    cfg = worker.library.config()
    scopes = {}
    pending = set()
    worker.next_due = float("inf")
    for row in rows:
        tid = row["id"]
        if tid in pending or row["collection"] not in active or row["phase"] in cloud_jobs.LOCKED:
            continue
        due = (row["review_due"] or 0) <= now
        if not due:
            worker.next_due = min(worker.next_due, row["review_due"])
        if worker.mode == "demo":
            needed = due
        elif row["client"] == cloud_jobs.DIRECT:
            needed = due or (load(row["info"] or "{}").get("phase") != row["phase"])
        else:
            needed = (due and not row["sync_error"] and row["info"]
                      and row["status"] in _CHECKABLE)
        if recheck and not needed and row["version"] and row["status"] in _CHECKABLE:
            with db(worker.root, worker.mode) as conn:
                links = service.linked_rows(conn, tid=tid, snapshot=True, compact=True)
            for link in links:
                cid = link["collection"]
                if cid not in active or link["sync_error"] or not link["fingerprint"]:
                    continue
                if cid not in scopes:
                    scopes[cid] = worker.library.collection(cid)
                if service.review_fingerprint(cfg, link, scopes[cid]) != link["fingerprint"]:
                    needed = True
                    break
        if needed:
            pending.add(tid)
            yield tid


def skipped_names(manifest):
    """这份清单里由星轨设为不下载的文件。用户自己在下载器里取消的不在其中。"""
    return {f["name"] for f in load(manifest or "[]") if f.get("skipped")}


def left_out(library, rows, names):
    """这个任务里可以不下载的视频：每张在用它的片单都定为不入库。有片单停着时无法判断，返回 None。"""
    if not rows or any(not library.runnable(r["collection"]) for r in rows):
        return None
    return set.intersection(*(
        season_pack.left_out(
            names, service._pack_scope(r, library.collection(r["collection"])), r["id"]
        ) for r in rows
    ))


def _manifest(files, *, ready, skipped=frozenset()):
    # 不保留下载器返回的其他字段、直链、云端 ID 或凭据。中途完成某个文件不触发入库。
    selected = []
    for i, item in enumerate(files):
        if not item.get("priority", 1):
            if item.get("name") in skipped:
                selected.append({
                    "name": item["name"], "size": int(item.get("size", 0)),
                    "index": int(item.get("index", i)), "priority": 0, "progress": 0, "skipped": 1,
                })
            continue
        if not isinstance(item.get("name"), str) or not item["name"]:
            raise TransferError("INVALID_RESPONSE", "文件清单缺少文件名")
        selected.append({
            "name": item["name"], "size": int(item.get("size", 0)),
            "index": int(item.get("index", i)), "priority": int(item.get("priority", 1)),
            "progress": int(ready and item.get("progress", 0) >= 1),
        })
    return selected


def _demo(worker, row, collection):
    info = {"save_path": str(worker.root / "downloads" / row["id"])}
    if not row["recipe"]:
        names = service.torrent_payload(bytes(row["raw"])).video_paths if row["raw"] else []
        return info, [{"name": name} for name in names], "demo_manual", "演示环境不向真实下载器提交手动种子"
    assets = demo.materialize(worker.root, row, collection)
    files = [{"name": a["relative"], "index": a["index"], "size": a["size"], "progress": 1}
             for a in assets]
    return info, files, "ready", "演示文件已准备"


def _direct(job):
    phase = job["phase"]
    info = {"phase": phase}
    if phase == "failed":
        return info, [], "blocked", job["message"]
    ready = phase == "ready"
    files = [{"name": f["name"], "size": f.get("size", 0), "progress": int(ready)}
             for f in load(job["manifest"])]
    return info, files, "ready" if ready else "downloading", job["message"]


def _reschedule(worker, tid, *, empty=None):
    with db(worker.root, worker.mode) as conn:
        if empty is not None:
            conn.execute("BEGIN IMMEDIATE")
            current = service.linked_rows(conn, tid=tid, snapshot=True, compact=True)
            if _identity(current) != empty:
                return
            # 已拿到空的选择清单，先撤回原可入库快照。网络超时则保留最后的观测。
            changed = conn.execute("""UPDATE transfer_observations
                SET manifest='[]',version=NULL,action=NULL
                WHERE transfer_id=? AND version IS NOT NULL""", (tid,))
            if changed.rowcount:
                conn.execute("DELETE FROM transfer_reviews WHERE transfer_id=?", (tid,))
                conn.execute("""INSERT INTO transfer_events(collection,transfer_id,kind,media)
                    SELECT collection,transfer_id,'input',1 FROM links WHERE transfer_id=?""", (tid,))
        conn.execute("""INSERT INTO transfer_observations(transfer_id,review_due,attempts)
            SELECT id,?,1 FROM transfers WHERE id=? AND status NOT IN ('retired','retiring')
            ON CONFLICT(transfer_id) DO UPDATE SET
                review_due=? + min(120, 2 << min(attempts,6)), attempts=attempts+1""",
            (worker.library.now()+2, tid, worker.library.now()))


def review(worker, tid):
    try:
        _review(worker, tid)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    except (OSError, KeyError, ValueError, AttributeError, TypeError) as exc:
        # 单个任务的临时坏响应不应挡住队尾。下次仍由该任务自己重试。
        _reschedule(worker, tid)
        if isinstance(exc, TransferError):
            return exc.code
        return "IO_ERROR" if isinstance(exc, OSError) else "INVALID_RESPONSE"


def _identity(rows):
    return {r["collection"]: tuple(r[k] for k in (
        "client", "remote_hash", "status", "info", "link_role", "link_target_keys",
        "link_episode_offset", "pack_selection", "pack_confirmed", "cloud_phase", "sync_error",
    )) for r in rows}


def _review(worker, tid):
    lib = worker.library
    cfg = lib.config()
    demo_mode = worker.mode == "demo"
    with db(worker.root, worker.mode) as conn:
        rows = service.linked_rows(conn, tid=tid, snapshot=True, compact=not demo_mode)
    scopes = {}
    scope_stamps = {}
    for r in rows:
        cid = r["collection"]
        if cid in scopes:
            continue
        col_row = lib.store.one(
            "SELECT * FROM collections WHERE id=? AND state='active' AND cancelled=0", (cid,)
        )
        if col_row is None:
            continue
        scopes[cid] = lib.from_row(col_row)
        scope_stamps[cid] = (col_row["media_revision"], col_row["updated"])
    if not scopes:
        return
    row = next(r for r in rows if r["collection"] in scopes)
    if row["status"] in ("retired", "retiring") or row["cloud_phase"] in cloud_jobs.LOCKED:
        return
    before = _identity(rows)
    direct = row["client"] == cloud_jobs.DIRECT
    if demo_mode:
        info, files, status, message = _demo(worker, row, scopes[row["collection"]])
    elif direct:
        job = cloud_jobs.job_for(worker.root, tid)
        if not job or job["phase"] != row["cloud_phase"]:
            return
        info, files, status, message = _direct(job)
    else:
        if (row["status"] not in _CHECKABLE or row["client"] != service.client_key(cfg)
                or row["sync_error"] or not row["remote_hash"]):
            return
        with worker.owner.login.watch(cfg):
            files = service.QBittorrent(cfg).files(row["remote_hash"])
        info = load(row["info"])
        status, message = row["status"], row["message"]
    files = _manifest(files, ready=status == "ready", skipped=skipped_names(row["manifest"]))
    if not files and not demo_mode and (not direct or info["phase"] in ("review", "ready")):
        _reschedule(worker, tid, empty=before)
        worker.notify()
        return
    manifest = dumps(files)
    version = digest(manifest)
    info_json = dumps(info)
    steady = version == row["version"]
    # 稳态快路径：清单、状态、远端信息与各片单指纹均无变化且无待处理告警时，跳过 check_manifest 与整份 JSON 重写。
    if (
        steady
        and not direct
        and not demo_mode
        and status != "paused_remote"
        and row["info"] == info_json
        and all(
            (cid := link["collection"]) in scopes
            and not link["review_issue"]
            and link["fingerprint"]
            == service.review_fingerprint(
                cfg, {**link, "status": status, "version": version}, scopes[cid]
            )
            for link in rows
        )
    ):
        with db(worker.root, worker.mode) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if worker.stopped.is_set() or lib.config() != cfg:
                return
            if before != _identity(service.linked_rows(conn, tid=tid, snapshot=True, compact=True)):
                return
            now = lib.now()
            interval = _recheck(worker, tid, status, files, True)
            conn.execute(
                "UPDATE transfer_observations SET review_due=?, attempts=0 WHERE transfer_id=?",
                (now + interval, tid),
            )
        return

    results = {}
    for link in rows:
        cid = link["collection"]
        if cid not in scopes or not (files or demo_mode):
            continue
        pack = service._pack_scope(link, scopes[cid])
        if demo_mode:
            issue, specials = None, False
        else:
            issue, specials = service.check_manifest(link, pack, files)
        link.update(status=status, version=version)
        fingerprint = service.review_fingerprint(cfg, link, scopes[cid])
        results[cid] = (fingerprint, issue, specials)
        steady = steady and not issue and fingerprint == link["fingerprint"]
    wrote_events = False
    set_action = False
    with db(worker.root, worker.mode) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 映射和设置先在片单库提交，再由 invalidate_reviews 写下载库。
        # 拿到写锁后复核，才能看见新输入或让它的立即复核请求排在本次提交之后。
        if worker.stopped.is_set() or lib.config() != cfg:
            return
        for link in rows:
            cid = link["collection"]
            if cid not in results:
                continue
            cur = lib.store.one(
                "SELECT state, cancelled, media_revision, updated FROM collections WHERE id=?",
                (cid,),
            )
            if not cur or cur["state"] != "active" or cur["cancelled"]:
                return
            if (cur["media_revision"], cur["updated"]) != scope_stamps[cid]:
                if results[cid][0] != service.review_fingerprint(cfg, link, lib.collection(cid)):
                    return
        now = lib.now()
        if before != _identity(service.linked_rows(conn, tid=tid, snapshot=True, compact=True)):
            return
        if direct and conn.execute(
            "SELECT manifest FROM cloud_jobs WHERE transfer_id=?", (tid,)
        ).fetchone()[0] != job["manifest"]:
            return
        if direct or demo_mode:
            progress = 1 if status == "ready" else 0
            if direct and status == "downloading":
                progress = job["done"] / max(1, job["total"])
            conn.execute("UPDATE transfers SET status=?,message=?,progress=? WHERE id=?",
                         (status, message, progress, tid))
            if demo_mode:
                total = sum(f["size"] for f in files)
                if total:
                    conn.execute("INSERT OR REPLACE INTO transfer_stats VALUES(?,?,?)",
                                 (tid, total, total))
        interval = _recheck(worker, tid, status, files, steady)
        conn.execute("""INSERT INTO transfer_observations(transfer_id,observed,info,manifest,version,review_due)
            VALUES(?,?,?,?,?,?) ON CONFLICT(transfer_id) DO UPDATE SET
            info=excluded.info,manifest=excluded.manifest,version=excluded.version,attempts=0,
            review_due=excluded.review_due,observed=COALESCE(excluded.observed,observed)""",
            (tid, now if direct or demo_mode else None, info_json, manifest, version, now+interval))
        wrote_events = _save_reviews(conn, tid, rows, results, now)
        if direct and info["phase"] == "review":
            _handoff(conn, tid, rows, results)
        elif not demo_mode and not direct and info.get("owned") and _choose_files(lib, rows, results, files, status):
            conn.execute("UPDATE transfer_observations SET action='files' WHERE transfer_id=?", (tid,))
            set_action = True
        elif not demo_mode and not direct and len(rows) == 1 and info.get("owned"):
            set_action = _suggest_action(conn, row, results[row["collection"]][1])
    if wrote_events or direct or demo_mode:
        worker.notify()
    if direct and worker.owner.cloud_worker:
        worker.owner.cloud_worker.wake_event.set()
    if not demo_mode and not direct and set_action:
        worker.owner.commands.wake_event.set()


def _choose_files(library, rows, results, files, status):
    """下载器里的文件选择和片单定下的不一致，要先改好再放行。"""
    if len(results) != len(rows) or any(issue for _, issue, _ in results.values()):
        return False
    drop, restore = file_changes(library, rows, files, status)
    return bool(drop or restore)


def file_changes(library, rows, files, status):
    """要设为不下载的和要收回来的文件。已经下完的不再取消，留给清源处理。"""
    skip = left_out(library, rows, service._selected_names(files))
    if skip is None:
        return [], []
    return (
        [f for f in files if f["name"] in skip and not f.get("skipped") and status != "ready"],
        [f for f in files if f.get("skipped") and f["name"] not in skip],
    )


def _recheck(worker, tid, status, files, steady):
    """下次核对前的秒数。保存位置、大小、状态或选集变化时会立即重新核对，不等这里到期。"""
    if status == "ready" and all(f["progress"] or f.get("skipped") for f in files):
        last = worker.quiet.get(tid) if steady else None
        delay = min(_READY_RECHECK_MAX, 2 * last) if last else _READY_RECHECK
        worker.quiet[tid] = delay
        return delay
    if status == "downloading" and steady:
        last = worker.quiet.get(tid)
        delay = min(300, 2 * last) if last and last >= 30 else 30
        worker.quiet[tid] = delay
        return delay
    worker.quiet.pop(tid, None)
    return 2 if status == "ready" else 30


def _save_reviews(conn, tid, rows, results, now):
    wrote = False
    for link in rows:
        cid = link["collection"]
        if cid not in results:
            continue
        fingerprint, issue, specials = results[cid]
        encoded = dumps(issue) if issue else None
        if fingerprint == link["fingerprint"] and encoded == link["review_issue"]:
            continue
        conn.execute("INSERT OR REPLACE INTO transfer_reviews VALUES(?,?,?,?,?)",
                     (cid, tid, fingerprint, encoded, int(specials)))
        if not link["fingerprint"]:
            conn.execute("""INSERT INTO transfer_events(collection,transfer_id,kind,created)
                          VALUES(?,?,'manifest',?)""", (cid, tid, now))
        state = review_status(issue) if issue else "verified"
        conn.execute("""INSERT INTO transfer_events(collection,transfer_id,kind,status,media,created)
                        VALUES(?,?,'review',?,1,?)""", (cid, tid, state, now))
        wrote = True
    return wrote


def _handoff(conn, tid, rows, results):
    if any(not issue for _, issue, _ in results.values()):
        conn.execute("""UPDATE cloud_jobs SET phase='sync',message='清单已核对，等待回传',due=0
                        WHERE transfer_id=? AND phase='review'""", (tid,))
    elif len(rows) == 1 and rows[0]["link_role"] == "episode":
        issue = results[rows[0]["collection"]][1]
        conn.execute("UPDATE cloud_jobs SET phase='failed',message=? WHERE transfer_id=?",
                     (issue["message"], tid))
        conn.execute("UPDATE transfers SET status='blocked',message=? WHERE id=?",
                     (issue["message"], tid))


def _suggest_action(conn, row, issue):
    tid, status = row["id"], row["status"]
    if issue and status == "downloading":
        conn.execute("UPDATE transfer_observations SET action='stop' WHERE transfer_id=?", (tid,))
        return True
    elif not issue and status == "paused_remote":
        cur = conn.execute("""UPDATE transfer_observations SET action='start' WHERE transfer_id=?
            AND (EXISTS (SELECT 1 FROM season_metadata_holds WHERE transfer_id=?)
              OR EXISTS (SELECT 1 FROM controlled_stops WHERE transfer_id=?))""", (tid, tid, tid))
        return bool(cur.rowcount)
    # 零进度的「下载中」可能来自取得元数据前的列表。等核对后的下一次同步确认。
    elif not issue and (status == "ready" or (status == "downloading" and row["progress"] > 0)):
        conn.execute("DELETE FROM season_metadata_holds WHERE transfer_id=?", (tid,))
    return False
