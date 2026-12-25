"""Identity-checked source removal and durable operation receipts."""

import json
import os
import stat
import time
from pathlib import Path, PurePosixPath

from .core import MediaError, same_stamp, stamp
from .subtitles import database

# Hidden entries a NAS or desktop OS adds beside media: Synology's index data, netatalk's
# resource forks, and the files Windows and macOS write when a folder is browsed. A
# folder holding only these looks empty to the user, so they go with the download.
SYSTEM_DIRS = frozenset({"@eadir", ".appledouble"})
SYSTEM_FILES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def _system_file(name):
    folded = name.casefold()
    return folded in SYSTEM_FILES or folded.startswith("._")


def prune(pack):
    """Remove the folders a cleaned download left behind, deepest first.

    A folder goes only when nothing but system metadata is left in it; any other file
    keeps it and its parents. Links are never followed.
    """
    pack = Path(pack)
    if pack.is_symlink() or not pack.is_dir():
        return
    for top, _dirs, files in os.walk(pack, topdown=False):
        here = Path(top)
        metadata = any(p.casefold() in SYSTEM_DIRS for p in here.relative_to(pack).parts)
        for name in files:
            if metadata or _system_file(name):
                try:
                    (here / name).unlink()
                except OSError:
                    pass
        try:
            here.rmdir()
        except OSError:
            pass  # Still holds a file of the user's, a kept file, or a link.


def own_folder(base, path, name):
    """The folder a torrent brought for its only file, as in "Movie/Movie.mkv". The
    downloader gives the file itself as the content then, so its folder has to be told
    from the shared download directory: only the name in the torrent says which it is."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    path = Path(path)
    if len(parts) < 2 or path.parts[-len(parts):] != parts:
        return None
    top = path.parents[len(parts) - 2]
    # A mapping can place the download directory itself inside the torrent's folder.
    return str(top) if top != Path(base) and top.is_relative_to(base) else None


def _unlink_recorded(pack, path, expected):
    relative = path.relative_to(pack)
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(pack, flags)
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            st = os.stat(relative.name, dir_fd=fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(st.st_mode)
                or not same_stamp(
                    [0, st.st_ino, st.st_size, st.st_mtime_ns], expected
                )
            ):
                raise MediaError(
                    "CLEANUP_CHANGED", "下载源文件已被替换，已保留更改后的文件"
                )
            os.unlink(relative.name, dir_fd=fd)
        finally:
            os.close(fd)
    else:
        path.lstat()
        if (
            path.resolve() != path
            or path.is_symlink()
            or not path.is_file()
            or not same_stamp(stamp(path), expected)
        ):
            raise MediaError(
                "CLEANUP_CHANGED", "下载源文件已被替换，已保留更改后的文件"
            )
        path.unlink()


def _receipt(folder, cid, receipt_id, records=None, state="pending"):
    with database(folder) as con:
        if records is not None:
            con.execute(
                "INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?)",
                (
                    cid,
                    receipt_id,
                    state,
                    json.dumps(records, ensure_ascii=False),
                    time.time(),
                ),
            )
        row = con.execute(
            "SELECT state,result FROM requests WHERE collection=? AND id=?",
            (cid, receipt_id),
        ).fetchone()
    return (row["state"], json.loads(row["result"])) if row else ("", [])
