"""Read the bundled, immutable Bangumi wiki export without network access."""

import gzip
import json
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from ..db import connect

PATH = Path(__file__).with_name("data") / "bangumi.sqlite3"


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
    try:
        return _year(PATH, PATH.stat().st_mtime_ns, year_number)
    except FileNotFoundError:
        return None


def subject(subject_id):
    if not PATH.is_file():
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
