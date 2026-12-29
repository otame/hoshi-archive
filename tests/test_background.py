"""后台线程的启动、停止、健康状态、退避和调度诊断。"""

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
from backend.clock import ManualClock
from backend.transfers.torrents import TransferError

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


def test_repeated_start_keeps_one_daemon_and_close_wakes_it_permanently(services):
    service = Scripted([0, 0], idle=600)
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
    # 同一线程已进入长时间空闲等待。close 要能叫醒它，之后也不能再开第二条。
    began = time.monotonic()
    assert service.close() is True
    assert time.monotonic() - began < WAIT
    assert service.stopped.is_set() and not service.thread.is_alive()
    assert service.health() == "stopped"
    service.start()
    assert service.thread is first and service.started == 1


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


def test_health_and_error_counts_through_failure_and_recovery(services, caplog):
    secret = "https://example.invalid/rss?token=SECRET"
    service = Scripted([600, ValueError(secret), *[OSError(secret)] * 3], idle=600, backoff=600)
    services.append(service)

    def advance(failures):
        service.wake_event.set()
        assert eventually(lambda: service.failures == failures)
        return service.diagnostics()

    with caplog.at_level(logging.ERROR, logger="backend.background"):
        service.start()
        assert service.stepped.wait(WAIT) and service.health() == "running"
        assert advance(1)["error_code"] == "INVALID_DATA"
        assert service.steps == 2
        assert advance(2)["status"] == "running"
        assert advance(3)["status"] == service.health() == "failing"
        failed = advance(4)
        assert failed["status"] == "failing" and failed["error_code"] == "IO_ERROR"
        stats = advance(0)
        assert service.health() == "running"
    lines = [r.getMessage() for r in caplog.records if r.name == "backend.background"]
    assert lines == ["测试线程出错：ValueError"] + ["测试线程出错：OSError"] * 3
    assert all(r.exc_info is None for r in caplog.records)
    assert "SECRET" not in caplog.text
    assert stats["last_success_at"] > 0 and stats["last_duration_ms"] >= 0
    assert stats["errors"] == failed["errors"] == {"INVALID_DATA": 1, "IO_ERROR": 3}
    assert stats["error_code"] is None
    assert "SECRET" not in str(stats)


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


def test_backoff_can_ignore_wake_until_close(services):
    class Strict(Scripted):
        wake_interrupts_backoff = False

    class Watched(threading.Event):
        """记下谁在这个信号上等过、等多久：线程睡在哪里看得见，不用等一会儿再猜。"""

        def __init__(self):
            super().__init__()
            self.waits, self.entered = [], threading.Event()

        def wait(self, timeout=None):
            self.waits.append(timeout)
            self.entered.set()
            return super().wait(timeout)

    service = Strict([RuntimeError("x")], backoff=600, wake=Watched())
    service.stopped = Watched()
    services.append(service)
    service.start()
    # 退避睡在停止信号上，整整 600 秒；唤醒信号上没有人等，set 了也叫不醒它。
    assert service.stopped.entered.wait(WAIT)
    assert service.failures == 1
    service.wake_event.set()
    assert (service.stopped.waits, service.wake_event.waits) == ([600], [])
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
def test_health_endpoints_share_one_component_check(tmp_path, monkeypatch):
    app = create_app(tmp_path, start_worker=False)
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {
            "status": "ok",
            "mode": "demo",
            "version": app.version,
            "base_version": app.version,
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
            ("baidu_worker", "worker", "stopped"),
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
        sync = app.state.downloads.sync
        monkeypatch.setattr(sync, "health", lambda: "stopped")
        assert client.get("/healthz").json() == {"status": "error"}
        assert client.get("/api/health").status_code == 503
        assert client.get("/api/health").json()["worker"] == "stopped"
        detail = client.get("/api/health/scheduling").json()
        assert detail["services"]["download_sync"]["status"] == "stopped"
        assert detail["services"]["worker"]["status"] == "disabled"
    # 应用退出时也要安全关闭从未启动过的调度服务。
    inspection = app.state.library.inspection
    assert inspection.stopped.is_set() and inspection.close() is True
    assert inspection.health() == "disabled" and inspection.thread is None


@pytest.mark.integration
def test_schedule_diagnostics_use_existing_auth_and_only_expose_fixed_codes(tmp_path, monkeypatch):
    secret = "NOT_A_PUBLIC_ERROR"
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", secret)
    app = create_app(tmp_path, start_worker=False)
    with TestClient(app) as client:
        path = "/api/health/scheduling"
        assert client.get(path).status_code == 401
        assert client.get("/healthz").json() == {"status": "ok"}
        app.state.library.inspection.record_error(secret)
        app.state.baidu_worker.record_error("BAIDU")
        response = client.get(path, auth=("admin", secret))
        assert response.status_code == 200 and secret not in response.text
        services = response.json()["services"]
        assert services["archive_inspection"]["errors"] == {"UNKNOWN": 1}
        assert services["baidu_worker"]["errors"] == {"BAIDU": 1}
        assert {k: v["status"] for k, v in services.items()} == dict.fromkeys(
            ("worker", "scheduler", "rss_poller", "upgrade_scanner", "cloud_worker", "baidu_worker",
             "subtitle_autofill", "bangumi", "download_events", "download_sync",
             "download_commands", "download_review", "source_cleanup", "online_subtitles",
             "season_end", "placeholders", "maintenance", "archive_inspection", "media_staging"), "disabled"
        )


@pytest.mark.integration
def test_unreadable_download_queue_keeps_thread_diagnostics_and_probes_available(tmp_path):
    from backend.db import transfer_path

    app = create_app(tmp_path, start_worker=False)
    with TestClient(app) as client:
        # 辅助库按需初始化。运维查询不能创建、更换、修复或泄露读不到的文件。
        store = transfer_path(app.state.library.folder, "demo")
        path = "/api/health/scheduling"
        assert client.get(path).json()["queues"]["qb"]["status"] == "idle"
        assert not store.exists()
        store.write_bytes(b"SECRET: unreadable")
        response = client.get(path)
        assert response.status_code == 200 and "SECRET" not in response.text
        assert response.json()["queues"] == {"error_code": "DATABASE_ERROR"}
        assert response.json()["services"]["download_review"]["status"] == "disabled"
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/api/health").json()["status"] == "ok"
        assert store.read_bytes() == b"SECRET: unreadable"


@pytest.mark.integration
def test_queued_download_survives_a_cleared_client_address(tmp_path, monkeypatch):
    from test_download_controls import DownloadClient

    from backend.transfers import service

    qb = DownloadClient()
    monkeypatch.setattr(service, "QBittorrent", lambda _: qb)
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        lib = app.state.library
        cfg = lib.configure({"qb_url": "http://localhost:18912"})
        c = lib.create({"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "1"},
                       "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {})
        service.submit(lib.folder, cfg, c, {"magnet": "magnet:?xt=urn:btih:" + "a" * 40})
        lib.configure({"qb_url": ""})
        worker = lib.downloads.commands
        worker.start()
        for count in range(1, 4):
            worker.wake_event.set()
            assert eventually(lambda n=count: worker.diagnostics()["errors"].get("CONFIG_REQUIRED", 0) >= n)
        assert worker.health() == "running" and client.get("/healthz").status_code == 200
        assert not qb.rows
        lib.configure({"qb_url": cfg["qb_url"]})
        assert eventually(lambda: len(qb.rows) == 1 and worker.diagnostics()["last_success_at"])
        assert client.get("/healthz").status_code == 200


@pytest.mark.integration
def test_refused_login_is_held_for_all_workers_until_the_user_acts(tmp_path, monkeypatch):
    from test_download_controls import DownloadClient

    from backend.transfers import service

    qb, attempts, refused = DownloadClient(), [], False

    def connect(config):
        attempts.append(1)
        if refused:
            raise TransferError("AUTH_REQUIRED", "API Key 无效", 502, field="qb_api_key")
        return qb

    qb.version = lambda: "v5.1.0"
    monkeypatch.setattr(service, "QBittorrent", connect)
    app = create_app(tmp_path, "live", start_worker=False, clock=ManualClock())
    with TestClient(app) as client:
        lib = app.state.library
        cfg = lib.configure({"qb_url": "http://localhost:18913", "qb_api_key": "qbt_" + "a" * 28})
        c = lib.create({"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "1"},
                       "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {})
        service.submit(lib.folder, cfg, c, {"magnet": "magnet:?xt=urn:btih:" + "a" * 40})
        lib.downloads.step()
        service.submit(lib.folder, cfg, c, {"magnet": "magnet:?xt=urn:btih:" + "b" * 40})

        def tries():
            """唤醒全部线程各跑一轮，返回实际连了几次下载器。"""
            attempts.clear()
            lib.downloads.wake()
            lib.downloads.step()
            return len(attempts)

        refused = True
        # qB 默认连续失败 5 次就封禁来源。一轮里只试一次，之后按 1、5、25 分钟拉长。
        for hold in (60, 300, 1500):
            assert tries() == 1
            assert lib.downloads.sync._step() == hold
            lib.clock.advance(hold - 1)
            assert tries() == 0
            lib.clock.advance(1)
        assert tries() == 1
        # 用户保存设置后马上再试。Key 还是被拒绝，就从 1 分钟重新计时。
        assert client.put("/api/settings", json={}).status_code == 200
        assert tries() == 1 and lib.downloads.sync._step() == 60
        # 点「重新检查」同样马上再试。
        assert client.post(f"/api/collections/{c['id']}/retry").status_code == 200
        assert tries() == 1 and lib.downloads.sync._step() == 60
        # 用户在 qB 那边修好了。后台仍在等待，连接测试通过后才立即恢复。
        refused = False
        assert tries() == 0
        assert client.post("/api/settings/test", json={"service": "qb"}).json()["ok"]
        assert tries() >= 1 and len(qb.rows) == 2


@pytest.mark.integration
def test_scheduling_separates_qb_outage_from_manifest_files_and_media_waits(setup, monkeypatch):  # noqa: F811
    from backend.library.diagnostics import queues

    lib, root, qb, add, _ = setup
    add(preview=True)
    lib.downloads.commands.run(manual=True)
    lib.downloads.sync._step()
    before = queues(lib)
    assert before["waiting"]["manifest"] == 1
    assert before["qb"]["status"] == "ok"
    (root / "Show S01E01.mkv").rename(root / "copying")
    assert lib._work_once()
    lib.clock.advance(25)

    def offline():
        raise TransferError("UPSTREAM_TIMEOUT", "https://example.invalid?token=SECRET")

    monkeypatch.setattr(qb, "torrents", offline)
    sync = lib.downloads.sync
    sync.start()
    assert eventually(lambda: sync.diagnostics()["last_duration_ms"] is not None)
    assert sync.diagnostics()["error_code"] == "UPSTREAM_TIMEOUT"
    assert sync.health() == "running" and sync.diagnostics()["last_success_at"] is None
    result = queues(lib)
    assert result["qb"]["status"] == "unavailable"
    assert result["qb"]["errors"] == {"UPSTREAM_TIMEOUT": 1}
    assert result["transfers"] == {"ready": 1}
    assert result["waiting"] == {"qb": 1, "manifest": 0, "files": 1, "publication": 1}
    assert result["worker"]["oldest_wait_seconds"] == 20
    assert "SECRET" not in str(result) and "Show" not in str(result)


@pytest.mark.integration
def test_maintenance_runs_while_publication_and_season_checks_are_busy(tmp_path, monkeypatch):
    lib = create_app(tmp_path, start_worker=False).state.library
    media = threading.Event()
    season = threading.Event()
    pruned = threading.Event()
    release = threading.Event()

    def block(entered):
        entered.set()
        release.wait(WAIT * 2)
        return False

    monkeypatch.setattr(lib, "_work_once", lambda: block(media))
    monkeypatch.setattr("backend.tracking.season_end.step", lambda _: block(season))
    monkeypatch.setattr("backend.maintenance.prune", lambda *_: pruned.set())
    others, staging = lib.download_events.start, []

    def start_others():
        # 入库线程已经开始工作，其余线程才陆续启动。这时没有暂存线程，它就会自己写大文件。
        assert media.wait(WAIT)
        staging.append(lib.staging.health())
        others()

    monkeypatch.setattr(lib.download_events, "start", start_others)
    lib.start()
    try:
        assert staging == ["running"]
        assert season.wait(WAIT)
        assert pruned.wait(WAIT)
    finally:
        release.set()
        lib.close()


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


def test_shutdown_signals_every_service_before_waiting_for_any(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    library, poller = app.state.library, app.state.rss_poller
    entered = threading.Event()
    told = []

    def busy():
        entered.set()
        poller.stopped.wait(WAIT)
        # 订阅线程还在收尾时，片库就该已经收到停止信号，不再开始新的整理。
        told.append(all(s.stopped.wait(1) for s in (library, *library.services)))
        return 30

    monkeypatch.setattr(poller, "_step", busy)
    with TestClient(app):
        assert entered.wait(WAIT)
    assert told == [True]


def test_shutdown_shares_one_deadline_between_stuck_services(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.app.SHUTDOWN_TIMEOUT", 0.5, raising=False)
    app = create_app(tmp_path)
    release = threading.Event()
    stuck = (app.state.rss_poller, app.state.upgrade_scanner, app.state.library.maintenance)
    entered = [threading.Event() for _ in stuck]
    for service, event in zip(stuck, entered, strict=True):
        monkeypatch.setattr(service, "_step", lambda event=event: event.set() or release.wait(30) or 30)
    try:
        with TestClient(app):
            assert all(event.wait(WAIT) for event in entered)
            begun = time.monotonic()
        # 各等各的默认时长要十几秒，超过容器停止时的宽限期就会被强制结束。
        assert time.monotonic() - begun < 4
    finally:
        release.set()
