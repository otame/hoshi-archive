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

from ..background import BackgroundService
from ..clock import SystemClock
from ..settings import defaults
from ..storage import Storage
from .controls import Controls
from .decisions import Decisions
from .folders import Folders
from .plan_jobs import Busy, PlanJobs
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
_DEFAULT_TIMEOUT = object()


class Library(Worker, Controls, Planning, Folders, Decisions, Records, BackgroundService):
    # 后台 worker：逐张处理到期的片单。忙的时候连续处理，空闲时等 0.6 秒或被
    # changed 唤醒；出错后的退避只有 close() 能打断。
    thread_name = "archive-worker"
    join_timeout = 30
    failure_message = "后台处理暂时失败，将自动重试"
    logger = logging.getLogger(__name__)
    clear_wake_before_step = False
    wake_interrupts_backoff = False

    def __init__(self, folder, mode, clock=None, *, defer_recovery=False):
        from ..media.cleanup_worker import Cleanup
        from ..transfers.commands import CommandLocks
        from ..transfers.scheduler import Downloads
        from .download_events import DownloadEvents
        from .inspection import Inspection
        from .online import OnlineSubtitles
        from .periodic import Maintenance, Placeholders, SeasonEnd
        from .staging import Staging

        self.folder = Path(folder).resolve()
        self.clock = clock or SystemClock()
        self.store = Storage(self.folder)
        self.default = defaults(self.folder, mode)
        if mode == "demo":
            for k in ("download_root", "tv_root", "movie_root"):
                Path(self.default[k]).mkdir(parents=True, exist_ok=True)
        self.changed = threading.Event()
        BackgroundService.__init__(self, wake=self.changed)
        # `guard` protects order state and is only held briefly. `work` is held while a
        # pass plans and publishes, which can take minutes when files have to be compared
        # or a whole library folder moves to another volume. Always take `work` first,
        # and never wait for it while holding `guard`.
        self.guard = threading.RLock()
        self.work = threading.RLock()
        self._work_state_lock = threading.Lock()
        self._work_holder = None
        self._collection_progress = {}
        self.download_commands = CommandLocks()
        self.download_events = DownloadEvents(self)
        self.downloads = Downloads(self)
        self.inspection = Inspection(self)
        self.cleanup = Cleanup(self)
        self.online = OnlineSubtitles(self)
        self.season_end = SeasonEnd(self)
        self.placeholders = Placeholders(self)
        self.maintenance = Maintenance(self)
        self.staging = Staging(self)
        self.plan_jobs = PlanJobs(self)
        self.services = (
            self.download_events,
            *self.downloads.services,
            self.staging,
            self.online,
            self.cleanup,
            self.inspection,
            self.season_end,
            self.placeholders,
            self.maintenance,
        )
        # 见 _season_end()：下一次检查追番季度完结处理的时刻（monotonic）。
        self.season_checked = 0.0
        # 见 listed()：片单 id → (这一行的原始内容, 解析结果, 唯一标识)，以及读到它时的变更记号。
        self._parsed = {}
        self._listing = (None, {})
        self._saved_config = (None, None)
        # 见 _fill_from_plex()：片单 id → (看过的 Plex 快照, 缺的集, 上次说明的原因)。
        self._plex_filled = {}
        self._swept = False  # 见 _sweep_staging()。
        # 见 _pace()：片单 id → 上一次没有变化的处理之后等了几秒。
        self._quiet = {}

        if not defer_recovery:
            self.recover_startup()

    def recover_startup(self):
        """试运行获准后，开放请求和后台写入之前，恢复下载状态和库存名称。"""
        from ..media.inventory_reorg import recover

        if self.default["mode"] == "live":
            from ..transfers.controls import mark_paused, recover_removals

            recover_removals(self.folder)
            mark_paused(self.folder, [r["id"] for r in self.store.all(
                "SELECT id FROM collections WHERE state='paused' OR cancelled=1")])
        restored, left = recover(self.folder, library=self)
        if restored:
            self.record_activity("startup", f"已恢复上次中断的 {restored} 组库存改名")
        if left:
            message = "库存重排未完成，请核对：" + "；".join(left[:5])
            self.logger.warning(message)
            self.record_activity("inventory_conflict", message)

    def start(self):
        self.staging.start()  # 先于入库线程：没有暂存线程时，入库线程会就地写文件。
        super().start()
        for service in self.services:
            service.start()

    def invalidate_reviews(self, cid=None):
        """选集、映射或设置已改变。立即复核，并取消按旧输入排队的指令。"""
        from ..transfers.store import db

        with db(self.folder, self.default["mode"]) as conn:
            conn.execute(
                """UPDATE transfer_observations SET review_due=0,action=NULL
                   WHERE transfer_id IN (SELECT transfer_id FROM links WHERE ? IS NULL OR collection=?)""",
                (cid, cid),
            )
        self.downloads.wake()

    def now(self):
        return self.clock.now()

    def utcnow(self):
        return self.clock.utcnow()

    @contextmanager
    def working(
        self, *, cid=None, action="organize", title="", pending_files=0, timeout=_DEFAULT_TIMEOUT,
        archive_review=False,
    ):
        wait = BUSY_TIMEOUT if timeout is _DEFAULT_TIMEOUT else timeout
        acquired = self.work.acquire() if wait is None else self.work.acquire(timeout=wait)
        if not acquired:
            raise Busy("后台正在整理其他文件，请稍后再试")
        prev = None
        now_iso = self.utcnow()
        with self._work_state_lock:
            prev = self._work_holder
            self._work_holder = {
                "cid": cid,
                "archive_review": archive_review,
                "title": str(title or ""),
                "action": str(action or "organize"),
                "started_at": now_iso,
                "last_progress_at": now_iso,
                "pending_files": int(pending_files or 0),
            }
            if cid:
                self._collection_progress[cid] = {
                    "stage": "identifying" if action == "organize" else action,
                    "last_progress_at": now_iso,
                    "pending_files": int(pending_files or 0),
                }
        try:
            yield
        finally:
            with self._work_state_lock:
                self._work_holder = prev
                if cid and cid in self._collection_progress:
                    self._collection_progress[cid]["last_progress_at"] = self.utcnow()
            self.work.release()

    def update_work_progress(self, cid, *, stage=None, pending_files=None):
        now_iso = self.utcnow()
        with self._work_state_lock:
            if self._work_holder and self._work_holder.get("cid") == cid:
                self._work_holder["last_progress_at"] = now_iso
                if pending_files is not None:
                    self._work_holder["pending_files"] = int(pending_files)
            entry = self._collection_progress.setdefault(
                cid, {"stage": stage or "identifying", "last_progress_at": now_iso, "pending_files": 0}
            )
            entry["last_progress_at"] = now_iso
            if stage is not None:
                entry["stage"] = stage
            if pending_files is not None:
                entry["pending_files"] = int(pending_files)

    def work_status(self, cid=None):
        with self._work_state_lock:
            holder = dict(self._work_holder) if self._work_holder else None
            live = dict(self._collection_progress.get(cid) or {}) if cid else {}
        held_by_other = bool(holder and (cid is None or holder.get("cid") != cid))
        active_here = bool(holder and cid is not None and holder.get("cid") == cid)
        return {
            "holder": holder,
            "held_by_other": held_by_other,
            "active_here": active_here,
            "live": live,
        }

    def organize_status(self, c):
        """分开报告下载、等待整理、识别分集、可选字幕和可入库阶段及队列占用。

        ``c`` 是详情接口组装的片单，已带上 staging 和 adoption_state，这里不再读一遍账本。
        """
        cid = c["id"]
        ws = self.work_status(cid)
        holder = ws["holder"]
        held_by_other = ws["held_by_other"]
        active_here = ws["active_here"]
        live = ws["live"]
        report = c.get("report") or {}
        prog = c.get("progress") or {}
        total = int(prog.get("total") or len(c.get("targets") or ()))
        downloaded = int(prog.get("downloaded") or 0)
        subtitled = int(prog.get("subtitled") or 0)
        published = int(prog.get("published") or 0)
        waived = int(prog.get("waived") or 0)
        dp = c.get("download_progress") or {}
        transfers = report.get("transfers") or ()
        finished_transfers = int(dp.get("finished") or 0) or sum(
            1 for t in transfers if t.get("status") == "ready"
        )
        total_transfers = int(dp.get("count") or 0) or len(transfers)
        rows = report.get("rows") or ()
        subtitles_pending = list(report.get("subtitles_pending") or ())
        unrecognized = max(0, total - downloaded) if finished_transfers > 0 else 0
        staging = c["staging"]
        pending_files = (
            int(staging["total"] - staging["done"])
            if staging and staging.get("total")
            else int(live.get("pending_files") or unrecognized)
        )
        active_task = self.plan_jobs.active_for(cid)

        if report.get("complete") or (total > 0 and published >= total):
            stage, label = "archived", "已入库"
        elif active_here:
            stage, label = "identifying", "正在识别分集与整理"
        elif finished_transfers > 0 and (not rows or downloaded == 0):
            stage = "waiting_organize"
            label = (
                "等待整理（其他任务正在占用整理资源）"
                if held_by_other
                else "文件已就绪，等待后台识别分集"
            )
        elif downloaded == 0 and total_transfers > 0 and finished_transfers < total_transfers:
            stage, label = "downloading", "正在下载"
        elif downloaded > 0 and (subtitles_pending or (subtitled + waived) < downloaded):
            stage, label = "selectable_subtitles", "分集已识别，可选字幕"
        elif downloaded > 0:
            stage, label = "ready_to_archive", "字幕已齐，可预览或入库"
        elif not rows and (adopted := c["adoption_state"]):
            # 认领来的作品文件已经在库里，只是还没轮到识别，不是等着下载。
            stage = "waiting_organize"
            label = (
                "等待识别库存文件（正在处理其他作品）"
                if held_by_other
                else "库存文件已登记，等待后台识别"
            )
            pending_files = adopted["adopted_files"]
        else:
            stage, label = "idle", "待下载"

        last_progress_at = live.get("last_progress_at") or c.get("updated") or ""
        retry_after = (
            Busy.RETRY_AFTER
            if (held_by_other or stage in {"waiting_organize", "identifying"} or active_task)
            else None
        )
        return {
            "stage": stage,
            "stage_label": label,
            "last_progress_at": last_progress_at,
            "pending_files": max(0, pending_files),
            "held_by_other": held_by_other,
            "holder_title": (holder.get("title") or "") if held_by_other and holder else "",
            "holder_action": (holder.get("action") or "") if held_by_other and holder else "",
            "holder_since": holder["started_at"] if held_by_other else "",
            "holder_pending": holder["pending_files"] if held_by_other else 0,
            "waiting_since": last_progress_at if stage == "waiting_organize" else "",
            "retry_after": retry_after,
            "can_preview": stage in {"selectable_subtitles", "ready_to_archive", "archived"}
            and not held_by_other,
            **({"active_plan_task": active_task} if active_task else {}),
        }
