"""应用内更新：引导器换槽、回滚与底座接管，更新包的验签与安装，接口的权限和忙碌保护。"""

import base64
import gzip
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from api_shapes import check_shape
from fastapi.testclient import TestClient

from backend import __version__, backup
from backend.app import create_app
from backend.background import BackgroundService
from backend.launcher import Launcher
from backend.routes.system import background_services
from backend.schemas import responses as rs
from backend.selfupdate import manifest, releases, restart
from backend.selfupdate.layout import (
    BASE,
    LAUNCHER_PROTOCOL,
    Layout,
    architecture,
    lock_hash,
    python_version,
)
from backend.selfupdate.service import UpdateError, Updater
from scripts import release_update

ROOT = Path(__file__).resolve().parents[1]
LOCK = """
[[package]]
name = "app"
source = {{ virtual = "." }}
dependencies = [{{ name = "dep" }}]
[[package]]
name = "dep"
version = "{0}"
"""
# 代替 backend.server：只认识自己那一版的数据库结构，和 Alembic 遇到更新的修订号一样会拒绝启动。
SERVER = """
import http.server, json, os, pathlib, signal, sqlite3, sys, time
from backend import __version__
schema, behaviour = {schema}, {behaviour!r}
state = pathlib.Path(os.environ["ANIMEBD_STATE"])
db = sqlite3.connect(state / "live/library.sqlite3")
if db.execute("PRAGMA user_version").fetchone()[0] > schema:
    sys.exit("数据库结构比程序新")
db.execute(f"PRAGMA user_version={{schema}}")
db.execute("INSERT INTO starts VALUES (?)", (__version__,))
db.commit()
if behaviour == "crash":
    print("ImportError: 缺少依赖", file=sys.stderr, flush=True)
    os._exit(3)
if behaviour == "hang":
    time.sleep(600)
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(__version__.encode())
        if self.path == "/restart":
            self.wfile.flush(); os._exit(75)
    def log_message(self, *args): pass
def stop(*_):
    (state / "stopped").write_text(__version__); os._exit(0)
signal.signal(signal.SIGTERM, stop)
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["ANIMEBD_LISTEN_PORT"])), Handler).serve_forever()
"""


def write_code(folder, version, *, schema=1, behaviour="ok"):
    package = folder / "backend"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (package / "server.py").write_text(SERVER.format(schema=schema, behaviour=behaviour))


def write_base(folder, version):
    """底座带着真正的引导器，服务换成上面的替身。"""
    write_code(folder, version, schema=3 if version == "3.0.0" else 1)
    for name in ("launcher.py", "healthcheck.py", "selfupdate/__init__.py", "selfupdate/layout.py"):
        (folder / "backend" / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / "backend" / name, folder / "backend" / name)
    (folder / "uv.lock").write_text(LOCK.format("1"))
    return folder


def write_slot(layout, version, **changes):
    info = {
        "version": version, "python": python_version(), "arch": architecture(), "launcher": 1,
        "lockhash": lock_hash(LOCK.format("1")), "vendor": False, "blobs": [], **changes,
    }
    folder = layout.slot(version)
    (folder / "app/backend").mkdir(parents=True)
    (folder / "slot.json").write_text(json.dumps(info))
    return folder / "app"


@pytest.fixture
def installation(tmp_path):
    """装着 1.0.0 底座、已经备份好并准备换到 2.0.0 的状态文件夹。"""
    state = tmp_path / "state"
    (state / "live").mkdir(parents=True)
    with closing(sqlite3.connect(state / "live/library.sqlite3")) as db:
        db.executescript("PRAGMA journal_mode=WAL; PRAGMA user_version=1; CREATE TABLE starts(version TEXT);")
    (state / "live/u2-session.json").write_text("{}")
    backup.backup(state, state / "backups/pre-upgrade-1.0.0", log=lambda _: None)
    layout = Layout(state)
    trial = {
        "to": "2.0.0", "from": BASE, "from_version": "1.0.0", "mode": "live",
        "backup": "backups/pre-upgrade-1.0.0",
    }
    return SimpleNamespace(
        state=state, layout=layout, trial=trial, base=write_base(tmp_path / "base", "1.0.0")
    )


def starts(state, folder="live"):
    with closing(sqlite3.connect(state / folder / "library.sqlite3")) as db:
        return [row[0] for row in db.execute("SELECT version FROM starts")]


class Running:
    """在独立进程里运行引导器。-S 去掉 site-packages：引导器用到第三方依赖就会启动失败。"""

    def __init__(self, base, state):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        env = {
            **os.environ, "ANIMEBD_STATE": str(state), "ANIMEBD_LISTEN_HOST": "127.0.0.1",
            "ANIMEBD_LISTEN_PORT": str(port), "HOSHI_UPDATE_HEALTH_TIMEOUT": "5",
            "PYTHONPATH": str(base), "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.process = subprocess.Popen(
            [sys.executable, "-S", "-m", "backend.launcher"], cwd=base, env=env, stderr=subprocess.PIPE
        )

    def get(self, path="/"):
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            self.url + path, timeout=2
        ) as reply:
            return reply.read().decode()

    def wait(self, condition, seconds=25):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            assert self.process.poll() is None, self.process.stderr.read().decode()
            try:
                if condition():
                    return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError("引导器没有在限定时间内到达预期状态")

    def stop(self):
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(15)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        # 让引导器自己收尾，它会把服务一起停掉。服务在自己的会话里，直接杀掉引导器的话，
        # Linux 以外的系统上服务会留成孤儿进程，一直占着端口。
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process.wait()
        self.process.stderr.close()


@pytest.mark.integration
@pytest.mark.slow
def test_update_is_kept_until_a_newer_base_takes_over(installation, tmp_path):
    state, layout = installation.state, installation.layout
    # 不带 vendor 的旧版槽位沿用底座依赖，锁定版本一致时允许跨架构迁移。
    write_code(write_slot(layout, "2.0.0", arch="another"), "2.0.0", schema=2)
    write_slot(layout, "0.9.0")
    with Running(installation.base, state) as app:
        app.wait(lambda: app.get() == "1.0.0")
        assert layout.versions() == ["2.0.0"], "不比底座新的旧槽位应清理掉"
        layout.save({"pending": installation.trial})
        app.get("/restart")
        app.wait(lambda: layout.state().get("last"))
        assert layout.state()["last"]["result"] == "success"
        assert app.get() == "2.0.0" and layout.pointer() == "2.0.0" and layout.pointer("previous") == BASE
        assert app.stop() == 0
        assert (state / "stopped").read_text() == "2.0.0", "停止信号要转发给子进程"
    # 再次启动时走已安装槽位，不能重新进入试运行或回到底座。
    launcher = Launcher(state, base=installation.base, base_version="1.0.0", env={})
    assert launcher.select() == layout.slot("2.0.0")
    with Running(installation.base, state) as app:
        app.wait(lambda: app.get() == "2.0.0")
        assert "trial" not in layout.state() and layout.pointer() == "2.0.0"
    # 用户后来换了更新的镜像：由底座接管，旧槽位清理掉，数据沿用。
    with Running(write_base(tmp_path / "newer", "3.0.0"), state) as app:
        app.wait(lambda: app.get() == "3.0.0")
        assert layout.pointer() == BASE and layout.versions() == []
        assert layout.state()["last"]["result"] == "base"
        assert starts(state) == ["1.0.0", "2.0.0", "2.0.0", "3.0.0"]


@pytest.mark.integration
@pytest.mark.slow
def test_crashing_version_is_rolled_back_with_its_database(installation):
    state, layout = installation.state, installation.layout
    write_code(write_slot(layout, "2.0.0"), "2.0.0", schema=2, behaviour="crash")
    layout.save({"pending": installation.trial})
    with Running(installation.base, state) as app:
        app.wait(lambda: app.get() == "1.0.0")
    last = layout.state()["last"]
    assert last["result"] == "rolled_back" and last["to_version"] == "2.0.0"
    assert "退出码 3" in last["reason"] and "ImportError: 缺少依赖" in last["reason"]
    assert layout.pointer() == BASE and "trial" not in layout.state()
    assert layout.versions() == [], "起不来的版本不留在磁盘上"
    # 新版本改过的数据整个移开留证，连同没合并的 WAL；还原出来的只有备份里的内容。
    assert last["failed_state"] == "live.failed-2.0.0"
    assert (state / "live.failed-2.0.0/library.sqlite3-wal").is_file()
    assert starts(state, "live.failed-2.0.0") == ["2.0.0"]
    assert starts(state) == ["1.0.0"]
    assert (state / "live/u2-session.json").is_file(), "备份不含的登录凭据要沿用"


@pytest.mark.integration
@pytest.mark.slow
def test_hung_version_is_stopped_and_a_damaged_backup_never_replaces_the_data(installation):
    state, layout = installation.state, installation.layout
    write_code(write_slot(layout, "2.0.0"), "2.0.0", behaviour="hang")
    with open(state / "backups/pre-upgrade-1.0.0/live/library.sqlite3", "ab") as damaged:
        damaged.write(b"x")
    layout.save({"pending": installation.trial})
    with Running(installation.base, state) as app:
        app.wait(lambda: app.get() == "1.0.0")
    last = layout.state()["last"]
    assert last["result"] == "rolled_back" and "5 秒内没有通过健康检查" in last["reason"]
    assert "与清单不一致" in last["restore_error"] and "failed_state" not in last
    assert starts(state) == ["2.0.0", "1.0.0"]


@pytest.mark.integration
def test_rotation_preserves_manual_backups_even_with_update_names(installation):
    layout = installation.layout
    personal = layout.backups / "pre-upgrade-family"
    personal.mkdir()
    (personal / "notes").write_text("keep")
    layout.prune_backups(keep=0)
    assert (personal / "notes").read_text() == "keep"
    assert (layout.backups / "pre-upgrade-1.0.0/live/library.sqlite3").is_file()


@pytest.mark.integration
@pytest.mark.parametrize("next_base", ["1.0.0", "2.0.0"])
def test_rollback_interrupted_between_renames_is_finished_on_the_next_start(
    installation, monkeypatch, next_base,
):
    state, layout = installation.state, installation.layout
    write_slot(layout, "2.0.0")
    layout.save({"trial": {**installation.trial, "attempts": 2}})
    rename, calls = os.rename, []

    def power_cut(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise KeyboardInterrupt
        rename(source, target)

    monkeypatch.setattr(os, "rename", power_cut)
    launcher = Launcher(state, base=installation.base, base_version="1.0.0", env={})
    with pytest.raises(KeyboardInterrupt):
        launcher.select()
    assert not (state / "live").exists()
    monkeypatch.undo()
    launcher = Launcher(state, base=installation.base, base_version=next_base, env={})
    assert launcher.select() is None
    assert starts(state) == [] and (state / "live/u2-session.json").is_file()
    assert {p.name for p in state.iterdir()} >= {"live", "live.failed-2.0.0"}
    assert layout.state()["last"]["result"] == "rolled_back" and "trial" not in layout.state()


def test_background_work_waits_until_the_launcher_has_confirmed_the_new_version(
    installation, monkeypatch
):
    """没通过试运行时只有数据库会还原：确认之前动过的文件回不来，所以后台任务先不开工。"""
    class Worker(BackgroundService):
        steps = 0

        def _step(self):
            self.steps += 1
            return 0.01

    layout, library = installation.layout, SimpleNamespace(folder=installation.state / "live")

    def updater(worker):
        return Updater(library, "live", lambda: {"worker": worker})

    # 平常启动，或者不是引导器拉起的：不用等。
    layout.save({"last": {"result": "success"}})
    monkeypatch.setenv("HOSHI_LAUNCHER", "1")
    assert not updater(Worker()).hold_until_confirmed()
    layout.save({"trial": {**installation.trial, "attempts": 1}})
    monkeypatch.delenv("HOSHI_LAUNCHER")
    assert not updater(Worker()).hold_until_confirmed()

    monkeypatch.setenv("HOSHI_LAUNCHER", "1")
    worker = Worker()
    trying = updater(worker)
    assert trying.hold_until_confirmed(poll=0.01)
    worker.start()
    try:
        time.sleep(0.2)
        # 线程在（健康检查照常通过，引导器才会确认），但一轮都没有开始。
        assert worker.health() == "running" and worker.steps == 0
        state = layout.state()
        state.pop("trial")
        layout.save(state)
        time.sleep(0.05)
        assert not worker.steps  # 不能把上一次更新的成功记录当成本次确认。
        layout.save({"last": {"result": "success", "to_version": installation.trial["to"]}})
        deadline = time.monotonic() + 5
        while not worker.steps and time.monotonic() < deadline:
            time.sleep(0.01)
        assert worker.steps
    finally:
        worker.close()
        trying.close()


@pytest.mark.parametrize(
    "change, reason",
    [
        ({}, ""),
        ({"python": "2.7"}, "需要 Python 2.7"),
        ({"launcher": LAUNCHER_PROTOCOL + 1}, "需要更新的引导器"),
        ({"base_version": "1.0.1"}, "需要 1.0.1 或更高版本的镜像或套件"),
        ({"lockhash": "new-dependencies"}, f"没有提供 {architecture()} 架构的依赖包"),
    ],
    ids=["compatible", "python", "launcher", "base-version", "dependencies"],
)
def test_a_release_the_running_base_cannot_take_says_what_has_to_be_upgraded(change, reason):
    abi = {"python": python_version(), "launcher": LAUNCHER_PROTOCOL, "base_version": "1.0.0"}
    vendor = {"lockhash": "base-dependencies", "files": {}}
    for key, value in change.items():
        (abi if key in abi else vendor)[key] = value
    found = manifest.full_upgrade_reason(
        {"min_runtime_abi": abi, "layers": {"vendor": vendor}},
        base_version="1.0.0", base_lock="base-dependencies", arch=architecture(),
    )
    assert reason in found and bool(found) == bool(reason)


@pytest.mark.integration
@pytest.mark.parametrize(
    "change, reason",
    [
        ({"python": "2.7"}, "槽位需要 Python 2.7"),
        ({"launcher": LAUNCHER_PROTOCOL + 1}, "槽位需要更新的引导器"),
        ({"launcher": str(LAUNCHER_PROTOCOL)}, "槽位需要更新的引导器"),
        ({"lockhash": "older-dependencies"}, "底座的依赖版本已经变了"),
        ({"vendor": True, "arch": "another", "lockhash": "older-dependencies"}, "依赖是 another 架构"),
    ],
    ids=["python", "launcher", "launcher-unreadable", "base-dependencies", "arch"],
)
def test_incompatible_installed_slot_reports_the_reason_and_returns_to_base(
    installation, change, reason,
):
    layout = installation.layout
    write_slot(layout, "2.0.0", **change)
    layout.point("current", "2.0.0")
    launcher = Launcher(installation.state, base=installation.base, base_version="1.0.0", env={})
    assert launcher.select() is None
    last = layout.state()["last"]
    assert last["result"] == "incompatible" and reason in last["reason"]
    assert layout.pointer() == BASE


@pytest.mark.integration
def test_rollback_without_recoverable_data_never_starts_an_empty_library(installation, monkeypatch):
    state, layout = installation.state, installation.layout
    layout.save({"trial": {
        **installation.trial, "attempts": 2,
        "rollback": {"failed": "live.failed-2.0.0", "reason": "中断"},
    }})
    shutil.rmtree(state / "live")
    shutil.rmtree(layout.backups)
    launcher = Launcher(state, base=installation.base, base_version="2.0.0", env={})
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    monkeypatch.setattr(launcher, "serve", lambda _: pytest.fail("不能用空库启动"))
    assert launcher.run() != 0
    assert "rollback" in layout.state()["trial"]


def _trial_launcher(state):
    launcher = Launcher(state, base_version="1.0.0", env={})
    launcher.layout.save({"trial": {
        "from": BASE, "from_version": "1.0.0", "to": __version__, "mode": "live", "attempts": 1,
    }})
    return launcher


@pytest.mark.integration
def test_trial_defers_writes_and_work_until_launcher_commit(tmp_path, monkeypatch):
    from backend.transfers import controls

    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "test-owner-password")
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        token, _ = client.app.state.access_tokens.create("probe", "read", 1)
    monkeypatch.setenv("HOSHI_LAUNCHER", str(LAUNCHER_PROTOCOL))
    launcher = _trial_launcher(tmp_path)
    recovered = threading.Event()
    monkeypatch.setattr(controls, "recover_removals", lambda _: recovered.set())
    app = create_app(tmp_path, "live", start_worker=True)
    started, ran = threading.Event(), threading.Event()
    monkeypatch.setattr(app.state.library, "_before_start", started.set)
    for worker in background_services(app.state).values():
        monkeypatch.setattr(worker, "_step", lambda: ran.set() or 60)
    with TestClient(app) as client:
        # 试运行的健康探针可以使用旧令牌，但连「最近使用」时间也不能写。
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/health", headers=headers).status_code == 200
        assert client.get("/api/auth/session", headers=headers).json()["authenticated"]
        assert app.state.access_tokens.items()[0]["last_used"] is None
        client.auth = ("admin", "test-owner-password")
        assert client.get("/api/updates").json()["confirming"]
        assert not recovered.is_set() and not started.is_set() and not ran.is_set()
        assert client.put("/api/settings", json={"poster_language": "ja"}).status_code == 503
        assert client.get("/api/settings").json()["poster_language"] == "zh"
        assert client.post("/api/plex/webhook/invalid", json={}).status_code == 503
        launcher.commit()
        deadline = time.monotonic() + 5
        while (saved := client.put("/api/settings", json={"poster_language": "ja"})).status_code == 503:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert saved.status_code == 200 and saved.json()["poster_language"] == "ja"
        assert recovered.is_set()
        assert started.is_set() and ran.wait(2)


@pytest.mark.integration
def test_trial_recovery_failure_keeps_writes_closed_and_fails_health_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSHI_TRIAL_VERSION", __version__)
    app = create_app(tmp_path, "live", start_worker=False)

    def failed_recovery():
        raise OSError("模拟磁盘故障")

    monkeypatch.setattr(app.state.library, "recover_startup", failed_recovery)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        _trial_launcher(tmp_path).commit()
        deadline = time.monotonic() + 3
        while (health := client.get("/healthz")).status_code == 200:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert health.status_code == 503
        detail = client.get("/api/health")
        assert detail.status_code == 503 and detail.json()["worker"] == "failing"
        assert client.put("/api/settings", json={"poster_language": "ja"}).status_code == 503


@pytest.mark.integration
def test_trial_child_waits_for_valid_confirmation_without_enabling_disabled_services(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSHI_TRIAL_VERSION", __version__)
    layout = Layout(tmp_path)
    layout.root.mkdir()
    (layout.root / "state.json").write_text("{")
    # 首次试运行在确认前退出。下次启动确认时，旧实例也不能补跑恢复。
    first = create_app(tmp_path, "live", start_worker=False)
    abandoned = threading.Event()
    monkeypatch.setattr(first.state.library, "recover_startup", abandoned.set)
    with TestClient(first) as client:
        assert client.get("/api/updates").json()["confirming"]
    assert not abandoned.is_set()
    app = create_app(tmp_path, "live", start_worker=False)
    recovered = threading.Event()
    monkeypatch.setattr(app.state.library, "recover_startup", recovered.set)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/updates").json()["confirming"]
        assert client.put("/api/settings", json={"poster_language": "ja"}).status_code == 503
        assert not recovered.is_set()
        _trial_launcher(tmp_path).commit()
        assert recovered.wait(5)
        deadline = time.monotonic() + 5
        while client.get("/api/updates").json()["confirming"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        saved = client.put("/api/settings", json={"poster_language": "ja"})
        assert saved.status_code == 200 and saved.json()["poster_language"] == "ja"
        assert all(worker.thread is None for worker in background_services(app.state).values())
        assert not abandoned.is_set()


# ---- 下载与安装 ----


class Reply(io.BytesIO):
    headers = {"ETag": '"1"'}


@pytest.fixture
def release(tmp_path, monkeypatch):
    """用发布脚本打包并签名的 9.9.9，由替身代替 GitHub 提供；索引和依赖都与当前版本不同。"""
    source = tmp_path / "source"
    shutil.copytree(
        ROOT / "backend", source / "backend", ignore=shutil.ignore_patterns("__pycache__", "*.sqlite3")
    )
    package = source / "backend/__init__.py"
    package.write_text(package.read_text().replace(f'"{__version__}"', '"9.9.9"', 1))
    (source / release_update.INDEX).parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(source / release_update.INDEX)) as db:
        db.execute("CREATE TABLE years(year INTEGER)")
    (source / "frontend/dist").mkdir(parents=True)
    (source / "frontend/dist/index.html").write_text("new")
    (source / "uv.lock").write_text(LOCK.format("2"))
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor/marker.py").write_text("MARK = 1\n")
    files = tmp_path / "files"
    release_update.pack(
        files, root=source, version="9.9.9", vendors={architecture(): tmp_path / "vendor"}, notes="更新说明"
    )
    private, public = release_update.generate_key()
    keys = [base64.b64decode(public)]
    release_update.sign(files, private, keys)
    monkeypatch.setattr(manifest, "trusted_keys", lambda: keys)
    monkeypatch.setenv("HOSHI_LAUNCHER", str(LAUNCHER_PROTOCOL))
    monkeypatch.delenv("ANIMEBD_ADMIN_PASSWORD", raising=False)
    seen = []

    def open_url(url, _config, _headers=None, *, mirrored=False):
        seen.append(url)
        if url == releases.API:
            return Reply(json.dumps([
                {"tag_name": "v10.0.0-rc.1", "prerelease": True, "assets": []},
                {"tag_name": "v9.9.9", "assets": [{"name": p.name} for p in files.iterdir()]},
                {"tag_name": f"v{__version__}", "assets": []},
            ]).encode())
        prefix = "https://github.com/otame/hoshi-archive/releases/download/v9.9.9/"
        assert url.startswith(prefix), url
        return Reply((files / url.removeprefix(prefix)).read_bytes())

    monkeypatch.setattr(releases, "open_url", open_url)
    restarted = threading.Event()
    monkeypatch.setattr(restart, "request", restarted.set)
    app = create_app(tmp_path / "state", "live", start_worker=False)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, updater=app.state.updater, files=files, seen=seen, restarted=restarted,
            layout=app.state.updater.layout,
        )


def finished(release):
    release.updater.thread.join(60)
    return release.client.get("/api/updates").json()["job"]


@pytest.mark.integration
def test_update_distinguishes_archive_work_without_blocking_on_read_only_inspections(release):
    from backend.library import UNTIL_WOKEN

    lib = release.updater.library
    work = {"provider": "tmdb", "kind": "tv", "source_id": "101", "title": "Old"}
    old = lib.create(work, "aired", [], {}, lifecycle="archived")
    with lib.store.tx() as run:
        run("UPDATE collections SET inspect_at=?,next_run=? WHERE id=?", (lib.now(), UNTIL_WOKEN, old["id"]))
    status = release.client.get("/api/updates").json()
    assert status["media_queue"] == {"publication": 0, "review": 0, "inspection": 1}
    assert status["busy"] == []

    lib.wake(old["id"])
    lib.create({**work, "source_id": "102", "title": "New"}, "aired", [], {})
    status = release.client.get("/api/updates").json()
    assert status["media_queue"] == {"publication": 1, "review": 1, "inspection": 0}
    assert {task["label"]: task["count"] for task in status["busy"]} == {"入库整理": 1, "归档复查": 1}


@pytest.mark.integration
def test_release_requires_a_launcher_that_can_resume_rollback(release, monkeypatch):
    monkeypatch.setenv("HOSHI_LAUNCHER", "1")
    available = release.client.post("/api/updates/check").json()["available"]
    assert available["requires_full_upgrade"]
    assert "引导器" in available["full_upgrade_reason"]
    started = release.client.post("/api/updates/install", json={"version": "9.9.9", "when": "now"})
    assert started.status_code == 202
    job = finished(release)
    assert job["phase"] == "failed" and "镜像或套件" in job["error"]
    assert not release.restarted.is_set() and not release.layout.versions()


@pytest.mark.integration
def test_switch_includes_inflight_settings_in_backup_and_refuses_later_writes(release, monkeypatch):
    client, library = release.client, release.updater.library
    entered, finish = threading.Event(), threading.Event()
    configure = library.configure

    def slow_save(patch):
        if "poster_language" in patch:
            entered.set()
            finish.wait(30)
        return configure(patch)

    monkeypatch.setattr(library, "configure", slow_save)
    client.post("/api/updates/check").raise_for_status()
    with ThreadPoolExecutor(max_workers=1) as pool:
        saving = pool.submit(client.put, "/api/settings", json={"poster_language": "ja"})
        try:
            assert entered.wait(5)
            client.post("/api/updates/install", json={"version": "9.9.9", "when": "now"}).raise_for_status()
            deadline = time.monotonic() + 20
            while not (job := client.get("/api/updates").json()["job"])["waiting"]:
                assert job["phase"] not in ("failed", "restarting") and time.monotonic() < deadline, job
                time.sleep(0.05)
            assert not release.layout.backups.exists()
            assert client.put("/api/settings", json={"default_provider": "tvdb"}).status_code == 503
        finally:
            finish.set()
        assert saving.result().status_code == 200
    assert finished(release)["phase"] == "restarting"
    assert client.put("/api/settings", json={"default_provider": "tvdb"}).status_code == 503
    folder = release.layout.state_dir / release.layout.state()["pending"]["backup"]
    with closing(sqlite3.connect(folder / "live/library.sqlite3")) as db:
        assert json.loads(db.execute("SELECT value FROM settings").fetchone()[0])["poster_language"] == "ja"


@pytest.mark.integration
@pytest.mark.parametrize("when", ["now", "idle"])
def test_update_timeout_or_cancellation_leaves_an_unfinished_webhook_alone(release, monkeypatch, when):
    from backend.plex import routes
    from backend.selfupdate import service

    entered, finish = threading.Event(), threading.Event()

    def slow_event(*_):
        entered.set()
        finish.wait(30)

    monkeypatch.setattr(routes, "handle_event", slow_event)
    monkeypatch.setattr(service, "GRACE_SECONDS", 0.1)
    client = release.client
    client.post("/api/updates/check").raise_for_status()
    path = client.get("/api/plex/webhook").json()["path"]
    try:
        client.post(path, json={"event": "media.play"}).raise_for_status()
        assert entered.wait(5)
        assert "writers" in {task["key"] for task in client.get("/api/updates").json()["busy"]}
        client.post("/api/updates/install", json={"version": "9.9.9", "when": when}).raise_for_status()
        if when == "idle":
            deadline = time.monotonic() + 20
            while not (job := client.get("/api/updates").json()["job"])["waiting"]:
                assert job["phase"] not in ("failed", "restarting") and time.monotonic() < deadline, job
                time.sleep(0.05)
            client.post("/api/updates/cancel").raise_for_status()
        job = finished(release)
        if when == "idle":
            assert job["phase"] == "cancelled"
        else:
            assert job["phase"] == "failed" and "任务" in job["error"]
        assert not release.layout.backups.exists() and not release.restarted.is_set()
        assert client.put("/api/settings", json={"poster_language": "ja"}).status_code == 200
    finally:
        finish.set()


@pytest.mark.integration
@pytest.mark.slow
def test_install_waits_for_running_work_then_backs_up_and_hands_over(release):
    client, layout = release.client, release.layout
    found = client.post("/api/updates/check").json()
    check_shape(rs.UpdateStatus, found)
    # 稳定渠道不看预发布版；说明和体积取自验过签的清单。
    assert found["available"]["version"] == "9.9.9" and found["available"]["notes"] == "更新说明"
    assert not found["available"]["requires_full_upgrade"]
    assert not found["available"]["full_upgrade_reason"]
    layers = [p for p in release.files.iterdir() if p.suffix == ".gz"]
    assert len(layers) == 3
    assert found["available"]["download_size"] == sum(p.stat().st_size for p in layers)

    working, done = threading.Event(), threading.Event()

    class Copying(BackgroundService):
        def _step(self):
            working.set()
            done.wait(30)
            return 0

    worker = Copying()
    release.updater.services = lambda: {"worker": worker}
    worker.start()
    try:
        assert working.wait(5)
        time.sleep(1.1)
        refused = client.post("/api/updates/install", json={"version": "9.9.9"})
        assert refused.status_code == 409 and refused.json()["code"] == "UPDATE_BUSY"
        assert [t["label"] for t in refused.json()["busy"]] == ["入库整理"]

        accepted = client.post("/api/updates/install", json={"version": "9.9.9", "when": "idle"})
        assert accepted.status_code == 202
        deadline = time.monotonic() + 60
        while not (job := client.get("/api/updates").json()["job"])["waiting"]:
            assert job["phase"] not in ("failed", "cancelled") and time.monotonic() < deadline, job
            time.sleep(0.05)
        assert not layout.backups.exists() and not release.restarted.is_set()
        done.set()
        job = finished(release)
    finally:
        done.set()
        worker.close()
    assert job["phase"] == "restarting" and release.restarted.is_set(), job
    pending = layout.state()["pending"]
    assert pending == {
        "to": "9.9.9", "from": BASE, "from_version": __version__, "mode": "live",
        "backup": f"backups/pre-upgrade-{__version__}",
    }
    assert (layout.state_dir / pending["backup"] / "live/library.sqlite3").is_file()
    # 轮换不能损伤正在交接的还原点。
    layout.prune_backups(keep=0)
    assert (layout.state_dir / pending["backup"] / "live/library.sqlite3").is_file()
    slot = layout.slot("9.9.9")
    assert (slot / "vendor/marker.py").is_file() and (slot / "app/frontend/dist/index.html").is_file()
    index = slot / "app" / release_update.INDEX
    assert index.stat().st_nlink == 2, "索引与 blobs/ 共用一份"
    assert index.read_bytes() == gzip.decompress(next(release.files.glob("bangumi-*")).read_bytes())
    # 没变的层留在本机，下次只剩应用层要下载。
    app_size = (release.files / "app-9.9.9.tar.gz").stat().st_size
    assert client.get("/api/updates").json()["available"]["download_size"] == app_size
    # 随包提供当前架构的依赖时，即使与底座依赖不同也能完成交接。
    info = layout.slot_info("9.9.9")
    assert info["vendor"] and info["lockhash"] != release.updater.base_lock
    assert Launcher(layout.state_dir, base=release.updater.base, env={}).select() == slot


@pytest.fixture
def backup_job(installation):
    """只运行升级前的备份，用现成的状态目录和真实数据库，不重复构建签名发布包。"""
    updater = Updater(SimpleNamespace(folder=installation.state / "live"), "live")
    updater.job = {}
    return updater


@pytest.mark.integration
def test_rotation_preserves_files_added_before_registration(backup_job, monkeypatch):
    original = backup.backup

    def before_registration(root, dest, **kwargs):
        saved = original(root, dest, **kwargs)
        (dest / "live/family").write_bytes(b"private")
        return saved

    monkeypatch.setattr(backup, "backup", before_registration)
    folder = backup_job.layout.state_dir / backup_job._backup()
    backup_job.layout.prune_backups(keep=0)
    assert (folder / "live/library.sqlite3").is_file()
    assert (folder / "live/family").read_bytes() == b"private"


@pytest.mark.integration
def test_pre_upgrade_backup_requires_the_original_manifest(backup_job, monkeypatch):
    original = backup.backup

    def before_registration(root, dest, **kwargs):
        saved = original(root, dest, **kwargs)
        (dest / "manifest.json").write_text("{}")
        return saved

    monkeypatch.setattr(backup, "backup", before_registration)
    with pytest.raises(UpdateError, match="与清单不一致"):
        backup_job._backup()
    backup_job.layout.prune_backups(keep=0)
    assert (backup_job.layout.backups / f"pre-upgrade-{__version__}/live/library.sqlite3").is_file()


@pytest.mark.integration
def test_rotation_detects_content_changes_that_preserve_size_and_time(backup_job):
    folder = backup_job.layout.state_dir / backup_job._backup()
    db = folder / "live/library.sqlite3"
    original_stat = db.stat()
    with db.open("r+b") as handle:
        handle.seek(512)
        handle.write(b"private")
    os.utime(db, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    backup_job.layout.prune_backups(keep=0)
    assert db.read_bytes()[512:519] == b"private"
    assert (folder / "manifest.json").is_file()


@pytest.mark.integration
def test_rotation_only_removes_unmodified_automatic_backups(backup_job):
    layout = backup_job.layout
    target = layout.state_dir / backup_job._backup()
    notes = target / "live/notes"
    notes.write_text("keep")
    layout.prune_backups(keep=0)
    assert notes.read_text() == "keep"
    assert (target / "live/library.sqlite3").is_file()
    other = layout.state_dir / backup_job._backup()
    layout.prune_backups(keep=0)
    assert not other.exists()
    assert notes.read_text() == "keep"


@pytest.mark.integration
@pytest.mark.parametrize(
    "name, position, message",
    [(manifest.NAME, -3, "签名无效"), ("app-9.9.9.tar.gz", 200, "与清单不一致")],
)
def test_tampered_release_is_rejected_before_anything_is_installed(release, name, position, message):
    release.client.post("/api/updates/check")
    file = release.files / name
    raw = bytearray(file.read_bytes())
    raw[position] ^= 1
    file.write_bytes(raw)
    started = release.client.post("/api/updates/install", json={"version": "9.9.9", "when": "now"})
    assert started.status_code == 202
    job = finished(release)
    assert job["phase"] == "failed" and message in job["error"]
    assert release.layout.versions() == [] and "pending" not in release.layout.state()
    assert not release.layout.backups.exists() and not release.restarted.is_set()


@pytest.mark.integration
def test_only_a_signed_in_administrator_can_update_to_a_published_version(release, tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "owner-password")
    install = {"version": "9.9.9", "when": "now"}
    with TestClient(create_app(tmp_path / "locked", "live", start_worker=False)) as client:
        assert client.get("/api/updates").status_code == 401
        for action, body in (("check", None), ("install", install), ("cancel", None)):
            assert client.post(f"/api/updates/{action}", json=body).status_code == 401
        owner = {"auth": ("admin", "owner-password")}
        assert client.post("/api/updates/check", **owner).status_code == 200
        for body in (
            {**install, "url": "https://example.com/app.tar.gz"},
            {**install, "version": "https://example.com/app.tar.gz"},
            {**install, "version": "9.9.8"},
            {**install, "version": __version__},
        ):
            assert client.post("/api/updates/install", json=body, **owner).status_code == 422, body
        assert client.app.state.updater.job is None
    monkeypatch.delenv("ANIMEBD_ADMIN_PASSWORD")
    release.seen.clear()
    with TestClient(create_app(tmp_path / "demo", "demo", start_worker=False)) as client:
        assert client.get("/api/updates").json()["supported"] is False
        for action, body in (("check", None), ("install", install), ("cancel", None)):
            refused = client.post(f"/api/updates/{action}", json=body)
            assert refused.status_code == 403 and refused.json()["code"] == "UPDATE_DEMO"
    assert release.seen == [], "演示模式不访问 GitHub"
