"""暂存线程：把跨盘复制这类耗时写入放在入库线程之外，一次只写一个文件。

它只写私有暂存目录和操作库里的暂存任务表（见 backend/media/staging.py），不碰媒体库、
台账和片单，也不取 `work`、片单租约或发布互斥。改名、登记和唤醒片单都由入库线程完成。
"""

import json
import logging
import threading
import time

from ..background import BackgroundService
from ..media import staging
from ..media.core import watching

# 写文件时每隔多久看一次要不要停下。
CHECK_SECONDS = 0.25
# 有等着入库的成品或等重试的任务时，多久核对一次片单是否已暂停或删除。
PENDING = 15
IDLE = 300


class Staging(BackgroundService):
    thread_name = "media-staging"
    failure_message = "暂存线程出错，将自动重试"
    logger = logging.getLogger(__name__)

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.active = None  # 正在写的任务和已处理的字节，给进度显示用。
        # 可能有片单要唤醒，由入库线程处理。重启后先看一次上次留下的。
        self.notified = threading.Event()
        self.notified.set()
        self._served = {}  # 片单 id → 上次轮到它的次序。

    def _failure_delay(self, failures):
        return min(60, 5 * failures)

    def _step(self):
        folder = self.library.folder
        self.reconcile()
        staging.collect(folder)
        job, due = staging.next_job(folder, self.library.now(), self._served)
        if job is not None:
            self._write(job)
            return 0
        if due is not None:
            return max(0.1, min(PENDING, due - self.library.now()))
        return PENDING if staging.waiting(folder) else IDLE

    def step(self):
        """没有线程时由入库循环推进，离线测试用。写文件在请求时就地完成（见 run）。"""
        if self.thread is None:
            self.reconcile()
            staging.collect(self.library.folder)

    def run(self, job_id):
        """没有线程时就地写完一个文件。"""
        job = staging.load(self.library.folder, job_id)
        if job is not None:
            self._write(job)

    def _write(self, job):
        folder = self.library.folder
        self._take_turn(job)
        # 源文件读一遍，写好的副本再回读一遍。
        self.active = {"job": job["id"], "done": 0, "total": 2 * job["size"]}
        try:
            with watching(self._watch(job)):
                code = staging.write(folder, self.library.config(), job, self.library.now())
        finally:
            self.active = None
        self.notified.set()
        self.library.changed.set()
        if code:
            self.record_error(code)
            self.logger.warning("暂存文件失败：%s", code)

    def _take_turn(self, job):
        waiting = staging.waiting(self.library.folder)
        self._served = {cid: n for cid, n in self._served.items() if cid in waiting}
        turn = 1 + max(self._served.values(), default=0)
        for cid in staging.waiting(self.library.folder, job["id"]):
            self._served[cid] = turn

    def _watch(self, job):
        inputs, active = json.loads(job["inputs"]), self.active
        checked = time.monotonic()

        def progressed(size):
            nonlocal checked
            active["done"] += size
            if self.stopped.is_set():
                raise staging.Cancelled
            if time.monotonic() - checked < CHECK_SECONDS:
                return
            checked = time.monotonic()
            self.reconcile()
            if not staging.waiting(self.library.folder, job["id"]):
                raise staging.Cancelled
            if not staging.inputs_current(inputs):
                raise staging.SourceChanged

        return progressed

    def reconcile(self):
        """暂停、停止或删除的片单不再等暂存文件。"""
        folder = self.library.folder
        gone = {cid for cid in staging.waiting(folder) if not self.library.runnable(cid)}
        if gone:
            staging.release(folder, gone)

    def progress(self, cid):
        return staging.progress(self.library.folder, cid, self.active)

    def retry(self, cid):
        """用户要求重新检查：出过错的文件马上再试，不等退避。"""
        staging.retry(self.library.folder, cid)
        self.wake_event.set()
