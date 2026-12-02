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


def table_columns(conn, table):
    return {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def add_column_if_missing(conn, table, column, ddl):
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def migrate_schema(conn, base_schema, migrations=None, *, base_version=1):
    steps = dict(migrations or {})
    for ver, step in steps.items():
        if not callable(step):
            raise TypeError(f"Migration step for version {ver} must be callable")
    target = max([int(base_version), *(int(v) for v in steps)])
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= target:
            return
    except sqlite3.OperationalError as exc:
        if not _busy(exc):
            raise
    with _setup:
        deadline = time.monotonic() + 20
        while True:
            try:
                current = conn.execute("PRAGMA user_version").fetchone()[0]
                if current >= target:
                    return
                # Journal mode changes cannot be made inside the schema transaction.
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if current < int(base_version):
                    conn.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + base_schema
                        + f"\nPRAGMA user_version={int(base_version)};\nCOMMIT;"
                    )
                    current = conn.execute("PRAGMA user_version").fetchone()[0]
                for version in sorted(int(v) for v in steps):
                    if current >= version:
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    current = conn.execute("PRAGMA user_version").fetchone()[0]
                    if current >= version:
                        conn.rollback()
                        continue
                    steps[version](conn)
                    conn.execute(f"PRAGMA user_version={version}")
                    conn.commit()
                    current = version
                return
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.rollback()
                if not _busy(exc) or time.monotonic() >= deadline:
                    raise
                # A first connection in a different process may also be switching to WAL.
                time.sleep(0.03)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise


def ensure_schema(conn, schema, version=1):
    migrate_schema(conn, schema, base_version=version)
