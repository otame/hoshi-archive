"""The cloud worker streams files outside Library.guard. Never block normal BT polling."""

import hashlib
import logging
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

import requests

from ..background import BackgroundService
from ..media.core import MediaError
from ..settings_ui import settings_path
from . import acceleration, cloud_jobs, controls, openlist, service
from .cloud_jobs import LOCKED, destination, job_for, local_path, stamp, update
from .commands import command, protect_links
from .openlist import fail, retry
from .store import db, dumps, load
from .torrents import TransferError

log = logging.getLogger(__name__)
# 低风控并发：最多 2 路并发单连接回传（不对单文件多段 Range 切分），进度每 2.5 秒落库一次。
_DATA_WORKERS = 2
_PROGRESS_INTERVAL = 2.5


class Interrupted(Exception):
    pass


class Pace:
    """回传一个文件的时间花在哪：排队、网络、读写本地文件、数据库、等锁。片库页变慢时，
    和 /collections 的 Server-Timing 对着看，就知道是不是互相在等。"""

    def __init__(self, queued):
        self.spent = Counter(queue=max(0.0, queued))
        self.started = time.monotonic()

    @contextmanager
    def on(self, part):
        begun = time.monotonic()
        try:
            yield
        finally:
            self.spent[part] += time.monotonic() - begun

    def report(self, size):
        total = time.monotonic() - self.started
        spent = self.spent
        network = max(0.0, total - spent["disk"] - spent["database"] - spent["lock"])
        log.info(
            "115 回传 %.1f MiB：排队 %.1f 秒，下载 %.1f 秒，读写文件 %.1f 秒，数据库 %.1f 秒，等锁 %.1f 秒",
            size / 2**20, spent["queue"], network, spent["disk"], spent["database"], spent["lock"],
        )


class CloudWorker(BackgroundService):
    thread_name = "openlist"
    failure_message = "115 下载线程异常"

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.root = library.folder
        self._next_cleanup = 0
        self.pace = Pace(0)
        self._sync_lock = threading.Lock()
        self._active_syncs: set[str] = set()
        self._sync_futures = set()
        self._sync_pool = ThreadPoolExecutor(
            max_workers=_DATA_WORKERS, thread_name_prefix="openlist-data"
        )

    def close(self, timeout=None):
        super().close(timeout)
        with self._sync_lock:
            futures = list(self._sync_futures)
        deadline = time.monotonic() + (timeout if timeout is not None else 10)
        for fut in futures:
            left = max(0.0, deadline - time.monotonic())
            try:
                fut.result(timeout=left)
            except Exception:
                pass
        self._sync_pool.shutdown(wait=False)

    def _run_sync_async(self, job):
        tid = job["transfer_id"]
        try:
            self.run_one(job)
        finally:
            with self._sync_lock:
                self._active_syncs.discard(tid)
            self.wake_event.set()

    def _cleanup(self):
        # Include previously completed jobs and boosts that qB overtook. This
        # worker is the only writer of .part files, so no stream is open here.
        self._next_cleanup = time.monotonic() + 600
        try:
            staging = Path(destination(self.library.config())) / ".hoshi115"
            if staging.resolve() != staging or not staging.is_dir():
                return
            tids = [p.name for p in staging.iterdir()]
        except (OSError, RuntimeError, TransferError):
            return
        for tid in tids:
            if self.stopped.is_set():
                return
            with command(self.library, tid):
                cloud_jobs.cleanup_finished(self.root, self.library.config(), tid)

    def _step(self):
        if time.monotonic() >= self._next_cleanup:
            self._cleanup()
        with db(self.root, "live") as con:
            rows = con.execute(
                """SELECT j.transfer_id, l.collection FROM cloud_jobs j
                JOIN links l ON j.transfer_id=l.transfer_id JOIN transfers t ON t.id=j.transfer_id
                WHERE j.due<=? AND (
                    (j.phase NOT IN ('failed','ready','cancelled','review')
                     AND t.status NOT IN ('retired','retiring','ready'))
                    OR (j.kind='direct' AND j.phase='ready' AND j.verify_local=1 AND t.status='ready'))
                ORDER BY j.phase IN ('checking','installing','restoring') DESC, j.due, j.rowid""",
                (time.time(),),
            ).fetchall()
        with self._sync_lock:
            active_syncs = set(self._active_syncs)
            slots_free = _DATA_WORKERS - len(active_syncs)
        dispatched = False
        for found in rows:
            tid = found["transfer_id"]
            if tid in active_syncs or not self.library.runnable(found["collection"]):
                continue
            job = job_for(self.root, tid)
            if not job:
                continue
            full_job = {**job, "collection": found["collection"]}
            if job["phase"] == "ready" and job["verify_local"]:
                self._verify_local(full_job)
                return 0
            if job["phase"] in (*cloud_jobs.FINISHED, "review"):
                continue
            # 守护线程运行时将耗时回传（sync）卸载到 2 路数据线程池，控制面可继续提交/轮询/交接。
            if job["phase"] == "sync" and self.thread is not None:
                if slots_free <= 0:
                    continue
                with self._sync_lock:
                    if tid in self._active_syncs or len(self._active_syncs) >= _DATA_WORKERS:
                        continue
                    self._active_syncs.add(tid)
                    fut = self._sync_pool.submit(self._run_sync_async, full_job)
                    self._sync_futures.add(fut)
                    fut.add_done_callback(lambda f: self._sync_futures.discard(f))
                    slots_free -= 1
                dispatched = True
                continue
            self.run_one(full_job)
            return 0
        return 0 if dispatched else 3

    def _verify_local(self, job):
        """复查入库发现的暂存文件异常。磁盘检查不占用下载指令锁或写事务。"""
        from ..media.subtitles import database

        tid = job["transfer_id"]
        cfg = self.library.config()
        with db(self.root, "live") as con:
            con.execute(
                """UPDATE cloud_jobs SET due=? WHERE transfer_id=? AND phase='ready' AND verify_local=1""",
                (time.time() + 60, tid),
            )
        error = None
        try:
            # 挂载消失后可能只剩空的下载根目录，不能认定文件已丢失。
            if not (Path(job["root"]) / ".hoshi115").is_dir():
                return
            cloud_jobs.direct_files(job, cfg)
        except OSError:
            return
        except TransferError as exc:
            if exc.code != "CLOUD115" or exc.field:
                return
            error = exc.message

        with command(self.library, tid):
            if (
                self.stopped.is_set()
                or cfg != self.library.config()
                or not self.library.runnable(job["collection"])
            ):
                return
            if not self.library.work.acquire(blocking=False):
                return
            try:
                if error:
                    with database(self.root) as operations:
                        if operations.execute(
                            "SELECT 1 FROM episode_versions WHERE transfer_id=? AND state='installed' LIMIT 1",
                            (tid,),
                        ).fetchone():
                            return  # 已发布的硬链接或副本不能交给重试、切换下载器处理。
                with db(self.root, "live") as con:
                    changed = con.execute(
                        """UPDATE cloud_jobs SET verify_local=0,phase=?,message=?
                           WHERE transfer_id=? AND phase='ready' AND verify_local=1 AND manifest=?
                             AND EXISTS (SELECT 1 FROM transfers WHERE id=? AND status='ready' AND client=?)""",
                        ("failed" if error else "ready", error or job["message"], tid,
                         job["manifest"], tid, cloud_jobs.DIRECT),
                    )
                    if error and changed.rowcount:
                        con.execute("UPDATE transfers SET status='blocked',message=? WHERE id=?", (error, tid))
            finally:
                self.library.work.release()
        self._wake(job)

    def _alive(self, job):
        with db(self.root, "live") as con:
            current = con.execute(
                """SELECT j.phase,j.account FROM cloud_jobs j
                JOIN transfers t ON j.transfer_id=t.id WHERE j.transfer_id=?
                AND t.status NOT IN ('retiring','retired','ready')""",
                (job["transfer_id"],),
            ).fetchone()
        if (
            self.stopped.is_set()
            or not current
            or current["phase"] != job["phase"]
            or current["account"] != job["account"]
            or not self.library.runnable(job["collection"])
        ):
            raise Interrupted
        if job["root"] != destination(self.library.config()):
            fail(f"下载目录已改变，已停止回传，请在{settings_path('download_root')}核对下载目录")
        if job["phase"] not in LOCKED and openlist.read(self.root).get("id") != job["account"]:
            fail(f"OpenList 连接已改变，请在{settings_path('url')}核对后手动重试")

    def _wake(self, job):
        downloads = getattr(self.library, "downloads", None)
        if downloads:
            downloads.wake()
        else:
            self.library.wake(job["collection"])

    def _move(self, job, **changes):
        waiting = time.monotonic()
        with command(self.library, job["transfer_id"]), self.library.guard:
            self.pace.spent["lock"] += time.monotonic() - waiting
            with self.pace.on("database"):
                self._alive(job)
                update(self.root, job["transfer_id"], attempts=0, **changes)
        self._wake(job)

    def _handover(self, job, files=None):
        """仅在真正交接文件时独占任务。慢速检查、停种、校验均不占用片库锁。"""
        tid = job["transfer_id"]
        with command(self.library, tid), protect_links(self.library, tid):
            self._alive(job)
            cfg = self.library.config()
            rows = service.list_transfers(self.root, cfg, job["collection"])
            row = next((r for r in rows if r["id"] == tid), None)
            if not row:
                return
            if job["phase"] in LOCKED:
                acceleration.finish(self.root, cfg, row, job)
            else:
                qb, _ = acceleration.inspect(self.root, cfg, row)
                with self.library.guard:
                    # 核对期间用户可能已暂停。落库后用户操作将收到交接中的提示。
                    self._alive(job)
                    if cfg != self.library.config():
                        raise Interrupted
                    update(self.root, tid, phase="installing", message="正在暂停 qB 并核对文件")
                acceleration.install(self.root, cfg, row, job, files, qb)
        self._wake(job)

    def run_one(self, job):
        tid = job["transfer_id"]
        try:
            if job["phase"] in LOCKED:
                self._handover(job)
                return
            self._alive(job)
            cfg = self.library.config()
            row = next(
                (
                    r
                    for r in service.list_transfers(self.root, cfg, job["collection"])
                    if r["id"] == tid
                ),
                None,
            )
            if not row:
                return
            connection = openlist.read(self.root)
            if connection.get("id") != job["account"]:
                fail(f"OpenList 连接已改变，请在{settings_path('url')}核对后手动重试")
            client = openlist.Client(connection)
            if job["kind"] == "boost":
                if job["phase"] == "queued":
                    acceleration.inspect(self.root, cfg, row)
                else:
                    acceleration.check_active(self.root, cfg, row)
            if job["phase"] == "sync":
                self._sync(client, job, cfg, row)
            else:
                self._cloud(client, job, cfg, row)
        except Interrupted:
            return
        except TransferError as exc:
            transient = exc.code == "CLOUD_RETRY" or exc.status >= 500
            self._error(job, exc.message, transient, wait=exc.code == "CLOUD_WAIT", code=exc.code)
        except (OSError, requests.RequestException) as exc:
            self._error(
                job, "115 回传中断，请检查网络、磁盘空间及写入权限", True, code=type(exc).__name__
            )
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            self._error(
                job, "OpenList 或 qB 返回了不完整的数据，请核对任务", False, code="INVALID_RESPONSE"
            )

    def _error(self, job, message, transient, wait=False, *, code=""):
        """wait: qB is fetching metadata or moving files. Do not use up retries."""
        tid = job["transfer_id"]
        with command(self.library, tid):
            current = job_for(self.root, tid)
            if (
                not current
                or current["phase"] in cloud_jobs.FINISHED
                or current["account"] != job["account"]
                or (current["phase"] != job["phase"] and current["phase"] not in LOCKED)
            ):
                return
            if current["phase"] == "queued" and job["submitted"] != current["submitted"]:
                return
            n = current["attempts"] + 1
            if wait:
                update(self.root, tid, message=message, due=time.time() + 10)
                if current["message"] == message:
                    # 等待状态没变时，不让每个单集都重复唤醒整张片单。
                    return
            elif current["phase"] in LOCKED or (transient and n <= 5):
                update(
                    self.root,
                    tid,
                    message=message,
                    attempts=n,
                    due=time.time() + min(120, 2 ** min(n, 7)),
                )
            else:
                failure = {
                    "stage": current["phase"],
                    "code": code,
                    "expected": current["total"],
                    "actual": current["done"],
                }
                update(self.root, tid, message=message, phase="failed", failure=dumps(failure))
        self._wake(job)

    @staticmethod
    def _offline_poll_delay(elapsed):
        """渐进式 115 离线轮询：秒传资源 2s 内即刻进入回传，长任务再逐步拉长到 15s。"""
        if elapsed < 10:
            return 2
        if elapsed < 30:
            return 4
        if elapsed < 90:
            return 8
        return 15

    def _cloud(self, client, job, cfg, row):
        now = time.time()
        task = client.find(job) if job["submitted"] else None
        if job["phase"] == "queued":
            if task and int(task["state"]) in (4, 7):
                task = None
            if not task:
                client.prepare(job)
            # Persist intent before the POST. Only a manual retry may issue a new one.
            with command(self.library, job["transfer_id"]):
                self._move(
                    job,
                    phase="cloud",
                    message="等待 OpenList 确认任务",
                    submitted=now,
                    remote_id=task["id"] if task else "",
                    due=now + 2,
                )
                job.update(phase="cloud", submitted=now, remote_id=task["id"] if task else "")
                if not task:
                    task = client.submit(job)
        if not task:
            if now - job["submitted"] > cloud_jobs.SUBMIT_GRACE:
                fail("OpenList 尚未确认提交，请先在云端核对，再手动重试")
            self._move(job, due=now + self._offline_poll_delay(now - job["submitted"]))
            return
        if task["id"] != job["remote_id"]:
            self._move(job, remote_id=task["id"])
        status = int(task["state"])
        if status in (4, 7):
            if status == 4:
                fail("115 离线任务已取消，没有回传任何文件", "OFFLINE_CANCELLED")
            fail(
                "115 离线任务失败，没有回传任何文件。原因请在 OpenList 的任务详情里查看，"
                "可能是资源无法下载或离线配额不足",
                "OFFLINE_FAILED",
            )
        if status != 2:
            if now - job["submitted"] > 1200:
                fail("115 云下载已等待 20 分钟，云端任务保留，可稍后重试")
            self._move(
                job,
                cloud_progress=min(1, max(0, float(task.get("progress") or 0) / 100)),
                message="OpenList 正在执行 115 云下载",
                due=now + self._offline_poll_delay(now - job["submitted"]),
            )
            return
        files = client.manifest(job["folder"], task)
        if job["kind"] == "boost":
            _, selected = acceleration.inspect(self.root, cfg, row)
            files = acceleration.match(files, selected)
            if job["rejected"] and cloud_jobs.manifest_digest(files) == job["rejected"]:
                fail(
                    "115 上还是上次那批文件，它们回传后没有通过 qB 校验，不再重复回传。原 qB 任务继续下载",
                    "SAME_FILES",
                )
        total = sum(f["size"] for f in files)
        self._move(
            job,
            phase="review" if job["kind"] == "direct" else "sync",
            message="115 云下载完成，核对文件清单",
            cloud_progress=1,
            total=total,
            manifest=dumps(files),
            # 同批单集先逐个提交，回传排在已经到期的任务后面。
            due=now,
        )
        if job["kind"] == "direct":
            controls.record_size(self.root, "live", job["transfer_id"], 0, total)
        elif job["journal"] == "[]":
            # qB may have finished files since the last attempt. What was staged for them
            # is in no manifest from here on, so nothing would ever remove it.
            wanted = {f["target"] for f in files} | {f["sha1"] for f in files if f.get("sha1")}
            with suppress(OSError, MediaError, KeyError, TypeError):
                cloud_jobs.discard_staged(job, [
                    f for f in load(job["manifest"])
                    if f["target"] not in wanted and f.get("sha1") not in wanted
                ])

    def _sync(self, client, job, cfg, row):
        files = load(job["manifest"])
        done = 0
        pending = []
        for idx, item in enumerate(files):
            self._alive(job)
            path = local_path(job, "files/" + item.get("target", item["name"]))
            if not item.get("stamp") or not path.is_file() or stamp(path) != item["stamp"]:
                pending.append((idx, item, path))
            else:
                done += item["size"]
        if not pending:
            if job["kind"] == "direct":
                self._move(job, phase="ready", message="本地文件 SHA-1 校验通过")
            else:
                self._handover(job, files)
            return
        # 守护模式下 direct 多文件任务最多并行 2 个文件（每文件仍为单连接顺序流），降低风控风险同时提速。
        if job["kind"] == "direct" and self.thread is not None and len(pending) >= 2:
            self._sync_parallel_direct(client, job, row, files, pending, done)
            return
        idx, item, path = pending[0]
        self.pace = Pace(time.time() - job["due"] if job["due"] else 0)
        self._download(client, job, item, path, done)
        item["stamp"] = stamp(path)
        self._move(
            job,
            manifest=dumps(files),
            message="正在从 115 回传至本地",
            done=done + item["size"],
            due=time.time(),
        )
        if job["kind"] == "direct":
            controls.record_size(
                self.root, "live", row["id"], done + item["size"], job["total"]
            )
        self.pace.report(item["size"])
        # boost 保留单步交接边界；direct 仅在还有剩余文件时让行，最后一个文件完成后直接就绪。
        if job["kind"] != "direct" or len(pending) > 1:
            return
        self._move(job, phase="ready", message="本地文件 SHA-1 校验通过")

    def _sync_parallel_direct(self, client, job, row, files, pending, initial_done):
        """Low-risk 2-file concurrent streaming for direct 115 multi-file downloads."""
        lock = threading.Lock()
        completed_bytes = initial_done
        inflight_offsets: dict[int, int] = {}
        last_db_push = [time.monotonic()]
        first_error: list[BaseException] = []

        def report_progress(idx, offset):
            now = time.monotonic()
            with lock:
                inflight_offsets[idx] = offset
                if now - last_db_push[0] < _PROGRESS_INTERVAL:
                    return
                last_db_push[0] = now
                total_done = completed_bytes + sum(inflight_offsets.values())
            self._alive(job)
            update(
                self.root,
                job["transfer_id"],
                done=total_done,
                message="正在从 115 回传至本地",
            )
            controls.record_size(self.root, "live", job["transfer_id"], total_done, job["total"])

        def worker(entry):
            nonlocal completed_bytes
            idx, item, path = entry
            if first_error:
                return
            try:
                self._download(
                    client, job, item, path, initial_done,
                    on_progress=lambda off: report_progress(idx, off),
                )
                file_stamp = stamp(path)
                with lock:
                    inflight_offsets.pop(idx, None)
                    item["stamp"] = file_stamp
                    completed_bytes += item["size"]
                    snapshot = dumps(files)
                    total_done = completed_bytes + sum(inflight_offsets.values())
                self._move(
                    job,
                    manifest=snapshot,
                    message="正在从 115 回传至本地",
                    done=total_done,
                    due=time.time(),
                )
                controls.record_size(self.root, "live", row["id"], total_done, job["total"])
            except BaseException as exc:
                with lock:
                    if not first_error:
                        first_error.append(exc)

        with ThreadPoolExecutor(max_workers=_DATA_WORKERS, thread_name_prefix="openlist-file") as pool:
            list(pool.map(worker, pending))
        if first_error:
            raise first_error[0]
        self._move(job, phase="ready", message="本地文件 SHA-1 校验通过")

    def _download(self, client, job, item, path, done, *, on_progress=None):
        part = local_path(job, "parts/" + item["sha1"] + ".part")
        path.parent.mkdir(parents=True, exist_ok=True)
        part.parent.mkdir(parents=True, exist_ok=True)
        existing = path.exists()
        source = path if existing else part
        if source.exists() and (source.stat().st_nlink != 1 or not source.is_file()):
            fail("暂存文件已由其他程序使用")
        size = item["size"]
        digest = hashlib.sha1()
        offset = 0
        last = time.monotonic()
        if source.exists():
            with source.open("rb") as fp:
                while True:
                    with self.pace.on("disk"):
                        if not (chunk := fp.read(2**20)):
                            break
                        digest.update(chunk)
                    offset += len(chunk)
                    if time.monotonic() - last > _PROGRESS_INTERVAL:
                        self._alive(job)
                        last = time.monotonic()
        if existing:
            if offset == size and digest.hexdigest() == item["sha1"]:
                return
            fail("暂存目录已有不同文件，已保留供核对")
        if offset > size:
            fail("未完成文件超过预期大小，请核对暂存目录")
        with part.open("ab") as fp:
            if offset < size:
                url = client.download_url(job["folder"], item)
                for chunk in openlist.stream(url, offset, size, base=client.url):
                    if chunk is None:
                        fp.truncate(0)
                        digest = hashlib.sha1()
                        offset = 0
                        continue
                    if offset + len(chunk) > size:
                        fail("115 回传超出预期文件大小")
                    with self.pace.on("disk"):
                        fp.write(chunk)
                        digest.update(chunk)
                    offset += len(chunk)
                    if on_progress is not None:
                        on_progress(offset)
                    elif time.monotonic() - last > _PROGRESS_INTERVAL:
                        with self.pace.on("database"):
                            self._alive(job)
                            update(
                                self.root,
                                job["transfer_id"],
                                done=done + offset,
                                message="正在从 115 回传至本地",
                            )
                            if job["kind"] == "direct":
                                controls.record_size(
                                    self.root, "live", job["transfer_id"], done + offset, job["total"]
                                )
                        last = time.monotonic()
            with self.pace.on("disk"):
                fp.flush()
                os.fsync(fp.fileno())
        self._alive(job)
        if offset < size:
            retry()
        if digest.hexdigest() != item["sha1"]:
            part.unlink()
            fail("115 文件 SHA-1 不匹配，已丢弃本次临时文件")
        os.replace(part, path)
