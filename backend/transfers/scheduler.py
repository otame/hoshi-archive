"""下载器的三条独立执行路径。队列和核对结果在下载库，Event 只用来缩短等待。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from ..background import BackgroundService
from . import cloud_jobs, controls, service
from .commands import command, protect_links
from .store import db, load
from .torrents import TransferError


class Downloads:
    def __init__(self, library, cloud_worker=None):
        self.library = library
        self.cloud_worker = cloud_worker
        self.commands = Commands(self)
        self.sync = Sync(self)
        self.review = Review(self)
        self.services = (self.commands, self.sync, self.review)

    def start(self):
        for worker in self.services:
            worker.start()

    def close(self):
        for worker in self.services:
            worker.stopped.set()
            worker.wake_event.set()
        for worker in self.services:
            worker.close()

    def wake(self):
        for worker in self.services:
            worker.wake_event.set()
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

    def notify(self):
        self.library.download_events.wake_event.set()

    def active(self):
        return {r["id"] for r in self.library.store.all(
            "SELECT id FROM collections WHERE state='active' AND cancelled=0"
        )}


class Commands(_Worker):
    thread_name = "download-commands"
    failure_message = "执行下载指令失败"

    def __init__(self, owner):
        super().__init__(owner)
        self.starting = {}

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
                if row["action"] != "start" or row["status"] == "queued":
                    continue
                del pending[tid]
                if self.stopped.is_set():
                    break
                if manual:
                    if code := self._release(tid, cfg, row["remote_hash"]):
                        self.record_error(code)
                elif tid not in self.starting and len(self.starting) < self.owner.review.parallelism:
                    future = self.owner.review.pool.submit(self._release, tid, cfg, row["remote_hash"])
                    self.starting[tid] = future
                    future.add_done_callback(lambda _: self.wake_event.set())
            if not pending:
                return self.library.control_delay()
            qb = service.QBittorrent(cfg)
            torrents = qb.torrents()
        except TransferError as exc:
            from .observations import sync_failed

            self.record_error(exc.code)
            sync_failed(self.root, pending, exc.code)
            return min(5, self.library.control_delay())
        # 批量查一次远端，每条指令仍须在自己的锁内重读意图、归属和控制状态。
        batch = list(pending) if manual else list(pending)[:6]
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
        from .review import _manifest

        try:
            if self.stopped.is_set() or cfg != self.library.config():
                return
            qb = service.QBittorrent(cfg)
            files = _manifest(qb.files(remote_hash), ready=False)
            with command(self.library, tid), protect_links(self.library, tid):
                self._execute(tid, cfg, qb, qb.torrents(), selection=(remote_hash, files))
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
        releasing = row["status"] != "queued" and action is not None and action[0] == "start"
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
        if (len(rows) != 1 or not remote or remote["hash"] != row["remote_hash"]
                or row["sync_error"] or not self.library.runnable(row["collection"])):
            self._clear_action(tid)
            return
        found = service._read_remote(remote)
        status, _ = service._classify_state(found.state, found.progress)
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

    def _clear_action(self, tid, *, retry=False):
        with db(self.root, self.mode) as conn:
            conn.execute("""UPDATE transfer_observations SET action=NULL,
                review_due=CASE WHEN ? THEN ? ELSE review_due END WHERE transfer_id=?""",
                (retry, self.library.now()+5, tid))


class Sync(_Worker):
    thread_name = "download-sync"
    failure_message = "同步下载器状态失败"

    def _step(self):
        from .observations import sync

        if self.mode == "demo":
            return 60
        delay = sync(self)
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
        self.refresh = Event()
        self.refresh.set()
        self.pool = ThreadPoolExecutor(max_workers=self.parallelism, thread_name_prefix="manifest")

    def close(self, timeout=None):
        stopped = super().close(timeout)
        self.pool.shutdown(wait=True, cancel_futures=True)
        return stopped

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
                    self.running[tid] = future
                    future.add_done_callback(lambda _: self.wake_event.set())
                    if len(self.running) >= self.parallelism:
                        if recheck:
                            self.refresh.set()
                        break
        return 2 if self.mode == "live" else 30
