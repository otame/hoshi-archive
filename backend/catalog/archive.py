"""Read the bundled, immutable Bangumi wiki export without network access."""

import gzip
import json
import logging
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from ..db import connect

PATH = Path(__file__).with_name("data") / "bangumi.sqlite3"
log = logging.getLogger(__name__)
_LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"


@lru_cache(maxsize=4)
def _lfs_pointer(path, modified):
    """The index is stored in Git LFS; a clone without git-lfs only has the pointer text."""
    with open(path, "rb") as handle:
        pointer = handle.read(len(_LFS_POINTER)) == _LFS_POINTER
    if pointer:
        log.warning("内置 Bangumi 索引是 Git LFS 指针文件，历史年份离线数据不可用：请安装 git-lfs 后运行 git lfs pull")
    return pointer


def _available(path):
    try:
        return not _lfs_pointer(path, path.stat().st_mtime_ns)
    except FileNotFoundError:
        return False


def _open(path):
    return connect(path, immutable=True, row_factory=None)


@lru_cache(maxsize=8)
def _year(path, modified, year):
    with closing(_open(path)) as db:
        row = db.execute(
            "SELECT updated, cards FROM years WHERE year=?", (year,)
        ).fetchone()
    if row is not None:
        return {
            "updated": row[0],
            "version": f"regions1-archive-{row[0]:.0f}",
            "rows": json.loads(gzip.decompress(row[1])),
        }


def year(year_number):
    if not _available(PATH):
        return None
    try:
        return _year(PATH, PATH.stat().st_mtime_ns, year_number)
    except FileNotFoundError:
        return None


def subject(subject_id):
    if not _available(PATH):
        return None
    with closing(_open(PATH)) as db:
        row = db.execute(
            "SELECT year FROM subjects WHERE id=?", (subject_id,)
        ).fetchone()
    if row:
        return next(
            (card for card in year(row[0])["rows"] if card["subject_id"] == subject_id),
            None,
        )
