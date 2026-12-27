"""入库预览的排队。

整理文件时片库一次只处理一张片单，预览要等手上这张做完。请求不能一直占着连接等：
能马上开始的当场返回结果，否则给出任务号和排队位置，由页面轮询。同一张片单已经在排队
或正在生成时，再次提交得到的是同一个任务。

确认入库遇到片库繁忙时也排在这里：记下确认的是哪一版计划，轮到时重新核对，
版本没变才执行，变了就要求重新预览。
"""

import threading
import time
import uuid

from fastapi import HTTPException

from ..background import track_writer

#: 提交后等多久还没轮到，就改为返回任务号。
START_WAIT = 0.5
#: 已经开始生成的，再多等一会儿，通常能直接给出结果。
FINISH_WAIT = 15
#: 排到以后仍拿不到片库时，最多再试多久。
GIVE_UP = 900
#: 结果保留多久，供页面取走。
KEEP = 600


class Busy(HTTPException):
    """片库正在整理，稍后再试就能成功；和片单本身的问题分开。"""

    RETRY_AFTER = 5
    code = "BUSY"

    def __init__(self, detail):
        detail = detail.replace("稍后再试", f"{self.RETRY_AFTER} 秒后再试")
        super().__init__(409, detail, headers={"Retry-After": str(self.RETRY_AFTER)})


class PlanJob:
    def __init__(self, cid, confirmed=None):
        self.id = uuid.uuid4().hex
        self.cid = cid
        self.confirmed = confirmed  # 确认入库时是 (计划编号, 计划版本)，预览时为空。
        self.created = time.time()
        self.started, self.finished = threading.Event(), threading.Event()
        self.ended = 0.0
        self.plan = self.error = None


class PlanJobs:
    def __init__(self, library):
        self.library = library
        self._lock = threading.Lock()
        self._jobs = {}
        self._queue = []
        self._thread = None
        self._closed = False

    def submit(self, cid, confirmed=None):
        """排一次预览或确认。返回任务；同一张片单还没做完的同一件事沿用原来那个。"""
        with self._lock:
            now = time.monotonic()
            for old in [j for j in self._jobs.values() if j.ended and now - j.ended > KEEP]:
                del self._jobs[old.id]
            job = next(
                (
                    j for j in self._jobs.values()
                    if (j.cid, j.confirmed) == (cid, confirmed) and not j.finished.is_set()
                ),
                None,
            )
            if job is None:
                job = PlanJob(cid, confirmed)
                self._jobs[job.id] = job
                self._queue.append(job)
                if self._thread is None and not self._closed:
                    self._thread = threading.Thread(target=self._run, name="plan-jobs", daemon=True)
                    self._thread.start()
                    track_writer(self.library.folder, self._thread)
        if self.library.work_status(cid)["held_by_other"]:
            # 整理资源正被其他任务占用时立即返回任务号，避免无谓阻塞。
            return job
        if job.started.wait(START_WAIT):
            job.finished.wait(FINISH_WAIT)
        return job

    def active_for(self, cid):
        with self._lock:
            job = next(
                (j for j in self._jobs.values() if j.cid == cid and not j.finished.is_set()), None
            )
            if job is None:
                return None
            ahead = self._queue.index(job) if job in self._queue else 0
        state = "running" if job.started.is_set() else "queued"
        return {
            "task": job.id,
            "kind": "apply" if job.confirmed else "preview",
            "state": state,
            "created": job.created,
            "position": ahead + 1 if state == "queued" else 0,
            "retry_after": Busy.RETRY_AFTER,
        }

    def find(self, cid, ident):
        with self._lock:
            job = self._jobs.get(ident)
        if job is None or job.cid != cid:
            raise HTTPException(404, "这次预览已经过期，请重新生成")
        return job

    def describe(self, job):
        """给页面看的任务状态。正在整理的那张片单排在队伍前面，所以位置从 1 数起。"""
        with self._lock:
            ahead = self._queue.index(job) if job in self._queue else 0
        state = "done" if job.finished.is_set() else "running" if job.started.is_set() else "queued"
        found = {
            "task": job.id, "kind": "apply" if job.confirmed else "preview",
            "state": state, "created": job.created,
        }
        if state in ("queued", "running"):
            ws = self.library.work_status(job.cid)
            found["retry_after"] = Busy.RETRY_AFTER
            found["held_by_other"] = ws["held_by_other"]
            if ws["held_by_other"] and ws["holder"]:
                found["holder_title"] = ws["holder"].get("title") or ""
            if ws["live"].get("last_progress_at"):
                found["last_progress_at"] = ws["live"]["last_progress_at"]
        if state == "queued":
            found["position"] = ahead + 1
        elif job.error is not None:
            found.update(state="failed", status=job.error.status_code, message=job.error.detail)
            if code := getattr(job.error, "code", None):
                found["code"] = code
        elif state == "done":
            found["applied" if job.confirmed else "plan"] = job.plan
        return found

    def close(self, timeout=None):
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _run(self):
        while True:
            with self._lock:
                if self._closed or not self._queue:
                    self._thread = None
                    return
                job = self._queue[0]
            try:
                job.plan = self._preview(job)
            except HTTPException as exc:
                job.error = exc
            except Exception as exc:
                self.library.logger.error("生成入库预览失败：%s", type(exc).__name__)
                self.library.logger.debug("生成入库预览失败，详细信息：", exc_info=True)
                # 领域错误的说明是写给用户看的，其他异常的原文可能带着路径或凭据。
                message = getattr(exc, "message", None) or "生成预览时出错，请稍后重试"
                job.error = HTTPException(409 if hasattr(exc, "message") else 500, message)
            finally:
                if job.confirmed and job.error is not None:
                    self._note_failure(job)
                with self._lock:
                    self._queue.remove(job)
                job.ended = time.monotonic()
                job.started.set()
                job.finished.set()

    def _note_failure(self, job):
        # 排队时页面可能早就关了，没执行成要在历史里看得到。
        try:
            self.library.record_activity(
                "plan_unapplied", f"排队的入库确认没有执行：{job.error.detail}", job.cid
            )
        except Exception:
            self.library.logger.exception("未能记录排队的入库确认")

    def _preview(self, job):
        deadline = time.monotonic() + GIVE_UP
        while True:
            try:
                if job.confirmed:
                    return self.library.confirm_plan(
                        job.cid, *job.confirmed, started=job.started.set, timeout=0.5
                    )
                return self.library.preview(job.cid, started=job.started.set, timeout=0.5)
            except Busy:
                if self._closed or time.monotonic() > deadline:
                    raise
                self.library.stopped.wait(0.2)
