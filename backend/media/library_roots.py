"""Refuse to publish into a library folder whose volume is not actually mounted.

An unmounted share usually leaves an empty folder behind (or lets one be created inside
the container). Publishing there succeeds, and the verified download source would then be
removed. Each library root therefore carries a small marker file, recorded in our database.
"""

import os
import tempfile
import uuid
from pathlib import Path

from ..directory_probe import container_unmounted
from ..settings_ui import settings_path
from .core import MediaError
from .subtitles import database

MARKER = ".hoshi-library"


def _key(root):
    return os.path.normcase(str(Path(root).resolve()))


def _marker(root):
    try:
        return (Path(root) / MARKER).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _write_marker(root, ident):
    # Plex ignores dot files, and an atomic rename never leaves a half-written marker.
    handle, name = tempfile.mkstemp(dir=root, prefix=MARKER + "-")
    try:
        with os.fdopen(handle, "w", encoding="ascii") as out:
            out.write(ident + "\n")
        os.replace(name, Path(root) / MARKER)
    except OSError:
        Path(name).unlink(missing_ok=True)
        raise


def _unmounted(message):
    # 挂载异常只知道磁盘目录，无法确定是哪个根目录字段。
    raise MediaError("LIBRARY_UNMOUNTED", message, target=("library", "roots"))


def _under(root, raw):
    try:
        return Path(os.path.normcase(str(Path(raw).resolve()))).is_relative_to(
            Path(_key(root))
        )
    except OSError:
        return False


def _published(db, root):
    found = [
        Path(r["dest"])
        for r in db.execute("SELECT dest FROM published")
        if _under(root, r["dest"])
    ]
    found.extend(
        Path(r["path"])
        for r in db.execute("SELECT path FROM fonts")
        if _under(root, r["path"])
    )
    return found


def _all_missing(paths):
    return bool(paths) and not any(path.is_file() for path in paths)


def ensure_root(data_dir, root, *, demo=False, register=True):
    """Return quietly only when `root` is the same folder that earlier files went to."""
    root = Path(root).resolve()
    if not demo and container_unmounted(root):
        _unmounted(
            f"{root} 尚未挂载到片库容器，已暂停入库和清理。请在容器的卷设置中添加这个文件夹。"
        )
    with database(data_dir) as db:
        if register:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT ident FROM library_roots WHERE root=?", (_key(root),)
        ).fetchone()
        known = [] if row else _published(db, root)
        if row or _all_missing(known):
            # Libraries filled by an earlier version have no marker yet. They are accepted
            # as soon as at least one of their published files can be seen.
            if not row or _marker(root) != row["ident"]:
                _unmounted(
                    f"{root} 与上次入库时的目录不同，可能是共享文件夹未挂载，已暂停入库和清理。"
                    f"确认目录正确后，请在{settings_path('tv_root')}点击“测试目录”。"
                )
            return
        if not register:
            return
        try:
            root.mkdir(parents=True, exist_ok=True)
            ident = _marker(root) or uuid.uuid4().hex
            if not _marker(root):
                _write_marker(root, ident)
        except OSError as exc:
            _unmounted(
                f"无法在 {root} 写入登记标记（{exc.errno}），请检查挂载和写入权限"
            )
        db.execute(
            "INSERT OR IGNORE INTO library_roots VALUES(?,?)", (_key(root), ident)
        )


def reregister(data_dir, root, *, confirmed=False):
    """Accept a folder again after its marker was lost. Returns None when nothing changed."""
    root = Path(root).resolve()
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT ident FROM library_roots WHERE root=?", (_key(root),)
        ).fetchone()
        missing = _all_missing(known := _published(db, root))
        if _marker(root) == row["ident"] if row else not missing:
            return None
        if missing and not confirmed:
            return {
                "ok": False,
                "confirm": True,
                "message": f"目录中没有找到已入库的 {len(known)} 个文件，可能未挂载。"
                "如果确实要改用这个目录，请点击“仍使用此目录”。",
            }
        # Issue a fresh marker when replacing a library whose prior files are absent so
        # the old volume and replacement folder never share an identity.
        ident = uuid.uuid4().hex if (missing or not row) else row["ident"]
        try:
            _write_marker(root, ident)
        except OSError:
            return {"ok": False, "message": "无法写入登记标记，请检查目录的写入权限"}
        db.execute(
            "INSERT OR REPLACE INTO library_roots VALUES(?,?)", (_key(root), ident)
        )
    return {"ok": True, "message": "目录访问正常，已重新登记，入库将继续"}
