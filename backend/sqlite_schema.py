"""Initialize the auxiliary SQLite databases once, before work starts on a connection."""

import sqlite3
import threading
import time


_setup = threading.Lock()


def _busy(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 255 in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


def ensure_schema(conn, schema, version=1):
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= version:
            return
    except sqlite3.OperationalError as exc:
        if not _busy(exc):
            raise
    with _setup:
        deadline = time.monotonic() + 20
        while True:
            try:
                if conn.execute("PRAGMA user_version").fetchone()[0] >= version:
                    return
                # Journal mode changes cannot be made inside the schema transaction.
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + schema
                    + f"\nPRAGMA user_version={int(version)};\nCOMMIT;"
                )
                return
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if not _busy(exc) or time.monotonic() >= deadline:
                    raise
                # A first connection in a different process may also be switching to WAL.
                time.sleep(0.03)
