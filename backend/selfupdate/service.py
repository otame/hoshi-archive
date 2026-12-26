"""一次应用内更新的完整过程，以及检查更新的缓存。

顺序是：核对清单 → 下载 → 验证并解压到新槽位 → 试导入 → 等手头任务做完 → 备份 → 写下
待切换标记并退出。换槽、健康检查和回滚由引导器负责（backend/launcher.py）。前几步都不碰正在
运行的版本，随时可以取消或失败；暂停后台任务之后才备份，备份和重启之间不会再有整理写入。
"""

import gzip
import hashlib
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from functools import cached_property, lru_cache
from pathlib import Path, PurePosixPath

from .. import __version__
from . import manifest, releases, restart
from .layout import (
    BACKUP_PREFIX,
    BASE,
    LAUNCHER_PROTOCOL,
    Layout,
    architecture,
    base_lock_hash,
    child_env,
    python_version,
    read_json,
    version_key,
    write_json,
)

log = logging.getLogger(__name__)

#: 自动检查的间隔。只在有人打开网页时检查，没人用时不访问 GitHub。
CHECK_INTERVAL = 12 * 3600
#: 检查失败后隔多久再自动重试。
RETRY_INTERVAL = 3600
#: 连续点「检查更新」时，这段时间内直接用上次的结果。
CHECK_PAUSE = 30
#: 选择立即更新时，最多等手头的任务这么久。
GRACE_SECONDS = 15

INDEX = Path("backend/catalog/data/bangumi.sqlite3")
_INSTALL_METHODS = {"docker", "spk"}
# queues() 里算「正在处理」的积压。其余各项（在线字幕、完结检查等）重启后照常继续，不必等。
_QUEUES = {
    "worker": "入库整理",
    "media_staging": "写入媒体库",
    "cloud_worker": "云下载",
    "download_commands": "下载指令",
    "source_cleanup": "清理下载源",
}
# 这些线程一轮就是一件实际的工作，做到一半时重启要重来。
_WORKERS = {
    "worker": "入库整理",
    "media_staging": "写入媒体库",
    "cloud_worker": "云下载",
    "source_cleanup": "清理下载源",
    "baidu_worker": "百度网盘回传",
}


class UpdateError(Exception):
    def __init__(self, message, code, status=409, **extra):
        super().__init__(message)
        self.message, self.code, self.status, self.extra = message, code, status, extra


class Cancelled(Exception):
    pass


@lru_cache(maxsize=4)
def _file_sha256(path, _modified):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def file_sha256(path):
    return _file_sha256(str(path), path.stat().st_mtime_ns)


def _extract(archive, target, limit, allowed=()):
    """解开更新包：只接受普通文件和文件夹，不接受链接、设备和跳出目标文件夹的路径。"""
    total = 0
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            inside = not path.is_absolute() and ".." not in path.parts and "\\" not in member.name
            if not inside or not (member.isfile() or member.isdir()) or (
                allowed and not any(path.is_relative_to(a) for a in allowed)
            ):
                raise UpdateError(f"更新包里有不允许的条目：{member.name}", "UPDATE_INVALID")
            total += member.size
            if total > limit:
                raise UpdateError("更新包解开后超过清单写明的大小", "UPDATE_INVALID")
            tar.extract(member, target, filter="data")


class Updater:
    def __init__(self, library, mode, services=dict):
        self.library = library
        self.mode = mode
        self.services = services  # 返回 {名称: BackgroundService}；在应用组装完成后才取。
        self.layout = Layout(library.folder.parent)
        self.base = Path(os.environ.get("HOSHI_BASE_DIR") or Path(__file__).resolve().parents[2])
        self.base_version = os.environ.get("HOSHI_BASE_VERSION") or __version__
        method = os.environ.get("HOSHI_INSTALL_METHOD", "")
        self.install_method = method if method in _INSTALL_METHODS else "source"
        self.lock = threading.Lock()
        self.checking = threading.Lock()
        self.cancel_event = threading.Event()
        self._closing = threading.Event()
        self.job = None
        self.thread = None

    @cached_property
    def base_lock(self):
        return base_lock_hash(self.base)

    # ---- 能不能更新 ----

    def unsupported(self):
        if self.mode != "live":
            return "演示模式不能更新"
        if not os.environ.get("HOSHI_LAUNCHER"):
            return "当前不是由内置引导器启动的，请按原来的方式更新"
        if not manifest.trusted_keys():
            return "这个版本没有内置发布公钥，请通过更新镜像或套件升级"
        return ""

    def require_supported(self):
        if self.mode != "live":
            raise UpdateError("演示模式不能更新", "UPDATE_DEMO", 403)
        if reason := self.unsupported():
            raise UpdateError(reason, "UPDATE_UNSUPPORTED")

    # ---- 检查更新 ----

    def _cache(self):
        return read_json(self.layout.root / "check.json")

    def _candidate(self, cache, channel):
        """当前渠道里比正在运行的版本新的最高版本。预发布渠道也包括正式版。"""
        rows = [
            row
            for row in cache.get("releases") or ()
            if (channel == "prerelease" or not row["prerelease"])
            and version_key(row["version"]) > version_key(__version__)
        ]
        return max(rows, key=lambda row: version_key(row["version"]), default=None)

    def _due(self, cache, config):
        found = self._candidate(cache, config["update_channel"])
        if cache.get("error"):
            wait = RETRY_INTERVAL
        elif found and found["version"] != cache.get("manifest_version"):
            wait = CHECK_PAUSE  # 换了渠道或刚升级过，缓存的清单不是现在这个候选版本的。
        else:
            wait = CHECK_INTERVAL
        return not 0 <= time.time() - cache.get("checked_at", 0) < wait

    def check(self, *, force=False):
        """问一次 GitHub 并保存结果。失败也记下来，之前读到的版本照旧保留。"""
        with self.checking:
            config, cache = self.library.config(), self._cache()
            recent = 0 <= time.time() - cache.get("checked_at", 0) < CHECK_PAUSE
            if self._due(cache, config) or (force and (not recent or cache.get("error"))):
                self._refresh(cache, config)

    def _refresh(self, cache, config):
        cache.update(checked_at=time.time(), error="")
        try:
            rows, etag = releases.fetch_releases(config, cache.get("etag"))
            if rows is not None:
                cache.update(releases=rows, etag=etag)
            found = self._candidate(cache, config["update_channel"])
            cache.update(manifest_version=found and found["version"], manifest="", signature="")
            if found and {manifest.NAME, manifest.SIGNATURE} <= set(found["assets"]):
                raw, signature = self._read_manifest(found["version"], config)
                cache.update(manifest=raw.decode("utf-8"), signature=signature.decode("ascii"))
        except (releases.ReleaseError, manifest.ManifestError) as exc:
            cache["error"] = str(exc)
        except UnicodeDecodeError:
            cache["error"] = "更新清单的编码无效"
        write_json(self.layout.root / "check.json", cache)

    @staticmethod
    def _read_manifest(version, config):
        raw = releases.read_asset(version, manifest.NAME, config, 1 << 20)
        signature = releases.read_asset(version, manifest.SIGNATURE, config, 4096)
        manifest.load(raw, signature, version)
        return raw, signature

    def recheck(self):
        """渠道或镜像改了：下次读状态时重新检查。"""
        cache = self._cache()
        if cache:
            write_json(self.layout.root / "check.json", {**cache, "checked_at": 0})

    def _check_if_due(self):
        if self.unsupported() or self.checking.locked():
            return
        if self._due(self._cache(), self.library.config()):
            threading.Thread(target=self._quiet_check, name="update-check", daemon=True).start()

    def _quiet_check(self):
        try:
            self.check()
        except Exception as exc:
            log.warning("自动检查更新失败：%s", type(exc).__name__)

    # ---- 状态 ----

    def _downloads(self, data):
        """这次要下载的层；本机已有内容相同的就不再下载。"""
        layers = data["layers"]
        wanted = [("app", layers["app"])]
        content = layers["bangumi"]["content_sha256"]
        if not (self.layout.blobs / f"bangumi-{content}.sqlite3").is_file():
            index = Path(__file__).resolve().parents[2] / INDEX
            if not index.is_file() or file_sha256(index) != content:
                wanted.append(("bangumi", layers["bangumi"]))
        vendor = self._vendor(data)
        if vendor and not (self.layout.blobs / vendor["file"]).is_file():
            wanted.append(("vendor", vendor))
        return wanted

    def _vendor(self, data):
        """需要随槽位安装的依赖包；依赖和底座一致时为 None。"""
        vendor = data["layers"]["vendor"]
        if vendor["lockhash"] == self.base_lock:
            return None
        return vendor["files"].get(architecture())

    def _full_upgrade(self, data):
        return manifest.full_upgrade_reason(
            data, base_version=self.base_version,
            base_lock=self.base_lock, arch=architecture(),
        )

    def _available(self, cache, channel):
        found = self._candidate(cache, channel)
        if not found:
            return None
        view = {
            "version": found["version"],
            "channel": "prerelease" if found["prerelease"] else "stable",
            "published_at": found["published_at"],
            "notes": found["notes"],
            "url": releases.release_page(found["version"]),
            "download_size": None,
            "requires_full_upgrade": True,
            "full_upgrade_reason": "这个版本没有提供应用内更新包",
        }
        if cache.get("manifest_version") != found["version"]:
            view["full_upgrade_reason"] = "还没有读到这个版本的更新清单，请重新检查"
        elif cache.get("manifest"):
            try:
                data = manifest.load(
                    cache["manifest"].encode(), cache["signature"].encode(), found["version"]
                )
            except manifest.ManifestError as exc:
                view["full_upgrade_reason"] = str(exc)
            else:
                reason = self._full_upgrade(data)
                view.update(
                    notes=data["notes"] or found["notes"],
                    download_size=sum(layer["size"] for _, layer in self._downloads(data)),
                    requires_full_upgrade=bool(reason),
                    full_upgrade_reason=reason,
                )
        elif cache.get("error"):
            view["full_upgrade_reason"] = cache["error"]
        return view

    def busy(self):
        """正在处理或排队的任务，给用户看的名称和数量。"""
        from ..library.diagnostics import queues

        found = {}
        snapshot = queues(self.library)
        if "error_code" in snapshot:
            found["database"] = {"key": "database", "label": "数据库正忙，任务队列暂时读不出来", "count": 0}
        for key, label in _QUEUES.items():
            if count := snapshot.get(key, {}).get("due", 0):
                found[key] = {"key": key, "label": label, "count": count}
        for item in self._working():
            found.setdefault(item["key"], item)
        return list(found.values())

    def _working(self, over=1.0):
        """手头这一轮已经超过 over 秒的线程。平时每轮只是看一眼队列，几毫秒就结束。"""
        services = self.services()
        return [
            {"key": key, "label": label, "count": 1}
            for key, label in _WORKERS.items()
            if key in services and (services[key].busy_seconds() or 0) > over
        ]

    def status(self):
        self._check_if_due()
        reason, cache, state = self.unsupported(), self._cache(), self.layout.state()
        config = self.library.config()
        with self.lock:
            job = dict(self.job) if self.job else None
        return {
            "supported": not reason,
            "unsupported_reason": reason,
            "install_method": self.install_method,
            "version": __version__,
            "base_version": self.base_version,
            "channel": config["update_channel"],
            "available": None if self.mode != "live" else self._available(cache, config["update_channel"]),
            "checked_at": cache.get("checked_at"),
            "check_error": cache.get("error", ""),
            "busy": self.busy() if not reason else [],
            "job": job,
            "last": state.get("last"),
            "confirming": "trial" in state,
        }

    # ---- 更新 ----

    def install(self, version, *, backup=True, when=None):
        self.require_supported()
        try:
            newer = version_key(version) > version_key(__version__)
        except ValueError:
            raise UpdateError("版本号无效", "UPDATE_VERSION", 422) from None
        known = {row["version"] for row in self._cache().get("releases") or ()}
        if not newer or version not in known:
            raise UpdateError("只能更新到已发布的新版本，请先检查更新", "UPDATE_VERSION", 422)
        state = self.layout.state()
        if "trial" in state or "pending" in state:
            raise UpdateError("刚换上新版本，确认能正常运行后才能再次更新", "UPDATE_RUNNING")
        if when is None and (busy := self._still_busy()):
            raise UpdateError("还有任务正在处理，请选择等任务做完或立即更新", "UPDATE_BUSY", busy=busy)
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                raise UpdateError("已经在更新了", "UPDATE_RUNNING")
            self.cancel_event.clear()
            self.job = {
                "version": version, "backup": backup, "phase": "verifying", "done": 0, "total": 0,
                "waiting": [], "error": "", "cancellable": True,
            }
            self.thread = threading.Thread(
                target=self._run, args=(version, backup, when or "idle"), name="update", daemon=True
            )
            self.thread.start()

    def _still_busy(self):
        # 定时复查会让队列偶尔有一项到期，几百毫秒就处理完，不值得打断用户。
        if self.busy():
            time.sleep(1)
            return self.busy()
        return []

    def cancel(self):
        self.require_supported()
        with self.lock:
            if not self.job or not self.job["cancellable"]:
                raise UpdateError("现在没有可以取消的更新", "UPDATE_NOT_CANCELLABLE")
            self.cancel_event.set()

    def close(self):
        """应用退出：下载和等待立即停下。"""
        self.cancel_event.set()
        self._closing.set()

    # ---- 试运行 ----

    def hold_until_confirmed(self, poll=0.5):
        """新版本试运行期间不让后台任务开工，引导器确认更新成功后再放开。返回是否在等。

        没通过试运行时引导器只用升级前的备份还原数据库；这段时间里挪过、删过的文件回不来，
        还原后的台账就和磁盘对不上。线程照常启动（健康检查看的是线程），只是不开始第一轮。
        要在各个后台任务 start() 之前调用。
        """
        if not os.environ.get("HOSHI_LAUNCHER") or "trial" not in self.layout.state():
            return False
        services = list(self.services().values())
        for service in services:
            service.pause()

        def wait():
            while not self._closing.wait(poll):
                state = self.layout.state()
                # 读不出来时得到的是空记录，不能当成「已确认」；引导器写的记录总带 schema。
                if state.get("schema") and "trial" not in state:
                    break
            else:
                return  # 应用先退出了：close() 会各自放开线程。
            log.info("更新已确认，后台任务开始工作")
            for service in services:
                service.resume()

        threading.Thread(target=wait, daemon=True, name="update-trial").start()
        return True

    def _progress(self, **fields):
        with self.lock:
            self.job.update(fields)

    def _checkpoint(self):
        if self.cancel_event.is_set():
            raise Cancelled

    def _run(self, version, backup, when):
        restarting = False
        try:
            data = self._fetch(version)
            self._stage(version, data)
            self._drain(when)
            with self.lock:  # 和 cancel() 互斥：从这里开始不能取消。
                self._checkpoint()
                self.job.update(cancellable=False, waiting=[])
            saved = self._backup() if backup else None
            self._progress(phase="restarting")
            self._switch(version, saved)
            restarting = True
        except Cancelled:
            self._progress(phase="cancelled", cancellable=False, waiting=[])
        except (UpdateError, manifest.ManifestError, releases.ReleaseError) as exc:
            self._fail(str(exc))
        except Exception as exc:
            log.error("更新失败：%s", type(exc).__name__)
            log.debug("更新失败，详细信息：", exc_info=True)
            self._fail(
                "磁盘空间不足或状态文件夹不能写入" if isinstance(exc, OSError)
                else f"更新时出现意外错误（{type(exc).__name__}），详见日志"
            )
        finally:
            if not restarting:
                for service in self.services().values():
                    service.resume()
                shutil.rmtree(self.layout.tmp, ignore_errors=True)

    def _fail(self, message):
        log.warning("更新没有完成：%s", message)
        self._progress(phase="failed", error=message, cancellable=False, waiting=[])

    def _fetch(self, version):
        config = self.library.config()
        raw, signature = self._read_manifest(version, config)
        data = manifest.load(raw, signature, version)
        if reason := self._full_upgrade(data):
            raise UpdateError(f"{reason}，请更新镜像或套件", "UPDATE_FULL")
        return data

    def _stage(self, version, data):
        """下载、核对并装好新槽位。全部完成后才改成正式的名字。"""
        layout, layers = self.layout, data["layers"]
        wanted = self._downloads(data)
        vendor = self._vendor(data)
        total = sum(layer["size"] for _, layer in wanted)
        unpacked = sum(layer["unpacked"] for layer in (layers["app"], layers["bangumi"], vendor) if layer)
        layout.root.mkdir(parents=True, exist_ok=True)
        # 留出备份数据库的空间：备份在换槽前才做，那时才发现放不下就白下载了。
        databases = sum(p.stat().st_size for p in self.library.folder.rglob("*.sqlite3"))
        if shutil.disk_usage(layout.root).free < total + unpacked + databases + (64 << 20):
            raise UpdateError("状态文件夹所在的磁盘空间不足", "UPDATE_SPACE")
        shutil.rmtree(layout.tmp, ignore_errors=True)
        for folder in (layout.tmp, layout.blobs, layout.slots):
            folder.mkdir(parents=True, exist_ok=True)
        self._progress(phase="downloading", total=total, done=0)
        files = {name: self._download(version, layer) for name, layer in wanted}

        self._progress(phase="extracting")
        slot = layout.tmp / "slot"
        _extract(files["app"], slot / "app", layers["app"]["unpacked"], ("backend", "frontend/dist"))
        blobs = [self._place_index(slot, layers["bangumi"], files.get("bangumi"))]
        self._checkpoint()
        if vendor:
            blob = layout.blobs / vendor["file"]
            if "vendor" in files:
                os.replace(files["vendor"], blob)
            elif file_sha256(blob) != vendor["sha256"]:
                blob.unlink()
                raise UpdateError("本机缓存的依赖包已损坏，请重试", "UPDATE_INVALID")
            _extract(blob, slot / "vendor", vendor["unpacked"])
            blobs.append(blob.name)
        write_json(
            slot / "slot.json",
            {
                "version": version, "python": python_version(), "arch": architecture(),
                "launcher": LAUNCHER_PROTOCOL, "lockhash": layers["vendor"]["lockhash"],
                "vendor": bool(vendor), "blobs": blobs,
            },
        )
        self._checkpoint()
        self._preflight(slot, version)
        self._checkpoint()
        final = layout.slot(version)
        shutil.rmtree(final, ignore_errors=True)  # 上次回滚留下的同版本槽位。
        os.replace(slot, final)

    def _download(self, version, layer):
        target = self.layout.tmp / layer["file"]
        digest, size = hashlib.sha256(), 0
        with open(target, "wb") as handle:
            for chunk in releases.stream_asset(version, layer["file"], self.library.config()):
                self._checkpoint()
                size += len(chunk)
                if size > layer["size"]:
                    break
                digest.update(chunk)
                handle.write(chunk)
                with self.lock:
                    self.job["done"] += len(chunk)
        if size != layer["size"] or digest.hexdigest() != layer["sha256"]:
            raise UpdateError(f"{layer['file']} 与清单不一致，已丢弃", "UPDATE_INVALID")
        return target

    def _place_index(self, slot, layer, archive):
        """Bangumi 索引按内容存一份，用硬链接放进各个槽位。"""
        content = layer["content_sha256"]
        blob = self.layout.blobs / f"bangumi-{content}.sqlite3"
        if archive is not None or not blob.is_file():
            part = self.layout.tmp / blob.name
            source = gzip.open(archive) if archive else open(
                Path(__file__).resolve().parents[2] / INDEX, "rb"
            )
            size = 0
            with source, open(part, "wb") as handle:
                while chunk := source.read(1 << 20):
                    size += len(chunk)
                    if size > layer["unpacked"]:
                        break
                    handle.write(chunk)
            os.replace(part, blob)
        if file_sha256(blob) != content:
            blob.unlink()
            raise UpdateError("Bangumi 索引与清单不一致，已丢弃", "UPDATE_INVALID")
        target = slot / "app" / INDEX
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        try:
            os.link(blob, target)
        except OSError:
            shutil.copyfile(blob, target)  # 文件系统不支持硬链接。
        return blob.name

    def _preflight(self, slot, version):
        """在停下旧版本之前先试着导入新版本，依赖缺失、架构不符之类的问题在这里就能发现。"""
        code = "import backend.app, backend.server; print(backend.__version__)"
        if not (slot / "app/frontend/dist/index.html").is_file():
            raise UpdateError("更新包里没有前端文件", "UPDATE_INVALID")
        try:
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=slot / "app",
                env=child_env(os.environ, self.base, slot),
                capture_output=True, text=True, timeout=180,
            )
        except subprocess.TimeoutExpired:
            raise UpdateError("新版本试运行超时", "UPDATE_PREFLIGHT") from None
        if result.returncode or result.stdout.strip() != version:
            last = (result.stderr.strip().splitlines() or ["版本号对不上"])[-1]
            raise UpdateError(f"新版本不能在当前环境运行：{last[:300]}", "UPDATE_PREFLIGHT")

    def _drain(self, when):
        """暂停后台任务，等手头的做完。排队的任务留在库里，重启后继续。"""
        self._checkpoint()
        self._progress(phase="waiting")
        services = self.services()
        for service in services.values():
            service.pause()
        deadline = time.monotonic() + GRACE_SECONDS
        while True:
            self._checkpoint()
            if all(s.busy_seconds() is None for s in services.values()):
                return
            waiting = self._working(over=0)
            # 只有实际工作值得一直等；其他线程（刷新目录、查订阅）最多等一小会儿。
            if time.monotonic() >= deadline and (when == "now" or not waiting):
                return
            self._progress(waiting=waiting)
            self.cancel_event.wait(0.3)

    def _backup(self):
        from ..backup import BackupError, backup

        self._progress(phase="backing_up")
        name = BACKUP_PREFIX + __version__
        if (self.layout.backups / name).exists():
            name += time.strftime("-%Y%m%d%H%M%S")
        target = self.layout.backups / name
        self.layout.backups.mkdir(mode=0o700, exist_ok=True)
        try:
            result = backup(self.layout.state_dir, target, log=lambda message: log.info("%s", message))
        except (BackupError, OSError, sqlite3.Error) as exc:
            detail = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
            raise UpdateError(f"升级前备份失败，没有更新：{detail}", "UPDATE_BACKUP") from None
        bad = [f["path"] for f in result["files"] if f.get("integrity", "ok") != "ok"]
        if bad:
            raise UpdateError(
                f"数据库没有通过完整性检查，没有更新：{'、'.join(bad)}", "UPDATE_BACKUP"
            )
        return target.relative_to(self.layout.state_dir).as_posix()

    def _switch(self, version, saved):
        state = self.layout.state()
        state["pending"] = {
            "to": version,
            # 正在运行的可能是底座，也可能是上一次更新的槽位。
            "from": __version__ if self.layout.pointer() == __version__ else BASE,
            "from_version": __version__,
            "mode": self.library.folder.name,
            "backup": saved,
        }
        self.layout.save(state)
        log.info("准备更新到 %s，正在重启", version)
        try:
            restart.request()
        except RuntimeError:
            state.pop("pending")  # 没能重启，别在下次启动时才突然换版本。
            self.layout.save(state)
            raise
