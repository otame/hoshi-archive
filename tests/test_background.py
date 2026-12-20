"""BackgroundService：四个后台线程共用的启动、停止、健康状态和退避。"""

import logging
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from test_bd_cleanup import setup  # noqa: F401

from backend.app import create_app
from backend.background import BackgroundService
from backend.catalog.scheduler import RefreshSchedule
from backend.library import Library
from backend.tracking.poller import RssPoller
from backend.upgrade import scanner as upgrade_scanner
from backend.upgrade.scanner import UpgradeScanner

WAIT = 5.0


def eventually(check, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return check()


class Scripted(BackgroundService):
    """每轮从 script 里取一个动作：数字是空闲秒数，异常就抛出去。"""

    thread_name = "test-background"
    join_timeout = 2
    failure_message = "测试线程出错"

    def __init__(self, script=(), idle=0.01, backoff=0.01, **kwargs):
        super().__init__(**kwargs)
        self.script = list(script)
        self.idle = idle
        self.backoff = backoff
        self.steps = 0
        self.started = 0
        self.stepped = threading.Event()

    def _before_start(self):
        self.started += 1

    def _step(self):
        self.steps += 1
        self.stepped.set()
        action = self.script.pop(0) if self.script else self.idle
        if isinstance(action, BaseException):
            raise action
        return action

    def _failure_delay(self, failures):
        return self.backoff


@pytest.fixture
def services():
    made = []
    yield made
    for service in made:
        service.close(timeout=2)


def test_start_is_idempotent_and_runs_one_named_daemon_thread(services):
    service = Scripted()
    services.append(service)
    assert service.health() == "disabled" and service.thread is None
    before = set(threading.enumerate())
    service.start()
    first = service.thread
    service.start()
    service.start()
    assert service.thread is first and service.started == 1
    assert first.daemon and first.name == "test-background"
    assert eventually(lambda: service.steps >= 3)
    assert [t for t in threading.enumerate() if t not in before] == [first]
    assert service.health() == "running"


def test_close_wakes_the_idle_wait_and_start_after_close_does_nothing(services):
    service = Scripted(idle=600)
    services.append(service)
    service.start()
    assert service.stepped.wait(WAIT)
    began = time.monotonic()
    assert service.close() is True
    assert time.monotonic() - began < WAIT
    assert service.stopped.is_set() and not service.thread.is_alive()
    assert service.health() == "stopped"
    thread = service.thread
    service.start()
    assert service.thread is thread and service.started == 1


def test_close_without_start_reports_stopped_and_keeps_disabled():
    service = Scripted()
    assert service.close() is True
    assert service.health() == "disabled"


def test_close_reports_a_thread_that_did_not_stop_in_time(services):
    release = threading.Event()

    class Stuck(Scripted):
        def _step(self):
            self.stepped.set()
            release.wait(WAIT)
            return 0

    service = Stuck()
    services.append(service)
    service.start()
    assert service.stepped.wait(WAIT)
    assert service.close(timeout=0.05) is False
    assert service.thread.is_alive()
    release.set()
    service.thread.join(WAIT)
    assert service.health() == "stopped"


def test_failures_are_counted_reset_and_reported_through_health(services, caplog):
    secret = "https://example.invalid/rss?token=SECRET"
    service = Scripted([ValueError(secret)] * 4, idle=600)
    services.append(service)
    with caplog.at_level(logging.ERROR, logger="backend.background"):
        service.start()
        assert eventually(lambda: service.steps >= 5 and service.failures == 0)
        assert service.health() == "running"
    lines = [r.getMessage() for r in caplog.records if r.name == "backend.background"]
    assert lines == ["测试线程出错：ValueError"] * 4
    assert all(r.exc_info is None for r in caplog.records)
    assert "SECRET" not in caplog.text


def test_debug_level_keeps_the_full_traceback_and_it_is_redacted(services, caplog):
    from backend.logging_setup import RedactingFormatter

    secret = "https://example.invalid/rss?token=SECRET"
    service = Scripted([ValueError(secret)], idle=600)
    services.append(service)
    with caplog.at_level(logging.DEBUG, logger="backend.background"):
        service.start()
        assert eventually(lambda: service.steps >= 2 and service.failures == 0)
    ours = [r for r in caplog.records if r.name == "backend.background"]
    errors = [r for r in ours if r.levelno == logging.ERROR]
    details = [r for r in ours if r.levelno == logging.DEBUG and r.exc_info]
    assert [r.getMessage() for r in errors] == ["测试线程出错：ValueError"]
    assert all(r.exc_info is None for r in errors)
    assert len(details) == 1
    # 经过应用的日志格式化器输出时，调用栈还在，令牌被遮盖。
    text = RedactingFormatter("%(message)s").format(details[0])
    assert "Traceback (most recent call last)" in text and "ValueError" in text
    assert "SECRET" not in text


def test_health_turns_failing_at_the_threshold_and_recovers(services):
    gate = threading.Event()
    failing = threading.Event()

    class Flaky(Scripted):
        def _step(self):
            self.steps += 1
            if failing.is_set():
                raise OSError("down")
            gate.set()
            return 0.01

    service = Flaky()
    services.append(service)
    service.start()
    assert gate.wait(WAIT) and service.health() == "running"
    failing.set()
    assert eventually(lambda: service.failures >= 1)
    assert eventually(lambda: service.health() == "failing")
    assert service.failures >= service.failure_threshold == 3
    failing.clear()
    assert eventually(lambda: service.health() == "running")
    assert service.failures == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_health_reports_a_dead_thread_and_start_revives_it(services):
    # SystemExit is not an Exception: it ends the thread like an unexpected crash would.
    service = Scripted([SystemExit()], idle=600)
    services.append(service)
    service.start()
    dead = service.thread
    dead.join(WAIT)
    assert service.health() == "stopped"
    service.start()
    assert service.thread is not dead and service.started == 2
    assert eventually(lambda: service.steps >= 2)
    assert service.health() == "running"


def test_wake_cuts_the_idle_wait_short(services):
    service = Scripted(idle=600)
    services.append(service)
    service.start()
    assert eventually(lambda: service.steps == 1)
    service.stepped.clear()
    service.wake_event.set()
    assert service.stepped.wait(WAIT) and service.steps == 2


def test_backoff_can_ignore_wake_until_close(services):
    class Strict(Scripted):
        wake_interrupts_backoff = False

    service = Strict([RuntimeError("x")], backoff=600)
    services.append(service)
    service.start()
    assert eventually(lambda: service.failures == 1)
    service.wake_event.set()
    time.sleep(0.2)
    assert service.steps == 1
    began = time.monotonic()
    assert service.close() is True
    assert time.monotonic() - began < WAIT


def test_wake_received_while_busy_can_be_kept_for_the_next_idle_wait(services):
    class Busy(Scripted):
        clear_wake_before_step = False

    # Two busy rounds, then idle. A wake set during the busy rounds must survive them
    # and make the first idle wait return at once.
    service = Busy([0, 0, 600, 600])
    services.append(service)
    service.wake_event.set()
    service.start()
    assert eventually(lambda: service.steps >= 4)
    assert not service.wake_event.is_set()


@pytest.mark.integration
def test_the_four_services_keep_their_own_timings(tmp_path, monkeypatch):
    library = Library(tmp_path / "state", "demo")
    try:
        schedule = RefreshSchedule(library, "demo")
        poller = RssPoller(library, "demo")
        scan = UpgradeScanner(library)
        for service in (library, schedule, poller, scan):
            assert isinstance(service, BackgroundService)
            assert service.health() == "disabled"
            assert service.failure_threshold == 3
        assert library.wake_event is library.changed
        assert schedule.wake_event is schedule.wake
        assert poller.wake_event is poller.wake
        assert scan.wake_event is scan.wake
        assert [s.thread_name for s in (library, schedule, poller, scan)] == [
            "archive-worker",
            "catalog-refresh",
            "rss-poller",
            "upgrade-scanner",
        ]
        assert [s.join_timeout for s in (library, schedule, poller, scan)] == [30, 5, 5, 5]
        # Each loop logs through its own module's logger. Library also defines a
        # log() method, so a careless `logger = log` could bind that method instead.
        for service in (library, schedule, poller, scan):
            assert isinstance(service.logger, logging.Logger)
            assert service.logger is logging.getLogger(type(service).__module__)
        assert [library._failure_delay(n) for n in (1, 2, 15, 16, 40)] == [2, 4, 30, 30, 30]
        for service in (schedule, poller):
            assert [service._failure_delay(n) for n in (1, 2, 20, 21)] == [15, 30, 300, 300]
        assert [scan._failure_delay(n) for n in (1, 2, 9, 30)] == [120, 180, 600, 600]
        # Only the library worker clears its wake after the idle wait and backs off
        # without listening to it.
        assert (library.clear_wake_before_step, library.wake_interrupts_backoff) == (False, False)
        for service in (schedule, poller, scan):
            assert service.clear_wake_before_step and service.wake_interrupts_backoff
        monkeypatch.setattr(scan, "run_once", lambda: [])
        assert scan._step() == upgrade_scanner.TICK
    finally:
        library.close()


@pytest.mark.integration
def test_health_endpoints_share_one_component_check(tmp_path, monkeypatch):
    app = create_app(tmp_path, start_worker=False)
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {
            "status": "ok",
            "mode": "demo",
            "worker": "disabled",
            "scheduler": "disabled",
            "rss_poller": "disabled",
            "upgrade_scanner": "disabled",
        }
        assert client.get("/healthz").json() == {"status": "ok"}
        for name, key, state in (
            ("catalog_schedule", "scheduler", "stopped"),
            ("upgrade_scanner", "upgrade_scanner", "stopped"),
            ("library", "worker", "failing"),
            ("library", "worker", "stopped"),
            ("rss_poller", "rss_poller", "failing"),
        ):
            service = getattr(app.state, name)
            monkeypatch.setattr(service, "health", lambda s=state: s)
            reply = client.get("/api/health")
            assert reply.status_code == 503
            assert reply.json()["status"] == "error" and reply.json()[key] == state
            assert client.get("/healthz").status_code == 503
            assert client.get("/healthz").json() == {"status": "error"}
            monkeypatch.undo()
        assert client.get("/healthz").status_code == 200


@pytest.mark.integration
def test_worker_survives_a_locked_database_and_reports_failures(setup, monkeypatch):  # noqa: F811
    lib, *_ = setup
    original = lib.store.tx
    broken = threading.Event()

    def tx():
        if broken.is_set():
            raise OperationalError("x", {}, sqlite3.OperationalError("locked"))
        return original()

    monkeypatch.setattr(lib.store, "tx", tx)
    monkeypatch.setattr(lib.stopped, "wait", lambda timeout=None: time.sleep(0.02))
    assert lib.health() == "disabled"
    lib.start()
    assert eventually(lambda: lib.health() == "running")
    broken.set()
    assert eventually(lambda: lib.health() == "failing")
    assert lib.thread.is_alive()
    broken.clear()
    assert eventually(lambda: lib.health() == "running")
