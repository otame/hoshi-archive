"""Drop expired caches and old history. Receipts and user decisions are never removed."""

import time
from datetime import UTC, datetime, timedelta

from .catalog.common import db_at
from .media.subtitles import database
from .transfers.store import db as transfer_db

DAY = 86400
SEARCH_DAYS = 30
CACHE_DAYS = 30
AUDIT_DAYS = 365
AUDIT_KEEP = 20000
# Results of read-only lookups. Everything else in `requests` is a receipt.
LOOKUPS = ("search:%", "page:%", "title:%", "post:%", "nekomoe-release")


def prune(folder, store, mode, now=None):
    now = time.time() if now is None else now
    with transfer_db(folder, mode) as db:
        before = now - SEARCH_DAYS * DAY
        db.execute(
            "DELETE FROM results WHERE search_id IN (SELECT id FROM searches WHERE created<?)",
            (before,),
        )
        db.execute("DELETE FROM searches WHERE created<?", (before,))
        db.execute("DELETE FROM work_search_scopes WHERE created<?", (before,))
    with database(folder) as db:
        for pattern in LOOKUPS:
            db.execute(
                "DELETE FROM requests WHERE id LIKE ? AND state<>'pending' AND updated<?",
                (pattern, now - CACHE_DAYS * DAY),
            )
        db.execute("DELETE FROM verified WHERE dest NOT IN (SELECT dest FROM writes)")
    with db_at(folder) as db:
        db.execute(
            "DELETE FROM metadata_cache WHERE updated<?", (now - CACHE_DAYS * DAY,)
        )
    oldest = datetime.fromtimestamp(now, UTC) - timedelta(days=AUDIT_DAYS)
    with store.tx() as run:
        run("DELETE FROM browser_sessions WHERE expires<?", (now,))
        run("DELETE FROM known_devices WHERE expires<?", (now,))
        run(
            """DELETE FROM audit WHERE time<? AND seq <
               (SELECT COALESCE(MAX(seq),0) FROM audit) - ?""",
            (oldest.isoformat(timespec="seconds"), AUDIT_KEEP),
        )
