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
from backend.schemas import responses as rs
from backend.selfupdate import manifest, releases, restart
from backend.selfupdate.layout import (
    BASE,
    LAUNCHER_PROTOCOL,
    Layout,
    architecture,
    incompatibility,
    lock_hash,
    python_version,
)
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
    write_code(write_slot(layout, "2.0.0"), "2.0.0", schema=2)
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
    # 用户后来换了更新的镜像：由底座接管，旧槽位清理掉，数据沿用。
    with Running(write_base(tmp_path / "newer", "3.0.0"), state) as app:
        app.wait(lambda: app.get() == "3.0.0")
        assert layout.pointer() == BASE and layout.versions() == []
        assert layout.state()["last"]["result"] == "base"
        assert starts(state) == ["1.0.0", "2.0.0", "3.0.0"]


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
def test_rollback_interrupted_between_renames_is_finished_on_the_next_start(installation, monkeypatch):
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
    assert launcher.select() is None
    assert starts(state) == [] and (state / "live/u2-session.json").is_file()
    assert {p.name for p in state.iterdir()} >= {"live", "live.failed-2.0.0"}
    assert layout.state()["last"]["result"] == "rolled_back" and "trial" not in layout.state()


def test_background_work_waits_until_the_launcher_has_confirmed_the_new_version(
    installation, monkeypatch
):
    """没通过试运行时只有数据库会还原：确认之前动过的文件回不来，所以后台任务先不开工。"""
    from backend.selfupdate.service import Updater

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
        layout.save(state)  # 引导器确认更新成功。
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
        # 换了依赖但带着这个架构的依赖包：可以应用内更新。
        ({"lockhash": "new-dependencies", "files": {architecture(): {}}}, ""),
    ],
    ids=["compatible", "python", "launcher", "base-version", "dependencies", "bundled-dependencies"],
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


@pytest.mark.parametrize(
    "change, reason",
    [
        ({}, ""),
        ({"python": "2.7"}, "槽位需要 Python 2.7"),
        ({"launcher": LAUNCHER_PROTOCOL + 1}, "槽位需要更新的引导器"),
        ({"launcher": str(LAUNCHER_PROTOCOL)}, "槽位需要更新的引导器"),
        ({"lockhash": "older-dependencies"}, "底座的依赖版本已经变了"),
        ({"vendor": True, "arch": "another"}, "依赖是 another 架构"),
        # 自带依赖的槽位不看底座的依赖版本。
        ({"vendor": True, "lockhash": "older-dependencies"}, ""),
    ],
    ids=["compatible", "python", "launcher", "launcher-unreadable", "base-dependencies", "arch", "own-dependencies"],
)
def test_an_installed_slot_the_base_cannot_run_says_why(change, reason):
    slot = {
        "python": python_version(), "arch": architecture(), "launcher": LAUNCHER_PROTOCOL,
        "lockhash": "base-dependencies", "vendor": False, **change,
    }
    found = incompatibility(slot, "base-dependencies")
    assert reason in found and bool(found) == bool(reason)


def test_slot_built_for_another_runtime_falls_back_to_the_base(installation):
    layout = installation.layout
    write_slot(layout, "2.0.0", lockhash="0" * 16)
    layout.point("current", "2.0.0")
    launcher = Launcher(installation.state, base=installation.base, base_version="1.0.0", env={})
    assert launcher.select() is None
    last = layout.state()["last"]
    assert last["result"] == "incompatible" and "依赖版本已经变了" in last["reason"]
    assert layout.pointer() == BASE
    # 自带依赖的槽位不看底座的依赖，但其中的扩展只能用在同一架构上。
    slot = layout.slot("2.0.0")
    info = json.loads((slot / "slot.json").read_text())
    for arch, runs in ((architecture(), True), ("riscv64", False)):
        (slot / "slot.json").write_text(json.dumps({**info, "vendor": True, "arch": arch}))
        layout.point("current", "2.0.0")
        assert (launcher.select() == slot) is runs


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
    monkeypatch.setenv("HOSHI_LAUNCHER", "1")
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
@pytest.mark.slow
def test_install_waits_for_running_work_then_backs_up_and_hands_over(release):
    client, layout = release.client, release.layout
    found = client.post("/api/updates/check").json()
    check_shape(rs.UpdateStatus, found)
    # 稳定渠道不看预发布版；说明和体积取自验过签的清单。
    assert found["available"]["version"] == "9.9.9" and found["available"]["notes"] == "更新说明"
    assert not found["available"]["requires_full_upgrade"]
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
    slot = layout.slot("9.9.9")
    assert (slot / "vendor/marker.py").is_file() and (slot / "app/frontend/dist/index.html").is_file()
    index = slot / "app" / release_update.INDEX
    assert index.stat().st_nlink == 2, "索引与 blobs/ 共用一份"
    assert index.read_bytes() == gzip.decompress(next(release.files.glob("bangumi-*")).read_bytes())
    # 没变的层留在本机，下次只剩应用层要下载。
    app_size = (release.files / "app-9.9.9.tar.gz").stat().st_size
    assert client.get("/api/updates").json()["available"]["download_size"] == app_size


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
