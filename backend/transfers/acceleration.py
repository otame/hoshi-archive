"""File-level qB supplementation. No writes until the torrent has actually stopped."""

import os
import time
from pathlib import Path, PurePosixPath

from ..settings_ui import settings_path
from . import controls
from .client import QBittorrent, fetch_torrents, map_path, pure_path
from .cloud_jobs import cleanup_finished, local_path, manifest_digest, stamp, update
from .openlist import fail
from .store import boost_waits, db, dumps, load
from .torrents import TransferError

MOVING = "qB 正在把已下载的部分移出未完成目录，完成后自动继续"


def _remote(qb, row, torrents=None):
    if torrents is None:
        torrents = qb.torrents()
    task = controls.owned_remote(row, torrents)
    if (
        not task
        or task.get("private", task.get("isPrivate")) is not False
        or task["hash"] != row["remote_hash"]
    ):
        fail("只能加速片库管理且 qB 已确认公开的种子")
    return task, torrents


def _separate(task):
    return bool(task.get("download_path")) and task["download_path"] != task["save_path"]


def _eligible(root, cfg, row, stopped, batch=None):
    from .service import _exclusive, client_key

    tid = row["id"]
    with db(root, "live") as con:
        held = con.execute(
            "SELECT 1 FROM season_metadata_holds WHERE transfer_id=?", (tid,)
        ).fetchone()
        if not _exclusive(con, tid):
            fail("多个片单共用的任务暂不支持加速")
    if row["client"] != client_key(cfg) or row["scope"] != "public":
        fail("请核对下载器和种子来源")
    # 按钮能不能点（store.accelerable）用的是同一条规则，这里换成刚查到的暂扣状态。
    if not stopped and boost_waits({"review_issue": None, **row, "held": bool(held)}):
        raise TransferError("CLOUD_WAIT", "等待 qB 确认公开种子和单集文件清单", 503)
    if held:
        fail("请先完成文件清单核对")
    # 仅批量发起时共用快照。回传、停机后的交接和校验都重新读取。
    if batch is None:
        batch = {}
    if "qb" not in batch:
        qb = QBittorrent(cfg)
        batch.update(qb=qb, torrents=qb.torrents())
    qb = batch["qb"]
    task, torrents = _remote(qb, row, batch["torrents"])
    if task["state"] == "moving":
        raise TransferError("CLOUD_WAIT", MOVING, 503)
    paused = ("stoppedDL", "pausedDL")
    # 清单通过后 qB 可能尚未处理恢复命令。只等待已登记加速的单集，
    # 没有启动凭据的远端暂停仍按人工暂停处理。
    if (
        not stopped and task["state"] in paused
        and (row["status"] == "downloading" or row.get("requested") is not None)
        and row["link_role"] == "episode" and row["cloud_phase"] == "queued"
    ):
        raise TransferError("CLOUD_WAIT", "等待 qB 恢复单集下载", 503)
    allowed = paused if stopped else ("downloading", "stalledDL", "forcedDL", "queuedDL")
    if task["state"] not in allowed or task["progress"] >= 1:
        fail("qB 未在下载或已完成，已停止加速")
    return qb, task, torrents


def check_active(root, cfg, row):
    """Lightweight tick check for an in-progress boost using targeted hash lookup only."""
    from .service import _exclusive, client_key

    tid = row["id"]
    with db(root, "live") as con:
        held = con.execute(
            "SELECT 1 FROM season_metadata_holds WHERE transfer_id=?", (tid,)
        ).fetchone()
        if not _exclusive(con, tid):
            fail("多个片单共用的任务暂不支持加速")
    if row["client"] != client_key(cfg) or row["scope"] != "public":
        fail("请核对下载器和种子来源")
    if boost_waits({"review_issue": None, **row, "held": bool(held)}):
        raise TransferError("CLOUD_WAIT", "等待 qB 确认公开种子和单集文件清单", 503)
    if held:
        fail("请先完成文件清单核对")
    qb = QBittorrent(cfg)
    remote_hash = row.get("remote_hash") or ""
    torrents = fetch_torrents(qb, [remote_hash] if remote_hash else None)
    task, _ = _remote(qb, row, torrents)
    if task["state"] == "moving":
        raise TransferError("CLOUD_WAIT", MOVING, 503)
    allowed = ("downloading", "stalledDL", "forcedDL", "queuedDL")
    if task["state"] not in allowed or task["progress"] >= 1:
        fail("qB 未在下载或已完成，已停止加速")
    if _separate(task):
        fail("qB 任务仍在独立的未完成目录，可点「重试 115」再次移出")
    return qb, task


def release(root, cfg, row, *, batch=None):
    """Before a boost, move a torrent out of qB's separate incomplete folder.

    After the forced recheck qB would move completed files out of that folder, and the
    handover could no longer be verified or rolled back. Returns True if a move started."""
    qb, task, _ = _eligible(root, cfg, row, False, batch)
    if not _separate(task):
        return False
    qb.release_download_path(task["hash"], automatic=bool(task.get("auto_tmm")))
    return True


def _other_paths(qb, other):
    """保存目录可以共享。没有独立内容路径时按真实的文件清单逐项核对。"""
    location, save = other.get("content_path"), other.get("save_path")
    if location and (not save or pure_path(location) != pure_path(save)):
        yield pure_path(location)
        return
    if not save:
        fail("无法排除其他 qB 任务占用同一目录")
    if other.get("state") in ("metaDL", "forcedMetaDL"):
        return
    for item in qb.files(other["hash"]):
        name = PurePosixPath(item["name"].replace("\\", "/"))
        if not name.parts or name.is_absolute() or ".." in name.parts or ":" in str(name):
            fail("其他 qB 任务的文件路径无效")
        yield pure_path(save).joinpath(*name.parts)


def inspect(root, cfg, row, *, stopped=False, batch=None):
    qb, task, torrents = _eligible(root, cfg, row, stopped, batch)
    if _separate(task):
        fail("qB 任务仍在独立的未完成目录，可点「重试 115」再次移出")
    if not pure_path(task["content_path"]).is_relative_to(pure_path(task["save_path"])):
        # qB has not finished moving the files into the save path yet.
        raise TransferError("CLOUD_RETRY", MOVING, 503)
    base = Path(cfg["download_root"]).resolve()
    content = map_path(task["content_path"], cfg, lexical=True)
    if (
        not content.is_relative_to(base)
        or content == base
        or content.resolve() != content
        or content.is_relative_to(base / ".hoshi115")
    ):
        fail("qB 下载包超出本地下载目录")
    own = pure_path(task["content_path"])
    for other in torrents:
        if other["hash"] == task["hash"]:
            continue
        # 未确定内容名时也不能把保存位置设在本任务之内。
        if other.get("save_path") and pure_path(other["save_path"]).is_relative_to(own):
            fail("其他 qB 任务也在使用同一目录")
        for remote in _other_paths(qb, other):
            if remote.is_relative_to(own) or own.is_relative_to(remote):
                fail("其他 qB 任务也在使用同一目录")
            try:
                local = map_path(remote, cfg)
            except TransferError as exc:
                if exc.code != "PATH_UNMAPPED":
                    raise
            else:
                if local.is_relative_to(content) or content.is_relative_to(local):
                    fail("其他 qB 任务映射到相同本地目录")
    files = qb.files(task["hash"])
    if row.get("link_role") == "episode":
        from . import service

        meta = service._link_meta(row)
        service.require_episode_manifest(
            service._selected_names(files),
            meta,
            row["title"],
            transfer_id=row.get("id"),
        )
    selected, seen = {}, set()
    for item in files:
        name = item["name"].replace("\\", "/")
        rel = PurePosixPath(name)
        if (
            not rel.parts
            or rel.is_absolute()
            or ".." in rel.parts
            or ":" in name
            or str(rel) != name
            or name.casefold() in seen
        ):
            fail("qB 文件名或路径无效")
        seen.add(name.casefold())
        if item.get("priority", 1) and item["progress"] < 1:
            raw = pure_path(task["save_path"]).joinpath(*rel.parts)
            path = map_path(raw, cfg, lexical=True)
            if (
                not path.is_relative_to(content)
                or path.resolve() != path
                or path.is_symlink()
                or path.is_relative_to(base / ".hoshi115")
            ):
                fail("qB 文件路径超出任务目录")
            if Path(str(path) + ".!qB").exists():
                fail("检测到 .!qB 临时文件，请关闭 qB 的未完成文件后缀后重试")
            if path.exists() and (
                not path.is_file()
                or path.stat().st_size > item["size"]
                or path.stat().st_nlink != 1
            ):
                fail("目标文件可能由其他任务使用，已保留原文件")
            selected[name] = (item["size"], path)
    if not selected:
        fail("没有待补全的文件")
    return qb, selected


def match(files, selected):
    # Allow only one uniform top-directory difference. Never match by basename alone.
    for trim_cloud, trim_qb in ((False, False), (True, True), (True, False), (False, True)):

        def key(name, trim):
            return name.partition("/")[2] if trim else name

        src = {key(f["name"], trim_cloud): f for f in files}
        if len(src) != len(files):
            continue
        wanted = []
        for name, (size, _) in selected.items():
            relative = key(name, trim_qb)
            f = src.get(relative)
            if not relative or not f or f["size"] != size:
                break
            wanted.append({**f, "target": name})
        if len(wanted) == len(selected) and len({f["name"] for f in wanted}) == len(wanted):
            return wanted
    fail("115 与 qB 的相对路径或文件大小不一致，原任务继续下载")


def install(root, cfg, row, job, files, qb):
    """调用者已核实远端身份，并将本次交接登记为 installing。"""
    tid, h = row["id"], row["remote_hash"]
    qb.control("stop", h)
    for _ in range(20):
        if _remote(qb, row, fetch_torrents(qb, [h]))[0]["state"].startswith(("stopped", "paused")):
            break
        time.sleep(0.25)
    _, selected = inspect(root, cfg, row, stopped=True)
    staged = {f["target"]: f for f in files}
    journal = []
    for i, (name, (size, path)) in enumerate(selected.items()):
        f = staged.get(name)
        src = local_path(job, "files/" + name)
        backup = local_path(job, f"backup/{i}")
        if not f or f["size"] != size or stamp(src) != f["stamp"] or backup.exists():
            fail("交接前文件清单发生变化，已停止写入")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.stat().st_dev != src.stat().st_dev:
            fail("暂存和 qB 文件需要在同一卷")
        journal.append(
            {
                "name": name,
                "path": str(path),
                "before": stamp(path) if path.exists() else None,
                "after": f["stamp"],
            }
        )
    update(root, tid, journal=dumps(journal))
    for i, rec in enumerate(journal):
        path = Path(rec["path"])
        if rec["before"]:
            backup = local_path(job, f"backup/{i}")
            backup.parent.mkdir(parents=True, exist_ok=True)
            if stamp(path) != rec["before"]:
                fail("qB 文件发生变化")
            os.replace(path, backup)
        if path.exists() or path.is_symlink():
            fail("目标文件已被其他程序写入")
        os.replace(local_path(job, "files/" + rec["name"]), path)
    qb.control("recheck", h)
    update(root, tid, phase="checking", message="等待 qB 分块校验", due=time.time() + 5)


def finish(root, cfg, row, job):
    from .service import client_key

    if row["client"] != client_key(cfg):
        fail(f"请先在{settings_path('qb_url')}恢复原 qB 连接", field="qb_url")
    qb = QBittorrent(cfg)
    task, _ = _remote(qb, row)
    tid, h = row["id"], task["hash"]
    if task["state"].startswith("checking") or task["state"] == "moving":
        update(root, tid, due=time.time() + 5)
        return
    journal = load(job["journal"])
    if (
        job["phase"] == "checking"
        and task["progress"] >= 1
        and task["state"] not in ("error", "unknown", "missingFiles")
    ):
        for rec in journal:
            path = Path(rec["path"])
            if path.resolve() != path or not path.is_file() or stamp(path) != rec["after"]:
                fail("qB 校验后文件位置或内容已变化，保留原备份等待核对")
        for i, rec in enumerate(journal):
            backup = local_path(job, f"backup/{i}")
            if rec["before"] and backup.exists() and stamp(backup) == rec["before"]:
                backup.unlink()
        update(root, tid, phase="ready", message="补全完成，qB 校验通过", journal="[]")
        cleanup_finished(root, cfg, tid)
        return
    if job["phase"] == "restoring" or not journal:
        if task["state"].startswith(("stopped", "paused")) and task["progress"] < 1:
            qb.control("start", h)
        failure = load(job["failure"] or "{}")
        reason = (
            f"回传完成，但 qB 校验没有通过（校验时有效进度 {failure['valid'] * 100:.1f}%）。"
            if "valid" in failure
            else "补全没有完成。"
        )
        update(
            root, tid, phase="failed", journal="[]",
            message=reason + "已恢复原文件，原 qB 任务继续下载",
        )
        return
    if not task["state"].startswith(("stopped", "paused")):
        fail("qB 正在写入，保留备份等待任务停止")
    for i, rec in enumerate(journal):
        path = Path(rec["path"])
        backup = local_path(job, f"backup/{i}")
        if path.resolve() != path or not path.is_relative_to(Path(job["root"])):
            fail("下载路径已变化，保留备份等待核对")
        if path.exists() and stamp(path) == rec["after"]:
            staged = local_path(job, "files/" + rec["name"])
            if staged.exists():
                fail("暂存目录出现同名文件，保留备份等待核对")
            os.replace(path, staged)
        if rec["before"] and backup.exists():
            if path.exists() or stamp(backup) != rec["before"]:
                fail("下载文件发生变化，保留备份等待核对")
            os.replace(backup, path)
        if rec["before"] and (not path.exists() or stamp(path) != rec["before"]):
            fail("无法确认原文件已恢复，保留备份等待核对")
    values = {}
    if job["phase"] == "checking":
        values["failure"] = dumps({
            "stage": "checking",
            "code": "QB_RECHECK",
            "expected": job["total"],
            "actual": sum(rec["after"][2] for rec in journal),
            "valid": task["progress"],
        })
        if task["state"] not in ("error", "unknown", "missingFiles"):
            # 每个文件的 SHA-1 都和 115 一致，是 115 上的内容和种子对不上，再传一遍也一样。
            values["rejected"] = manifest_digest(load(job["manifest"]))
    qb.control("recheck", h)
    update(
        root, tid, phase="restoring", message="已恢复原文件，等待 qB 校验",
        due=time.time() + 5, **values,
    )
