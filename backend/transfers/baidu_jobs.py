"""每个任务一份原子快照。已完成文件只读保留，停止监控不会删除网盘或本地文件。"""

import copy
import hashlib
import json
import os
import secrets
import stat
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from ..background import BackgroundService
from ..media.cleanup import _unlink_recorded
from ..media.core import MediaError
from . import baidu, cloud_jobs
from .torrents import TransferError

LOCK = threading.RLock()
RUNNING = {}
_JOBS_CACHE_LOCK = threading.Lock()
_JOBS_CACHE: dict[str, tuple[tuple, list[dict]]] = {}
_EMPTY_BACKOFF = (5, 15, 30, 60)


def _jobs_signature(folder: Path):
    try:
        entries = []
        with os.scandir(folder) as it:
            for e in it:
                if e.name.endswith(".json") and e.is_file():
                    st = e.stat()
                    entries.append((e.name, st.st_mtime_ns, st.st_size))
        entries.sort()
        return tuple(entries)
    except OSError:
        return None


def jobs(root, cid=None):
    folder = Path(root) / "baidu"
    sig = _jobs_signature(folder)
    if sig is None:
        return
    if not sig:
        with _JOBS_CACHE_LOCK:
            _JOBS_CACHE.pop(str(folder), None)
        return
    key = str(folder)
    with _JOBS_CACHE_LOCK:
        cached = _JOBS_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        loaded = cached[1]
    else:
        loaded = []
        for name, _, _ in sig:
            try:
                loaded.append(json.loads((folder / name).read_text("utf-8")))
            except (OSError, ValueError):
                continue
        with _JOBS_CACHE_LOCK:
            _JOBS_CACHE[key] = (sig, loaded)
    for job in loaded:
        if cid is None or job["cid"] == cid:
            yield copy.deepcopy(job)


def save(root, job):
    folder = Path(root) / "baidu"
    folder.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as f:
        json.dump(job, f)
    os.replace(f.name, folder / (job["id"] + ".json"))
    with _JOBS_CACHE_LOCK:
        _JOBS_CACHE.pop(str(folder), None)


def public(job):
    return {**{k: job[k] for k in ("id", "path", "message", "watch", "active", "subtitles")},
            "count": len(job["files"]), "choices": list(job["files"]) if job["subtitles"] else []}


def create(lib, cid, body):
    if not lib.runnable(cid):
        baidu.fail("请先恢复片单")
    disk = baidu.Disk(lib.folder)
    root = cloud_jobs.destination(lib.config())
    source = body.source.strip()
    code = body.code.strip()
    subtitles = body.subtitles
    ident = "baidu-" + secrets.token_hex(12)
    path = body.path
    receipt = None
    if source:
        disk.entries("")
        if source.startswith("https://bbs.acgrip.com/"):
            source, found = baidu.forum_share(source, lib.config())
            code = code or found
            subtitles = True
        if source.startswith("magnet:"):
            source = baidu.public_magnet(source, body.public_confirmed)
        elif not baidu.SHARE.fullmatch(source):
            baidu.fail("请填写有效的百度分享链接")
        # 仅记录来源摘要，链接内的提取码和磁力附加参数不进入持久状态。
        receipt = hashlib.sha256(source.split("?pwd=")[0].encode()).hexdigest()
        path = ident
    else:
        if not baidu.path_parts(path):
            baidu.fail("请选择文件或专用子目录")
        item = disk.query("get", path)
        if item["is_dir"] == body.single:
            baidu.fail("文件类型已变化，请重新选择")
        if body.single and Path(path).suffix.lower() not in (baidu.SUBS if subtitles else baidu.MEDIA):
            baidu.fail("不支持此文件类型")
    job = dict(id=ident, cid=cid, path=path, single=body.single and not source,
               subtitles=subtitles, watch=body.watch and not body.single and not source,
               receipt=receipt, root=root, account=disk.identity, files={}, pending={},
               active=True, due=0, message="等待网盘文件")
    if not source:
        with LOCK:
            return reuse(lib.folder, job) or register(lib.folder, job)
    # 串行操作独立的 PCS 工作目录。不要在网络请求期间持有本地任务锁。
    with baidu.PCS_LOCK:
        with LOCK:
            prior = reuse(lib.folder, job)
        if prior:
            return prior
        baidu.submit(source, code, body.public_confirmed, ident)
        return register(lib.folder, job)


def register(root, job):
    save(root, job)
    return public(job)


def reuse(root, job):
    for prior in jobs(root, job["cid"]):
        if prior["account"] != job["account"] or prior["subtitles"] != job["subtitles"]:
            continue
        if prior["path"] == job["path"] or (
            job["receipt"] and prior.get("receipt") == job["receipt"]
        ):
            if not prior["active"]:
                prior.update(active=True, watch=job["watch"], due=0, message="等待重新扫描")
                save(root, prior)
            return public(prior)


def stop(lib, cid, ident):
    with LOCK:
        for job in jobs(lib.folder, cid):
            if job["id"] == ident:
                if ident in RUNNING:
                    RUNNING[ident].set()
                _discard_partial(job)
                job.update(active=False, message="已停止回传，保留已导入文件")
                save(lib.folder, job)
                return public(job)
    baidu.fail("找不到此片单的百度任务")


def local(job, name):
    baidu.path_parts(name)
    path = Path(job["root"]) / ".hoshi-baidu" / job["id"] / name
    if path.resolve() != path:
        baidu.fail("本地目录包含符号链接")
    return path


def _part_dir(job):
    folder = Path(job["root"]) / ".hoshi-baidu" / ".parts"
    if folder.resolve() != folder:
        baidu.fail("本地临时目录包含符号链接")
    return folder


def _stamp(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _owned_part(job):
    record = job.get("partial")
    if not record or Path(record["file"]).name != record["file"]:
        return None
    path = _part_dir(job) / record["file"]
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and _stamp(st) == record["stamp"]:
        return path


def _discard_partial(job):
    with suppress(OSError, MediaError, TransferError):
        if path := _owned_part(job):
            _unlink_recorded(Path(job["root"]), path, job["partial"]["stamp"])
    job.pop("partial", None)


@contextmanager
def _partial_file(job, name, size, modified, active):
    # 只有来源版本和本地文件身份都能核对时才续传。无记录的旧临时文件原样保留。
    versioned = bool(modified) and not str(modified).startswith("0001-01-01")
    record = job.get("partial")
    path = _owned_part(job)
    if (versioned and path and record["name"] == name and record["size"] == size
            and record["modified"] == modified and 0 < record["stamp"][2] < size):
        tmp = path.open("r+b")
        st = os.fstat(tmp.fileno())
        if st.st_nlink != 1 or _stamp(st) != record["stamp"]:
            tmp.close()
            baidu.fail("本地临时文件已变化")
        job.pop("partial")
    else:
        _discard_partial(job)
        folder = _part_dir(job)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(dir=folder, suffix=".part", delete=False)
        path = Path(tmp.name)

    keep = False
    stamp = None
    try:
        with tmp:
            try:
                yield tmp, tmp.seek(0, os.SEEK_END)
            except OSError:
                keep = versioned and active()
                raise
            finally:
                # 异常中断时也要按文件描述符核对身份。磁盘故障时保留现场及原错误。
                with suppress(OSError):
                    tmp.flush()
                    stamp = _stamp(os.fstat(tmp.fileno()))
    finally:
        if stamp and keep and active() and 0 < stamp[2] < size:
            job["partial"] = dict(name=name, size=size, modified=modified, file=path.name, stamp=stamp)
        elif stamp:
            with suppress(OSError, MediaError):
                _unlink_recorded(Path(job["root"]), path, stamp)


def assets(root, config, cid):
    for job in jobs(root, cid):
        if job["subtitles"] or not job["files"]:
            continue
        if job["root"] != cloud_jobs.destination(config):
            baidu.fail("百度网盘下载目录已变更，请恢复原目录")
        files = []
        for name, entry in job["files"].items():
            path = local(job, name)
            if not path.is_file() or cloud_jobs.stamp(path) != entry["stamp"]:
                baidu.fail("百度网盘本地文件缺失或已变化，请核对下载目录")
            files.append({"name": name, "index": len(files), "size": entry["size"]})
        yield from cloud_jobs.direct_assets(
            {"id": job["id"], "title": Path(job["path"]).name},
            Path(job["root"]) / ".hoshi-baidu" / job["id"], files, False,
        )


class BaiduWorker(BackgroundService):
    thread_name = "baidu-import"
    failure_message = "百度网盘导入失败"

    def __init__(self, library):
        super().__init__()
        self.lib = library

    def _step(self):
        lib = self.lib
        for job in jobs(lib.folder):
            cid = job["cid"]
            if not job["active"] or job["due"] > time.time() or not lib.runnable(cid):
                continue
            original = len(job["files"])
            with LOCK:
                if not self.current(job):
                    continue
                cancel = RUNNING[job["id"]] = threading.Event()
            try:
                self.sync(job, cancel)
            except Exception as exc:
                # 网络异常可能包含签名地址，不能将异常文本或调用栈送入日志。
                job["message"] = (exc.message if isinstance(exc, TransferError) and exc.code == "BAIDU"
                                  else "回传失败，请检查授权、文件及剩余空间")
                job["message"] += "，稍后重试"
                self.record_error("BAIDU")
            if job.pop("_empty_listing", False):
                n = int(job.get("empty_polls") or 0) + 1
                job["empty_polls"] = n
                delay = 300 if (job["watch"] and job["files"]) else _EMPTY_BACKOFF[min(n - 1, len(_EMPTY_BACKOFF) - 1)]
            else:
                job.pop("empty_polls", None)
                delay = 300 if job["watch"] else 60
            job["due"] = time.time() + delay
            with LOCK:
                RUNNING.pop(job["id"], None)
                if not cancel.is_set() and self.current(job):
                    save(lib.folder, job)
                    if len(job["files"]) > original:
                        lib.wake(cid)
            return 0
        return 30

    def current(self, job):
        return not self.stopped.is_set() and self.lib.runnable(job["cid"]) and any(
            j["id"] == job["id"] and j["active"] for j in jobs(self.lib.folder, job["cid"])
        )

    def sync(self, job, cancel):
        disk = baidu.Disk(self.lib.folder)
        if disk.identity != job["account"] or cloud_jobs.destination(self.lib.config()) != job["root"]:
            baidu.fail("连接或下载目录已变更")
        listing = list(disk.files(job["path"], job["single"], job["subtitles"]))
        if not listing:
            job["message"] = "暂未发现可导入文件，将继续检查"
            job["_empty_listing"] = True
            return

        def active():
            return not (cancel.is_set() or self.stopped.is_set())

        complete = {}
        for remote, size, modified in listing:
            if not active():
                return
            name = Path(remote).name if job["single"] else remote.removeprefix(job["path"] + "/")
            dest = local(job, name)
            pending = job["pending"].get(name)
            if pending and dest.exists():
                if cloud_jobs.stamp(dest) != pending["stamp"]:
                    baidu.fail("未完成的本地文件已被替换")
                complete[name] = pending
            old = job["files"].get(name) or complete.get(name)
            if old:
                if old["size"] != size or old["modified"] != modified:
                    baidu.fail("发现同名文件变更，已保留原文件，请另选目录")
                continue
            if job["subtitles"] and size > 36 * 1024**2:
                baidu.fail("单份字幕包不能超过 36 MiB")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                baidu.fail("本地存在未登记的同名文件，已停止写入")
            with _partial_file(job, name, size, modified, active) as (tmp, offset):
                disk.fetch(remote, size, modified, tmp, active, offset=offset)
                tmp.flush()
                os.fsync(tmp.fileno())
                with LOCK:
                    if cancel.is_set() or not self.current(job):
                        return
                    part = Path(tmp.name)
                    st = os.fstat(tmp.fileno())
                    if (st.st_nlink != 1 or st.st_size != size or part.resolve() != part
                            or cloud_jobs.stamp(part) != _stamp(st)):
                        baidu.fail("本地临时文件已变化")
                    # 先记下临时文件的身份，重启后只认自己已完成的硬链接。
                    entry = dict(size=size, modified=modified, stamp=_stamp(st))
                    job["pending"][name] = entry
                    job["message"] = f"回传中，已下载 {len(job['pending'])} 个文件"
                    save(self.lib.folder, job)
                    os.link(part, dest)
                    complete[name] = entry
        if complete.keys() != job["pending"].keys():
            baidu.fail("下载期间云端清单发生变化")
        _discard_partial(job)
        job["files"].update(complete)
        job["pending"].clear()
        if job["subtitles"]:
            job["message"] = "字幕已下载，请选择文件生成整季预览"
        else:
            job["message"] = "正在监控新增文件" if job["watch"] else "已回传，交由片单整理"
        job["active"] = job["watch"]
