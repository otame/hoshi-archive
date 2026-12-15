"""User-requested controls for linked downloads and qBittorrent byte counters."""

from collections import Counter
from time import sleep, time

from ..settings_ui import settings_path
from .client import QBittorrent, lookup, torrent_identity
from .store import boostable, db, load
from .torrents import TransferError


def record_size(root, mode, ident, completed, total):
    if not isinstance(total, int) or total <= 0 or not isinstance(completed, int):
        return
    with db(root, mode) as con:
        con.execute(
            "INSERT OR REPLACE INTO transfer_stats VALUES(?,?,?)",
            (ident, max(0, min(total, completed)), total),
        )


def summaries(root, mode, cid=None):
    with db(root, mode) as con:
        query = """SELECT l.collection, l.role AS link_role, t.status, t.scope, t.source,
                   t.hashes, s.completed, s.total, j.kind AS cloud_kind, j.phase AS cloud_phase,
                   j.message AS cloud_message, j.cloud_progress, j.done AS cloud_done,
                   j.total AS cloud_total
                   FROM links l JOIN transfers t ON t.id=l.transfer_id
                   LEFT JOIN transfer_stats s ON s.transfer_id=t.id
                   LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
                   WHERE l.role IN ('pack', 'episode')"""
        rows = con.execute(
            query + (" AND l.collection=?" if cid else ""), (cid,) if cid else ()
        ).fetchall()
    groups = {}
    for row in rows:
        groups.setdefault(row["collection"], []).append(row)
    found = {}
    for key, items in groups.items():
        found[key] = {
            **summary(items),
            # Public packs qB is still downloading that a 115 boost can start on.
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
    return {
        "kind": row["cloud_kind"],
        "phase": row["cloud_phase"],
        "message": row["cloud_message"],
        "progress": row["cloud_progress"],
        "done": row["cloud_done"],
        "total": row["cloud_total"],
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


def resume_managed(root, mode, row, qb, remote):
    with db(root, mode) as con:
        stopped = con.execute(
            "SELECT 1 FROM controlled_stops WHERE transfer_id=?", (row["id"],)
        ).fetchone()
    if stopped and owned_remote(row, [remote]):
        if float(remote.get("progress", 0)) < 1:
            qb.control("start", remote["hash"])
        with db(root, mode) as con:
            con.execute(
                "DELETE FROM controlled_stops WHERE transfer_id=?", (row["id"],)
            )


def apply(library, cid, state):
    """Caller holds the library guard across polling, linking and remote commands."""
    from .cloud_jobs import DIRECT, LOCKED
    from .service import client_key, list_transfers

    config = library.config()
    root, mode = library.folder, config["mode"]
    qb, torrents = None, []
    notes = Counter()
    states = {
        r["id"]: ("paused" if r["cancelled"] else r["state"])
        for r in library.store.all("SELECT id,state,cancelled FROM collections")
    }
    for row in list_transfers(root, config, cid):
        ident = row["id"]
        with db(root, mode) as con:
            others = [
                r[0]
                for r in con.execute(
                    "SELECT collection FROM links WHERE transfer_id=? AND collection<>?",
                    (ident, cid),
                )
            ]
        active_other = any(
            states.get(other, "active") in {"active", "resuming"} for other in others
        )
        remove_remote = state == "deleting" and not others
        needs_remote = (state == "resuming" or not active_other) and mode == "live"
        if row["client"] == DIRECT:
            needs_remote = False
        if row.get("cloud_phase") in LOCKED:
            raise TransferError("CLOUD_BUSY", "正在交接文件或等待 qB 校验，请稍后重试", 409)
        if active_other and state in {"pausing", "deleting"}:
            notes["个共享种子由其他片单继续使用"] += 1
        if row["status"] == "retiring" and state == "deleting":
            raise TransferError(
                "CLEANUP_PENDING", "片库正在清理下载源文件，请稍后删除片单", 409
            )
        if needs_remote and row["status"] not in {
            "queued",
            "rejected",
            "retiring",
            "retired",
        }:
            if row["client"] != client_key(config):
                if state == "deleting":
                    notes["个原下载器任务因连接已变更仅移除本地记录"] += 1
                    needs_remote = False
                else:
                    raise TransferError(
                        "CLIENT_CHANGED",
                        f"请在{settings_path('qb_url')}恢复这张片单原来的下载器连接后重试",
                        409, field="qb_url",
                    )
        if needs_remote and row["status"] not in {
            "queued",
            "rejected",
            "retiring",
            "retired",
        }:
            if qb is None:
                qb = QBittorrent(config)
                torrents = qb.torrents()
            remote = owned_remote(row, torrents)
            if remote and remove_remote:
                qb.control("delete", remote["hash"])
                for delay in (0, 0.1, 0.2, 0.4, 0.6):
                    if delay:
                        sleep(delay)
                    if not owned_remote(row, qb.torrents()):
                        break
                else:
                    raise TransferError(
                        "DELETE_PENDING", "下载器正在移除种子，片库将自动复核", 409
                    )
            elif remote and state == "resuming":
                resume_managed(root, mode, row, qb, remote)
            elif remote and not str(remote.get("state", "")).startswith(
                ("stopped", "paused")
            ):
                # Record intent before the request so a lost response can be retried.
                with db(root, mode) as con:
                    con.execute(
                        "INSERT OR IGNORE INTO controlled_stops VALUES(?)", (ident,)
                    )
                qb.control("stop", remote["hash"])
                notes["个种子已在下载器暂停"] += 1
            elif remote and state == "pausing":
                notes["个种子原已在下载器暂停"] += 1
            elif not remote:
                if lookup(torrents, load(row["hashes"]), row["tag"]):
                    notes["个外部任务仍由下载器管理，仅更改本单"] += 1
                else:
                    notes["个任务在下载器中已不存在"] += 1
        if state == "deleting":
            with db(root, mode) as con:
                _forget(con, cid, ident, shared=bool(others))
    return "。".join(f"{count} {message}" for message, count in notes.items())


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


def remove(library, cid, tid):
    """从片单里移除一个下载：删掉 qB 里的任务和它下载的文件，再删掉这条下载记录。

    用来丢掉下错的包。已经有文件从它入库的不在这里移除，入库后的源文件由清理流程处理。
    还有别的片单在用时只从这张片单摘下来，qB 里的任务和文件都不动；不是星轨添加的同一个
    种子也不动。返回 ``(下载的标题, 给人看的结果)``。调用方要拿着片库的锁。
    """
    from ..media.ledger import active_versions
    from .cloud_jobs import DIRECT, LOCKED
    from .service import SUBMIT_GRACE, client_key, list_transfers

    config = library.config()
    root, mode = library.folder, config["mode"]
    row = next((r for r in list_transfers(root, config, cid) if r["id"] == tid), None)
    if row is None:
        raise TransferError("NOT_FOUND", "这张片单里没有这个下载", 404)
    if row.get("cloud_phase") in LOCKED:
        raise TransferError("CLOUD_BUSY", "正在交接文件或等待 qB 校验，请稍后重试", 409)
    if row["status"] == "retiring":
        raise TransferError("CLEANUP_PENDING", "片库正在清理这个下载的源文件，请稍后重试", 409)
    if row["status"] == "retired" or any(
        str(version.get("transfer_id") or "") == tid
        for version in active_versions(root, cid).values()
    ):
        raise TransferError(
            "PUBLISHED", "这个下载已经有文件入库，入库后的源文件会按做种设置清理", 409
        )
    with db(root, mode) as con:
        shared = con.execute(
            "SELECT 1 FROM links WHERE transfer_id=? AND collection<>?", (tid, cid)
        ).fetchone()
    if shared:
        note = "其他片单还在用这个下载，只从这张片单移除，qB 里的任务和文件没有动"
    elif row["client"] == DIRECT:
        note = "这个下载没有经过 qB，已下载的文件留在原处"
    elif mode != "live" or row["status"] in {"queued", "rejected"}:
        note = "这个下载还没有交给 qB"
    elif row["client"] != client_key(config):
        note = "下载器连接已经换过，原来 qB 里的任务和文件没有删除"
    else:
        qb = QBittorrent(config)
        torrents = qb.torrents()
        remote = owned_remote(row, torrents)
        if remote:
            # 种子是星轨添加的（带着这个下载的标签），它下载的文件只属于这个任务。入库是
            # 硬链接或复制，不会挪走下载里的文件，所以连文件一起删不会碰到片库。
            qb.control("delete", remote["hash"], delete_files=True)
            for delay in (0, 0.1, 0.2, 0.4, 0.6):
                if delay:
                    sleep(delay)
                if not owned_remote(row, qb.torrents()):
                    break
            else:
                raise TransferError("DELETE_PENDING", "qB 正在删除这个任务，请稍后再试", 409)
            note = "已删除 qB 里的任务和下载的文件"
        elif row["status"] == "submitting" and row["submitted"] > time() - SUBMIT_GRACE:
            # qB 先答应添加、过一会儿才列出来：这时删记录会在 qB 里留下没人管的任务。
            raise TransferError("SUBMIT_PENDING", "下载刚交给 qB，稍等一会儿再移除", 409)
        elif lookup(torrents, load(row["hashes"]), row["tag"]):
            note = "qB 里的同一个种子不是星轨添加的，没有删除"
        else:
            note = "qB 里已经没有这个任务"
    with db(root, mode) as con:
        _forget(con, cid, tid, shared=bool(shared))
    return row["title"] or "", note
