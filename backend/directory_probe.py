"""Check container-visible media paths using the application's own identity."""

import errno
import re
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile


def missing_nas_mount(path, mountinfo):
    path = PurePosixPath(path.as_posix())
    if not re.match(r"^/volume\d+/", str(path)):
        return False
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        target = PurePosixPath(
            re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        )
        if target != PurePosixPath("/") and path.is_relative_to(target):
            return False
    return True


def probe_directory(path, *, writable):
    path = Path(path)
    try:
        if Path("/.dockerenv").exists() and re.match(r"^/volume\d+/", str(path)):
            mounts = Path("/proc/self/mountinfo").read_text()
            if missing_nas_mount(path.resolve(), mounts):
                return {
                    "ok": False,
                    "message": f"{path} 尚未挂载到片库容器。请在 Container Manager 的卷设置中添加这个文件夹。",
                }
        if writable:
            path.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(prefix=".hoshi-probe-", dir=path) as handle:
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
