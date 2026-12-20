"""Persistent 115 jobs. A direct job owns a local download, a boost belongs to qB."""

import logging
import re
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath

from ..settings_ui import settings_path
from . import openlist
from .openlist import fail
from .store import PUBLIC_SOURCES, boostable, db, load, v1_hash
from .torrents import TransferError

DIRECT = "115-cloud"
SUBMIT_GRACE = 180
LOCKED = ("installing", "checking", "restoring")
FINISHED = ("failed", "cancelled", "ready")
log = logging.getLogger(__name__)


def destination(config):
    p = Path(config.get("download_root") or "")
    if not p.is_absolute():
        fail(f"请先在{settings_path('download_root')}配置本地下载目录", field="download_root")
    return str(p.resolve())


def check(root, config, source, scope, hashes, role, confirmed=False, *, kind="direct", tier=None):
    if kind == "direct" and role == "episode" and tier != "web":
        fail("115 单集直下请在 WEB 完结中选择公开片源")
    if (
        config["mode"] != "live"
        or scope != "public"
        or kind not in ("direct", "boost")
        or role not in ("pack", "episode")
        or source not in PUBLIC_SOURCES
        or (source == "manual" and not confirmed)
    ):
        fail("115 仅支持已确认公开的资源，私种请用 qB")
    v1 = v1_hash(hashes)
    if not v1:
        fail("115 需要唯一的 BT v1 标识，纯 v2 种子请用 qB")
    account = openlist.read(root)
    if not account:
        fail(f"请先在{settings_path('folder')}配置 115 Cloud 目录", field="folder")
    return v1, account["id"], account["folder"], destination(config)


def create(conn, tid, kind, checked, *, message=None):
    btih, account, folder, root = checked
    folder = folder.rstrip("/") + "/hoshi-" + tid
    conn.execute(
        """INSERT INTO cloud_jobs(transfer_id, kind, btih, account, folder, root, message)
           VALUES(?,?,?,?,?,?,?)""",
        (tid, kind, btih, account, folder, root, message or "等待提交至 115"),
    )


def update(root, tid, **values):
    with db(root, "live") as con:
        con.execute(
            "UPDATE cloud_jobs SET "
            + ",".join(f"{key}=?" for key in values)
            + " WHERE transfer_id=?",
            (*values.values(), tid),
        )


def job_for(root, tid):
    with db(root, "live") as con:
        row = con.execute("SELECT * FROM cloud_jobs WHERE transfer_id=?", (tid,)).fetchone()
    return dict(row) if row else None


def cancel_download(root, tid):
    """删除独占任务前停止云下载。已到回传阶段的任务只需停止本地工作。"""
    job = job_for(root, tid)
    if not job or not job["submitted"] or job["phase"] in ("review", "sync", "ready"):
        return None
    account = openlist.read(root)
    if account.get("id") != job["account"]:
        return "个 115 任务因 OpenList 连接已变更未取消"
    client = openlist.Client(account)
    try:
        task = client.cancellation_target(job)
    except TransferError as exc:
        if exc.code == "CLOUD_CONFLICT":
            return "个 115 任务因无法确认独占归属未取消"
        raise
    if not task:
        # 提交时间先于请求落库，删除时 OpenList 可能还没列出这条任务。
        if not job["remote_id"] and time.time() - job["submitted"] < SUBMIT_GRACE:
            fail("等待 OpenList 确认刚提交的任务，片库会自动重试删除", "SUBMIT_PENDING")
        return None
    if not job["remote_id"]:
        update(root, tid, remote_id=task["id"])
    client.cancel_download(task)
    return "个 115 云下载任务已取消"


def action(library, cid, tid, command, *, row=None, batch=None):
    from . import acceleration, service

    root, cfg = library.folder, library.config()
    if cfg["mode"] != "live" or not library.runnable(cid):
        fail("仅可操作真实模式的活动片单")
    if row is None:
        row = next((r for r in service.list_transfers(root, cfg, cid) if r["id"] == tid), None)
    if not row or row["status"] in ("retiring", "retired", "ready"):
        fail("下载任务已完成或不存在")
    job = job_for(root, tid)
    if job and job["phase"] in LOCKED:
        fail("正在交接文件或等待 qB 校验，请稍后操作")
    if command == "cancel" and job and job["kind"] == "boost":
        update(root, tid, phase="cancelled", message="已停止加速，保留 qB 任务、暂存和云端文件")
    elif command == "fallback" and job and job["kind"] == "direct":
        client = service.client_key(cfg)
        if "qb_api_key" in cfg and not (cfg.get("qb_api_key") or cfg.get("qb_username")):
            fail(f"请先在{settings_path('qb_api_key')}连接 qB，再切换下载器", field="qb_api_key")
        with db(root, "live") as con:
            con.execute("BEGIN IMMEDIATE")
            if not service._exclusive(con, tid) or service._identity_matches(
                con, client, load(row["hashes"])
            ):
                fail("存在其他关联任务，不能切换下载器")
            con.execute("UPDATE identities SET client=? WHERE transfer_id=?", (client, tid))
            con.execute(
                """UPDATE transfers SET client=?,status='queued',progress=0,
                           message='已切换回 qB' WHERE id=?""",
                (client, tid),
            )
            con.execute("DELETE FROM transfer_stats WHERE transfer_id=?", (tid,))
            con.execute("DELETE FROM cloud_jobs WHERE transfer_id=?", (tid,))
    elif command in ("boost", "retry"):
        if command == "retry" and not job:
            fail("没有可重试的 115 任务")
        if job and job["phase"] not in ("failed", "cancelled"):
            fail("115 任务已在处理")
        kind = job["kind"] if job else "boost"
        if kind == "boost" and not boostable(row):
            fail("请在 qB 开始下载公开种子后再加速")
        checked = check(
            root, cfg, row["source"], row["scope"], load(row["hashes"]), row["link_role"], True,
            kind=kind, tier=row["tier"],
        )
        message = None
        if kind == "boost":
            try:
                if not acceleration.release(root, cfg, row, batch=batch):
                    acceleration.inspect(root, cfg, row, batch=batch)
            except TransferError as exc:
                if exc.code != "CLOUD_WAIT":
                    raise
                message = exc.message
        with db(root, "live") as con:
            if job:
                con.execute("DELETE FROM cloud_jobs WHERE transfer_id=?", (tid,))
            create(con, tid, kind, checked, message=message)
            if job and job["account"] == checked[1] and job["submitted"]:
                # Reconcile a previous submission before spending quota again.
                con.execute(
                    "UPDATE cloud_jobs SET submitted=?,remote_id=? WHERE transfer_id=?",
                    (job["submitted"], job["remote_id"], tid),
                )
    else:
        fail("当前任务不支持该操作")
    if batch is None:
        library.wake(cid)


def boost_many(library, ids, tids=None):
    """Start a 115 boost for every boostable download of the given collections."""
    from . import service

    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        fail("请选择要加速的片单")
    cfg = library.config()
    boosted, skipped = 0, []
    pending = set(tids) if tids is not None else None
    batch = {}
    for cid in dict.fromkeys(ids):
        before = boosted
        for row in service.list_transfers(library.folder, cfg, cid):
            if pending is not None:
                if row["id"] not in pending:
                    continue
                pending.remove(row["id"])
            if not boostable(row):
                if pending is not None:
                    skipped.append({"collection": cid, "title": row["title"], "reason": "当前任务不可加速"})
                continue
            try:
                action(library, cid, row["id"], "boost", row=row, batch=batch)
                boosted += 1
            except TransferError as exc:
                skipped.append({"collection": cid, "title": row["title"], "reason": exc.message})
        if boosted > before:
            library.wake(cid)
    for _ in pending or ():
        skipped.append({"collection": ids[0], "title": "", "reason": "片单中没有此下载"})
    return {"boosted": boosted, "skipped": skipped}


def local_path(job, name):
    # Revalidate persisted paths on every use, including after restarting with a new mount.
    rel = PurePosixPath(name)
    tid = job["transfer_id"]
    if (
        not re.fullmatch("[a-f0-9]{32}", tid)
        or not rel.parts
        or rel.is_absolute()
        or ".." in rel.parts
        or "\\" in name
        or ":" in name
        or str(rel) != name
    ):
        fail("115 下载路径无效")
    base = Path(job["root"])
    path = base / ".hoshi115" / tid / Path(*rel.parts)
    if path.resolve() != path or path.is_symlink():
        fail("115 下载路径发生变化，已停止写入")
    return path


def cleanup_finished(root, config, tid):
    """Caller holds the library guard. Only the cloud worker cleans boost files,
    between streams. Direct downloads are unlinked exclusively by retirement.
    """
    from ..media.cleanup import _unlink_recorded
    from ..media.core import MediaError

    with db(root, "live") as con:
        job = con.execute(
            """SELECT j.* FROM cloud_jobs j JOIN transfers t ON j.transfer_id=t.id
               WHERE j.transfer_id=? AND (
                 (j.kind='direct' AND t.status='retired') OR
                 (j.kind='boost' AND (j.phase='ready' OR t.status IN ('ready','retired')))
               )""", (tid,),
        ).fetchone()
    if not job or job["phase"] in LOCKED or job["journal"] != "[]":
        return
    try:
        if job["root"] != destination(config):
            return
        files = local_path(job, "files")
        task = files.parent
        if not task.is_dir():
            return
        folders = {files, local_path(job, "parts"), local_path(job, "backup")}
        if job["kind"] == "boost":
            # qB can finish individual members while 115 is streaming. Only the
            # still missing ones were moved out of staging at handover.
            for item in load(job["manifest"]):
                path = local_path(job, "files/" + item["target"])
                folders.update(p for p in path.parents if p.is_relative_to(files))
                if item.get("stamp") and path.is_file() and stamp(path) == item["stamp"]:
                    _unlink_recorded(task, path, item["stamp"])
                sha1 = item.get("sha1", "")
                if not item.get("stamp") and re.fullmatch("[a-f0-9]{40}", sha1):
                    part = local_path(job, "parts/" + sha1 + ".part")
                    if part.is_file() and part.stat().st_nlink == 1:
                        sig = stamp(part)
                        if sig[2] <= item["size"]:
                            _unlink_recorded(task, part, sig)
        # rmdir leaves backups, unrecognised files and manually kept sources intact.
        for path in sorted(folders, key=lambda p: len(p.parts), reverse=True):
            with suppress(OSError):
                path.rmdir()
        with suppress(OSError):
            task.rmdir()
    except (OSError, TransferError, MediaError, KeyError, ValueError, TypeError, RuntimeError, AttributeError):
        log.warning("115 暂存清理未完成，已保留剩余文件：%s", tid)


def direct_files(job, config):
    if not job or job["root"] != destination(config):
        fail(f"115 下载目录已变更，请在{settings_path('download_root')}恢复原目录", field="download_root")
    directory = local_path(job, "files")
    files = []
    for index, f in enumerate(load(job["manifest"])):
        path = local_path(job, "files/" + f["name"])
        if not path.is_file() or stamp(path) != f.get("stamp"):
            fail("115 本地文件不足或已变化，请重新核对")
        files.append({"name": f["name"], "size": f["size"], "index": index, "progress": 1})
    if not files:
        fail("115 没有可读取的文件")
    return directory, files


def stamp(path):
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def direct_poll(root, config, row, collection):
    from . import service

    job = job_for(root, row["id"])
    if not job:
        fail("缺少 115 任务记录")
    tid = row["id"]
    phase = job["phase"]
    if phase == "failed":
        service._state(root, "live", tid, "blocked", job["message"])
        return [], service._issue("CLOUD115", job["message"], tid)
    manifest = load(job["manifest"])
    pack = service._pack_scope(row, collection)
    meta = service._link_meta(row)
    specials = False
    if meta["link_role"] == "episode":
        # 完结片单可能同时有整季包和散集。每份单集清单只核对自己绑定的那一集。
        if manifest or phase in ("review", "sync", "ready"):
            names = [f["name"] for f in manifest]
            try:
                service.require_episode_manifest(names, meta, row["title"], collection=pack)
            except TransferError as exc:
                with db(root, "live") as conn:
                    exclusive = service._exclusive(conn, tid)
                if exclusive:
                    update(root, tid, phase="failed", message=exc.message)
                    service._state(root, "live", tid, "blocked", exc.message)
                return [], service._file_issue(exc, tid, names, 50)
    elif manifest and (pack.get("policy") or {}).get("season_pack"):
        names = [f["name"] for f in manifest]
        row["manifest_names"] = names
        try:
            service.season_pack.require_manifest(
                names, pack, bool(row.get("pack_confirmed")), release=row["title"], transfer_id=tid
            )
        except TransferError as exc:
            return [], service._file_issue(exc, tid, names, 200)
        specials = bool(row.get("pack_confirmed")) and service.season_pack.needs_specials(
            names, pack, release=row["title"], transfer_id=tid
        )
    if phase == "review":
        update(root, tid, phase="sync", message="清单已核对，等待回传")
    if phase != "ready":
        progress = job["done"] / max(1, job["total"])
        service._state(root, "live", tid, "downloading", job["message"], progress)
        return [], None
    try:
        directory, files = direct_files(job, config)
    except TransferError as exc:
        update(root, tid, phase="failed", message=exc.message)
        service._state(root, "live", tid, "blocked", exc.message)
        raise
    assets = [
        {
            "path": str(directory / item["name"]),
            "relative": item["name"],
            "size": item["size"],
            "release": row["title"],
            "transfer_id": tid,
            "index": item["index"],
            **meta,
            "specials_as_episodes": specials,
        }
        for item in files
    ]
    service._state(root, "live", tid, "ready", "115 文件已回传并校验", 1)
    return assets, None
