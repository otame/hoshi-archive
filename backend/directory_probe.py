"""Check container-visible media paths using the application's own identity."""

import errno
import os
import re
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile


def ephemeral_mount(path, mountinfo):
    """Whether `path` lives in the container's own layer (or memory) and not on a volume."""
    path = PurePosixPath(path.as_posix())
    deepest, kind = None, ""
    for line in mountinfo.splitlines():
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) < 5:
            continue
        target = PurePosixPath(
            re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        )
        if path.is_relative_to(target) and (
            deepest is None or len(target.parts) >= len(deepest.parts)
        ):
            deepest, kind = target, (right.split() or [""])[0]
    return deepest in (None, PurePosixPath("/")) or kind in {"tmpfs", "ramfs"}


def _in_container():
    if (
        Path("/.dockerenv").exists()
        or Path("/run/.containerenv").exists()
        or bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
    ):
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return bool(re.search(r"docker|containerd|kubepods|crio|libpod|podman", cgroup))


def container_unmounted(path):
    """Inside a container, files outside every volume vanish when it is recreated."""
    if not _in_container():
        return False
    try:
        mounts = Path("/proc/self/mountinfo").read_text()
    except OSError:
        return False
    return ephemeral_mount(Path(path).resolve(), mounts)


def probe_directory(path, *, writable, create=True, demo=False):
    path = Path(path)
    try:
        if not demo and container_unmounted(path):
            return {
                "ok": False,
                "message": f"{path} 尚未挂载到片库容器。请在 Container Manager 的卷设置中添加这个文件夹。",
            }
        if writable:
            if create:
                path.mkdir(parents=True, exist_ok=True)
                target = path
            elif path.exists():
                if not path.is_dir():
                    raise NotADirectoryError
                target = path
            else:
                # For unsaved draft paths, verify writability on the nearest existing
                # ancestor without mutating the filesystem by creating arbitrary folders.
                target = path
                while not target.exists() and target != target.parent:
                    target = target.parent
                if not target.exists():
                    raise FileNotFoundError
                if not target.is_dir():
                    raise NotADirectoryError
            with NamedTemporaryFile(prefix=".hoshi-probe-", dir=target) as handle:
                handle.write(b"1")
                handle.flush()
        else:
            next(path.iterdir(), None)
            return {"ok": True, "message": "下载目录可读。清理时需要源文件所在目录的删除权限。"}
        return {"ok": True, "message": "目录访问正常"}
    except FileNotFoundError:
        return {
            "ok": False,
            "message": f"应用中找不到 {path}。请检查挂载和容器内的目录路径。",
        }
    except (NotADirectoryError, FileExistsError):
        return {
            "ok": False,
            "message": f"{path} 不是有效的目录，请检查路径的各级文件夹。",
        }
    except PermissionError:
        ability = "写入目录" if writable else "读取和进入目录"
        return {
            "ok": False,
            "message": f"片库运行账号无权{ability}，请检查共享文件夹权限及挂载。",
        }
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return {
                "ok": False,
                "message": "媒体库挂载为只读，入库需要可写的容器目录。",
            }
        return {"ok": False, "message": "目录测试失败，请检查存储卷状态和可用空间。"}
