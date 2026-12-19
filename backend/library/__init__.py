"""片库：所有片单的状态、对它们的操作，以及逐张处理到期片单的后台 worker。

``Library`` 由几部分拼成，各管一件事：

- ``records``：配置、片单的读写、活动日志；
- ``decisions``：用户对某一集、某个文件的决定；
- ``folders``：片单的文件在媒体库里的位置；
- ``planning``：入库计划、报告、人工预览和确认；
- ``controls``：暂停、继续、删除；
- ``worker``：后台的一轮处理和下一次的时间。

其他模块拿到的都是同一个 ``Library`` 对象，方法名和以前一样。
"""

import logging
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from ..background import BackgroundService
from ..clock import SystemClock
from ..settings import defaults
from ..storage import Storage
from .controls import Controls
from .decisions import Decisions
from .folders import Folders
from .planning import Interrupted, Planning
from .records import Records, progress
from .worker import (
    QUIET_DOWNLOAD,
    QUIET_REFRESH,
    SEASON_END_INTERVAL,
    SETTLED_REFRESH,
    UNTIL_WOKEN,
    Worker,
    waits_for_rss,
)

__all__ = [
    "BUSY_TIMEOUT",
    "QUIET_DOWNLOAD",
    "QUIET_REFRESH",
    "SEASON_END_INTERVAL",
    "SETTLED_REFRESH",
    "UNTIL_WOKEN",
    "Interrupted",
    "Library",
    "progress",
    "waits_for_rss",
]

BUSY_TIMEOUT = 20


class Library(Worker, Controls, Planning, Folders, Decisions, Records, BackgroundService):
    # 后台 worker：逐张处理到期的片单。忙的时候连续处理，空闲时等 0.6 秒或被
    # changed 唤醒；出错后的退避只有 close() 能打断。
    thread_name = "archive-worker"
    join_timeout = 30
    failure_message = "后台处理暂时失败，将自动重试"
    logger = logging.getLogger(__name__)
    clear_wake_before_step = False
    wake_interrupts_backoff = False

    def __init__(self, folder, mode, clock=None):
        self.folder = Path(folder).resolve()
        self.clock = clock or SystemClock()
        self.store = Storage(self.folder)
        self.default = defaults(self.folder, mode)
        if mode == "demo":
            for k in ("download_root", "tv_root", "movie_root"):
                Path(self.default[k]).mkdir(parents=True, exist_ok=True)
        self.changed = threading.Event()
        BackgroundService.__init__(self, wake=self.changed)
        # `guard` protects order state and is only held briefly. `work` is held while
        # files are hashed, copied or muxed, which can take an hour. Always take `work`
        # first, and never wait for it while holding `guard`.
        self.guard = threading.RLock()
        self.work = threading.RLock()
        self.maintained = 0.0
        # 见 _season_end()：下一次检查追番季度完结处理的时刻（monotonic）。
        self.season_checked = 0.0
        # 见 listed()：片单 id → (这一行的原始内容, 解析结果)。
        self._parsed = {}
        # 见 _fill_from_plex()：片单 id → (看过的 Plex 快照, 缺的集, 上次说明的原因)。
        self._plex_filled = {}
        # 见 _pace()：片单 id → 上一次没有变化的处理之后等了几秒。
        self._quiet = {}

    def now(self):
        return self.clock.now()

    def utcnow(self):
        return self.clock.utcnow()

    @contextmanager
    def working(self):
        if not self.work.acquire(timeout=BUSY_TIMEOUT):
            raise HTTPException(409, "后台正在整理其他文件，请稍后再试")
        try:
            yield
        finally:
            self.work.release()
