"""Remove the source files of finished downloads when the user asks, for one or many orders.

Automatic retirement keeps a whole download as soon as a video, soundtrack or subtitle in it
lacks a verified copy in the library, so a BD pack with a menu clip stays on disk. Here the user
has looked at a preview and decided: the downloader task is removed and every file listed
in the torrent is deleted. Fonts are collected first. Anything that cannot be attributed to
one of this app's own finished downloads is still left alone.
"""

import os
import time
from pathlib import Path

from fastapi import HTTPException

from ..schemas.errors import CodedError
from ..settings_ui import settings_path
from ..storage import dump as dump_report
from ..transfers import cloud_jobs, controls
from ..transfers.client import QBittorrent, lookup, pure_path
from ..transfers.service import client_key, list_transfers
from ..transfers.store import db as transfer_db
from ..transfers.store import load
from ..transfers.torrents import TransferError
from . import rar
from .cleanup import _receipt, _unlink_recorded, own_folder, prune
from .core import FONT_SUFFIXES, VIDEO_SUFFIXES, MediaError, classify, same_stamp, stamp, token
from .retirement import (
    ARCHIVES,
    _archive_files,
    _check_scope,
    _member_path,
    disposable,
    retired_result,
    stopped_journal,
    summarize,
)
from .subtitles import database

# Receipt namespace for a cleanup that removed the downloader task but was interrupted
# before its files were gone. The next attempt finishes it from this list.
JOURNAL = "manual-cleanup"
# What a confirmed preview did, by its token, for a repeated request.
RESULTS = "manual-cleanup-result"
CONTROLS = {"pausing", "resuming", "deleting"}
UNSETTLED = {"moving", "error", "missingFiles", "unknown"}
LIMIT = 200
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
DONE_MESSAGE = "已手动清理下载源文件"


class Skip(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _ids(raw):
    if (
        not isinstance(raw, list)
        or not raw
        or len(raw) > LIMIT
        or not all(isinstance(i, str) and i for i in raw)
    ):
        raise HTTPException(422, "请选择要清理源文件的片单")
    return list(dict.fromkeys(raw))


def _size(value):
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size, unit = float(value), 0
    while size >= 1024 and unit < len(units) - 1:
        size /= 1024
        unit += 1
    return f"{size:.1f} {units[unit]}".replace(".0 ", " ")


def _owners(folder, mode, tid):
    with transfer_db(folder, mode) as db:
        return sorted(
            r[0]
            for r in db.execute("SELECT collection FROM links WHERE transfer_id=?", (tid,))
        )


def _title(library, cid):
    try:
        return library.collection(cid)["work"]["title"]
    except HTTPException:
        return None


def _label(job, path):
    pack, path = Path(job["pack"]), Path(path)
    return path.relative_to(pack).as_posix() if path != pack and path.is_relative_to(pack) else path.name


def _collect_fonts(library, config, job, *, dry_run):
    """What becomes of this download's fonts and font packs: ``(packages, kept)``, where
    ``kept`` has the reason for every file that must stay. The preview asks the same function
    as the cleanup itself, so both give each pack the same answer."""
    from .fonts import collect

    assets = [
        {"path": p, "relative": _label(job, p), "transfer_id": job["tid"]}
        for p in sorted(job["records"])
    ]
    packages = collect(library.folder, config, job["owner"], assets, dry_run=dry_run)["packages"]
    kept = {}
    for package in packages:
        if package["status"] != "failed":
            continue
        reason = "字体未能收集：" + package["reason"]
        kept[package["path"]] = reason
        if package["path"].lower().endswith(".rar"):
            try:  # A volume set is of no use without its later parts.
                volumes = rar.volume_set(Path(package["path"]))
            except (MediaError, OSError, ValueError):
                volumes = [p for p in job["records"] if rar.is_volume(p)]
            kept.update({str(p): reason for p in volumes if str(p) in job["records"]})
    return packages, kept


def _members(config, remote, files, torrents):
    """The local path and identity of every torrent member that is on disk."""
    content = pure_path(str(remote.get("content_path") or ""))
    base, pack = _check_scope(config, content, remote["hash"], torrents)
    save = pure_path(str(remote.get("save_path") or ""))
    records, kept, folder = {}, [], None
    for item in files:
        try:
            name, path = _member_path(
                config, content, pack, save, str(item.get("name") or ""), len(files) == 1
            )
        except MediaError as exc:
            raise Skip(exc.message + "，已保留源文件") from exc
        if path == pack:
            folder = own_folder(base, path, name)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            kept.append({"name": name, "reason": "不是普通文件"})
            continue
        if not path.exists():
            continue  # Never downloaded, or already removed.
        if path.resolve() != path:
            kept.append({"name": name, "reason": "路径经过链接重定向"})
            continue
        records[str(path)] = stamp(path)
    return base, pack, records, kept, folder


def _check_library(pack, roots):
    for raw in filter(None, roots):
        root = Path(raw).resolve()
        if pack.is_relative_to(root) or root.is_relative_to(pack):
            raise Skip("下载目录与媒体库或字体目录重叠，已保留源文件")


class _Downloader:
    """One qBittorrent connection and task list for the whole request."""

    def __init__(self, config):
        self.config = config
        self.client = None
        self.torrents = None
        self.error = None

    def load(self):
        if self.client is None and self.error is None:
            try:
                self.client = QBittorrent(self.config)
                self.torrents = self.client.torrents()
            except TransferError as exc:
                self.error = exc.message
        if self.error:
            raise Skip(self.error)
        return self.client, self.torrents


def _stopped_job(config, journal, torrents, roots):
    """Finish an automatic cleanup that stopped after it had removed the downloader task."""
    base, pack = _check_scope(
        config, pure_path(journal["content"]), journal["remote_hash"], torrents
    )
    if str(base) != journal["base"] or str(pack) != journal["pack"]:
        raise Skip("下载目录映射已变化，已保留源文件")
    _check_library(pack, roots)
    records, kept = {}, []
    for name, sig in journal["records"].items():
        path = Path(name)
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or not path.is_file() or path.resolve() != path or not same_stamp(stamp(path), sig):
            kept.append({"name": path.name, "reason": "文件在入库后有变化"})
            continue
        records[name] = sig
    return {"base": base, "pack": pack, "folder": journal.get("folder"), "records": records,
            "kept": kept, "hash": ""}


def _job(library, config, qb, c, row, roots):
    folder, tid = library.folder, row["id"]
    if config["mode"] != "live":
        base = (library.folder / "downloads").resolve()
        pack = base / tid
        if not pack.is_dir() or pack.is_symlink():
            raise Skip("没有可清理的文件")
        records = {
            str(p): stamp(p)
            for p in sorted(pack.rglob("*"))
            if p.is_file() and not p.is_symlink()
        }
        return {"base": base, "pack": pack, "records": records, "kept": [], "hash": ""}
    if row.get("cloud_phase") in cloud_jobs.LOCKED:
        raise Skip("正在交接文件或等待 qB 校验")
    if row["client"] == cloud_jobs.DIRECT:
        if row["cloud_phase"] != "ready":
            raise Skip("115 回传尚未完成")
        pack, files = cloud_jobs.direct_files(cloud_jobs.job_for(folder, tid), config)
        _check_library(pack, roots)
        records = {str(pack / f["name"]): stamp(pack / f["name"]) for f in files}
        return {"base": Path(config["download_root"]).resolve(), "pack": pack,
                "records": records, "kept": [], "hash": ""}
    if row["client"] != client_key(config):
        raise Skip(f"此任务属于另一个下载器连接，请在{settings_path('qb_url')}恢复原连接后再清理")
    client, torrents = qb.load()
    remote = controls.owned_remote(row, torrents)
    if remote is None:
        state, journal = _receipt(folder, JOURNAL, tid)
        if state == "pending" and isinstance(journal, dict):
            # The task was removed but the files were not: finish the earlier request.
            pack = Path(journal["pack"])
            records = {
                name: sig
                for name, sig in journal["records"].items()
                if Path(name).is_file() and same_stamp(stamp(name), sig)
            }
            return {
                "base": Path(journal["base"]),
                "pack": pack,
                "folder": journal.get("folder"),
                "records": records,
                "kept": [],
                "hash": "",
            }
        if lookup(torrents, load(row["hashes"]), row["tag"]):
            raise Skip("下载器里的这个任务不是由片库添加的，已保留源文件")
        if journal := stopped_journal(folder, tid):
            return _stopped_job(config, journal, torrents, roots)
        raise Skip("下载器中已找不到这个任务，无法确认源文件位置")
    progress = float(remote.get("progress") or 0)
    state = str(remote.get("state") or "")
    if progress < 1:
        raise Skip(f"下载尚未完成（{progress:.0%}）")
    if state == "missingFiles":
        raise Skip("下载器报告文件缺失，请先在下载器中处理")
    if state in UNSETTLED or state.startswith("checking"):
        raise Skip("下载器正在校验或移动文件，请稍后再试")
    base, pack, records, kept, own = _members(
        config, remote, client.files(remote["hash"]), torrents
    )
    _check_library(pack, roots)
    return {"base": base, "pack": pack, "folder": own, "records": records, "kept": kept,
            "hash": remote["hash"],
            "seeding": not state.startswith(("stopped", "paused"))}


def _recorded(folder, paths):
    """The files with a record of having been published, replaced or superseded."""
    paths, known = list(paths), set()
    with database(folder) as db:
        for start in range(0, len(paths), 400):
            chunk = paths[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for query in (
                f"SELECT source FROM writes WHERE phase='done' AND source IN ({marks})",
                f"SELECT source FROM published WHERE source IN ({marks})",
                f"SELECT source FROM episode_versions WHERE source IN ({marks})",
                f"SELECT source FROM replaced WHERE source IN ({marks})",
            ):
                known.update(r[0] for r in db.execute(query, chunk))
    return known


def _unarchived(job, known):
    """Every file about to go that has no record in the library, with the reason and whether
    this is the only copy: ``[{"path", "reason", "only"}]``. The ones that would have to be
    downloaded again come first, so the preview says all that the automatic cleanup holds back."""
    collected = {p["path"] for p in job["fonts"] if p["status"] != "failed"}
    found = []
    for path in job["delete"]:
        if path in known:
            continue
        label, suffix = _label(job, path), Path(path).suffix.lower()
        only = path not in job["linked"]
        if suffix in VIDEO_SUFFIXES:
            main = classify(label, None, job["owner"]["work"]) == "video"
            rank, reason = (0, "没有入库记录，像是正片") if main else (1, "没有入库记录")
        elif not only:
            continue  # The same file is still linked elsewhere, usually in the library.
        elif suffix in ARCHIVES or rar.is_volume(path):
            if path in collected and _only_fonts(path):
                continue
            rank, reason = 2, "压缩包没有归档，里面的文件不会另外保留"
        elif suffix in FONT_SUFFIXES and path in collected:
            continue
        elif suffix in IMAGES:
            rank, reason = 4, "图片没有入库"
        else:
            rank, reason = 3, "没有入库"
        if only:
            reason += "，这是唯一一份" if rank else "，这是唯一一份，删除后要重新下载"
        found.append(((not only, rank, -job["records"][path][2], label),
                      {"path": path, "reason": reason, "only": only}))
    return [entry for _, entry in sorted(found, key=lambda e: e[0])]


def _only_fonts(path):
    path = Path(path)
    try:
        names = _archive_files(path, tuple(map(tuple, [stamp(path)])))
    except (MediaError, OSError):
        return False
    return all(Path(n).suffix.lower() in FONT_SUFFIXES or disposable(n) for n in names)


def _published(order):
    rows = [r for r in (order["report"] or {}).get("rows") or () if isinstance(r, dict)]
    return {"done": sum(bool(r.get("published")) for r in rows), "total": len(rows)}


def _inspect(library, ids):
    config = library.config()
    mode = config["mode"]
    orders = {cid: library.collection(cid) for cid in ids}
    selected = set(ids)
    roots = [
        config.get(key)
        for key in ("tv_root", "movie_root", "tracking_root", "plex_tracking_root", "font_root")
    ] + [c["library_root"] for c in orders.values()]
    qb = _Downloader(config)
    jobs, skipped, items = {}, {}, []
    for cid, c in orders.items():
        item = {
            "id": cid,
            "title": c["work"]["title"],
            "transfers": [],
            "skipped": [],
            "clean": 0,
        }
        rows = list_transfers(library.folder, config, cid)
        if not rows:
            item["skipped"].append({"title": "", "reason": "这张片单没有下载任务"})
        for row in rows:
            tid = row["id"]
            if row["status"] == "retired":
                item["clean"] += 1
                continue
            if tid in jobs:
                item["transfers"].append(tid)
                continue
            try:
                if tid in skipped:
                    raise Skip(skipped[tid])
                if c["state"] in CONTROLS:
                    raise Skip("片单正在暂停、继续或删除，请稍后再试")
                if row["status"] == "retiring":
                    raise Skip("片库正在自动清理这个任务，请稍后再看")
                others = [
                    title
                    for other in _owners(library.folder, mode, tid)
                    if other not in selected and (title := _title(library, other))
                ]
                if others:
                    raise Skip(
                        "《" + "》《".join(others) + "》也在使用这个下载，请一起选择后再清理"
                    )
                job = _job(library, config, qb, c, row, roots)
            except (Skip, MediaError, TransferError) as exc:
                skipped[tid] = exc.message
                item["skipped"].append({"title": row["title"], "reason": exc.message})
                continue
            job.update(tid=tid, row=row, owner=c, title=row["title"])
            jobs[tid] = job
            item["transfers"].append(tid)
        items.append(item)
    for job in jobs.values():
        paths = list(job["records"])
        known = _recorded(library.folder, paths)
        job["fonts"], job["kept_fonts"] = _collect_fonts(library, config, job, dry_run=True)
        job["delete"] = {p: s for p, s in job["records"].items() if p not in job["kept_fonts"]}
        job["shared"], job["linked"] = 0, set()
        for name, sig in job["delete"].items():
            try:
                if os.stat(name).st_nlink > 1:
                    job["shared"] += sig[2]
                    job["linked"].add(name)
            except OSError:
                pass
        job["unarchived"] = _unarchived(job, known)
        job["unlinked"] = [
            f["path"] for f in job["unarchived"] if Path(f["path"]).suffix.lower() in VIDEO_SUFFIXES
        ]
    preview = {
        "token": token(
            [
                ids,
                sorted(
                    [tid, job["hash"], sorted(job["records"].items()), sorted(job["kept_fonts"])]
                    for tid, job in jobs.items()
                ),
            ]
        ),
        "transfers": len(jobs),
        "files": sum(len(j["delete"]) for j in jobs.values()),
        "bytes": sum(sig[2] for j in jobs.values() for sig in j["delete"].values()),
        "shared_bytes": sum(j["shared"] for j in jobs.values()),
        "free_bytes": sum(
            sig[2] for j in jobs.values() for sig in j["delete"].values()
        ) - sum(j["shared"] for j in jobs.values()),
        "font_root": bool(config.get("font_root")),
        "items": [],
    }
    for item in items:
        own = [jobs[tid] for tid in item.pop("transfers")]
        unlinked = [Path(p).name for j in own for p in j["unlinked"]]
        preview["items"].append(
            {
                **item,
                "ready": len(own),
                "files": sum(len(j["delete"]) for j in own),
                "bytes": sum(sig[2] for j in own for sig in j["delete"].values()),
                "unlinked": unlinked[:5],
                "unlinked_count": len(unlinked),
                "protected": [
                    {
                        "id": token([j["tid"], f["path"]]), "name": _label(j, f["path"]),
                        "bytes": j["records"][f["path"]][2], "reason": f["reason"], "only": f["only"],
                    }
                    for j in own
                    for f in j["unarchived"]
                ]
                + [
                    {"name": _label(j, p), "bytes": j["records"][p][2], "reason": reason}
                    for j in own
                    for p, reason in sorted(j["kept_fonts"].items())
                ]
                + [{**k, "bytes": None} for j in own for k in j["kept"]],
                "seeding": sum(j.get("seeding", False) for j in own),
                "published": _published(orders[item["id"]]),
                "fonts": sum(len(j["fonts"]) for j in own),
                "font_packages": [
                    {
                        "name": p["relative"],
                        "title": j["title"],
                        **{k: p[k] for k in ("status", "reason", "fonts", "duplicates")},
                    }
                    for j in own
                    for p in j["fonts"]
                ],
                "kept": sum(len(j["kept"]) + len(j["kept_fonts"]) for j in own),
            }
        )
    return preview, list(jobs.values())


def preview(library, raw_ids):
    ids = _ids(raw_ids)
    with library.guard:
        result, _ = _inspect(library, ids)
    return result


def _remove_tasks(config, jobs):
    """Remove the downloader tasks without their files; the files go after this."""
    live = [j for j in jobs if j["hash"]]
    if not live:
        return
    qb = QBittorrent(config)
    for job in live:
        try:
            qb.control("delete", job["hash"])
        except TransferError as exc:
            job["error"] = exc.message
    waiting = [j for j in live if not j.get("error")]
    for delay in (0, 0.2, 0.4, 0.8, 1.2):
        if not waiting:
            return
        if delay:
            time.sleep(delay)
        try:
            torrents = qb.torrents()
        except TransferError:
            continue
        waiting = [j for j in waiting if controls.owned_remote(j["row"], torrents)]
    for job in waiting:
        job["error"] = "下载器仍在移除任务，请稍后重试"


def _delete_files(job):
    base, pack = Path(job["base"]), Path(job["pack"])
    deleted, kept = {}, []
    for name, sig in job["delete"].items():
        path = Path(name)
        if not path.is_relative_to(pack):
            kept.append({"name": path.name, "reason": "不在这个任务的下载目录里，已保留"})
            continue
        label = path.name if path == pack else path.relative_to(pack).as_posix()
        try:
            _unlink_recorded(base, path, sig)
            deleted[name] = sig
        except FileNotFoundError:
            pass
        except MediaError:
            kept.append({"name": label, "reason": "确认后文件有变化，已保留"})
        except OSError:
            kept.append({"name": label, "reason": "无法删除，请检查下载目录的写入权限"})
    prune(job.get("folder") or pack)
    return deleted, kept


def _retire(folder, mode, job, deleted):
    tid = job["tid"]
    with transfer_db(folder, mode) as db:
        db.execute(
            "UPDATE transfers SET status='retired',progress=1,message=? WHERE id=?",
            (DONE_MESSAGE, tid),
        )
        for table in ("identities", "controlled_stops", "season_metadata_holds"):
            db.execute(f"DELETE FROM {table} WHERE transfer_id=?", (tid,))
    receipt = {
        "manual": True,
        "remote_hash": job["hash"],
        "pack": str(job["pack"]),
        "base": str(job["base"]),
        "records": deleted,
    }
    _receipt(folder, "source-cleanup", tid, receipt, "done")
    _receipt(folder, JOURNAL, tid, receipt, "done")


def _note(library, config, ids, jobs):
    """Bring each order's stored report in line with what the worker would compute."""
    mode = config["mode"]
    summary = []
    for cid in ids:
        c = library.collection(cid)
        own = [j for j in jobs if cid in j["owners"]]
        rows = list_transfers(library.folder, config, cid)
        status = {r["id"]: r for r in rows}
        report = dict(c["report"] or {})
        for transfer in report.get("transfers", []):
            row = status.get(transfer.get("id"))
            if row and row["status"] == "retired":
                transfer.update(status="retired", message=row["message"])
        cleaned = bool(rows) and all(r["status"] == "retired" for r in rows)
        if cleaned and mode == "live" and report:
            report["source_cleanup"] = summarize(
                [retired_result(library.folder, r["id"]) for r in rows]
            )
        done = [j for j in own if not j.get("error")]
        files = sum(len(j["deleted"]) for j in done)
        size = sum(sig[2] for j in done for sig in j["deleted"].values())
        kept = sum(len(j["kept_now"]) for j in done)
        failed = [j for j in own if j.get("error")]
        parts = []
        if done:
            parts.append(f"已手动清理 {files} 个下载源文件（{_size(size)}）")
        if kept:
            parts.append(f"保留 {kept} 个文件")
        if failed:
            parts.append(f"{len(failed)} 个任务未能清理：{failed[0]['error']}")
        with library.store.tx() as run:
            if report:
                run(
                    "UPDATE collections SET report=? WHERE id=?",
                    (dump_report(report), cid),
                )
            if cleaned:
                run("DELETE FROM retained_downloads WHERE collection=?", (cid,))
            if parts:
                library.log(run, cid, "cleanup", "，".join(parts))
        summary.append(
            {
                "id": cid,
                "title": c["work"]["title"],
                "files": files,
                "bytes": size,
                "kept": [k for j in done for k in j["kept_now"]],
                "errors": [{"title": j["title"], "reason": j["error"]} for j in failed],
            }
        )
    return summary


def run(library, raw_ids, expected, keep=None):
    """``keep`` 是预览里要留在下载目录的文件（``protected`` 里的 ``id``）。"""
    ids = _ids(raw_ids)
    keep = keep or []
    if not isinstance(keep, list) or not all(isinstance(i, str) for i in keep):
        raise HTTPException(422, "要保留的文件无效，请重新预览")
    if not isinstance(expected, str) or not expected:
        raise HTTPException(422, "请先预览要清理的源文件")
    config = library.config()
    mode = config["mode"]
    with library.working(), library.guard:
        # 响应丢失后重复提交：同一份预览已经清理完，直接给出当时的结果。
        state, saved = _receipt(library.folder, RESULTS, expected)
        if state == "done" and saved["ids"] == ids:
            return {**saved["result"], "repeated": True}
        result, jobs = _inspect(library, ids)
        if result["token"] != expected:
            raise CodedError(409, "CLEANUP_STALE", "下载内容已有变化，请重新确认要清理的文件")
        if not jobs:
            raise HTTPException(409, "没有可清理的源文件")
        spared = {
            f["path"] for job in jobs for f in job["unarchived"]
            if token([job["tid"], f["path"]]) in keep
        }
        if len(spared) != len(set(keep)):
            raise CodedError(409, "CLEANUP_STALE", "要保留的文件已有变化，请重新预览")
        for job in jobs:
            job["owners"] = _owners(library.folder, mode, job["tid"])
            # A pack the preview keeps stays even when it could be collected by now.
            packages, failed = _collect_fonts(library, config, job, dry_run=False)
            fonts = {**job["kept_fonts"], **failed, **{
                p: "按你的选择保留" for p in job["records"] if p in spared
            }}
            job["fonts"] = packages
            job["delete"] = {p: s for p, s in job["records"].items() if p not in fonts}
            job["kept_fonts"] = [
                {"name": Path(p).name, "reason": reason} for p, reason in sorted(fonts.items())
            ]
            if mode == "live":
                _receipt(
                    library.folder,
                    JOURNAL,
                    job["tid"],
                    {
                        "pack": str(job["pack"]),
                        "base": str(job["base"]),
                        "folder": job.get("folder"),
                        "records": job["delete"],
                    },
                    "pending",
                )
        if mode == "live":
            _remove_tasks(config, jobs)
        for job in jobs:
            job["deleted"], job["kept_now"] = {}, []
            if job.get("error"):
                continue
            deleted, kept = _delete_files(job)
            job["deleted"] = deleted
            job["kept_now"] = job["kept"] + job["kept_fonts"] + kept
            _retire(library.folder, mode, job, deleted)
            if mode == "live" and job["row"].get("cloud_kind") == "direct":
                cloud_jobs.cleanup_finished(library.folder, config, job["tid"])
        items = _note(library, config, ids, jobs)
        done = [j for j in jobs if not j.get("error")]
        outcome = {
            "files": sum(len(j["deleted"]) for j in done),
            "bytes": sum(sig[2] for j in done for sig in j["deleted"].values()),
            # 还有其他硬链接的文件删掉以后，磁盘空间不会变。
            "free_bytes": sum(
                sig[2]
                for j in done
                for name, sig in j["deleted"].items()
                if name not in j["linked"]
            ),
            "transfers": len(done),
            "failed": len(jobs) - len(done),
            "items": items,
        }
        if len(done) == len(jobs):
            _receipt(library.folder, RESULTS, expected, {"ids": ids, "result": outcome}, "done")
    for cid in ids:
        if library.runnable(cid):
            library.wake(cid)
    return outcome
