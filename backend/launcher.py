"""常驻的引导器：选出要运行的版本，拉起 ``python -m backend.server`` 并负责换槽和回滚。

    python -m backend.launcher

Docker 里它是 PID 1，群晖套件里它的进程号写进 PID 文件。它始终运行镜像或套件自带的那份
代码（底座），应用内更新只替换子进程，所以坏掉的更新不会让它自己起不来。只用标准库，
不导入 FastAPI 等第三方依赖。

启动时：

1. 底座版本不低于槽位版本（用户换了新镜像或新套件）时改用底座，并清理过期槽位。
2. 槽位的 Python 版本、架构或依赖和底座对不上时改用底座，原因写进 state.json。
3. 子进程以 EXIT_RESTART 退出时不跟着退出，重新选择版本再拉起。

换到新版本后先试运行：在限定时间内连续通过 /healthz 才算更新成功。子进程退出、超时，或者
试运行期间整机重启过多次，都会换回原来的版本，并把新版本可能改过结构的数据文件夹移到
``<模式>.failed-<版本>`` 留证，用升级前的备份还原。每一步都先记到 state.json，中途断电后
下次启动接着做完。

环境变量 HOSHI_UPDATE_HEALTH_TIMEOUT 可以延长试运行的时限（秒，默认 60）。
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

from . import __version__, healthcheck
from .selfupdate.layout import (
    BASE,
    EXIT_RESTART,
    LAUNCHER_PROTOCOL,
    Layout,
    base_lock_hash,
    child_env,
    incompatibility,
    version_key,
)

#: 收到停止信号后等子进程收尾的时间，和 compose.yaml 的 stop_grace_period 一致。
STOP_GRACE = 40
#: 连续几次健康检查通过才算稳定。
HEALTHY_PASSES = 3
#: 试运行期间引导器自己被重启（断电、容器重建）几次之后放弃新版本。
MAX_ATTEMPTS = 2
#: 备份有意不包含的连接凭据（见 backend/backup.py）。同一台机器上回滚时直接沿用，免得重新登录。
CREDENTIALS = ("u2-session.json", "openlist.json", "baidu-connection")


def log(message):
    print(f"[launcher] {message}", file=sys.stderr, flush=True)


def _die_with_parent():
    """引导器被强制结束时子进程一起退出，不留下占着端口和数据库的孤儿。只有 Linux 支持。"""
    with suppress(Exception):
        import ctypes

        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def _free_name(folder, name):
    """folder 里还没被占用的名字：name、name-2、name-3……"""
    candidate, n = name, 1
    while (folder / candidate).exists():
        n += 1
        candidate = f"{name}-{n}"
    return candidate


class Launcher:
    def __init__(self, state, *, base=None, base_version=__version__, env=None):
        self.layout = Layout(state)
        self.base = Path(base or Path(__file__).resolve().parents[1])
        self.base_version = base_version
        self.env = dict(os.environ if env is None else env)
        try:
            self.health_timeout = max(5.0, float(self.env.get("HOSHI_UPDATE_HEALTH_TIMEOUT", 60)))
        except ValueError:
            self.health_timeout = 60.0
        self.child = None
        self.stopping = None
        self.stop_deadline = None
        self.tail = deque(maxlen=20)

    # ---- 选择版本 ----

    def _is_newer(self, version):
        return version_key(version) > version_key(self.base_version)

    def _finish(self, state, result, source, target, **extra):
        """记下最近一次结果，设置页据此提示。"""
        state["last"] = {
            "result": result, "from_version": source, "to_version": target, "at": time.time(), **extra,
        }

    def select(self):
        """处理待切换和没做完的回滚，返回要运行的槽位文件夹；None 表示底座。"""
        state = self.layout.state()
        if "rollback" in (state.get("trial") or {}):
            # 上次可能刚把原库移开。即使底座更新了，也要先把活动目录恢复完整。
            self.rollback(state["trial"]["rollback"]["reason"])
            state = self.layout.state()
        pending = state.pop("pending", None)
        if pending:
            state["trial"] = {**pending, "attempts": 0}
            self.layout.save(state)
        trial = state.get("trial")
        if trial and not self._is_newer(trial["to"]):
            # 试运行还没结束就换了更新的镜像或套件，由底座接管。
            state.pop("trial")
            self.layout.save(state)
            trial = None
        if trial:
            if trial["attempts"] >= MAX_ATTEMPTS:
                self.rollback("新版本多次启动都没有通过健康检查")
            else:
                self.layout.point("previous", trial["from"])
                self.layout.point("current", trial["to"])
                info = self.layout.slot_info(trial["to"])
                reason = (
                    incompatibility(info, base_lock_hash(self.base)) if info else "槽位文件不完整"
                )
                if reason:
                    self.rollback(reason)
                else:
                    return self.layout.slot(trial["to"])
        return self._settled()

    def _settled(self):
        """没有试运行时用 current；底座更新或槽位不能用时改用底座。"""
        current = self.layout.pointer()
        if current == BASE:
            self._drop_outdated()
            return None
        state = self.layout.state()
        if not self._is_newer(current):
            log(f"底座 {self.base_version} 不低于槽位 {current}，改用底座")
            self._finish(state, "base", current, self.base_version)
        else:
            info = self.layout.slot_info(current)
            reason = incompatibility(info, base_lock_hash(self.base)) if info else "槽位文件不完整"
            if not reason:
                return self.layout.slot(current)
            log(f"槽位 {current} 不能使用：{reason}；改用底座 {self.base_version}")
            self._finish(
                state, "incompatible", current, self.base_version,
                reason=f"{reason}。数据可能已由 {current} 升级过，请把镜像或套件更新到 {current} 或更高版本",
            )
        self.layout.save(state)
        self.layout.point("current", BASE)
        self.layout.point("previous", BASE)
        self._drop_outdated()
        return None

    def _current(self):
        """不写任何文件，直接取 current 指向的版本。"""
        current = self.layout.pointer()
        if current != BASE and self._is_newer(current) and self.layout.slot_info(current):
            return self.layout.slot(current)
        return None

    def _drop_outdated(self):
        versions = self.layout.versions()
        keep = {v for v in versions if self._is_newer(v)}
        if len(keep) < len(versions):
            self.layout.prune(keep)

    # ---- 试运行的结果 ----

    def commit(self):
        state = self.layout.state()
        trial = state.pop("trial")
        self._finish(state, "success", trial["from_version"], trial["to"])
        # 先清理再记结果：记下结果之后应用就可能开始下一次更新，不能删到它正在下载的文件。
        self.layout.prune({trial["to"], trial["from"]})
        self.layout.prune_backups()
        self.layout.save(state)
        log(f"已更新到 {trial['to']}")

    def rollback(self, reason):
        state = self.layout.state()
        trial = state["trial"]
        plan = trial.get("rollback")
        if plan is None:
            plan = trial["rollback"] = {
                "reason": reason,
                "failed": _free_name(
                    self.layout.state_dir, f"{trial['mode']}.failed-{trial['to']}"
                ),
            }
            self.layout.save(state)
        log(f"更新到 {trial['to']} 失败，换回 {trial['from_version']}：{plan['reason']}")
        extra = {"reason": plan["reason"], "backup": trial.get("backup")}
        if trial.get("backup"):
            try:
                self.restore(trial, plan["failed"])
                extra["failed_state"] = plan["failed"]
            except (OSError, ValueError, KeyError) as exc:
                log(f"没有还原数据：{exc}")
                live = self.layout.state_dir / trial["mode"]
                failed = self.layout.state_dir / plan["failed"]
                if failed.exists() and not live.exists():
                    # 数据文件夹不能缺着：旧版本会当成全新安装，建出一套空的数据库。
                    os.rename(failed, live)
                extra["restore_error"] = str(exc)
        if not (self.layout.state_dir / trial["mode"]).is_dir():
            raise RuntimeError("回滚尚未恢复数据目录，请检查升级前的备份")
        self.layout.point("current", trial["from"])
        self.layout.point("previous", BASE)
        with suppress(OSError):
            self.layout.prune({trial["from"]})  # 起不来的版本不留；要重试时重新下载应用层。
        state.pop("trial")
        self._finish(state, "rolled_back", trial["from_version"], trial["to"], **extra)
        self.layout.save(state)

    def restore(self, trial, failed_name):
        """把模式文件夹整个移开，再用升级前的备份重建。

        不往原文件夹里覆盖：残留的 -wal/-shm 会被 SQLite 合并进恢复的库（见 backend/backup.py）。
        先在旁边拼好、核对过哈希再改名，所以模式文件夹要么是旧的、要么是完整还原的。
        """
        root, mode = self.layout.state_dir, trial["mode"]
        live, failed, staged = root / mode, root / failed_name, root / f".{mode}.restoring"
        if failed.exists() and live.exists():
            return  # 上次已经做到最后一步。
        source = root / trial["backup"]
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(mode=0o700)
        for entry in manifest["files"]:
            path = Path(entry["path"])
            if path.parts[0] != mode or ".." in path.parts:
                continue
            target = staged.joinpath(*path.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / path, target)
            with open(target, "rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != entry["sha256"]:
                    raise ValueError(f"备份文件与清单不一致：{path}")
        if not any(staged.iterdir()):
            raise ValueError(f"备份里没有 {mode} 的数据")
        held = failed if failed.exists() else live
        for name in CREDENTIALS:
            item = held / name
            if item.is_dir():
                shutil.copytree(item, staged / name)
            elif item.is_file():
                shutil.copy2(item, staged / name)
        if live.exists():
            os.rename(live, failed)
        os.rename(staged, live)

    # ---- 子进程 ----

    def _signal(self, signum, _frame):
        self.stopping = signum
        if self.stop_deadline is None:
            self.stop_deadline = time.monotonic() + STOP_GRACE
        if self.child is not None and self.child.poll() is None:
            self.child.send_signal(signum)

    def _spawn(self, slot, watch):
        env = child_env(self.env, self.base, slot)
        env["HOSHI_LAUNCHER"] = str(LAUNCHER_PROTOCOL)
        env["HOSHI_BASE_VERSION"] = self.base_version
        env["HOSHI_BASE_DIR"] = str(self.base)
        if watch:
            env["HOSHI_TRIAL_VERSION"] = slot.name if slot else self.base_version
        else:
            env.pop("HOSHI_TRIAL_VERSION", None)
        self.tail.clear()
        self.child = subprocess.Popen(
            [sys.executable, "-m", "backend.server"],
            cwd=(slot / "app") if slot else self.base,
            env=env,
            # 终端里的 Ctrl-C 只由引导器转发一次，uvicorn 收到两次会放弃收尾。
            start_new_session=True,
            preexec_fn=_die_with_parent if sys.platform == "linux" else None,
            stderr=subprocess.PIPE if watch else None,
        )
        if watch:
            threading.Thread(target=self._relay, args=(self.child.stderr,), daemon=True).start()
        if self.stopping is not None:  # 信号正好在拉起的途中到达。
            self.child.send_signal(self.stopping)

    def _relay(self, pipe):
        """试运行的错误输出照常写进日志，同时留下最后几行说明失败原因。"""
        for line in iter(pipe.readline, b""):
            self.tail.append(line.decode("utf-8", "replace").strip())
            with suppress(OSError):
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()

    def _last_words(self):
        time.sleep(0.2)  # 等转发线程读完管道里剩下的内容。
        line = next((text for text in reversed(self.tail) if text), "")
        return f"：{line[:300]}" if line else ""

    def _reap(self):
        """PID 1 要回收孤儿进程，例如应用退出时还没结束的 ffmpeg。"""
        if os.getpid() != 1:
            return
        while True:
            try:
                done = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if done is None or done.si_pid == self.child.pid:
                    return
                os.waitpid(done.si_pid, os.WNOHANG)
            except ChildProcessError:
                return

    def _end_child(self):
        self.child.terminate()
        try:
            self.child.wait(10)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()

    def serve(self, slot):
        """运行一个版本直到它结束。返回引导器的退出码；None 表示重新选择版本再拉起。"""
        state = self.layout.state()
        trial = state.get("trial")
        if trial:
            trial["attempts"] += 1
            with suppress(OSError):  # 磁盘写满时也要能启动。
                self.layout.save(state)
        self._spawn(slot, watch=bool(trial))
        log(f"运行 {trial['to'] if trial else slot.name if slot else self.base_version}")
        deadline = time.monotonic() + self.health_timeout
        next_probe, passes = 0.0, 0
        while (code := self.child.poll()) is None:
            now = time.monotonic()
            if self.stopping is not None:
                if now >= self.stop_deadline:
                    self.child.kill()
            elif trial and now >= next_probe:
                passes = passes + 1 if healthcheck.main() == 0 else 0
                next_probe = time.monotonic() + 1
                if passes >= HEALTHY_PASSES:
                    self.commit()
                    trial = None
                elif not passes and now >= deadline:
                    self._end_child()
                    if self.stopping is None:
                        self.rollback(
                            f"新版本在 {self.health_timeout:.0f} 秒内没有通过健康检查"
                            + self._last_words()
                        )
                        return None
            self._reap()
            time.sleep(0.25)
        if self.stopping is not None:
            return 0 if code in (0, EXIT_RESTART, -self.stopping) else 128 - code if code < 0 else code
        if trial:
            self.rollback(f"新版本启动后退出（退出码 {code}）" + self._last_words())
            return None
        if code == EXIT_RESTART:
            return None
        return 128 - code if code < 0 else code

    def run(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, self._signal)
        while True:
            try:
                slot = self.select()
            except Exception as exc:  # 记录损坏或磁盘写满不能让应用从此起不来。
                if "rollback" in (self.layout.state().get("trial") or {}):
                    log(f"回滚未完成，停止启动以免创建空库：{exc!r}")
                    return 1
                log(f"处理更新记录时出错，沿用当前版本：{exc!r}")
                slot = self._current()
            if self.stopping is not None:
                return 0
            code = self.serve(slot)
            if code is not None:
                return code


def main():
    return Launcher(os.environ.get("ANIMEBD_STATE") or ".state").run()


if __name__ == "__main__":
    sys.exit(main())
