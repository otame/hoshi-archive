"""更新槽位的目录布局、版本比较和运行时兼容检查。

引导器（backend/launcher.py）在任何第三方依赖可用之前就要用到这里，所以只能依赖标准库。
"""

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import sys
import tomllib
from contextlib import suppress
from pathlib import Path

#: 引导器与应用之间的约定版本。约定不兼容地改动时加一，清单可以据此要求先更新镜像或套件。
LAUNCHER_PROTOCOL = 2  # 底座必须支持恢复中断的回滚，并按归属记录轮换备份。
#: 应用以这个退出码结束，表示请引导器重新选择槽位后再拉起（EX_TEMPFAIL）。
EXIT_RESTART = 75
#: current / previous 里代表「镜像或套件自带的那份」。
BASE = "base"
BACKUP_PREFIX = "pre-upgrade-"

_VERSION = re.compile(
    r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})"
    r"(?:-([0-9A-Za-z]{1,20}(?:\.[0-9A-Za-z]{1,20}){0,4}))?"
)


def version_key(text):
    """把 1.2.3 或 1.2.3-rc.1 变成可比较的键；写法不对时抛出 ValueError。

    预发布版排在同号正式版之前，数字段按数值比较（rc.10 比 rc.9 新）。通过校验的文本只含
    字母、数字、点和连字符，可以安全地用作文件夹名。
    """
    found = _VERSION.fullmatch(text) if isinstance(text, str) else None
    if not found:
        raise ValueError(f"版本号无效：{text!r}")
    numbers = tuple(int(part) for part in found.groups()[:3])
    if found[4] is None:
        return (*numbers, (1,))
    return (
        *numbers,
        (0, *((0, int(p), "") if p.isdecimal() else (1, 0, p) for p in found[4].split("."))),
    )


def lock_hash(text):
    """uv.lock 里运行时依赖的指纹。只升级测试或 lint 工具时不变，不必重新下载依赖包。"""
    packages = {}
    for package in tomllib.loads(text).get("package", ()):
        packages.setdefault(package["name"], []).append(package)
    root = next(
        p for rows in packages.values() for p in rows if "virtual" in p.get("source", {})
    )
    pins, seen, queue = set(), set(), list(root.get("dependencies", ()))
    while queue:
        wanted = queue.pop()
        key = (wanted["name"], *wanted.get("extra", ()))
        if key in seen:
            continue
        seen.add(key)
        for package in packages[wanted["name"]]:
            pins.add(f"{package['name']}=={package['version']}")
            queue += package.get("dependencies", ())
            for extra in wanted.get("extra", ()):
                queue += package.get("optional-dependencies", {}).get(extra, ())
    return hashlib.sha256("\n".join(sorted(pins)).encode()).hexdigest()[:16]


def base_lock_hash(base):
    """底座自带依赖的指纹；读不到 uv.lock 时为空，按「依赖不一致」处理。"""
    try:
        return lock_hash((Path(base) / "uv.lock").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, StopIteration):
        return ""


def python_version():
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def architecture():
    machine = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)


def incompatibility(slot, base_lock):
    """槽位不能在当前底座上运行的原因；可以运行时返回空串。"""
    if slot.get("python") != python_version():
        return f"槽位需要 Python {slot.get('python')}，当前是 {python_version()}"
    if not isinstance(slot.get("launcher"), int) or slot["launcher"] > LAUNCHER_PROTOCOL:
        return "槽位需要更新的引导器"
    if slot.get("vendor"):
        # 只有自带的依赖里有编译好的扩展，应用代码本身与架构无关。
        if slot.get("arch") != architecture():
            return f"槽位的依赖是 {slot.get('arch')} 架构，当前是 {architecture()}"
    elif slot.get("lockhash") != base_lock:
        return "槽位沿用底座的依赖，但底座的依赖版本已经变了"
    return ""


def child_env(env, base, slot=None):
    """子进程的环境变量。槽位的代码和依赖排在底座的依赖之前，底座的代码不再参与导入。"""
    env = dict(env)
    if slot is not None:
        base = Path(base).resolve()
        inherited = [
            p
            for p in env.get("PYTHONPATH", "").split(os.pathsep)
            if p and Path(p).resolve() != base
        ]
        vendor = [str(slot / "vendor")] if (slot / "vendor").is_dir() else []
        env["PYTHONPATH"] = os.pathsep.join([str(slot / "app"), *vendor, *inherited])
    return env


def _sync_folder(folder):
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # 有些网络文件系统不支持对文件夹 fsync。
    finally:
        os.close(fd)


def write_atomic(path, text):
    """整体替换一个小文件：断电后要么是旧内容，要么是新内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _sync_folder(path.parent)


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def write_json(path, value):
    write_atomic(path, json_text(value))


def discard_entry(path, before):
    """只撤回仍是本次创建的文件和空目录。不递归删除并发写入的内容。"""
    with suppress(OSError):
        now = path.lstat()
        if os.path.samestat(now, before):
            if stat.S_ISDIR(before.st_mode):
                path.rmdir()
            elif (
                now.st_mtime_ns == before.st_mtime_ns and now.st_size == before.st_size
                and now.st_ctime_ns == before.st_ctime_ns
            ):
                path.unlink()


def _backup_identity(folder, manifest=None):
    """登记时只认本次写出的内容。轮换时重新读文件，不凭大小和时间判断内容没变。"""
    entries = [(folder, folder.lstat())]
    entries.extend((path, path.lstat()) for path in sorted(folder.rglob("*")))
    digest = hashlib.sha256()
    files, directories = {}, set()
    for path, info in entries:
        relative = path.relative_to(folder)
        if stat.S_ISDIR(info.st_mode):
            directories.add(relative)
            content = None
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as handle:
                content = hashlib.file_digest(handle, "sha256").hexdigest()
            files[relative] = content
        else:
            raise ValueError("备份中含有链接或特殊文件")
        digest.update(repr((
            relative.as_posix(), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, content,
        )).encode())
    if manifest is not None:
        expected = {Path(item["path"]): item["sha256"] for item in manifest["files"]}
        expected[Path("manifest.json")] = hashlib.sha256(json_text(manifest).encode()).hexdigest()
        if any(files.get(path) != checksum for path, checksum in expected.items()):
            raise ValueError("升级备份与本次生成的清单不一致")
        if files != expected or directories != {parent for path in expected for parent in path.parents}:
            return None, []  # 额外内容不影响还原，但整份备份不参与轮换。
    return digest.hexdigest(), entries


class Layout:
    """状态文件夹下的 updates/。只有引导器改指针；应用在退出前写一次待切换标记。"""

    def __init__(self, state):
        self.state_dir = Path(state).resolve()
        self.root = self.state_dir / "updates"
        self.blobs = self.root / "blobs"
        self.slots = self.root / "slots"
        self.tmp = self.root / "tmp"
        self.backups = self.state_dir / "backups"

    def slot(self, version):
        version_key(version)
        return self.slots / version

    def slot_info(self, version):
        """槽位的 slot.json；槽位不存在或不完整时为空。"""
        folder = self.slot(version)
        info = read_json(folder / "slot.json")
        if info.get("version") != version or not (folder / "app" / "backend").is_dir():
            return {}
        return info

    def pointer(self, name="current"):
        try:
            value = (self.root / name).read_text(encoding="utf-8").strip()
            version_key(value)
        except (OSError, ValueError):
            return BASE
        return value

    def point(self, name, version):
        write_atomic(self.root / name, version + "\n")

    def state(self):
        return read_json(self.root / "state.json")

    def save(self, state):
        write_json(self.root / "state.json", {"schema": 1, **state})

    def versions(self):
        """现有的槽位版本；没写完的临时槽位不算。"""
        found = []
        if self.slots.is_dir():
            for folder in self.slots.iterdir():
                try:
                    version_key(folder.name)
                except ValueError:
                    continue
                found.append(folder.name)
        return found

    def prune(self, keep):
        """删掉 keep 以外的槽位、没写完的槽位，以及不再有槽位引用的共用文件。"""
        if self.slots.is_dir():
            for folder in self.slots.iterdir():
                if folder.name not in keep:
                    shutil.rmtree(folder, ignore_errors=True)
        used = set()
        for version in self.versions():
            used.update(self.slot_info(version).get("blobs", ()))
        if self.blobs.is_dir():
            for blob in self.blobs.iterdir():
                if blob.name not in used:
                    blob.unlink(missing_ok=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def record_backup(self, folder, manifest):
        index = self.root / "backups.json"
        recorded = read_json(index)
        recorded.pop(folder.name, None)
        digest, _ = _backup_identity(folder, manifest)
        if digest:
            recorded[folder.name] = digest
        write_json(index, recorded)

    def prune_backups(self, keep=2):
        """只清理登记过的升级前备份。旧版和手动备份都不自动删除。"""
        if not self.backups.is_dir():
            return
        state = self.state()
        active = {(state.get(key) or {}).get("backup") for key in ("pending", "trial")}
        index = self.root / "backups.json"
        recorded = read_json(index)
        # 按登记顺序保留最近几次，不能依赖用户可改动的目录时间。
        for name in list(recorded)[:max(0, len(recorded) - keep)]:
            if not name.startswith(BACKUP_PREFIX) or Path(name).name != name:
                continue
            folder = self.backups / name
            if folder.relative_to(self.state_dir).as_posix() in active:
                continue
            with suppress(OSError, ValueError):
                digest, entries = _backup_identity(folder)
                if digest == recorded[name]:
                    for path, before in reversed(entries):
                        discard_entry(path, before)
            recorded.pop(name)
        with suppress(OSError):
            write_json(index, recorded)


def active_version(state, base_version):
    """状态文件夹现在由哪个版本的应用使用。

    ``docker compose exec`` 里的命令跑的是镜像自带的代码，而数据可能已由更新的槽位升级过。
    """
    layout = Layout(state)
    current = layout.pointer()
    if current != BASE and layout.slot_info(current):
        return max(base_version, current, key=version_key)
    return base_version
