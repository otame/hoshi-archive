"""下载器的三条独立执行路径。队列和核对结果在下载库，Event 只用来缩短等待。"""

import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from threading import Event, Lock

from ..background import BackgroundService, track_writer
from . import cloud_jobs, controls, service
from .client import fetch_torrents
from .commands import command, protect_links
from .store import db, dumps, load
from .torrents import TransferError

# 下载器连不上时的重试间隔：5、10、20、40、60 秒。
_RETRY, _RETRY_MAX = 5, 60


class LoginGuard:
    """API Key 被拒绝后，后台停一段时间再试，每次更久。

    qB 默认连续认证失败 5 次就封禁来源地址，不能按同步的节奏反复请求。同步、指令、核对和
    源文件清理共用这一份等待期。保存设置、连接测试通过或手动重新检查后立即再试。用户直接
    操作下载器的请求不经过这里。
    """

    _FIELDS = ("qb_url", "qb_api_key")
    _HOLD, _HOLD_MAX = 60, 3600

    def __init__(self, clock):
        self.clock = clock
        self._lock = Lock()
        self.clear()

    def clear(self):
        with self._lock:
            self._account = self._error = None
            self._until = self._count = 0

    @contextmanager
    def watch(self, config):
        """包住后台对下载器的访问。还在等待期内就直接报上次的错误，不发请求。"""
        with self._lock:
            if self._held(config):
                raise self._error.with_traceback(None)
        try:
            yield
        except TransferError as exc:
            if exc.code == "AUTH_REQUIRED":
                self._refuse(config, exc)
            raise

    def remaining(self, config):
        """等待期还剩几秒，不在等待期内时是 0。"""
        with self._lock:
            return self._until - self.clock.monotonic() if self._held(config) else 0

    def _refuse(self, config, exc):
        with self._lock:
            if self._held(config):
                return  # 几个线程同时被拒绝，只算一次。
            account = self._of(config)
            self._count = self._count + 1 if account == self._account else 1
            self._account, self._error = account, exc
            hold = min(self._HOLD_MAX, self._HOLD * 5 ** (self._count - 1))
            self._until = self.clock.monotonic() + hold

    def _held(self, config):
        return self.clock.monotonic() < self._until and self._account == self._of(config)

    def _of(self, config):
        return tuple(config.get(k) for k in self._FIELDS)


class Downloads:
    def __init__(self, library, cloud_worker=None):
        self.library = library
        self.cloud_worker = cloud_worker
        self.login = LoginGuard(library.clock)
        self.commands = Commands(self)
        self.sync = Sync(self)
        self.review = Review(self)
        self.services = (self.commands, self.sync, self.review)

    def start(self):
        for worker in self.services:
            worker.start()

    def close(self):
        for worker in self.services:
            worker.signal_stop()
        for worker in self.services:
            worker.close()

    def wake(self):
        for worker in self.services:
            worker.wake_event.set()
        if self.cloud_worker is not None:
            self.cloud_worker.wake_event.set()
        self.library.download_events.wake_event.set()

    def step(self):
        """未启动后台线程时，同步完成一轮提交、观测、核对和由此产生的启停。"""
        if any(s.thread is not None or s.stopped.is_set() for s in self.services):
            return
        self.commands.run(manual=True)
        self.sync._step()
        self.review.run(manual=True)
        self.commands.run(manual=True, controls_only=True)


class _Worker(BackgroundService):
    join_timeout = 60

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.library = owner.library
        self.root = self.library.folder
        self.mode = self.library.default["mode"]
        self.misses = 0

    def retry_delay(self, config):
        """访问下载器失败后隔多久再试。唤醒仍会立即重试，只有认证失败必须等。"""
        if held := self.owner.login.remaining(config):
            return held
        self.misses += 1
        return min(_RETRY_MAX, _RETRY << min(self.misses - 1, 4))

    def close_pool(self, pool, jobs, timeout):
        """停下线程和它的线程池。限时关闭时两者共用 ``timeout``，到点不再等。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        stopped = BackgroundService.close(self, timeout)
        pool.shutdown(wait=deadline is None, cancel_futures=True)
        if deadline is None:
            return stopped
        pending = [f for f in list(jobs.values()) if not f.done()]
        return stopped and not wait(pending, max(0.0, deadline - time.monotonic())).not_done

    def notify(self):
        self.library.download_events.wake_event.set()

    def active(self):
        return {r["id"] for r in self.library.store.all(
            "SELECT id FROM collections WHERE state='active' AND cancelled=0"
        )}


class Commands(_Worker):
    thread_name = "download-commands"
    failure_message = "执行下载指令失败"
    release_parallelism = 3

    def __init__(self, owner):
        super().__init__(owner)
        self.starting = {}
        self.release_pool = ThreadPoolExecutor(
            max_workers=self.release_parallelism, thread_name_prefix="release"
        )

    def close(self, timeout=None):
        return self.close_pool(self.release_pool, self.starting, timeout)

    def _step(self):
        for tid, future in list(self.starting.items()):
            if future.done():
                del self.starting[tid]
                if code := future.result():
                    self.record_error(code)
        return self.run()

    def run(self, *, manual=False, controls_only=False):
        if not controls_only and self.library.retry_control():
            return 0
        if self.mode == "demo":
            return self.library.control_delay()
        with db(self.root, self.mode) as conn:
            rows = conn.execute("""
                SELECT t.id,t.status,t.client,t.remote_hash,l.collection,o.action
                FROM transfers t JOIN links l ON l.transfer_id=t.id
                LEFT JOIN transfer_observations o ON o.transfer_id=t.id
                LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
                WHERE t.status NOT IN ('retired','retiring')
                  AND t.client<>? AND COALESCE(j.phase,'') NOT IN ('checking','installing','restoring')
                  AND (o.action IS NOT NULL OR t.status='queued')
                ORDER BY o.action IS NULL,t.rowid""", (cloud_jobs.DIRECT,)).fetchall()
        if not rows:
            return self.library.control_delay()
        cfg = self.library.config()
        active = self.active()
        pending = {r["id"]: r for r in rows if r["collection"] in active
                   and (not controls_only or r["action"])}
        if not pending:
            return self.library.control_delay()
        try:
            client = service.client_key(cfg)
            pending = {tid: r for tid, r in pending.items() if r["client"] == client}
            # 放行前需再查已选文件。共用清单线程池，慢请求不能挡住其他集的提交和放行。
            for tid, row in list(pending.items()):
                if row["action"] not in ("start", "files") or row["status"] == "queued":
                    continue
                del pending[tid]
                if self.stopped.is_set():
                    break
                if manual:
                    if code := self._release(tid, cfg, row["remote_hash"]):
                        self.record_error(code)
                elif tid not in self.starting and len(self.starting) < self.release_parallelism:
                    future = self.release_pool.submit(self._release, tid, cfg, row["remote_hash"])
                    track_writer(self.root, future)
                    self.starting[tid] = future
                    future.add_done_callback(lambda _: self.wake_event.set())
            if not pending:
                return self.library.control_delay()
            # 批量查一次远端，每条指令仍须在自己的锁内重读意图、归属和控制状态。
            batch = list(pending) if manual else list(pending)[:24]
            batch_rows = [pending[tid] for tid in batch]
            need_all = any(
                r["status"] == "queued" or not r["remote_hash"] for r in batch_rows
            )
            with self.owner.login.watch(cfg):
                qb = service.QBittorrent(cfg)
                torrents = (
                    qb.torrents()
                    if need_all
                    else fetch_torrents(qb, [r["remote_hash"] for r in batch_rows])
                )
            self.misses = 0
        except TransferError as exc:
            from .observations import sync_failed

            self.record_error(exc.code)
            sync_failed(self.root, pending, exc.code)
            return min(self.retry_delay(cfg), self.library.control_delay())
        for tid in batch:
            if self.stopped.is_set():
                break
            try:
                with command(self.library, tid), protect_links(self.library, tid):
                    self._execute(tid, cfg, qb, torrents)
            except TransferError as exc:
                self.record_error(exc.code)
                # 失败的启停留待下轮观测重新决定，绝不把提交中改回排队。
                self._clear_action(tid, retry=True)
        self.owner.sync.wake_event.set()
        self.notify()
        return 0 if len(pending) > len(batch) else min(5, self.library.control_delay())

    def _release(self, tid, cfg, remote_hash):
        from .review import _manifest, skipped_names

        try:
            with db(self.root, self.mode) as conn:
                row = conn.execute(
                    "SELECT manifest FROM transfer_observations WHERE transfer_id=?", (tid,)
                ).fetchone()
            if self.stopped.is_set() or cfg != self.library.config():
                return
            with self.owner.login.watch(cfg):
                qb = service.QBittorrent(cfg)
                files = _manifest(
                    qb.files(remote_hash), ready=False, skipped=skipped_names(row and row[0])
                )
            with command(self.library, tid), protect_links(self.library, tid):
                self._execute(
                    tid,
                    cfg,
                    qb,
                    fetch_torrents(qb, [remote_hash]),
                    selection=(remote_hash, files),
                )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            self._clear_action(tid, retry=True)
            return exc.code if isinstance(exc, TransferError) else "INVALID_RESPONSE"
        finally:
            self.owner.sync.wake_event.set()
            self.notify()

    def _execute(self, tid, cfg, qb, torrents, *, selection=None):
        if cfg != self.library.config() or self.stopped.is_set():
            return
        with db(self.root, self.mode) as conn:
            rows = service.linked_rows(conn, tid=tid, snapshot=True)
            action = conn.execute(
                "SELECT action FROM transfer_observations WHERE transfer_id=?", (tid,)
            ).fetchone()
        row = next((r for r in rows if self.library.runnable(r["collection"])), None)
        if not row or row["client"] != service.client_key(cfg) or row["cloud_phase"] in cloud_jobs.LOCKED:
            return
        releasing = row["status"] != "queued" and action is not None and action[0] in ("start", "files")
        if releasing != (selection is not None):
            return  # 排队期间指令已变，留给下一轮。
        collection = self.library.collection(row["collection"])
        if row["status"] == "queued":
            hashes = load(row["hashes"])
            if service.lookup(torrents, hashes, row["tag"]):
                # 同标识已存在，交给同步判断来源和身份，禁止重复添加。
                service._state(self.root, self.mode, tid, "bound", "等待核对下载器已有任务")
                return
            pack = service._pack_scope(row, collection)
            episode = row["link_role"] == "episode"
            check = not episode and (pack.get("policy") or {}).get("season_pack")
            claimed, hold, stopped = service._claim_queued(
                self.root, self.mode, row, pack, check, episode, now=self.library.now()
            )
            if claimed:
                code = service.submit_claimed(self.root, self.mode, row, qb, hashes, hold, stopped)
                if code:
                    self.record_error(code)
            return
        if not action or not action[0] or row["status"] in ("retiring", "retired"):
            return
        remote = controls.owned_remote(row, torrents)
        if (len(rows) != 1 and action[0] != "files" or not remote or remote["hash"] != row["remote_hash"]
                or row["sync_error"] or not self.library.runnable(row["collection"])):
            self._clear_action(tid)
            return
        found = service._read_remote(remote)
        status, _ = service._classify_state(found.state, found.progress)
        if action[0] == "files":
            if selection[0] == found.hash:
                self._select_files(tid, rows, qb, found, selection[1])
            with db(self.root, self.mode) as conn:  # 按新的选择立即再核对，通过后才放行。
                conn.execute("UPDATE transfer_observations SET action=NULL,review_due=0 WHERE transfer_id=?", (tid,))
            self.owner.review.wake_event.set()
            return
        ready = action[0] == "stop_ready"
        if ready:
            retained = self.library.store.one(
                "SELECT 1 FROM retained_downloads WHERE collection=?", (row["collection"],)
            )
            if not retained and cfg.get("stop_completed", True) and service._stops_when_complete(
                {**cfg, "stop_completed": True}, row, found, True, status
            ):
                # 无论响应是否丢失，只有后续观测到停止才算成功。
                with db(self.root, self.mode) as conn:
                    claimed = conn.execute("""UPDATE transfer_observations SET action=NULL,
                        stop_due=?+min(300,5 << min(stop_attempts,6)),stop_attempts=stop_attempts+1
                        WHERE transfer_id=? AND action='stop_ready' AND stop_due<=?""",
                        (self.library.now(), tid, self.library.now()))
                if not claimed.rowcount:
                    return
                qb.control("stop", found.hash)
                return
        elif row["fingerprint"] != service.review_fingerprint(cfg, row, collection):
            self._clear_action(tid, retry=True)
            return
        elif action[0] == "stop" and row["review_issue"] and status == "downloading":
            with db(self.root, self.mode) as conn:
                conn.execute("INSERT OR IGNORE INTO season_metadata_holds VALUES(?)", (tid,))
            qb.control("stop", found.hash)
        elif action[0] == "start" and not row["review_issue"] and status == "paused_remote":
            from .observations import remote_info

            if (remote_info(row, remote) != load(row["info"])
                    or selection != (found.hash, load(row["manifest"]))):
                with db(self.root, self.mode) as conn:
                    conn.execute("""UPDATE transfer_observations SET action=NULL,review_due=0
                                  WHERE transfer_id=? AND action='start' AND version=?""",
                                 (tid, row["version"]))
                self.owner.review.wake_event.set()
                return
            with db(self.root, self.mode) as conn:
                held = conn.execute(
                    "SELECT 1 FROM season_metadata_holds WHERE transfer_id=? "
                    "UNION SELECT 1 FROM controlled_stops WHERE transfer_id=?", (tid, tid)
                ).fetchone()
            if held and self.library.runnable(row["collection"]):
                requested = controls.request_start(self.library, row, qb, found.hash)
                with db(self.root, self.mode) as conn:
                    for table in ("season_metadata_holds", "controlled_stops"):
                        conn.execute(f"DELETE FROM {table} WHERE transfer_id=?", (tid,))
                    conn.execute(
                        """INSERT INTO transfer_events(collection,transfer_id,kind,created)
                           VALUES(?,?,'requested',?)""", (row["collection"], tid, requested),
                    )
        self._clear_action(tid)

    def _select_files(self, tid, rows, qb, found, files):
        """不入库的视频设为不下载；后来又要收的改回来。用户自己取消的文件不动。"""
        from .review import file_changes

        status, _ = service._classify_state(found.state, found.progress)
        drop, restore = file_changes(self.library, rows, files, status)
        if not drop and not restore:
            return
        names = {f["name"] for f in drop}
        marked = [{**f, "skipped": 1} if f["name"] in names else f for f in files]
        with db(self.root, self.mode) as conn:
            # 先记下再改：中途断掉时，优先级没变的文件下次核对会当作还没略过。
            conn.execute("UPDATE transfer_observations SET manifest=? WHERE transfer_id=?",
                         (dumps(marked), tid))
            if restore and found.state.startswith(("stopped", "paused")) and len(rows) == 1:
                # 下载完停着的任务要重新启动，核对通过后由 start 指令放行。
                conn.execute("INSERT OR IGNORE INTO season_metadata_holds VALUES(?)", (tid,))
        qb.set_file_priority(found.hash, [f["index"] for f in drop], 0)
        qb.set_file_priority(found.hash, [f["index"] for f in restore], 1)

    def _clear_action(self, tid, *, retry=False):
        with db(self.root, self.mode) as conn:
            conn.execute("""UPDATE transfer_observations SET action=NULL,
                review_due=CASE WHEN ? THEN ? ELSE review_due END WHERE transfer_id=?""",
                (retry, self.library.now()+5, tid))
        if retry:
            self.owner.review.wake_event.set()  # 核对线程按到期时间休眠，要重新计时。


class Sync(_Worker):
    thread_name = "download-sync"
    failure_message = "同步下载器状态失败"
    #: 最近一次读到下载器任务列表的时间。没有变化时不写库，诊断用它判断同步是否正常。
    observed_at = None

    def _step(self):
        from .observations import sync

        if self.mode == "demo":
            return 60
        delay, changed = sync(self)
        if changed:
            self.owner.review.wake_event.set()
            self.notify()
        return delay


class Review(_Worker):
    thread_name = "download-review"
    failure_message = "下载清单核对失败"
    parallelism = 3

    def __init__(self, owner):
        super().__init__(owner)
        self.running = {}
        # 见 review._recheck()：已完成的任务 → 上次核对后等了几秒。
        self.quiet = {}
        self.next_due = 0
        self.refresh = Event()
        self.refresh.set()
        self.pool = ThreadPoolExecutor(max_workers=self.parallelism, thread_name_prefix="manifest")

    def close(self, timeout=None):
        return self.close_pool(self.pool, self.running, timeout)

    def _step(self):
        return self.run()

    def run(self, *, manual=False):
        from .review import candidates, review

        for tid, future in list(self.running.items()):
            if future.done():
                del self.running[tid]
                if code := future.result():
                    self.record_error(code)
        if len(self.running) < self.parallelism:
            recheck = manual or self.refresh.is_set()
            self.refresh.clear()
            for tid in candidates(self, recheck):
                if self.stopped.is_set():
                    break
                if manual:
                    if code := review(self, tid):
                        self.record_error(code)
                elif tid not in self.running:
                    future = self.pool.submit(review, self, tid)
                    track_writer(self.root, future)
                    self.running[tid] = future
                    future.add_done_callback(lambda _: self.wake_event.set())
                    if len(self.running) >= self.parallelism:
                        if recheck:
                            self.refresh.set()
                        break
        if self.mode != "live":
            return 30
        # 睡到最近一条到期。到期时间提前时都会唤醒，上限只用来兜底。
        return max(2, min(15, self.next_due - self.library.now()))
