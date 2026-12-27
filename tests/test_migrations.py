"""数据库升级、历史数据兼容与中断恢复。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from tracking_fixtures import _targets, _work

from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.sqlite_schema import migrate_schema
from backend.storage import compute_owner_key
from backend.transfers import service as transfer_service
from backend.transfers import store as transfer_store
from backend.transfers.store import db as transfer_db

pytestmark = pytest.mark.integration


def test_sqlite_schema_rechecks_version_and_requires_callable(tmp_path):
    conn = sqlite3.connect(tmp_path / "aux.sqlite3")
    try:
        with pytest.raises(TypeError):
            migrate_schema(
                conn,
                "CREATE TABLE IF NOT EXISTS t(id TEXT PRIMARY KEY);",
                {2: "ALTER TABLE t ADD COLUMN x TEXT;"},
                base_version=1,
            )

        calls = []

        def step_v2(c):
            calls.append(2)
            c.execute("ALTER TABLE t ADD COLUMN x TEXT")

        migrate_schema(
            conn,
            "CREATE TABLE IF NOT EXISTS t(id TEXT PRIMARY KEY);",
            {2: step_v2},
            base_version=1,
        )
        assert calls == [2]
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2

        # Re-running is a no-op and does not invoke step_v2 again.
        migrate_schema(
            conn,
            "CREATE TABLE IF NOT EXISTS t(id TEXT PRIMARY KEY);",
            {2: step_v2},
            base_version=1,
        )
        assert calls == [2]
    finally:
        conn.close()


def test_operations_v3_to_v4_migration_and_installed_uniqueness(tmp_path):
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True)
    with closing(sqlite3.connect(media_dir / "operations.sqlite3")) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE subtitles (collection TEXT, id TEXT, item TEXT, PRIMARY KEY(collection,id));
            CREATE TABLE requests (collection TEXT, id TEXT, state TEXT, result TEXT, updated REAL, PRIMARY KEY(collection,id));
            CREATE TABLE writes (dest TEXT PRIMARY KEY, source TEXT, identity TEXT, phase TEXT);
            CREATE TABLE published (collection TEXT, target TEXT, source TEXT, dest TEXT, PRIMARY KEY(collection,target));
            CREATE TABLE orders (library TEXT, identity TEXT, ordering TEXT, PRIMARY KEY(library,identity));
            CREATE TABLE episode_mux (dest TEXT, output TEXT, source TEXT NOT NULL, video TEXT NOT NULL, audio TEXT NOT NULL, summary TEXT NOT NULL, PRIMARY KEY(dest,output));
            CREATE TABLE library_roots (root TEXT PRIMARY KEY, ident TEXT NOT NULL);
            CREATE TABLE fonts (sha256 TEXT PRIMARY KEY, path TEXT NOT NULL, name TEXT NOT NULL);
            INSERT INTO published VALUES('c1', 'S01E01', '/dl/e01.mkv', '/tv/S01E01.mkv');
            PRAGMA user_version=3;
            """
        )

    with operations_db(tmp_path) as db:
        # v4 adds the version ledger, v5 the BD replacement record, v6 the staging queue, v7 indexes, v8 probe_cache.
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8
        tables = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "probe_cache" in tables
        indexes = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {
            "ix_published_dest",
            "ix_ep_ver_dest",
            "ix_ep_ver_transfer",
            "ix_writes_source",
            "ix_replaced_by",
            "ix_requests_id",
            "ix_subtitles_path",
        } <= indexes
        assert db.execute("SELECT count(*) FROM replaced").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM staging_jobs").fetchone()[0] == 0
        pub_cols = [r[1] for r in db.execute("PRAGMA table_info(published)").fetchall()]
        assert pub_cols == ["collection", "target", "source", "dest"]
        ver = ledger.active_version(db, "c1", "S01E01")
        assert ver is not None
        assert ver["id"] == "legacy:c1:S01E01"
        assert ver["source"] == "/dl/e01.mkv"
        assert ver["dest"] == "/tv/S01E01.mkv"
        assert ver["state"] == "installed"
        assert db.execute("SELECT count(*) FROM swaps").fetchone()[0] == 0

        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO episode_versions(id, collection, target, state)
                   VALUES('ver:dup', 'c1', 'S01E01', 'installed')"""
            )

        # Explicit distinct version_id supersedes old row even if source path were identical.
        new_vid = ledger.record_installed_version(
            db,
            "c1",
            "S01E01",
            source="/dl/e01.mkv",
            dest="/tv/S01E01.mkv",
            tier="bdrip",
            version_id="ver:bd01",
            now=1234.0,
        )
        assert new_vid == "ver:bd01"
        old_state = db.execute(
            "SELECT state FROM episode_versions WHERE id='legacy:c1:S01E01'"
        ).fetchone()[0]
        assert old_state == "superseded"
        assert ledger.active_version(db, "c1", "S01E01")["tier"] == "bdrip"

    with operations_db(tmp_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8
        assert ledger.active_version(db, "c1", "S01E01")["id"] == "ver:bd01"


def test_transfer_upgrade_recovers_missed_media_changes_without_releasing_holds(tmp_path):
    with closing(sqlite3.connect(tmp_path / "transfer.sqlite3")) as conn, conn:
        migrate_schema(conn, transfer_store._TRANSFER_BASE_SCHEMA, {
            5: transfer_store._migrate_transfer_v5,
            6: transfer_store._migrate_transfer_v6,
            7: transfer_store._migrate_transfer_v7,
            8: transfer_store._migrate_transfer_v8,
            9: transfer_store._migrate_transfer_v9,
            10: transfer_store._migrate_transfer_v10,
            11: transfer_store._migrate_transfer_v11,
        }, base_version=4)
        conn.executescript("""
            INSERT INTO transfers(id,status) VALUES
                ('a','checking'),('b','blocked'),('c','ready'),('d','retired'),('e','paused_remote');
            INSERT INTO links(collection,transfer_id) SELECT 'show',id FROM transfers;
            INSERT INTO links(collection,transfer_id) VALUES('other','c');
            INSERT INTO transfer_reviews VALUES('show','a','old',NULL,0);
            INSERT INTO controlled_stops VALUES('e');
            INSERT INTO season_metadata_holds VALUES('e');
            DELETE FROM transfer_events;
        """)
    with transfer_db(tmp_path, "live") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {
            "ix_transfers_active",
            "ix_obs_action",
            "ix_obs_review_due",
            "ix_reviews_task",
            "ix_identities_hash",
            "ix_identities_task",
            "ix_cloud_jobs_active",
        } <= indexes
        assert not conn.execute("SELECT 1 FROM transfer_reviews WHERE transfer_id='a'").fetchone()
        assert conn.execute("SELECT 1 FROM controlled_stops WHERE transfer_id='e'").fetchone()
        assert conn.execute("SELECT 1 FROM season_metadata_holds WHERE transfer_id='e'").fetchone()
    events = transfer_store.pending_events(tmp_path, "live")
    assert sorted((e["collection"], e["transfer_id"]) for e in events if e["media"]) == [
        ("other", "c"), ("show", "a"), ("show", "b"), ("show", "c"),
    ]


def test_transfer_v4_upgrade_fills_safe_defaults_and_retention_merge(tmp_path):
    with closing(sqlite3.connect(tmp_path / "transfer.sqlite3")) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE searches(id TEXT PRIMARY KEY, collection TEXT, queries TEXT, created REAL);
            CREATE TABLE work_search_scopes(id TEXT PRIMARY KEY, selection TEXT, created REAL);
            CREATE TABLE results(search_id TEXT, source TEXT, items TEXT, status TEXT, message TEXT, page INTEGER, has_more INTEGER, busy INTEGER, PRIMARY KEY(search_id,source));
            CREATE TABLE transfers(id TEXT PRIMARY KEY, title TEXT, source TEXT, scope TEXT, client TEXT, hashes TEXT, tag TEXT, status TEXT, message TEXT, progress REAL, raw BLOB, magnet TEXT, recipe TEXT, remote_hash TEXT);
            CREATE TABLE identities(client TEXT, hash TEXT, transfer_id TEXT, PRIMARY KEY(client,hash));
            CREATE TABLE links(collection TEXT, transfer_id TEXT, PRIMARY KEY(collection,transfer_id));
            CREATE TABLE intents(collection TEXT, key TEXT, signature TEXT, transfer_id TEXT, PRIMARY KEY(collection,key));
            CREATE TABLE transfer_stats(transfer_id TEXT PRIMARY KEY, completed INTEGER, total INTEGER);
            CREATE TABLE controlled_stops(transfer_id TEXT PRIMARY KEY);
            CREATE TABLE season_pack_links(collection TEXT, transfer_id TEXT, selection TEXT NOT NULL, confirmed INTEGER NOT NULL, PRIMARY KEY(collection,transfer_id));
            CREATE TABLE season_metadata_holds(transfer_id TEXT PRIMARY KEY);
            INSERT INTO transfers VALUES('t1','[VCB-Studio] Show BDRip','nyaa','public','cli','["aaa"]','animebd-t1','ready','ok',1,X'','magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','','aaa');
            INSERT INTO links VALUES('c1','t1');
            PRAGMA user_version=4;
            """
        )

    with transfer_db(tmp_path, "live") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        row = dict(conn.execute("SELECT * FROM transfers WHERE id='t1'").fetchone())
        assert row["tier"] == "unknown"
        assert row["submitted"] == 0
        assert row["retention_mode"] == "retire_on_publish"
        assert row["seed_ratio"] == 0
        assert row["seed_hours"] == 0
        assert row["qb_category"] == ""
        assert (row["revision"], row["release_group"]) == (1, "")
        link = dict(conn.execute("SELECT * FROM links WHERE collection='c1'").fetchone())
        assert link["role"] == "pack"
        assert link["target_keys"] == "[]"
        assert link["episode_offset"] == 0

    assert transfer_service._merge_retention(
        {"retention_mode": "retire_on_publish", "seed_ratio": 0.0, "seed_hours": 0},
        "seed_until",
        1.5,
        24,
    ) == ("seed_until", 1.5, 24)
    assert transfer_service._merge_retention(
        {"retention_mode": "seed_until", "seed_ratio": 1.5, "seed_hours": 24},
        "seed_until",
        1.0,
        72,
    ) == ("seed_until", 1.5, 72)
    assert transfer_service._merge_retention(
        {"retention_mode": "seed_until", "seed_ratio": 2.0, "seed_hours": 48},
        "keep_seeding",
        0.0,
        0,
    ) == ("keep_seeding", 0.0, 0)


def test_alembic_0007_upgrade_backfills_owner_key_and_handles_duplicates(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'library.sqlite3'}")
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations")
    )
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0006")
        tv_root = str((tmp_path / "TV Shows").resolve())
        work_json = json.dumps(_work())
        cour1 = json.dumps(_targets(1, 1, 12))
        cour2 = json.dumps(_targets(1, 13, 24))
        for cid, ident, targets_json, created, report_json, state in [
            ("c_old", "id_old", cour1, "2026-01-01T00:00:00+00:00", '{"complete":true}', "active"),
            ("c_dup", "id_dup", cour1, "2026-01-02T00:00:00+00:00", '{"complete":false}', "active"),
            ("c_del", "deleted:c_del", cour1, "2026-01-03T00:00:00+00:00", '{}', "deleted"),
            ("c_cour2", "id_cour2", cour2, "2026-01-04T00:00:00+00:00", '{}', "active"),
        ]:
            conn.exec_driver_sql(
                """INSERT INTO collections(
                       id, identity, work, ordering, targets, policy, library_root,
                       created, updated, report, state
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, ident, work_json, "aired", targets_json, "{}", tv_root, created, created, report_json, state),
            )
        command.upgrade(cfg, "head")

    with engine.connect() as conn:
        rows = {
            r["id"]: dict(r)
            for r in conn.exec_driver_sql("SELECT * FROM collections").mappings().all()
        }
        expected_cour1 = compute_owner_key(tv_root, _work(), "aired", _targets(1, 1, 12))
        expected_cour1_grown = compute_owner_key(tv_root, _work(), "aired", _targets(1, 1, 13))
        expected_cour2 = compute_owner_key(tv_root, _work(), "aired", _targets(1, 13, 24))
        assert expected_cour1 == expected_cour1_grown
        assert expected_cour1 != expected_cour2

        assert rows["c_old"]["owner_key"] == expected_cour1
        assert rows["c_old"]["lifecycle"] == "archived"
        assert rows["c_old"]["kind"] == "archive"
        assert rows["c_dup"]["owner_key"] is None
        assert rows["c_dup"]["lifecycle"] == "collecting"
        assert rows["c_del"]["owner_key"] is None
        assert rows["c_cour2"]["owner_key"] == expected_cour2

        tables = {
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"subscriptions", "feed_items"} <= tables
        assert "release_watches" not in tables
    engine.dispose()


def test_alembic_0007_dirty_rows_and_half_migrated_recovery(tmp_path):
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations")
    )

    # 1. Dirty data (missing source_id + corrupt JSON) does not block upgrade.
    engine1 = create_engine(f"sqlite:///{tmp_path / 'dirty.sqlite3'}")
    with engine1.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0006")
        tv_root = str((tmp_path / "TV Shows").resolve())
        conn.exec_driver_sql(
            """INSERT INTO collections(
                   id, identity, work, ordering, targets, policy, library_root,
                   created, updated, report, state
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "c_missing_id",
                "id_missing",
                json.dumps({"provider": "tmdb", "kind": "tv"}),
                "aired",
                json.dumps(_targets(1, 1, 1)),
                "{}",
                tv_root,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                '{"complete":true}',
                "active",
            ),
        )
        conn.exec_driver_sql(
            """INSERT INTO collections(
                   id, identity, work, ordering, targets, policy, library_root,
                   created, updated, report, state
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "c_corrupt",
                "id_corrupt",
                "{not-json",
                "aired",
                "{not-json",
                "{}",
                tv_root,
                "2026-01-02T00:00:00+00:00",
                "2026-01-02T00:00:00+00:00",
                "{bad-report",
                "active",
            ),
        )
        conn.exec_driver_sql(
            """INSERT INTO collections(
                   id, identity, work, ordering, targets, policy, library_root,
                   created, updated, report, state
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "c_good",
                "id_good",
                json.dumps(_work()),
                "aired",
                json.dumps(_targets(1, 1, 12)),
                "{}",
                tv_root,
                "2026-01-03T00:00:00+00:00",
                "2026-01-03T00:00:00+00:00",
                "{}",
                "active",
            ),
        )
        command.upgrade(cfg, "head")

    with engine1.connect() as conn:
        rows = {
            r["id"]: dict(r)
            for r in conn.exec_driver_sql("SELECT * FROM collections").mappings().all()
        }
        assert rows["c_missing_id"]["owner_key"] is None
        assert rows["c_missing_id"]["lifecycle"] == "archived"
        assert rows["c_corrupt"]["owner_key"] is None
        assert rows["c_corrupt"]["lifecycle"] == "collecting"
        assert rows["c_good"]["owner_key"] == compute_owner_key(
            tv_root, _work(), "aired", _targets(1, 1, 12)
        )
    engine1.dispose()

    # 2. Half-migrated DB (columns already added while alembic_version is still 0006) recovers cleanly.
    engine2 = create_engine(f"sqlite:///{tmp_path / 'half.sqlite3'}")
    with engine2.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0006")
        conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN kind TEXT NOT NULL DEFAULT 'archive'")
        conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN lifecycle TEXT NOT NULL DEFAULT 'collecting'")
        conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN target_mode TEXT NOT NULL DEFAULT 'frozen'")
        conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN upgrade TEXT NOT NULL DEFAULT '{}'")
        conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN owner_key TEXT")
        command.upgrade(cfg, "head")
        ver = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        assert ver == "0019"
        indexes = {
            r[0]
            for r in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='index'").all()
        }
        assert {"ix_feed_items_verdict_seen", "ix_audit_action", "ix_collection_issues", "ix_collection_scope_candidates"} <= indexes
    engine2.dispose()


def test_upgrade_keeps_pending_control_retries_separate_from_media(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'library.sqlite3'}")
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0010")
        conn.exec_driver_sql(
            """INSERT INTO collections(id,identity,work,ordering,targets,policy,library_root,
                                      created,updated,state,next_run)
               VALUES(?,?,'{}','aired','[]','{}','/tv','2026','2026',?,?)""",
            [("a", "1", "active", 15), ("b", "2", "deleting", 20)],
        )
        command.upgrade(cfg, "head")
        assert conn.exec_driver_sql(
            "SELECT id,control_due,media_revision,download_seq FROM collections ORDER BY id"
        ).all() == [("a", 0, 0, 0), ("b", 20, 0, 0)]
    engine.dispose()


def test_upgrade_keeps_issue_history_and_pages_current_attention(tmp_path):
    from fastapi.testclient import TestClient

    from backend.app import create_app

    folder = tmp_path / "live"
    folder.mkdir()
    engine = create_engine(f"sqlite:///{folder / 'library.sqlite3'}")
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0017")
        conn.exec_driver_sql(
            """INSERT INTO collections(id,identity,work,ordering,targets,policy,library_root,
                                      created,updated,report)
               VALUES('a','1','{}','aired','[]','{}','/tv','t','t','{"issues":[{"code":"NO_SPACE"}]}')"""
        )
        conn.exec_driver_sql(
            "INSERT INTO audit(collection_id,time,action,detail) VALUES(?,'t',?,?)",
            [
                ("a", "issue", "磁盘空间不足"), ("a", "issue", "入库目标已有其他文件"),
                (None, "plex_order_error", "未知的旧集序错误"), (None, "plex_error", "连接失败"),
            ],
        )
    engine.dispose()
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        path = "/api/activity?category=attention&limit=1"
        first = client.get(path).json()
        second = client.get(f"{path}&before={first['next_before']}").json()
        assert first["attention_count"] == second["attention_count"] == 2
        assert [r["detail"] for r in first["items"] + second["items"]] == ["连接失败", "磁盘空间不足"]
        assert second["next_before"] is None
        history = client.get("/api/activity").json()["items"]
        assert [r["detail"] for r in history] == [
            "连接失败", "未知的旧集序错误", "入库目标已有其他文件", "磁盘空间不足",
        ]
        assert not history[1]["attention"]


@pytest.fixture
def library_0011(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'library.sqlite3'}")
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations"))
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0011")
            conn.exec_driver_sql(
                """INSERT INTO collections(id,identity,work,ordering,targets,policy,library_root,
                                          created,updated,next_run)
                   VALUES('a','1','{}','aired','[]','{}','/tv','2026','2026',15)"""
            )
            yield cfg, conn
    finally:
        engine.dispose()


def test_favorite_upgrade_keeps_media_revision_and_schedule(library_0011):
    cfg, conn = library_0011
    command.upgrade(cfg, "0012")
    assert conn.exec_driver_sql("SELECT favorited_at FROM collections").scalar_one() is None
    # 先确认媒体输入触发器还在生效，再验证收藏不会让现有计划过期。
    conn.exec_driver_sql("UPDATE collections SET state='paused'")
    assert conn.exec_driver_sql("SELECT media_revision FROM collections").scalar_one() == 1
    conn.exec_driver_sql("UPDATE collections SET favorited_at='2026-01-01T00:00:00+00:00'")
    assert conn.exec_driver_sql("SELECT media_revision,updated,next_run FROM collections").one() == (1, "2026", 15)
    command.downgrade(cfg, "0011")
    assert "favorited_at" not in conn.exec_driver_sql("SELECT * FROM collections").keys()


def test_favorite_upgrade_resumes_after_column_added(library_0011):
    cfg, conn = library_0011
    conn.exec_driver_sql("ALTER TABLE collections ADD COLUMN favorited_at TEXT")
    stamp = "2026-01-01T00:00:00+00:00"
    conn.exec_driver_sql("UPDATE collections SET favorited_at=?", (stamp,))
    command.upgrade(cfg, "0012")
    assert conn.exec_driver_sql("SELECT favorited_at FROM collections").scalar_one() == stamp


def test_wall_favorites_migrate_explicit_links_and_preserve_legacy_marks(library_0011):
    cfg, conn = library_0011
    command.upgrade(cfg, "0012")
    first = "2026-01-01T00:00:00+00:00"
    last = "2026-01-02T00:00:00+00:00"
    conn.exec_driver_sql("UPDATE collections SET favorited_at=?", (first,))
    conn.exec_driver_sql(
        """INSERT INTO collections(id,identity,work,ordering,targets,policy,library_root,
                                   created,updated,state,link_source,favorited_at)
           VALUES(?,?,'{}','aired','[]','{}','/tv','2026','2026',?,?,?)""",
        [
            ("b", "2", "active", "3101", last),
            ("c", "3", "paused", '"3101"', first),
            ("d", "4", "active", '"3102"', first),
            ("e", "5", "active", "3103bad", last),
            ("f", "6", "deleted", "3104", last),
            ("g", "7", "active", "3105", None),
            ("h", "8", "active", "1000000000000", last),
        ],
    )
    command.upgrade(cfg, "head")
    assert conn.exec_driver_sql(
        "SELECT subject_id, favorited_at FROM subject_favorites ORDER BY subject_id"
    ).all() == [(3101, last), (3102, first)]
    assert "favorited_at" not in conn.exec_driver_sql("SELECT * FROM collections").keys()
    assert conn.exec_driver_sql(
        "SELECT media_revision,updated,next_run FROM collections WHERE id='a'"
    ).one() == (0, "2026", 15)
    conn.exec_driver_sql("UPDATE collections SET state='paused' WHERE id='a'")
    assert conn.exec_driver_sql("SELECT media_revision FROM collections WHERE id='a'").scalar_one() == 1

    command.downgrade(cfg, "0012")
    assert dict(conn.exec_driver_sql("SELECT id, favorited_at FROM collections").all()) == {
        "a": first, "b": last, "c": first, "d": first, "e": last, "f": None, "g": None, "h": last,
    }


def test_wall_favorites_upgrade_resumes_after_column_removed(library_0011):
    cfg, conn = library_0011
    command.upgrade(cfg, "0012")
    conn.exec_driver_sql("UPDATE collections SET link_source='3101', favorited_at='2026-01-01'")
    command.upgrade(cfg, "head")
    # 模拟 SQLite 已完成结构和数据迁移，但版本号还没写回。
    conn.exec_driver_sql("UPDATE alembic_version SET version_num='0012'")
    command.upgrade(cfg, "head")
    assert conn.exec_driver_sql("SELECT subject_id, favorited_at FROM subject_favorites").all() == [
        (3101, "2026-01-01"),
    ]


def test_upgrade_restores_archived_collections_with_enabled_subscriptions(library_0011):
    cfg, conn = library_0011
    command.upgrade(cfg, "0013")
    conn.exec_driver_sql(
        """INSERT INTO collections(id,identity,work,ordering,targets,policy,library_root,
                                   created,updated,kind,lifecycle,state,cancelled,next_run)
           VALUES(?1,?1,'{}','aired','[]','{}','/tv','2026','2026',?2,?3,?4,?5,1200)""",
        [
            ("following", "tracking", "archived", "active", 0),
            ("retry", "tracking", "archived", "active", 0),
            ("paused", "tracking", "archived", "paused", 0),
            ("cancelled", "tracking", "archived", "active", 1),
            ("deleted", "tracking", "archived", "deleted", 0),
            ("disabled", "tracking", "archived", "active", 0),
            ("completed", "tracking", "archived", "active", 0),
            ("archive", "archive", "archived", "active", 0),
            ("aired", "tracking", "aired", "active", 0),
            ("unsubscribed", "tracking", "archived", "active", 0),
            ("imported", "tracking", "aired", "active", 0),
            ("imported_then_followed", "tracking", "aired", "active", 0),
            ("stopped", "tracking", "aired", "active", 0),
        ],
    )
    conn.exec_driver_sql(
        """INSERT INTO subscriptions(id,collection_id,enabled,status,start_episode,next_poll_at,created,updated)
           VALUES(?1,?1,?2,?3,15,600,'2026','2026')""",
        [
            ("following", 1, "active"),
            ("retry", 1, "error"),
            ("paused", 1, "active"),
            ("cancelled", 1, "active"),
            ("deleted", 1, "active"),
            ("disabled", 0, "active"),
            ("completed", 1, "completed"),
            ("archive", 1, "active"),
            ("aired", 1, "active"),
        ],
    )
    conn.exec_driver_sql(
        "INSERT INTO audit(collection_id,time,action,detail) VALUES(?,'2026',?,'')",
        [
            ("imported", "adopted"),
            ("imported_then_followed", "adopted"),
            ("imported_then_followed", "tracking_deleted"),
            ("stopped", "tracking_deleted"),
        ],
    )
    subscriptions = conn.exec_driver_sql("SELECT * FROM subscriptions ORDER BY id").all()
    command.upgrade(cfg, "head")
    # 从 Plex 认领、没订阅过的不算追更结束；订阅过又取消的照旧。
    assert conn.exec_driver_sql(
        "SELECT id,lifecycle FROM collections WHERE kind='tracking' AND lifecycle IN ('aired','collecting') ORDER BY id"
    ).all() == [
        ("aired", "aired"),
        ("imported", "collecting"),
        ("imported_then_followed", "aired"),
        ("stopped", "aired"),
    ]
    assert conn.exec_driver_sql(
        """SELECT id,lifecycle,target_mode,state,next_run FROM collections
           WHERE lifecycle='tracking' OR target_mode='dynamic' OR next_run=0 ORDER BY id"""
    ).all() == [
        ("following", "tracking", "dynamic", "active", 0),
        ("paused", "tracking", "dynamic", "paused", 0),
        ("retry", "tracking", "dynamic", "active", 0),
    ]
    assert conn.exec_driver_sql("SELECT * FROM subscriptions ORDER BY id").all() == [
        (*row, 0) for row in subscriptions
    ]


def test_transfer_v5_to_v6_preserves_existing_rows_with_safe_defaults(tmp_path):
    mig_root = tmp_path / "mig"
    db_path = mig_root / "transfer.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE transfers(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
                scope TEXT NOT NULL, client TEXT NOT NULL, hashes TEXT NOT NULL,
                tag TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
                progress REAL NOT NULL, raw BLOB NOT NULL, magnet TEXT NOT NULL,
                recipe TEXT NOT NULL, remote_hash TEXT NOT NULL,
                tier TEXT NOT NULL DEFAULT 'unknown',
                retention_mode TEXT NOT NULL DEFAULT 'retire_on_publish',
                seed_ratio REAL NOT NULL DEFAULT 0,
                seed_hours INTEGER NOT NULL DEFAULT 0,
                qb_category TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE identities(client TEXT NOT NULL, hash TEXT NOT NULL, transfer_id TEXT NOT NULL, PRIMARY KEY(client,hash));
            CREATE TABLE links(
                collection TEXT NOT NULL, transfer_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'pack', target_keys TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY(collection,transfer_id)
            );
            CREATE TABLE intents(collection TEXT NOT NULL, key TEXT NOT NULL, signature TEXT NOT NULL, transfer_id TEXT NOT NULL, PRIMARY KEY(collection,key));
            CREATE TABLE searches(id TEXT PRIMARY KEY, collection TEXT, queries TEXT, created REAL);
            CREATE TABLE season_pack_links(collection TEXT NOT NULL, transfer_id TEXT NOT NULL, selection TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(collection,transfer_id));
            CREATE TABLE season_metadata_holds(transfer_id TEXT PRIMARY KEY);
            CREATE TABLE transfer_stats(transfer_id TEXT PRIMARY KEY, completed INTEGER, total INTEGER);
            INSERT INTO transfers(id,title,source,scope,client,hashes,tag,status,message,progress,raw,magnet,recipe,remote_hash)
            VALUES('t_old','Old Pack','nyaa','public','live','["aaa"]','tag1','ready','ok',1.0,X'','','','');
            INSERT INTO links(collection,transfer_id,role,target_keys)
            VALUES('c_old','t_old','pack','["S01E01"]');
            PRAGMA user_version=5;
            """
        )
    with transfer_db(mig_root, "live") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        trow = conn.execute("SELECT revision, release_group FROM transfers WHERE id='t_old'").fetchone()
        assert trow["revision"] == 1
        assert trow["release_group"] == ""
        lrow = conn.execute("SELECT episode_offset FROM links WHERE transfer_id='t_old'").fetchone()
        assert lrow["episode_offset"] == 0
