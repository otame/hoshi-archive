"""Identity-checked source removal and durable operation receipts."""

import json
import os
import stat
import time

from .core import MediaError, same_stamp, stamp
from .subtitles import database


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
