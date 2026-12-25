"""Per-download seeding deadlines and resumable retirement, independent of publication."""

from ..background import BackgroundService
from ..transfers.commands import command, protect_links
from ..transfers.store import db as transfer_db
from ..transfers.store import dumps, load
from ..transfers.torrents import TransferError
from . import retirement
from .core import MediaError
from .subtitles import database


class Cleanup(BackgroundService):
    thread_name = "source-cleanup"
    failure_message = "下载源清理暂时失败"

    def __init__(self, library):
        super().__init__()
        self.library = library

    def _step(self):
        lib = self.library
        if lib.default["mode"] != "live" or self.stopped.is_set():
            return 60
        with transfer_db(lib.folder, "live") as db:
            active = dict(db.execute(
                "SELECT id,status FROM transfers WHERE status IN ('ready','retiring')"
            ))
        if not active:
            return 60
        with database(lib.folder) as db:
            # A previous version or a crash may leave just the journal and retiring flag.
            db.executemany(
                """INSERT OR IGNORE INTO requests VALUES('source-schedule',?,'recovery','{}',0)""",
                [(tid,) for tid, status in active.items() if status == "retiring"],
            )
            schedules = [
                (load(r["result"]).get("due", 0), active[r["id"]] != "retiring", r["id"],
                 r["state"], load(r["result"]))
                for r in db.execute(
                    "SELECT id,state,result FROM requests WHERE collection='source-schedule'"
                ) if r["id"] in active and (r["state"] != "manual" or active[r["id"]] == "retiring")
            ]
        if not schedules:
            return 60
        due, _, tid, generation, previous = min(schedules)
        if due > lib.now():
            return min(60, due - lib.now())
        attempts = previous.get("attempts", 0)
        next_delay = []
        try:
            with command(lib, tid), protect_links(lib, tid):
                if self.stopped.is_set():
                    return 60
                if generation == "manual":
                    # Crash between protecting the schedule and releasing the retiring flag.
                    retirement.protect_remaining(lib, tid)
                    return 0
                try:
                    result = retirement.retire(lib, tid, active[tid], next_delay=next_delay)
                except MediaError as exc:
                    if (exc.code not in {"CLEANUP_CHANGED", "CLEANUP_OVERLAP"}
                            or not retirement.protect_remaining(lib, tid)):
                        raise
                    return 0
            delay, attempts = (next_delay[0] if next_delay else 60), 0
        except (OSError, TransferError, MediaError) as exc:
            result = retirement.failure_result(exc)
            if getattr(exc, "code", "") == "CLEANUP_BUSY":
                delay = 2
            else:
                delay = min(300, 5 << min(attempts, 6))
                attempts += 1
        except (ValueError, KeyError, TypeError, AttributeError):
            # A malformed response must not stop later, unrelated cleanups.
            result = retirement._result("protected", "清理凭据或下载器响应无效，已保留文件")
            delay = 300
        lib.download_events.wake_event.set()
        with database(lib.folder) as db:
            if result["status"] == "completed":
                db.execute("DELETE FROM requests WHERE collection='source-schedule' AND id=?", (tid,))
                return 0
            updated = db.execute(
                """UPDATE requests SET result=?,updated=?
                   WHERE collection='source-schedule' AND id=? AND state=?""",
                (dumps({"result": result, "due": lib.now() + delay, "attempts": attempts}),
                 lib.now(), tid, generation),
            )
        if updated.rowcount and previous.get("result") != result:
            # Only the media worker writes full reports. A result change is not a
            # change to media inputs, so do not invalidate existing source proofs.
            owners = retirement._owners(lib.folder, tid)
            with lib.store.tx() as run:
                for cid in owners:
                    run("""UPDATE collections SET next_run=0 WHERE id=? AND state='active'
                           AND cancelled=0 AND lease IS NULL""", (cid,))
            lib.changed.set()
        return 0
