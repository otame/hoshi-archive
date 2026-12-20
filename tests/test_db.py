"""统一的 SQLite 连接入口：PRAGMA、只读、文件缺失时各调用点的行为。"""

import json
import os
import shutil
import sqlite3
import threading
from contextlib import closing

import pytest

from backend import db, plex, sqlite_schema
from backend.catalog import archive, inventory
from backend.catalog.common import db_at
from backend.media import layout_migration, ledger, naming, publish, replace
from backend.media.subtitles import database as operations_db
from backend.storage import Storage
from backend.transfers.store import db as transfer_db

pytestmark = pytest.mark.integration

WORK = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "title": "星轨档案"}


def _pragmas(conn):
    return (
        conn.execute("PRAGMA busy_timeout").fetchone()[0],
        conn.execute("PRAGMA foreign_keys").fetchone()[0],
    )


def _add_collection(store, cid, *, root, work=WORK, ordering="aired", state="active", report=None):
    with store.tx() as run:
        run(
            """INSERT INTO collections(id, identity, work, ordering, targets, policy,
                   library_root, created, updated, report, state)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                "identity-" + cid,
                json.dumps(work),
                ordering,
                json.dumps([{"key": "S01E01", "season": 1, "episode": 1}]),
                "{}",
                str(root),
                "2026-12-10T00:00:00+00:00",
                "2026-12-10T00:00:00+00:00",
                json.dumps(report or {}),
                state,
            ),
        )


# --- connect ------------------------------------------------------------------


def test_connect_applies_pragmas_and_row_factory(tmp_path):
    path = tmp_path / "a.sqlite3"
    with closing(db.connect(path, timeout=7)) as conn:
        assert _pragmas(conn) == (7000, 1)
        assert conn.row_factory is sqlite3.Row
        conn.execute("CREATE TABLE t(x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        assert conn.execute("SELECT x FROM t").fetchone()["x"] == 1
    with closing(db.connect(path, row_factory=None)) as conn:
        # 和 sqlite3.connect 一样默认等 5 秒。
        assert _pragmas(conn) == (5000, 1)
        assert conn.execute("SELECT x FROM t").fetchone() == (1,)


def test_readonly_cannot_write_and_never_creates_the_file(tmp_path):
    path = tmp_path / "a.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        db.connect(path, readonly=True)
    assert not path.exists()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE t(x)")
    with closing(db.connect(path, readonly=True, timeout=30)) as conn:
        assert _pragmas(conn) == (30000, 1)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE u(y)")


def test_immutable_reads_and_cannot_write(tmp_path):
    path = tmp_path / "bundled.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE t(x)")
        conn.execute("INSERT INTO t VALUES (2)")
    with closing(db.connect(path, immutable=True, row_factory=None)) as conn:
        assert conn.execute("SELECT x FROM t").fetchall() == [(2,)]
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO t VALUES (3)")
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        db.connect(missing, immutable=True)
    assert not missing.exists()


def test_bundled_archive_missing_file_is_still_none(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "PATH", tmp_path / "bangumi.sqlite3")
    assert archive.year(2024) is None
    assert archive.subject(1) is None
    assert not (tmp_path / "bangumi.sqlite3").exists()


def test_path_helpers_name_every_state_database(tmp_path):
    assert db.library_path(tmp_path) == tmp_path / "library.sqlite3"
    assert db.catalog_path(tmp_path) == tmp_path / "catalog.sqlite3"
    assert db.plex_path(tmp_path) == tmp_path / "plex.sqlite3"
    assert db.transfer_path(tmp_path, "demo") == tmp_path / "transfer-demo.sqlite3"
    assert db.transfer_path(tmp_path, "live") == tmp_path / "transfer.sqlite3"
    assert db.operations_path(tmp_path) == tmp_path / "media" / "operations.sqlite3"
    assert set(db.STATE_DATABASES) == {
        "library.sqlite3",
        "catalog.sqlite3",
        "plex.sqlite3",
        "transfer.sqlite3",
        "transfer-demo.sqlite3",
        "media/operations.sqlite3",
    }


def test_sqlite_schema_names_still_import():
    assert sqlite_schema.migrate_schema is db.migrate_schema
    assert sqlite_schema.add_column_if_missing is db.add_column_if_missing
    assert sqlite_schema.table_columns is db.table_columns
    assert sqlite_schema.ensure_schema is db.ensure_schema


def test_open_migrated_closes_the_connection_when_setup_fails(tmp_path, monkeypatch):
    opened = []
    real = db.connect

    def tracking(*args, **kwargs):
        conn = real(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(db, "connect", tracking)

    def broken(conn):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        db.open_migrated(
            tmp_path / "aux.sqlite3", "CREATE TABLE t(x);", {2: broken}, timeout=3
        )
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")
    # 失败的一步已回滚，下次打开从这一步重来。
    with closing(real(tmp_path / "aux.sqlite3")) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


# --- transaction：辅助库的连接按线程复用 -------------------------------------------

SCHEMA = "CREATE TABLE IF NOT EXISTS t(x INTEGER);"


def _tx(path):
    return db.transaction(path, SCHEMA, timeout=3)


def _rows(path):
    with closing(db.connect(path)) as conn:
        return [r[0] for r in conn.execute("SELECT x FROM t ORDER BY x")]


@pytest.fixture
def fresh_thread_cache():
    db.release_connections()
    yield
    db.release_connections()


def test_transaction_reuses_the_connection_and_commits(tmp_path, fresh_thread_cache):
    path = tmp_path / "aux.sqlite3"
    with _tx(path) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        first = conn
    assert _rows(path) == [1]
    with _tx(path) as conn:
        assert conn is first and not conn.in_transaction
        assert _pragmas(conn) == (3000, 1)
        conn.execute("INSERT INTO t VALUES (2)")
    assert _rows(path) == [1, 2]


def test_transaction_rolls_back_on_error_and_the_connection_stays_usable(
    tmp_path, fresh_thread_cache
):
    path = tmp_path / "aux.sqlite3"
    with pytest.raises(RuntimeError), _tx(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO t VALUES (1)")
        failed = conn
        raise RuntimeError("boom")
    assert _rows(path) == []
    with _tx(path) as conn:
        assert conn is failed and not conn.in_transaction
        conn.execute("INSERT INTO t VALUES (2)")
    assert _rows(path) == [2]


def test_nested_transactions_on_one_file_stay_separate(tmp_path, fresh_thread_cache):
    path = tmp_path / "aux.sqlite3"
    with _tx(path) as outer:
        outer.execute("INSERT INTO t VALUES (1)")
        with _tx(path) as inner:
            assert inner is not outer
            assert inner.execute("SELECT count(*) FROM t").fetchone()[0] == 0
        with pytest.raises(RuntimeError), _tx(path) as inner:
            raise RuntimeError("inner fails alone")
    assert _rows(path) == [1]


def test_threads_never_share_a_connection(tmp_path, fresh_thread_cache):
    path = tmp_path / "aux.sqlite3"
    with _tx(path) as conn:
        mine = conn
    seen = []

    def other():
        with _tx(path) as conn:
            seen.append(conn)
            conn.execute("INSERT INTO t VALUES (1)")

    worker = threading.Thread(target=other)
    worker.start()
    worker.join()
    assert seen and seen[0] is not mine
    assert _rows(path) == [1]


@pytest.mark.skipif(os.name == "nt", reason="Windows 不能移走仍打开着的文件")
def test_a_replaced_or_removed_folder_is_opened_again(tmp_path, fresh_thread_cache):
    folder = tmp_path / "live"
    folder.mkdir()
    path = folder / "aux.sqlite3"
    with _tx(path) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        old = conn
    # 恢复备份的做法：整个文件夹移开，换成备份里的同名文件夹。
    backup = tmp_path / "backup"
    backup.mkdir()
    with closing(db.connect(backup / "aux.sqlite3")) as conn:
        conn.executescript(SCHEMA + "INSERT INTO t VALUES (7);")
    folder.rename(tmp_path / "aside")
    backup.rename(folder)
    with _tx(path) as conn:
        assert conn is not old
        assert [r[0] for r in conn.execute("SELECT x FROM t")] == [7]
        restored = conn
    # 文件夹被删掉后重建：和以前每次新开连接一样，得到一个新的空库。
    shutil.rmtree(folder)
    folder.mkdir()
    with _tx(path) as conn:
        assert conn is not restored
        assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 0


def test_idle_connections_are_bounded_per_thread(tmp_path, fresh_thread_cache):
    opened = []
    for n in range(db._IDLE_FILES + 3):
        with _tx(tmp_path / f"{n}.sqlite3") as conn:
            opened.append(conn)
    assert len(db._idle()) == db._IDLE_FILES
    # 最早的几个已经关掉，最近的留着。
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")
    assert opened[-1].execute("SELECT 1").fetchone()[0] == 1


# --- 各个库的连接设置 ------------------------------------------------------------


def test_every_state_database_keeps_its_timeout_and_wal(tmp_path):
    store = Storage(tmp_path)
    try:
        with store.engine.connect() as conn:
            raw = conn.connection.dbapi_connection
            assert _pragmas(raw) == (15000, 1)
            assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        store.engine.dispose()
    with closing(plex._db(tmp_path)) as conn:
        assert _pragmas(conn) == (15000, 1)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.row_factory is sqlite3.Row
    with db_at(tmp_path) as conn:
        assert _pragmas(conn) == (10000, 1)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for mode, name in (("demo", "transfer-demo.sqlite3"), ("live", "transfer.sqlite3")):
        with transfer_db(tmp_path, mode) as conn:
            assert _pragmas(conn) == (20000, 1)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert (tmp_path / name).is_file()
    with operations_db(tmp_path) as conn:
        assert _pragmas(conn) == (30000, 1)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert (tmp_path / "media" / "operations.sqlite3").is_file()


# --- readonly_library 与各调用点 -------------------------------------------------


def test_readonly_library_yields_none_and_creates_nothing(tmp_path):
    with db.readonly_library(tmp_path) as conn:
        assert conn is None
    assert list(tmp_path.iterdir()) == []


def test_readonly_library_reads_committed_rows_beside_a_writer(tmp_path):
    store = Storage(tmp_path)
    try:
        _add_collection(store, "c1", root=tmp_path / "lib")
        with store.engine.connect() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            writer.exec_driver_sql("UPDATE collections SET state='deleted'")
            # 写事务未提交时只读连接照常读到已提交的内容，也不能写。
            with db.readonly_library(tmp_path, timeout=1) as conn:
                assert _pragmas(conn) == (1000, 1)
                row = conn.execute("SELECT id, state FROM collections").fetchone()
                assert (row["id"], row["state"]) == ("c1", "active")
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    conn.execute("DELETE FROM collections")
            writer.rollback()
        with db.readonly_library(tmp_path, row_factory=None) as conn:
            assert conn.execute("SELECT id FROM collections").fetchall() == [("c1",)]
    finally:
        store.engine.dispose()


def test_call_sites_without_a_library_database(tmp_path):
    collection = {"id": "c1", "work": WORK, "order": "aired", "library_root": "/lib"}
    assert inventory.load_collection_headers(tmp_path) == []
    assert inventory.load_collection_reports(tmp_path, ["c1"]) == {}
    assert naming._collection_works(tmp_path, {"c1"}) == {}
    assert replace.sibling_collections(tmp_path, collection) == {"c1"}
    assert replace._reports(tmp_path, ["c1"]) == {}
    assert layout_migration._related_orders(tmp_path, "/lib", collection) == [collection]
    assert publish._claim_is_stale(tmp_path, None, "/lib", "tmdb:900001", "tmdb:aired") is False
    assert ledger._load_transfer_metadata(tmp_path, {"t1"}) == {}
    assert list(tmp_path.iterdir()) == []


def test_call_sites_read_the_library_database(tmp_path):
    root = tmp_path / "lib"
    store = Storage(tmp_path)
    try:
        _add_collection(store, "c1", root=root, report={"stage": "one"})
        _add_collection(store, "c2", root=root, report={"stage": "two"}, state="deleted")
        _add_collection(store, "c3", root=root, work={**WORK, "source_id": "1"})
    finally:
        store.engine.dispose()
    collection = {"id": "c1", "work": WORK, "order": "aired", "library_root": str(root)}

    headers = inventory.load_collection_headers(tmp_path)
    assert sorted(row["id"] for row in headers) == ["c1", "c3"]
    assert inventory.load_collection_reports(tmp_path, ["c1", "c2"]) == {
        "c1": {"stage": "one"},
        "c2": {"stage": "two"},
    }
    assert naming._collection_works(tmp_path, {"c1"}) == {"c1": WORK}
    assert replace.sibling_collections(tmp_path, collection) == {"c1", "c2"}
    assert replace._reports(tmp_path, ["c2"]) == {"c2": {"stage": "two"}}
    assert replace._reports(tmp_path, []) == {}
    assert [o["id"] for o in layout_migration._related_orders(tmp_path, root, collection)] == [
        "c1",
        "c2",
    ]
    with operations_db(tmp_path) as ops:
        # c1 仍在使用，所以这个名字的认领没有过期。
        assert not publish._claim_is_stale(tmp_path, ops, root, "tmdb:900001", "tmdb:aired")
        # tmdb:1 的认领者 c3 也仍在使用。
        assert not publish._claim_is_stale(tmp_path, ops, root, "tmdb:1", "tmdb:aired")
    with db.readonly_library(tmp_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0] == 3


def test_claim_is_stale_when_every_owner_was_deleted(tmp_path):
    root = tmp_path / "lib"
    store = Storage(tmp_path)
    try:
        _add_collection(store, "gone", root=root, state="deleted")
    finally:
        store.engine.dispose()
    with operations_db(tmp_path) as ops:
        assert publish._claim_is_stale(tmp_path, ops, root, "tmdb:900001", "tmdb:aired")


def test_lightweight_reads_swallow_errors_where_they_always_did(tmp_path):
    (tmp_path / "library.sqlite3").write_bytes(b"not a database" * 100)
    assert inventory.load_collection_headers(tmp_path) == []
    assert inventory.load_collection_reports(tmp_path, ["c1"]) == {}
    with pytest.raises(sqlite3.DatabaseError):
        naming._collection_works(tmp_path, {"c1"})
    with pytest.raises(sqlite3.DatabaseError):
        replace._reports(tmp_path, ["c1"])
    (tmp_path / "transfer.sqlite3").write_bytes(b"not a database" * 100)
    assert ledger._load_transfer_metadata(tmp_path, {"t1"}) == {}


def test_transfer_metadata_reads_both_transfer_databases(tmp_path):
    for mode, tid in (("live", "t-live"), ("demo", "t-demo")):
        with transfer_db(tmp_path, mode) as conn:
            conn.execute(
                "INSERT INTO transfers(id, title, tier) VALUES (?,?,?)",
                (tid, "标题 " + mode, "bd"),
            )
    assert ledger._load_transfer_metadata(tmp_path, {"t-live", "t-demo", "t-none"}) == {
        "t-live": {"id": "t-live", "title": "标题 live", "tier": "bd"},
        "t-demo": {"id": "t-demo", "title": "标题 demo", "tier": "bd"},
    }


def test_bundled_archive_lfs_pointer_reads_as_unavailable(tmp_path, monkeypatch, caplog):
    # 没装 git-lfs 就克隆时，索引文件只是一段 LFS 指针文本。
    pointer = tmp_path / "bangumi.sqlite3"
    pointer.write_text(
        "version https://git-lfs.github.com/spec/v1\n"
        "oid sha256:dc056c4a75197909c11368b22396782fe6dcd003b6ba37ccaee85b68c630e3b2\n"
        "size 8159232\n"
    )
    monkeypatch.setattr(archive, "PATH", pointer)
    with caplog.at_level("WARNING", logger=archive.__name__):
        assert archive.year(2024) is None
        assert archive.subject(1) is None
    assert "git lfs pull" in caplog.text


def test_bundled_archive_is_a_real_database_in_this_checkout():
    assert archive._available(archive.PATH), "请安装 git-lfs 后运行 git lfs pull"
