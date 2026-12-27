"""User-requested controls for linked downloads and qBittorrent byte counters."""

from collections import Counter
from time import sleep

from ..settings_ui import settings_path
from .client import (
    QBittorrent,
    awaiting_metadata,
    fetch_torrents,
    lookup,
    pure_path,
    torrent_identity,
)
from .commands import command, protect_links
from .store import boostable, db, load, review_status
from .torrents import TransferError


def record_size(root, mode, ident, completed, total):
    if not isinstance(total, int) or total <= 0 or not isinstance(completed, int):
        return
    with db(root, mode) as con:
        con.execute(
            "INSERT OR REPLACE INTO transfer_stats VALUES(?,?,?)",
            (ident, max(0, min(total, completed)), total),
        )


class Activity:
    """一张片单的下载各自管哪些集，给逐集状态用。"""

    def __init__(self):
        self.season = False  # 还有没下完的整季或合集下载，每一集都可能由它带来。
        self.keys = set()  # 没下完的单集下载指定的集。
        self.downloading = set()  # 其中下载器正在下的。
        self.requested = set()  # 片单只下单集时，这些下载指定过的全部集。
        self.packs = False

    def add(self, row):
        keys = load(row["target_keys"]) if row["link_role"] == "episode" else []
        self.requested.update(keys)
        self.packs = self.packs or row["link_role"] != "episode"
        # 源文件清理以后任务只剩记录，不算还在下载。
        if row["status"] in ("retired", "retiring") or (
            row["total"] and row["completed"] >= row["total"]
        ):
            return
        if row["link_role"] == "episode":
            self.keys.update(keys)
            if row["status"] == "downloading":
                self.downloading.update(keys)
        else:
            self.season = True


def summaries(root, mode, cid=None, *, activity: dict[str, Activity] | None = None):
    """按片单汇总进度。需要逐集进度时，从同一份下载快照填入每张片单的 Activity。"""
    with db(root, mode) as con:
        query = """SELECT l.collection, l.role AS link_role, t.status, t.scope, t.source, t.tier,
                   CASE WHEN json_valid(l.target_keys) THEN l.target_keys ELSE '[]' END AS target_keys,
                   t.hashes, s.completed, s.total, j.kind AS cloud_kind, j.phase AS cloud_phase,
                   j.message AS cloud_message, j.cloud_progress, j.done AS cloud_done,
                   j.total AS cloud_total, j.failure AS cloud_failure, r.issue AS review_issue,
                   h.transfer_id IS NOT NULL AS held
                   FROM links l JOIN transfers t ON t.id=l.transfer_id
                   LEFT JOIN transfer_reviews r ON r.collection=l.collection AND r.transfer_id=t.id
                   LEFT JOIN transfer_stats s ON s.transfer_id=t.id
                   LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
                   LEFT JOIN season_metadata_holds h ON h.transfer_id=t.id
                   WHERE l.role IN ('pack', 'episode')"""
        rows = con.execute(
            query + (" AND l.collection=?" if cid else ""), (cid,) if cid else ()
        ).fetchall()
    groups = {}
    for row in rows:
        if row["review_issue"] and row["status"] not in ("retired", "retiring"):
            row = {**row, "status": review_status(load(row["review_issue"]))}
        groups.setdefault(row["collection"], []).append(row)
        # 核对未通过的任务这里已换成核对状态，不会计入下载中。
        if activity is not None:
            activity.setdefault(row["collection"], Activity()).add(row)
    found = {}
    for key, items in groups.items():
        found[key] = {
            **summary(items),
            "accelerable": sum(1 for row in items if boostable(row)),
        }
        cloud = cloud_summary(items)
        if cloud:
            found[key]["cloud"] = cloud
    return found


# The order a 115 job goes through. A collection shows its least advanced job.
CLOUD_STAGES = ("queued", "cloud", "review", "sync", "installing", "checking", "restoring")


def cloud_summary(rows):
    """The 115 job of a collection that is still running, else the one that failed."""
    live = [
        row
        for row in rows
        if row["cloud_phase"] in (*CLOUD_STAGES, "failed")
        and row["status"] not in {"retired", "retiring", "ready"}
    ]
    if not live:
        return None
    row = min(
        live,
        key=lambda r: CLOUD_STAGES.index(r["cloud_phase"])
        if r["cloud_phase"] in CLOUD_STAGES
        else len(CLOUD_STAGES),
    )
    active = [r for r in live if r["cloud_phase"] != "failed"] or live
    failure = load(row["cloud_failure"]) if row["cloud_failure"] else None
    return {
        **({"failure": failure} if failure and row["cloud_phase"] in ("failed", "restoring") else {}),
        "kind": row["cloud_kind"],
        "phase": row["cloud_phase"],
        "message": row["cloud_message"],
        "progress": sum(r["cloud_progress"] for r in active) / len(active),
        "done": sum(r["cloud_done"] for r in active),
        "total": sum(r["cloud_total"] for r in active),
        "count": len(live),
    }


def summary(rows):
    effective = [row for row in rows if row["status"] != "retired"] or rows
    known = [row for row in effective if row["total"]]
    completed = sum(row["completed"] for row in known)
    total = sum(row["total"] for row in known)
    return {
        "count": len(effective),
        "known": len(known),
        # Downloads that have every byte and still hold their files: these can be cleaned.
        "finished": sum(
            1
            for row in effective
            if row["status"] not in {"retired", "retiring"}
            and row["total"]
            and row["completed"] >= row["total"]
        ),
        "completed_bytes": completed,
        "total_bytes": total,
        "fraction": completed / total if total and len(known) == len(effective) else None,
        "statuses": sorted({row["status"] for row in effective}),
    }


def owned_remote(row, torrents):
    hashes = set(load(row["hashes"]))
    return next(
        (
            t
            for t in torrents
            if row["tag"] in [s.strip() for s in (t.get("tags") or "").split(",")]
            and hashes.intersection(torrent_identity(t))
        ),
        None,
    )


def _awaiting_qb(row, now):
    from .service import SUBMIT_GRACE

    # qB 接收后可能还没列出任务，这时删掉关联会让随后的下载无人管理。
    return row["status"] == "submitting" and row["submitted"] > now - SUBMIT_GRACE


def request_start(library, row, qb, remote_hash):
    """qB 列表可能滞后，响应也可能丢失。暂停需要知道是否已有启动请求在途。"""
    now = library.now()
    with db(library.folder, library.default["mode"]) as con:
        con.execute(
            """INSERT INTO transfer_observations(transfer_id,requested) VALUES(?,?)
               ON CONFLICT(transfer_id) DO UPDATE SET requested=excluded.requested""",
            (row["id"], now),
        )
    qb.control("start", remote_hash)
    return now


def resume_managed(library, row, qb, remote):
    root, mode = library.folder, library.default["mode"]
    with db(root, mode) as con:
        stopped = con.execute(
            """SELECT h.transfer_id AS held
               FROM controlled_stops s
               LEFT JOIN season_metadata_holds h ON h.transfer_id=s.transfer_id
               WHERE s.transfer_id=?""",
            (row["id"],),
        ).fetchone()
    if stopped and owned_remote(row, [remote]):
        if stopped["held"]:
            # 旧版可能已向 qB 发送 stop，原 MetadataReceived 条件随之失效。
            # 禁止直接 start 或自动重投。已有清单交给核对线程。
            if (row["magnet"] and _paused(remote) and not float(remote.get("progress", 0))
                    and not qb.files(remote["hash"])):
                return "个磁力在元数据到达前已停止，请核对后移除并重新提交"
            return
        if float(remote.get("progress", 0)) < 1:
            request_start(library, row, qb, remote["hash"])
        with db(root, mode) as con:
            con.execute(
                "DELETE FROM controlled_stops WHERE transfer_id=?", (row["id"],)
            )


def _paused(remote):
    return str(remote.get("state", "")).startswith(("stopped", "paused"))


def _check_intent(library, cid, state, version):
    if not library.store.one(
        "SELECT 1 FROM collections WHERE id=? AND state=? AND control_version=?",
        (cid, state, version),
    ):
        raise TransferError("SUPERSEDED", "片单已有新的控制操作", 409)


def _active_owner(library, others):
    if not others:
        return False
    states = {
        r["id"]: ("paused" if r["cancelled"] else r["state"])
        for r in library.store.all("SELECT id,state,cancelled FROM collections")
    }
    return any(states.get(owner, "active") in {"active", "resuming"} for owner in others)


def apply(library, cid, state, version):
    """调用者持有本批任务的指令锁，等待下载器期间可以登记新意图。"""
    from . import cloud_jobs
    from .service import client_key, list_transfers

    config = library.config()
    root, mode = library.folder, config["mode"]
    qb, torrents = None, []
    notes = Counter()
    # 尚待下载器确认的任务保留关联，先把本片单其余下载处理完。
    pending = None
    for row in list_transfers(root, config, cid):
        _check_intent(library, cid, state, version)
        ident = row["id"]
        with db(root, mode) as con:
            others = [
                r[0]
                for r in con.execute(
                    "SELECT collection FROM links WHERE transfer_id=? AND collection<>?",
                    (ident, cid),
                )
            ]
        active_other = _active_owner(library, others)
        remove_remote = state == "deleting" and not others
        needs_remote = (
            (state == "resuming" or not active_other)
            and mode == "live"
            and row["client"] != cloud_jobs.DIRECT
            and row["status"] not in {"queued", "rejected", "retiring", "retired"}
        )
        if row.get("cloud_phase") in cloud_jobs.LOCKED:
            raise TransferError("CLOUD_BUSY", "正在交接文件或等待 qB 校验，请稍后重试", 409)
        if active_other and state in {"pausing", "deleting"}:
            notes["个共享种子由其他片单继续使用"] += 1
        if row["status"] == "retiring" and state == "deleting":
            raise TransferError(
                "CLEANUP_PENDING", "片库正在清理下载源文件，请稍后删除片单", 409
            )
        if needs_remote and row["client"] != client_key(config):
            if state == "deleting":
                notes["个原下载器任务因连接已变更仅移除本地记录"] += 1
                needs_remote = False
            else:
                raise TransferError(
                    "CLIENT_CHANGED",
                    f"请在{settings_path('qb_url')}恢复这张片单原来的下载器连接后重试",
                    409, field="qb_url",
                )
        if needs_remote:
            if qb is None:
                qb = QBittorrent(config)
                torrents = qb.torrents()
            _check_intent(library, cid, state, version)
            if row["client"] != client_key(library.config()):
                raise TransferError("CLIENT_CHANGED", "下载器连接已变更，请重新核对", 409)
            remote = owned_remote(row, torrents)
            if state != "resuming" and _active_owner(library, others):
                notes["个共享种子由其他片单继续使用"] += 1
            elif remote and remove_remote:
                qb.control("delete", remote["hash"])
                for delay in (0, 0.1, 0.2, 0.4, 0.6):
                    if delay:
                        sleep(delay)
                    remaining = fetch_torrents(qb, [remote["hash"]])
                    if not owned_remote(row, remaining):
                        torrents = [t for t in torrents if t.get("hash") != remote["hash"]]
                        break
                else:
                    pending = TransferError(
                        "DELETE_PENDING", "下载器正在移除种子，片库将自动复核", 409
                    )
                    continue
                notes["个 qB 任务已移除"] += 1
            elif remote and state == "resuming":
                if note := resume_managed(library, row, qb, remote):
                    notes[note] += 1
            elif remote and (row["requested"] is not None or not _paused(remote)):
                # Record intent before the request so a lost response can be retried.
                with db(root, mode) as con:
                    # qB 收到 stop 会清除 MetadataReceived。保留它，只暂停片单放行，
                    # 让 qB 在元数据到达时自行停止，恢复后仍须核对清单。
                    if (state == "pausing" and row["requested"] is None and row["magnet"]
                            and remote.get("state") in ("metaDL", "forcedMetaDL")
                            and con.execute("SELECT 1 FROM season_metadata_holds WHERE transfer_id=?",
                                            (ident,)).fetchone()):
                        notes["个磁力继续获取元数据，拿到清单后自动暂停，恢复片单前不会放行"] += 1
                        continue
                    con.execute(
                        "INSERT OR IGNORE INTO controlled_stops VALUES(?)", (ident,)
                    )
                qb.control("stop", remote["hash"])
                with db(root, mode) as con:
                    con.execute(
                        "UPDATE transfer_observations SET requested=NULL WHERE transfer_id=?",
                        (ident,),
                    )
                    _show_paused(con, ident)
                notes["个种子已在下载器暂停"] += 1
            elif remote and state == "pausing":
                with db(root, mode) as con:
                    _show_paused(con, ident)
                notes["个种子原已在下载器暂停"] += 1
            elif not remote:
                if state != "resuming" and _awaiting_qb(row, library.now()):
                    pending = TransferError(
                        "SUBMIT_PENDING", "等待 qB 列出刚提交的任务，片库会自动重试", 409
                    )
                    continue
                if lookup(torrents, load(row["hashes"]), row["tag"]):
                    notes["个外部任务仍由下载器管理，仅更改本单"] += 1
                else:
                    notes["个任务在下载器中已不存在"] += 1
        if remove_remote and mode == "live" and row.get("cloud_phase"):
            _check_intent(library, cid, state, version)
            try:
                note = cloud_jobs.cancel_download(root, ident)
            except TransferError as exc:
                if exc.code not in {"SUBMIT_PENDING", "DELETE_PENDING"}:
                    raise
                pending = exc
                continue
            if note:
                notes[note] += 1
        if state == "deleting":
            with db(root, mode) as con:
                _forget(con, cid, ident, shared=bool(others))
    if pending:
        raise pending
    return "。".join(f"{count} {message}" for message, count in notes.items())


def _show_paused(con, ident):
    """暂停的片单不再同步下载器，这里不改的话会一直停在「正在下载」。"""
    con.execute(
        """UPDATE transfers SET status='paused_remote',message='已在下载器暂停'
           WHERE id=? AND status='downloading'""",
        (ident,),
    )


def mark_paused(folder, paused):
    """旧版本暂停的片单，下载记录还停在「正在下载」。启动时改过来；还有别的片单在用的不动。"""
    from ..db import transfer_path

    if not paused or not transfer_path(folder, "live").is_file():
        return
    paused = set(paused)
    with db(folder, "live") as con:
        users = {}
        for ident, cid in con.execute("""SELECT t.id,l.collection FROM transfers t
                JOIN links l ON l.transfer_id=t.id WHERE t.status='downloading'"""):
            users.setdefault(ident, set()).add(cid)
        for ident, owners in users.items():
            if owners <= paused:
                _show_paused(con, ident)


def _forget(con, cid, ident, *, shared):
    """把下载从片单 cid 上摘下来；没有别的片单在用时，连这条下载记录一起删掉。"""
    for table in ("links", "intents", "season_pack_links"):
        con.execute(
            f"DELETE FROM {table} WHERE collection=? AND transfer_id=?", (cid, ident)
        )
    if shared:
        return
    for table in (
        "identities",
        "transfer_stats",
        "controlled_stops",
        "season_metadata_holds",
        "cloud_jobs",
    ):
        con.execute(f"DELETE FROM {table} WHERE transfer_id=?", (ident,))
    con.execute("DELETE FROM transfers WHERE id=?", (ident,))


def _check_removal_scope(config, remote, torrents):
    """标签证明任务是星轨的。删除文件还要确认内容范围不与其他任务重叠。"""
    from ..media.core import MediaError
    from ..media.retirement import _check_scope

    try:
        _check_scope(config, pure_path(str(remote.get("content_path") or "")), remote["hash"], torrents)
    except (MediaError, TransferError) as exc:
        raise TransferError(exc.code, exc.message, 409, field=getattr(exc, "field", None)) from exc
    except OSError as exc:
        raise TransferError("CLEANUP_PROTECTED", "无法核对下载文件路径，已保留任务", 409) from exc


def _removal(row, config, published, shared, snapshot, now):
    """单条和批量共用保护条件。仅返回确属本片单的 qB 哈希。"""
    from .cloud_jobs import DIRECT, LOCKED
    from .service import client_key

    if row is None:
        raise TransferError("NOT_FOUND", "这张片单里没有这个下载", 404)
    if row.get("cloud_phase") in LOCKED:
        raise TransferError("CLOUD_BUSY", "正在交接文件或等待 qB 校验，请稍后重试", 409)
    if row["status"] == "retiring":
        raise TransferError("CLEANUP_PENDING", "片库正在清理这个下载的源文件，请稍后重试", 409)
    if row["status"] == "retired" or row["id"] in published:
        raise TransferError(
            "PUBLISHED", "这个下载已经有文件入库，入库后的源文件会按做种设置清理", 409
        )
    if shared:
        note = "其他片单还在用这个下载，只从这张片单移除，qB 里的任务和文件没有动"
    elif row["client"] == DIRECT:
        note = "这个下载没有经过 qB，已下载的文件留在原处"
    elif config["mode"] != "live" or row["status"] in {"queued", "rejected"}:
        note = "这个下载还没有交给 qB"
    elif row["client"] != client_key(config):
        note = "下载器连接已经换过，原来 qB 里的任务和文件没有删除"
    else:
        torrents = snapshot()
        remote = owned_remote(row, torrents)
        if remote:
            if awaiting_metadata(remote):
                return remote["hash"], "已移除 qB 里的磁力任务，未删除文件"
            return remote["hash"], "已删除 qB 里的任务和下载的文件"
        elif _awaiting_qb(row, now):
            raise TransferError("SUBMIT_PENDING", "下载刚交给 qB，稍等一会儿再移除", 409)
        elif lookup(torrents, load(row["hashes"]), row["tag"]):
            note = "qB 里的同一个种子不是星轨添加的，没有删除"
        else:
            note = "qB 里已经没有这个任务"
    return None, note


def task_ids(tids):
    if not isinstance(tids, list) or not tids or not all(isinstance(t, str) and t for t in tids):
        raise TransferError("INVALID_INPUT", "请先选择下载任务", 422)
    return list(dict.fromkeys(tids))


def _remove(library, cid, tids, *, single=False):
    """先核实归属和保护条件，再删除，确认后才摘掉记录。"""
    from .commands import publication_slot

    with command(library, *tids), protect_links(library, *tids):
        with publication_slot(library, cid) as available:
            if not available:
                raise TransferError("PUBLICATION_BUSY", "正在整理这张片单，请稍后再移除下载", 409)
            return _remove_locked(library, cid, tids, single)


def _finish_removals(con, tids):
    """已摘关联的任务没有后续动作。结果未知的任务需重新观测和核对后才可入库。"""
    for tid in tids:
        con.execute("DELETE FROM pending_removals WHERE transfer_id=?", (tid,))
        con.execute("DELETE FROM transfer_reviews WHERE transfer_id=?", (tid,))
        con.execute("""UPDATE transfer_observations
                       SET action=NULL,review_due=0,sync_error='REMOVAL_PENDING'
                       WHERE transfer_id=?""", (tid,))
        con.execute("""INSERT INTO transfer_events(collection,transfer_id,kind,media)
                       SELECT collection,transfer_id,'input',1 FROM links WHERE transfer_id=?""",
                    (tid,))


def recover_removals(folder):
    """启动时先撤销可能已经被 qB 删除的快照，绝不自动重发删除。"""
    from ..db import transfer_path

    if not transfer_path(folder, "live").is_file():
        return
    with db(folder, "live") as con:
        _finish_removals(con, [r[0] for r in con.execute("SELECT transfer_id FROM pending_removals")])


def _remove_locked(library, cid, tids, single):
    from ..media.ledger import active_versions
    from . import cloud_jobs
    from .service import list_transfers

    config = library.config()
    root, mode = library.folder, config["mode"]
    rows = {r["id"]: r for r in list_transfers(root, config, cid)}
    published = {v.get("transfer_id") for v in active_versions(root, cid).values()}
    with db(root, mode) as con:
        shared = {r[0] for r in con.execute(
            """SELECT a.transfer_id FROM links a JOIN links b ON a.transfer_id=b.transfer_id
               WHERE a.collection=? AND b.collection<>?""", (cid, cid)
        )}
    qb = torrents = error = None

    def snapshot():
        nonlocal qb, torrents, error
        if error:
            raise error
        if torrents is None:
            try:
                qb = QBittorrent(config)
                torrents = qb.torrents()
            except TransferError as exc:
                error = exc
                raise
        return torrents

    notes, remote, skipped = {}, {}, []

    def skip(tid, exc):
        if single:
            raise exc
        skipped.append({"id": tid, "code": exc.code, "reason": exc.message})
        notes.pop(tid, None)

    for tid in tids:
        try:
            h, notes[tid] = _removal(
                rows.get(tid), config, published, tid in shared, snapshot, library.now()
            )
            if h:
                remote[tid] = h
        except TransferError as exc:
            skip(tid, exc)

    def recheck(tasks):
        """慢操作之后重新核对。qB 可变更同一哈希的标签、位置、元数据和文件归属。"""
        if not tasks:
            return
        current = {r["id"]: r for r in list_transfers(root, config, cid)}
        published = {v.get("transfer_id") for v in active_versions(root, cid).values()}
        fresh = library.config()
        deleting = library.store.one(
            "SELECT 1 FROM collections WHERE id=? AND state IN ('deleting','deleted')", (cid,)
        )
        for tid in tasks:
            try:
                if deleting:
                    raise TransferError("CONTROL_PENDING", "片单正在删除，保留下载文件", 409)
                h, _ = _removal(current.get(tid), fresh, published, False, snapshot, library.now())
                if h != remote[tid]:
                    raise TransferError("CLIENT_CHANGED", "下载任务已变更，请重新核对", 409)
                task = owned_remote(current[tid], torrents)
                content = task.get("content_path"), task.get("save_path"), awaiting_metadata(task)
                if content != locations.setdefault(tid, content):
                    raise TransferError("CLIENT_CHANGED", "下载位置已变更，请重新核对", 409)
                if not awaiting_metadata(task):
                    _check_removal_scope(fresh, task, torrents)
            except TransferError as exc:
                skip(tid, exc)

    locations = {}
    recheck(remote)
    cloud = [
        tid for tid in notes
        if mode == "live" and tid not in shared and rows[tid].get("cloud_phase")
    ]
    for tid in cloud:
        try:
            if cloud_jobs.cancel_download(root, tid, strict=True):
                notes[tid] = "已取消 115 云下载任务，云端文件保留。" + notes[tid]
        except TransferError as exc:
            if exc.code == "DELETE_PENDING":
                exc = TransferError(exc.code, "OpenList 正在取消云下载，请稍后再移除", 409)
            skip(tid, exc)
    if cloud and remote:
        torrents = None
        recheck(remote.keys() & notes.keys())

    selected = remote.keys() & notes.keys()
    if selected:
        metadata = {tid for tid in selected if locations[tid][2]}
        with db(root, mode) as con:
            con.executemany("INSERT OR IGNORE INTO pending_removals VALUES(?)",
                            [(tid,) for tid in selected])
        try:
            if single or metadata:
                pending_ids = selected if single else metadata
                for tid in pending_ids:
                    qb.control("delete", remote[tid], delete_files=tid not in metadata)
                for delay in (0, 0.1, 0.2, 0.4, 0.6):
                    if delay:
                        sleep(delay)
                    torrents = qb.torrents()
                    pending_ids = {tid for tid in pending_ids if owned_remote(rows[tid], torrents)}
                    if not pending_ids:
                        break
                for tid in pending_ids:
                    skip(tid, TransferError("DELETE_PENDING", "qB 正在删除这个任务，请稍后再试", 409))
            if not single and selected - metadata:
                if metadata:
                    recheck(selected - metadata)
                deleting = [tid for tid in remote if tid in notes and tid not in metadata]
                if deleting:
                    pending = qb.delete_many([remote[tid] for tid in deleting])
                    for tid in deleting:
                        if remote[tid] in pending:
                            skip(tid, TransferError("DELETE_PENDING", "qB 正在删除这个任务，请稍后再试", 409))
        except Exception as exc:
            if single or not isinstance(exc, TransferError):
                with db(root, mode) as con:
                    _finish_removals(con, selected)
                raise
            for tid in selected:
                if tid in notes:
                    skip(tid, exc)
    with db(root, mode) as con:
        for tid in notes:
            _forget(con, cid, tid, shared=tid in shared)
        _finish_removals(con, selected)
    if single:
        return rows[tids[0]]["title"] or "", notes[tids[0]]
    summary = [f"已移除 {len(notes)} 个下载，跳过 {len(skipped)} 个"]
    summary.extend(f"{note}（{n} 个）" for note, n in Counter(notes.values()).items())
    summary.extend(f"{reason}（{n} 个）" for reason, n in Counter(s["reason"] for s in skipped).items())
    message = "。".join(summary)
    library.wake(cid, audit=("transfers_removed", message))
    return {"removed": list(notes), "skipped": skipped, "message": message}


def removal_preview(library, cid, tid):
    """移除下载前列明云端（115 / OpenList）和本地各自会保留、移除哪些文件。只读，不改动任何文件。"""
    from pathlib import Path

    from ..media.ledger import active_versions
    from .cloud_jobs import DIRECT, LOCKED, cancellation_target, direct_files, job_for
    from .service import client_key, list_transfers

    config = library.config()
    root, mode = library.folder, config["mode"]
    rows = {r["id"]: r for r in list_transfers(root, config, cid)}
    row = rows.get(tid)
    if row is None:
        raise TransferError("NOT_FOUND", "这张片单里没有这个下载", 404)
    published_versions = active_versions(root, cid)
    published_tids = {v.get("transfer_id") for v in published_versions.values()}
    library_files = sorted(
        {str(v["dest"]) for v in published_versions.values() if v.get("dest")}
    )
    with db(root, mode) as con:
        shared = bool(
            con.execute(
                "SELECT 1 FROM links WHERE transfer_id=? AND collection<>? LIMIT 1",
                (tid, cid),
            ).fetchone()
        )
    job = job_for(root, tid) if mode == "live" else None
    blocked_reason = ""
    if row.get("cloud_phase") in LOCKED:
        blocked_reason = "正在交接文件或等待 qB 校验，暂时不能移除"
    elif row["status"] == "retiring":
        blocked_reason = "片库正在清理这个下载的源文件，暂时不能移除"
    elif row["status"] == "retired" or tid in published_tids:
        blocked_reason = "这个下载已经有文件入库，入库后的源文件会按做种设置清理"

    cloud_kept: list[str] = []
    cloud_removed: list[str] = []
    local_kept: list[str] = []
    local_removed: list[str] = []

    if library_files:
        local_kept.append(f"媒体库已登记成品（{len(library_files)} 个文件，保持原样）")

    is_direct = row["client"] == DIRECT
    cloud_phase = (job or {}).get("phase") or row.get("cloud_phase")
    if job or is_direct or cloud_phase:
        remote_dir = (job or {}).get("folder") or (job or {}).get("root") or ""
        cloud_files = load((job or {}).get("manifest")) if job and job.get("manifest") else []
        cloud_names = [
            str(f.get("target") or f.get("name") or "")
            for f in cloud_files
            if isinstance(f, dict) and (f.get("target") or f.get("name"))
        ]
        if cloud_names:
            cloud_kept.extend(
                f"115 云端保留：{remote_dir + '/' if remote_dir else ''}{name}"
                for name in cloud_names[:20]
            )
            if len(cloud_names) > 20:
                cloud_kept.append(f"115 云端其余 {len(cloud_names) - 20} 个文件保留")
        else:
            cloud_kept.append(
                f"115 云端离线目录与文件保留（{remote_dir or '默认离线目录'}）"
            )
        if not shared and not blocked_reason:
            try:
                if cancellation_target(root, job):
                    cloud_removed.append("115 进行中的云下载任务将被取消（已完成的云端文件保留）")
            except TransferError as exc:
                blocked_reason = exc.message

    if is_direct:
        found_local = []
        if job:
            try:
                directory, files = direct_files(job, config)
                found_local = [directory / f["name"] for f in files]
            except (TransferError, OSError):
                found_local = []
        if found_local:
            local_kept.extend(f"本地已回传文件留在原处：{Path(p).name}" for p in found_local[:20])
            if len(found_local) > 20:
                local_kept.append(f"本地其余 {len(found_local) - 20} 个已回传文件留在原处")
        else:
            local_kept.append("本地直下文件留在原处（不会自动删除已下载的本地文件）")
        summary = ("取消 115 云下载任务并移除星轨记录" if cloud_removed else "仅移除本片单的 115 直下记录")
        summary += "，115 云端文件与本地已下载文件都会保留在原处"
    elif shared:
        local_kept.append("qB 里的共享种子和本地下载文件由其他片单继续使用，保持不变")
        summary = "此下载由其他片单共用：只从当前片单移除，本地下载文件和媒体库成品均保留"
    elif mode != "live" or row["status"] in {"queued", "rejected"}:
        local_kept.append("尚未交给 qB，本地无下载器文件需要删除")
        summary = "此下载尚未交给 qB，仅移除片单内的任务记录，媒体库已有文件保留"
    elif row["client"] != client_key(config):
        local_kept.append("原 qB 连接已变更，原下载器中的任务与本地文件均保留不删")
        summary = "原 qB 连接已变更：仅移除星轨记录，原有 qB 任务与本地文件均保留"
    else:
        summary = "仅移除星轨记录，保留本地文件"
        if not blocked_reason:
            try:
                torrents = QBittorrent(config).torrents()
                task = owned_remote(row, torrents)
                if task and awaiting_metadata(task):
                    summary = "移除 qB 中的磁力任务，保留本地文件"
                elif task:
                    _check_removal_scope(config, task, torrents)
                    local_removed.append(f"qB 中由星轨添加的独占任务及本地下载文件：{row.get('title') or tid}")
                    summary = "将删除星轨独占的 qB 任务和本地下载文件，115 云端文件与媒体库成品均保留"
            except TransferError as exc:
                blocked_reason = exc.message
        if cloud_removed:
            summary = "取消 115 云下载任务。" + summary

    return {
        "transfer_id": tid,
        "title": str(row.get("title") or ""),
        "can_remove": not blocked_reason,
        "blocked_reason": blocked_reason,
        "cloud_kept": cloud_kept,
        "cloud_removed": cloud_removed,
        "local_kept": local_kept,
        "local_removed": local_removed,
        "summary": summary,
    }


def remove(library, cid, tid):
    return _remove(library, cid, [tid], single=True)


def remove_many(library, cid, tids):
    return _remove(library, cid, task_ids(tids))
