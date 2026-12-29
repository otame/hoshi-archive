"""后台守护线程的公共生命周期：启动、停止、健康状态和出错后的退避。

片库调度、海报墙定时更新、RSS 追番轮询和自动洗版等守护线程都用这里的
``start`` / ``close`` / ``health`` 和主循环。各自的节奏通过三处表达：

- ``_step()`` 做一轮工作，返回下一轮之前空闲等待的秒数；
- ``_failure_delay(failures)`` 决定连续出错后的退避；
- 类属性（线程名、等待退出的时长、失败阈值、日志文案、唤醒信号的清除时机）。
"""

import logging
import sqlite3
import threading
import time
from collections import Counter
from weakref import WeakKeyDictionary

from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)

#: health() 的这两种状态都算健康：线程在跑，或者这次进程根本没启动它。
HEALTHY = frozenset({"running", "disabled"})

# 部分写入交给独立线程或线程池，外层请求、调度轮次会先结束。更新前也要等它们。
_writers_lock = threading.Lock()
_writers = WeakKeyDictionary()


def track_writer(folder, task):
    """启动任务的请求或上级任务结束前登记。弱引用不会延长任务的生命周期。"""
    with _writers_lock:
        _writers[task] = str(folder)


def pending_writers(folder):
    with _writers_lock:
        return sum(
            task.is_alive() if isinstance(task, threading.Thread) else not task.done()
            for task, root in _writers.items() if root == str(folder)
        )


# 诊断只暴露约定的错误码。即使上游把响应原文塞进 code 也不能带到接口中。
_CODES = frozenset({
    "AUTH_REQUIRED", "BAIDU", "CLIENT_CHANGED", "CLIENT_REJECTED", "CLIENT_VERSION",
    "CONFIG_REQUIRED", "INVALID_KEY", "INVALID_RESPONSE", "RATE_LIMITED",
    "RESPONSE_LIMIT", "UPSTREAM_HTTP", "UPSTREAM_REDIRECT", "UPSTREAM_TIMEOUT",
    "UPSTREAM_UNAVAILABLE", "WAIT_FILES", "PATH_UNMAPPED", "LIBRARY_UNMOUNTED",
    "DATABASE_ERROR", "IO_ERROR", "INVALID_DATA", "CLEANUP_BUSY",
    "NO_SPACE", "WRITE_FAILED", "COPY_VERIFY", "STAGING_INVALID", "PATH_ESCAPE",
    "AUDIO_MUX_FAILED", "AUDIO_MUX_VERIFY_FAILED",
})


def error_code(code):
    return code if isinstance(code, str) and code in _CODES else "UNKNOWN"


def exception_code(exc):
    if isinstance(exc, (sqlite3.Error, SQLAlchemyError)):
        return "DATABASE_ERROR"
    if hasattr(exc, "code"):
        return exc.code
    if isinstance(exc, OSError):
        return "IO_ERROR"
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return "INVALID_DATA"
    return "UNKNOWN"


class BackgroundService:
    #: 线程名，出现在线程转储和日志里。
    thread_name = "background"
    #: close() 默认等线程退出的秒数。
    join_timeout = 5.0
    #: 连续失败到这个次数，health() 报告 "failing"。
    failure_threshold = 3
    #: 主循环捕获异常后写的日志。ERROR 只附上异常类型名：异常内容可能带着令牌或密码。
    #: 完整的异常和调用栈写在 DEBUG 级别（ANIMEBD_LOG_LEVEL=DEBUG），输出前会脱敏。
    failure_message = "后台线程发生异常"
    #: 写日志用的 logger；子类换成自己模块的，日志来源保持不变。
    logger = log
    #: 每轮开始前清掉唤醒信号。设为 False 时改在空闲等待之后再清：连续忙碌期间
    #: 收到的唤醒留到第一次空闲等待时生效，那次等待立刻返回。
    clear_wake_before_step = True
    #: 失败退避能否被唤醒信号提前结束。不能时只有 close() 会打断退避。
    wake_interrupts_backoff = True

    def __init__(self, wake=None):
        # 子类可以传入自己沿用的唤醒信号（片库叫 changed，其他服务叫 wake）。
        self.wake_event = wake if wake is not None else threading.Event()
        self.stopped = threading.Event()
        self._open = threading.Event()  # 清掉时不开始下一轮，见 pause()。
        self._open.set()
        self.thread = None
        self.failures = 0
        self._lifecycle = threading.Lock()
        self._metrics = threading.Lock()
        self._errors = Counter()
        self._error_code = self._step_error = None
        self._last_success_at = self._last_duration_ms = self._started_at = None

    # ---- 子类实现 ----

    def _step(self):
        """做一轮工作，返回下一轮之前空闲等待的秒数；0 表示马上继续。"""
        raise NotImplementedError

    def _failure_delay(self, failures):
        """连续第 ``failures`` 次出错之后等多久再试。"""
        return min(300, 15 * failures)

    def _before_start(self):
        """线程启动前，在调用 start() 的线程里执行一次。"""

    # ---- 生命周期 ----

    def start(self):
        """启动后台线程。线程还活着或已经 close() 过时什么也不做；线程意外退出后可以重新启动。"""
        with self._lifecycle:
            if self.stopped.is_set() or (
                self.thread is not None and self.thread.is_alive()
            ):
                return
            self._before_start()
            self.thread = threading.Thread(
                target=self._run, daemon=True, name=self.thread_name
            )
            self.thread.start()

    def signal_stop(self):
        """通知线程做完手头这一轮就退出，不等它。关闭一组服务时先逐个通知，再逐个 close()。"""
        self.stopped.set()
        self.wake_event.set()
        self._open.set()

    def close(self, timeout=None):
        """让线程退出并等它最多 ``timeout`` 秒。返回线程是否真的停了（没启动过也算）。"""
        self.signal_stop()
        thread = self.thread
        if thread is not None:
            thread.join(timeout=self.join_timeout if timeout is None else timeout)
        return thread is None or not thread.is_alive()

    def pause(self):
        """做完手头这一轮就不再开始新的一轮，应用内更新在备份和重启前使用。仍算健康。"""
        with self._metrics:
            self._open.clear()

    def resume(self):
        self._open.set()

    def busy_seconds(self):
        """手头这一轮已经做了多久；没有在做时为 None。"""
        with self._metrics:
            if self._started_at is None or self.thread is None or not self.thread.is_alive():
                return None
            return time.monotonic() - self._started_at

    def health(self):
        if self.thread is None:
            return "disabled"
        if not self.thread.is_alive():
            return "stopped"
        return "failing" if self.failures >= self.failure_threshold else "running"

    def record_error(self, code):
        """记录本轮已处理的错误。外部服务不可用不等于本线程崩溃。"""
        with self._metrics:
            self._step_error = self._error_code = error_code(code)
            self._errors[self._error_code] += 1

    def diagnostics(self):
        with self._metrics:
            status = self.health()
            active = self._started_at is not None and status in ("running", "failing")
            return {
                "status": status,
                "failures": self.failures,
                "last_success_at": self._last_success_at,
                "last_duration_ms": self._last_duration_ms,
                "active_ms": round(1000 * (time.monotonic() - self._started_at), 2) if active else None,
                "error_code": self._error_code,
                "errors": dict(self._errors),
            }

    def _run(self):
        while not self.stopped.is_set():
            self._open.wait()
            if self.stopped.is_set():
                return
            if self.clear_wake_before_step:
                self.wake_event.clear()
            with self._metrics:
                # 和 pause() 用同一把锁：暂停之后读到「没有在做」，就不会再开始。
                if not self._open.is_set():
                    continue
                self._started_at = time.monotonic()
                self._step_error = None
            try:
                delay = self._step()
                failures = 0
            except Exception as exc:
                # 出错不能结束这个唯一的线程：记下次数，退避之后再试。
                self.record_error(exception_code(exc))
                failures = self.failures + 1
                self.logger.error("%s：%s", self.failure_message, type(exc).__name__)
                self.logger.debug("%s，详细信息：", self.failure_message, exc_info=True)
                delay = self._failure_delay(failures)
            with self._metrics:
                self.failures = failures
                self._last_duration_ms = round(1000 * (time.monotonic() - self._started_at), 2)
                self._started_at = None
                if self._step_error is None:
                    self._error_code = None
                    self._last_success_at = time.time()
            if self.failures and not self.wake_interrupts_backoff:
                self.stopped.wait(delay)
                continue
            if delay > 0:
                self.wake_event.wait(delay)
                if not self.clear_wake_before_step:
                    self.wake_event.clear()
