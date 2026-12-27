"""本地索引库 plex.sqlite3：表结构、迁移、连接，以及 meta 表的读写。"""

from ..db import add_column_if_missing, open_migrated, plex_path, transaction

# One row per playable Plex item. `parent_key` is the show for an episode and empty for a
# movie; `last` is the final episode number of a file that holds several.
_WATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
    server TEXT NOT NULL,
    rating_key TEXT NOT NULL,
    parent_key TEXT NOT NULL DEFAULT '',
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    last INTEGER NOT NULL DEFAULT 0,
    view_count INTEGER NOT NULL DEFAULT 0,
    view_offset INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    last_viewed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (server, rating_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
"""

_PLEX_BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS library (
    server TEXT PRIMARY KEY, updated REAL DEFAULT 0, attempted REAL DEFAULT 0,
    error TEXT DEFAULT '', counts TEXT DEFAULT '{}', works TEXT DEFAULT '[]',
    sections TEXT DEFAULT '[]', schema_version INTEGER DEFAULT 0,
    config_hash TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS stream_cache (
    server TEXT NOT NULL,
    part_sig TEXT NOT NULL,
    tier TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (server, part_sig)
);
""" + _WATCH_SCHEMA


def _migrate_plex_v2(conn):
    add_column_if_missing(conn, "library", "sections", "TEXT DEFAULT '[]'")
    add_column_if_missing(conn, "library", "schema_version", "INTEGER DEFAULT 0")


def _migrate_plex_v3(conn):
    add_column_if_missing(conn, "library", "config_hash", "TEXT DEFAULT ''")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS stream_cache (
               server TEXT NOT NULL,
               part_sig TEXT NOT NULL,
               tier TEXT NOT NULL,
               reason TEXT NOT NULL,
               updated REAL NOT NULL,
               PRIMARY KEY (server, part_sig)
           )"""
    )


def _migrate_plex_v4(conn):
    for statement in _WATCH_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def _migrate_plex_v5(conn):
    add_column_if_missing(conn, "watch", "item_revision", "INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_watch_parent ON watch(server, parent_key)")


_PLEX_MIGRATIONS = {2: _migrate_plex_v2, 3: _migrate_plex_v3, 4: _migrate_plex_v4, 5: _migrate_plex_v5}


def _db(root):
    return open_migrated(
        plex_path(root),
        _PLEX_BASE_SCHEMA,
        migrations=_PLEX_MIGRATIONS,
        base_version=1,
        timeout=15,
    )


def database(root):
    """线程复用池化的 plex.sqlite3 事务连接，避免反复关库触发 WAL checkpoint。"""
    return transaction(
        plex_path(root),
        _PLEX_BASE_SCHEMA,
        migrations=_PLEX_MIGRATIONS,
        base_version=1,
        timeout=15,
    )


def _meta_get(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else ""


def _meta_set(conn, key: str, value: str):
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
