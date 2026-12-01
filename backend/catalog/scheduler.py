"""Persist periodic Bangumi refreshes separately from the published year snapshots."""

import json
import logging
import sqlite3
import threading
import time
from datetime import date

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from . import discovery
from .common import db_at

router = APIRouter(prefix="/catalog-refresh")
DAY = 86400


class RefreshSchedule:
    def __init__(self, library, mode):
        self.library = library
        self.root = library.folder
        self.mode = mode
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.thread = None
        self.failures = 0
        with db_at(self.root) as db:
            db.execute(
                "INSERT OR IGNORE INTO catalog_schedule(namespace, next_run) VALUES(?,?)",
                (mode, time.time() + 7 * DAY),
            )

    def health(self):
        if self.thread is None:
            return "disabled"
        if not self.thread.is_alive():
            return "stopped"
        return "failing" if self.failures >= 3 else "running"

    def start(self):
        with self.guard:
            if self.stopped.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.thread = threading.Thread(
                target=self._loop, daemon=True, name="catalog-refresh"
            )
            self.thread.start()

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _row(self, db):
        return db.execute(
            "SELECT * FROM catalog_schedule WHERE namespace=?", (self.mode,)
        ).fetchone()

    def status(self):
        with db_at(self.root) as db:
            row = self._row(db)
            pending = json.loads(row["pending"])
            current = pending[0] if pending else None
            partial = (
                db.execute(
                    "SELECT offset,total FROM imports WHERE namespace=? AND year=?",
                    (self.mode, current),
                ).fetchone()
                if current is not None
                else None
            )
        return {
            "interval_days": row["interval_days"],
            "next_run": row["next_run"],
            "last_success": row["last_success"],
            "started": row["started"],
            "status": row["status"],
            "total": row["total"],
            "completed": row["total"] - len(pending),
            "year": current,
            "page_read": partial["offset"] if partial else 0,
            "page_total": partial["total"] if partial else 0,
            "error": row["error"],
        }

    def configure(self, days):
        with db_at(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db)
            now = time.time()
            # Keep the elapsed part of the current interval when editing the schedule.
            anchor = row["last_success"] or row["next_run"] - row["interval_days"] * DAY
            due = max(now, anchor + days * DAY)
            if row["status"] == "error":
                due = min(due, row["next_run"])
            db.execute(
                "UPDATE catalog_schedule SET interval_days=?,next_run=? WHERE namespace=?",
                (days, due, self.mode),
            )
        self.wake.set()
        return self.status()

    def _queue(self, *, manual):
        with db_at(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db)
            now = time.time()
            if row["status"] == "running" or (not manual and row["next_run"] > now):
                return
            # Resume the failed year, including any saved page checkpoint.
            years = json.loads(row["pending"])
            if not years:
                current = date.today().year
                history = db.execute(
                    """SELECT year FROM catalog_watched WHERE namespace=?
                       UNION SELECT year FROM years WHERE namespace=? ORDER BY year DESC""",
                    (self.mode, self.mode),
                )
                years = list(
                    dict.fromkeys(
                        [current, current + 1, current - 1, *(r[0] for r in history)]
                    )
                )
            db.execute(
                """UPDATE catalog_schedule SET status='running',pending=?,total=?,started=?,error=''
                   WHERE namespace=?""",
                (
                    json.dumps(years),
                    row["total"] if row["pending"] != "[]" else len(years),
                    now,
                    self.mode,
                ),
            )
        self.library.record_activity("catalog_sync", "已开始更新 Bangumi 海报墙")

    def request(self):
        self._queue(manual=True)
        self.wake.set()
        self.start()
        return self.status()

    def _step(self):
        current = self.status()
        if current["status"] != "running":
            if current["next_run"] > time.time():
                return min(60, current["next_run"] - time.time())
            self._queue(manual=False)
            current = self.status()
            if current["status"] != "running":
                return 0
        year = current["year"]
        done = discovery.refresh(
            self.root, self.library.config(), year, True, stop_event=self.stopped
        )
        while not done.wait(0.25):
            if self.stopped.is_set():
                return 0
        if self.stopped.is_set():
            return 0
        with db_at(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db)
            job = db.execute(
                "SELECT error FROM imports WHERE namespace=? AND year=?",
                (self.mode, year),
            ).fetchone()
            now = time.time()
            if job and job["error"]:
                message = f"{year} 年更新失败，{job['error']}"
                db.execute(
                    "UPDATE catalog_schedule SET status='error',error=?,next_run=? WHERE namespace=?",
                    (message, now + 3600, self.mode),
                )
            else:
                pending = json.loads(row["pending"])[1:]
                if pending:
                    db.execute(
                        "UPDATE catalog_schedule SET pending=? WHERE namespace=?",
                        (json.dumps(pending), self.mode),
                    )
                    return 0
                db.execute(
                    """UPDATE catalog_schedule SET status='ready',pending='[]',last_success=?,next_run=?
                       WHERE namespace=?""",
                    (now, now + row["interval_days"] * DAY, self.mode),
                )
                message = f"Bangumi 海报墙已更新，共 {row['total']} 个年份"
        self.library.record_activity(
            "catalog_error" if job and job["error"] else "catalog_sync", message
        )
        return 0

    def _loop(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                delay = self._step()
                self.failures = 0
            except Exception:
                self.failures += 1
                logging.getLogger(__name__).exception("海报墙定时更新循环发生异常")
                delay = min(300, 15 * self.failures)
            self.wake.wait(delay)


class Interval(BaseModel):
    days: int = Field(ge=1, le=365, strict=True)


@router.get("")
def status(request: Request):
    return request.app.state.catalog_schedule.status()


@router.put("")
def configure(request: Request, body: Interval):
    return request.app.state.catalog_schedule.configure(body.days)


@router.post("", status_code=202)
def refresh(request: Request):
    return request.app.state.catalog_schedule.request()
