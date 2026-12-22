"""Files prepared in the private staging folder before they are published.

A copy between volumes, a remux or a revised version takes minutes. It is made here by the
staging thread (`backend/library/staging.py`), which writes to two places only: the staging
folder and the `staging_*` tables. Publishing asks for a file with `Stager.file` and leaves
that episode alone until the file is ready. All that is left then is a rename and the ledger.

A job is identified by its inputs and destination, so orders that need the same file share
it and every other change makes a new job. It lives as long as an order wants it.
"""

import json
import os
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from . import publish
from .core import VIDEO_SUFFIXES, MediaError, stamp, token
from .library_roots import ensure_root
from .subtitles import database

RETRY = 30
RETRY_LIMIT = 900

_FILE = re.compile(r"stage-([0-9a-f]{32})\.part")
# Written by earlier versions, and wherever publishing runs without a stager.
_REMUX = re.compile(r"([0-9a-f]{64})\.mux\.part")
_SWAP = re.compile(r"swap-([0-9a-f]{32})")
# Names used by writes that run under the copy lock, and by the test for hard links.
_LOCKED = re.compile(r"(?:[0-9a-f]{64}(?:\.sub)?|link-[0-9a-f]{32})\.part|[0-9a-f]{64}\.move")


class Cancelled(Exception):
    """The service stops, or no order wants the file any more."""


class SourceChanged(Exception):
    """A source file is not the one that was planned."""


@dataclass(frozen=True)
class Staged:
    job: str
    path: Path
    identity: str
    detail: dict


def inputs_current(inputs):
    try:
        return all(stamp(i["path"]) == i["stamp"] for i in inputs)
    except OSError:
        return False


def _intact(job):
    try:
        return token(stamp(job["file"])) == job["identity"]
    except OSError:
        return False


# ---- For the publishing thread ----------------------------------------------------


class Stager:
    """What one pass over one order asks for."""

    def __init__(self, data_dir, config, collection, service):
        self.data_dir, self.config, self.service = data_dir, config, service
        self.cid = str(collection["id"])
        self.asked = set()

    def file(self, item, f, root, kind="copy"):
        """The prepared file for one planned file, or None while it is being written.
        Raises the error of the last attempt; the staging thread tries again by itself.

        `kind` is "copy", "mux" (the video with all its external tracks) or "swap" (a new
        version, linked when possible, with its checksum)."""
        tracks = f["audio"] if kind == "mux" else ()
        inputs = [
            {"path": str(path), "stamp": signature}
            for path, signature in [
                (f["source"], f["stamp"]),
                *((a["path"], a["stamp"]) for a in tracks),
            ]
        ]
        job = self._job(item, f, root, kind, inputs)
        if job["state"] != "ready" and self.service.thread is None:
            self.service.run(job["id"])
            job = self._job(item, f, root, kind, inputs)
        if job["state"] == "ready":
            path = Path(job["file"])
            if kind != "mux":
                publish.remember_copy(Path(f["source"]), path)
            return Staged(job["id"], path, job["identity"], json.loads(job["detail"]))
        if job["code"]:
            raise MediaError(job["code"], job["message"])
        self.service.wake_event.set()
        return None

    def _job(self, item, f, root, kind, inputs):
        dst = Path(f["destination"])
        request = [kind, publish._path_key(dst), inputs, str(self.config.get("staging_root") or "")]
        if kind == "swap":  # Linked or copied, as the setting says.
            request.append(self.config.get("publish_mode", "auto"))
        request = token(request)
        find = """SELECT j.*, w.job IS NOT NULL AS wanted FROM staging_jobs j
                  LEFT JOIN staging_wants w ON w.job=j.id AND w.collection=? AND w.item=?
                  WHERE j.request=?"""
        key = (self.cid, str(item), request)
        with database(self.data_dir) as db:
            job = db.execute(find, key).fetchone()
            if job is None or not job["wanted"] or job["state"] == "ready" and not _intact(job):
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """INSERT OR IGNORE INTO staging_jobs(id,request,kind,root,dest,inputs,size)
                       VALUES(?,?,?,?,?,?,?)""",
                    (
                        uuid.uuid4().hex, request, kind, str(root), str(dst),
                        json.dumps(inputs), sum(i["stamp"][2] for i in inputs),
                    ),
                )
                job = db.execute(find, key).fetchone()
                if job["state"] == "ready" and not _intact(job):
                    # Removed or changed by someone else, or a backup was restored.
                    db.execute("UPDATE staging_jobs SET state='queued' WHERE id=?", (job["id"],))
                db.execute(
                    "INSERT OR IGNORE INTO staging_wants(collection,item,job) VALUES(?,?,?)",
                    (self.cid, str(item), job["id"]),
                )
                job = db.execute(find, key).fetchone()
        self.asked.add(job["id"])
        return job

    def settle(self):
        """Drop what this order asked for earlier and no longer needs."""
        with database(self.data_dir) as db:
            stale = [
                r["job"]
                for r in db.execute(
                    "SELECT DISTINCT job FROM staging_wants WHERE collection=? AND done=0",
                    (self.cid,),
                )
                if r["job"] not in self.asked
            ]
            if not stale:
                return
            db.execute("BEGIN IMMEDIATE")
            db.executemany(
                "DELETE FROM staging_wants WHERE collection=? AND job=? AND done=0",
                [(self.cid, job) for job in stale],
            )
            _forget_finished(db)
        if self.service.thread is None:
            collect(self.data_dir)
        self.service.wake_event.set()


def claim(db, staged):
    """Check, in the transaction that renames it, that the file is still the prepared one."""
    row = db.execute(
        "SELECT * FROM staging_jobs WHERE id=? AND state='ready'", (staged.job,)
    ).fetchone()
    if row is None or row["identity"] != staged.identity or not _intact(row):
        raise MediaError("COPY_VERIFY", "暂存文件已变化，将重新准备")


def consumed(db, staged):
    """The file is in the library. Other orders that want it find it there when woken."""
    _notify_waiting(db, {"id": staged.job}, others=True)
    db.execute("UPDATE staging_wants SET done=1 WHERE job=?", (staged.job,))
    db.execute("DELETE FROM staging_jobs WHERE id=?", (staged.job,))
    _forget_finished(db)


def _forget_finished(db):
    """Once an order waits for nothing, its finished items no longer count as progress."""
    db.execute(
        """DELETE FROM staging_wants
           WHERE collection NOT IN (SELECT collection FROM staging_wants WHERE done=0)"""
    )


def _notify_waiting(db, job, others=False):
    rows = db.execute(
        "SELECT DISTINCT collection FROM staging_wants WHERE job=? AND done=0", (job["id"],)
    ).fetchall()
    if others and len(rows) < 2:
        return
    db.executemany(
        "INSERT OR REPLACE INTO staging_notices VALUES(?,?)",
        [(r["collection"], uuid.uuid4().hex) for r in rows],
    )


# ---- For the staging thread --------------------------------------------------------


def notices(data_dir):
    with database(data_dir) as db:
        return db.execute("SELECT collection,id FROM staging_notices").fetchall()


def delivered(data_dir, rows):
    with database(data_dir) as db:
        # A newer notice for the same order has another id and stays.
        db.executemany(
            "DELETE FROM staging_notices WHERE collection=? AND id=?",
            [(r["collection"], r["id"]) for r in rows],
        )


def waiting(data_dir, job=None):
    """Orders that still wait for `job`, or for anything."""
    query, values = "SELECT DISTINCT collection FROM staging_wants WHERE done=0", ()
    if job is not None:
        query, values = query + " AND job=?", (job,)
    with database(data_dir) as db:
        return {r["collection"] for r in db.execute(query, values)}


def retry(data_dir, cid):
    with database(data_dir) as db:
        db.execute(
            """UPDATE staging_jobs SET due=0 WHERE due>0
               AND id IN (SELECT job FROM staging_wants WHERE collection=?)""",
            (str(cid),),
        )


def release(data_dir, collections):
    with database(data_dir) as db:
        db.executemany(
            "DELETE FROM staging_wants WHERE collection=?", [(c,) for c in collections]
        )


def collect(data_dir):
    """Delete jobs that no order wants, with their files."""
    unwanted = """SELECT id,file FROM staging_jobs
                  WHERE id NOT IN (SELECT job FROM staging_wants WHERE done=0)"""
    with database(data_dir) as db:
        if not db.execute(unwanted).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(unwanted).fetchall()
        db.executemany("DELETE FROM staging_jobs WHERE id=?", [(r["id"],) for r in rows])
    for row in rows:
        _unlink(row)


def _unlink(job):
    if job["file"]:
        with suppress(OSError):  # An unreachable folder is swept after the next start.
            Path(job["file"]).unlink(missing_ok=True)


def load(data_dir, job_id):
    with database(data_dir) as db:
        return db.execute("SELECT * FROM staging_jobs WHERE id=?", (job_id,)).fetchone()


def next_job(data_dir, now, served):
    """The next file to write and when to look again. The order whose last turn is longest
    ago comes first, so a whole season does not hold up a single episode. A job still
    marked `writing` was interrupted when the last run ended and starts over."""
    with database(data_dir) as db:
        jobs = db.execute(
            """SELECT j.id, j.due, w.collection FROM staging_jobs j
               JOIN staging_wants w ON w.job=j.id AND w.done=0
               WHERE j.state<>'ready' ORDER BY j.rowid"""
        ).fetchall()
        ready = [j for j in jobs if j["due"] <= now]
        if not ready:
            return None, min((j["due"] for j in jobs), default=None)
        first = min(ready, key=lambda j: served.get(j["collection"], 0))
        return (
            db.execute("SELECT * FROM staging_jobs WHERE id=?", (first["id"],)).fetchone(),
            None,
        )


def _update(data_dir, job, notify=False, **values):
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        fields = ",".join(f"{name}=?" for name in values)
        db.execute(f"UPDATE staging_jobs SET {fields} WHERE id=?", (*values.values(), job["id"]))
        if notify:
            _notify_waiting(db, job)


def _discard(data_dir, job):
    """The plan behind this job is out of date. The orders that asked for it plan again."""
    _unlink(job)
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _notify_waiting(db, job)
        db.execute("DELETE FROM staging_wants WHERE job=?", (job["id"],))
        db.execute("DELETE FROM staging_jobs WHERE id=?", (job["id"],))
        _forget_finished(db)


def write(data_dir, config, job, now):
    """Prepare one file. The outcome is stored with the wake-ups for the orders that wait.
    Returns the error code, if any."""
    root, dst, inputs = Path(job["root"]), Path(job["dest"]), json.loads(job["inputs"])
    try:
        ensure_root(data_dir, root, demo=config.get("mode") == "demo", register=False)
        folder = publish.staging_directory(dst, root, config, 0)
        file = folder / f"stage-{job['id']}.part"
        # Stored first, so that a file on the disk always has a job that knows it.
        _update(data_dir, job, state="writing", file=str(file))
        job = load(data_dir, job["id"])
        file.unlink(missing_ok=True)  # From an attempt that was interrupted.
        if not inputs_current(inputs):
            raise SourceChanged
        detail = _WRITERS[job["kind"]](config, root, dst, inputs, file)
        if not inputs_current(inputs):
            raise SourceChanged
        _update(
            data_dir, job, notify=True, state="ready", identity=token(stamp(file)),
            detail=json.dumps(detail), code="", message="", attempts=0, due=0,
        )
        return None
    except Cancelled:
        _unlink(job)
        _update(data_dir, job, state="queued")
        return None
    except SourceChanged:
        _discard(data_dir, job)
        return None
    except Exception as exc:  # None may come up again and again before every other file.
        failure = _failure(exc)
    _unlink(job)
    attempts = job["attempts"] + 1
    _update(
        data_dir, job, notify=True, state="failed", code=failure["code"],
        message=failure["message"], attempts=attempts,
        due=now + min(RETRY_LIMIT, RETRY * 2 ** (attempts - 1)),
    )
    return failure["code"]


def _failure(exc):
    if isinstance(exc, MediaError):
        return exc.issue()
    if isinstance(exc, OSError):
        return publish._write_issue(None, exc, "无法写入暂存目录")
    return {"code": "WRITE_FAILED", "message": f"无法准备文件 ({type(exc).__name__})"}


# One function for each kind of job. It returns what publishing needs to know (`detail`).


def _copy(config, root, dst, inputs, file):
    src = Path(inputs[0]["path"])
    publish.staging_directory(dst, root, config, inputs[0]["stamp"][2])
    publish.copy_to_staging(src, file)
    if not publish.same_content(src, file):
        raise MediaError("COPY_VERIFY", "复制后校验失败")
    return {}


def _mux(config, root, dst, inputs, file):
    from .mux_publish import write_mux

    publish.staging_directory(dst, root, config, sum(i["stamp"][2] for i in inputs))
    video, *tracks = (Path(i["path"]) for i in inputs)
    return write_mux(video, tracks, file, config)


def _swap(config, root, dst, inputs, file):
    from .supersede import write_new_file

    return {"sha256": write_new_file(Path(inputs[0]["path"]), file, dst, root, config)}


_WRITERS = {"copy": _copy, "mux": _mux, "swap": _swap}


def work_size(job):
    """How many bytes the job reports to `core.watching`: a copy is read once more to verify
    it, a remux reports the growth of its file."""
    return job["size"] if job["kind"] == "mux" else 2 * job["size"]


# ---- Shown in the collection -------------------------------------------------------


def progress(data_dir, cid, active=None):
    """How far the files of an order are: finished and all items, and the current one.
    `active` is what the thread is writing now."""
    with database(data_dir) as db:
        rows = db.execute(
            """SELECT w.item, w.done, w.job, coalesce(j.code,'')<>'' AS failed
               FROM staging_wants w LEFT JOIN staging_jobs j ON j.id=w.job
               WHERE w.collection=? ORDER BY w.rowid""",
            (str(cid),),
        ).fetchall()
        approved = db.execute(
            "SELECT 1 FROM approvals WHERE collection=? AND state='active'", (str(cid),)
        ).fetchone()
    if not rows:
        return {"state": "scheduled", "done": 0, "total": 0} if approved else None
    items = {}
    for row in rows:
        items.setdefault(row["item"], []).append(row)
    current = [r for r in rows if active and r["job"] == active["job"] and not r["done"]]
    open_rows = [r for r in rows if not r["done"]]
    result = {
        "state": "writing" if current
        else "retrying" if open_rows and all(r["failed"] for r in open_rows)
        else "waiting",
        "done": sum(all(r["done"] for r in group) for group in items.values()),
        "total": len(items),
        "episodes": not any(str(item).startswith("extra:") for item in items),
    }
    if current:
        size = active["total"]
        result["item"] = current[0]["item"]
        result["percent"] = min(99, 100 * active["done"] // size) if size else 0
    return result


# ---- Leftovers ---------------------------------------------------------------------


def sweep(data_dir, folder):
    """Remove files that an interrupted run left in one staging folder. Only names that
    this app gives and that no job refers to; anything else is not touched.

    The caller holds the lock for publishing, so none of these names is in use here."""
    from .mux_publish import stage_lock

    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        return
    names, swaps = [], []
    for entry in os.scandir(folder):
        if entry.is_file(follow_symlinks=False):
            names.append(entry.name)
        elif entry.is_dir(follow_symlinks=False) and _SWAP.fullmatch(entry.name):
            swaps.append(entry.name)
    # Read after the listing: a job is stored before its file is created.
    with database(data_dir) as db:
        jobs = {r["id"] for r in db.execute("SELECT id FROM staging_jobs")}
        pending = {
            "swap-" + r["id"]
            for r in db.execute("SELECT id FROM swaps WHERE phase IN ('planned','staged')")
        }
    for name in swaps:
        if name not in pending:
            _remove_swap(folder / name)
    for match in filter(None, map(_REMUX.fullmatch, names)):
        with suppress(MediaError), stage_lock(folder, match[1]):
            pass  # Taking the lock removes what the last holder left.
    for name in names:
        match = _FILE.fullmatch(name)
        if match and match[1] not in jobs:
            (folder / name).unlink(missing_ok=True)
    locked = [n for n in names if _LOCKED.fullmatch(n)]
    if locked:
        with suppress(MediaError), publish._copy_lock(folder, timeout=1):
            for name in locked:
                (folder / name).unlink(missing_ok=True)


def _remove_swap(directory):
    """Such a folder only ever holds the new version of one episode. With anything else in
    it, it is left as it is."""
    entries = list(os.scandir(directory))
    if len(entries) > 1 or any(
        not e.is_file(follow_symlinks=False) or Path(e.name).suffix.lower() not in VIDEO_SUFFIXES
        for e in entries
    ):
        return
    for entry in entries:
        os.unlink(entry.path)
    directory.rmdir()
