"""Phase 0 foundation tests: incremental migrations, owner_key, versioned decisions, retention & Clock."""

import json
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import create_engine

from backend.clock import ManualClock
from backend.library import Library
from backend.media import decisions as dec
from backend.media import ledger, publish, retirement, workflow
from backend.media.core import stamp
from backend.media.subtitles import database as operations_db
from backend.settings import defaults, resolve_private_retention, validated
from backend.sqlite_schema import migrate_schema
from backend.storage import compute_owner_key
from backend.transfers import service as transfer_service
from backend.transfers.client import QBittorrent
from backend.transfers.store import db as transfer_db, dumps
from backend.transfers.torrents import Payload, TransferError


def _work(source_id="900001", kind="tv", provider="tmdb"):
    return {
        "provider": provider,
        "kind": kind,
        "source_id": source_id,
        "title": "星轨档案",
        "original_title": "Hoshi Archive",
        "year": "2023",
    }


def _targets(season=1, start=1, end=12):
    return [
        {
            "key": f"S{season:02d}E{n:02d}",
            "season": season,
            "episode": n,
            "title": f"Ep {n}",
        }
        for n in range(start, end + 1)
    ]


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
    with sqlite3.connect(media_dir / "operations.sqlite3") as conn:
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
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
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
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert ledger.active_version(db, "c1", "S01E01")["id"] == "ver:bd01"


def test_transfer_v4_to_v5_migration_and_retention_merge(tmp_path):
    with sqlite3.connect(tmp_path / "transfer.sqlite3") as conn:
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        row = dict(conn.execute("SELECT * FROM transfers WHERE id='t1'").fetchone())
        assert row["tier"] == "unknown"
        assert row["retention_mode"] == "retire_on_publish"
        assert row["seed_ratio"] == 0
        assert row["seed_hours"] == 0
        assert row["qb_category"] == ""
        link = dict(conn.execute("SELECT * FROM links WHERE collection='c1'").fetchone())
        assert link["role"] == "pack"
        assert link["target_keys"] == "[]"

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
        assert {"subscriptions", "feed_items", "release_watches"} <= tables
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
        assert ver == "0007"
    engine2.dispose()


def test_library_owner_key_reuse_release_and_decide_rejects_forged_version(tmp_path):
    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 12)
    first = lib.create(work, "aired", targets, {"preview": False})
    assert first["owner_key"] is not None
    assert first["kind"] == "archive"
    assert first["lifecycle"] == "collecting"
    assert first["created"] == clock.utcnow()

    # record_activity and wake audit use injected clock too.
    clock.advance(60)
    lib.record_activity("startup", "测试时间")
    last_audit = lib.store.one("SELECT time FROM audit ORDER BY seq DESC LIMIT 1")
    assert last_audit["time"] == clock.utcnow()

    # decide() rejects mismatched/forged client version_id with 409.
    with pytest.raises(HTTPException) as exc:
        lib.decide(
            first["id"],
            "waive",
            {"key": "S01E01", "version_id": "ver:forged"},
        )
    assert exc.value.status_code == 409

    # find_by_owner locates the season even if targets append an airing episode.
    assert lib.find_by_owner(work, "aired", _targets(1, 1, 13))["id"] == first["id"]

    # reuse_owner=True reuses the canonical season archive even when policy differs.
    reused = lib.create(
        work, "aired", _targets(1, 1, 13), {"preview": True}, reuse_owner=True
    )
    assert reused["id"] == first["id"]

    # Legacy duplicate with different policy does not crash with IntegrityError; gets NULL owner_key.
    legacy_dup = lib.create(work, "aired", targets, {"preview": True})
    assert legacy_dup["id"] != first["id"]
    assert legacy_dup["owner_key"] is None

    # Deleting the owner releases owner_key so a new archive can claim it.
    lib.control_download(first["id"], "delete")
    assert lib.find_by_owner(work, "aired", targets) is None
    fresh = lib.create(work, "aired", targets, {"preview": False})
    assert fresh["owner_key"] == first["owner_key"]


def test_decisions_version_isolation_prevents_web_leak_to_bd():
    legacy_vid = ledger.legacy_version_id("c1", "S01E01")
    bd_vid = "ver:bd_001"
    d = {}
    dec.record_waive(d, "S01E01", version_id=legacy_vid)
    dec.record_subtitle(d, "S01E01", "sub_web_1", version_id=legacy_vid)
    dec.record_hardsub(d, "S01E01", "sig_web", version_id=legacy_vid)

    assert dec.is_waived(d, "S01E01", version_id=legacy_vid) is True
    assert dec.chosen_subtitle_id(d, "S01E01", version_id=legacy_vid) == "sub_web_1"
    assert dec.is_hardsub_confirmed(d, "S01E01", {"sig_web"}, version_id=legacy_vid) is True

    assert dec.is_waived(d, "S01E01", version_id=bd_vid) is False
    assert dec.chosen_subtitle_id(d, "S01E01", version_id=bd_vid) is None
    assert dec.is_hardsub_confirmed(d, "S01E01", {"sig_web"}, version_id=bd_vid) is False

    dec.record_waive(d, "S01E01", version_id=bd_vid)
    dec.record_subtitle(d, "S01E01", "sub_bd_9", version_id=bd_vid)
    assert dec.is_waived(d, "S01E01", version_id=bd_vid) is True
    assert dec.chosen_subtitle_id(d, "S01E01", version_id=bd_vid) == "sub_bd_9"
    assert dec.chosen_subtitle_id(d, "S01E01", version_id=legacy_vid) == "sub_web_1"
    assert d["subtitles"]["S01E01"] == "sub_web_1"


def test_real_flow_web_to_bd_candidate_version_isolation_and_same_tier_redownload(
    tmp_path, monkeypatch
):
    """End-to-end build_plan -> apply_plan flow proving WEB decisions do not leak to BD,
    superseding creates a new installed row while marking WEB superseded, and same-tier
    redownloads preserve existing decisions."""
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )

    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 1)
    c = lib.create(work, "aired", targets, {"preview": False})
    cid = c["id"]
    cfg = lib._config_for(c)

    # 1. Publish WEB version via real build_plan + apply_plan.
    web_dir = tmp_path / "downloads" / "web_ep1"
    web_dir.mkdir(parents=True)
    web_file = web_dir / "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p].mkv"
    web_file.write_bytes(b"web-video-content-001")
    web_sub = web_dir / "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p].chs.ass"
    web_sub.write_text(
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好\n",
        encoding="utf-8",
    )
    web_assets = [
        {
            "path": str(web_file),
            "relative": web_file.name,
            "size": web_file.stat().st_size,
            "release": "[Group] Hoshi Archive - 01 [WEB-DL 1080p]",
            "transfer_id": "tr_web",
            "tier": "web",
        },
        {
            "path": str(web_sub),
            "relative": web_sub.name,
            "size": web_sub.stat().st_size,
            "release": "[Group] Hoshi Archive - 01 [WEB-DL 1080p]",
            "transfer_id": "tr_web",
            "tier": "web",
        },
    ]
    web_plan = workflow.build_plan(tmp_path, cfg, c, web_assets, c["decisions"])
    web_row = web_plan["rows"][0]
    assert web_row["tier"] == "web"
    assert web_row["version_id"] == ledger.legacy_version_id(cid, "S01E01")
    res_web = publish.apply_plan(tmp_path, cfg, c, web_plan)
    assert res_web["published"] == ["S01E01"]
    assert res_web["issues"] == []

    # Save report & record a WEB-era waiver + explicit uploaded subtitle selection.
    report_web, _ = lib._record(c, {"transfers": []}, web_plan, [])
    assert "versions" not in report_web  # Fix #7: no duplicate report["versions"]
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report_web), cid))
    # Upload a subtitle into the pool so decide("subtitle") can assign it.
    sub_pool_file = tmp_path / "media/subtitles/web_custom.ass"
    sub_pool_file.parent.mkdir(parents=True, exist_ok=True)
    sub_pool_file.write_text(web_sub.read_text(encoding="utf-8"), encoding="utf-8")
    with operations_db(tmp_path) as db:
        db.execute(
            "INSERT OR REPLACE INTO subtitles VALUES(?,?,?)",
            (
                cid,
                "cand_web_1",
                json.dumps(
                    {
                        "id": "cand_web_1",
                        "source": "upload",
                        "label": "Hoshi Archive S01E01.chs.ass",
                        "key": "S01E01",
                        "path": str(sub_pool_file),
                        "language": "zh-Hans",
                        "purpose": "dialogue",
                        "format": "ass",
                        "trusted": False,
                        "end": 3.0,
                    }
                ),
            ),
        )
    lib.decide(cid, "waive", {"key": "S01E01"})
    c = lib.decide(cid, "subtitle", {"key": "S01E01", "candidate_id": "cand_web_1"})
    # Verify explicit untrusted subtitle IS selected for the WEB legacy version.
    web_replan = workflow.build_plan(tmp_path, cfg, c, web_assets, c["decisions"])
    assert web_replan["rows"][0]["subtitle"]["id"] == "cand_web_1"
    assert web_replan["rows"][0]["waived"] is True

    # 2. Higher-tier BD candidate arrives (remove old dest to allow publish.apply_plan in Phase 0).
    old_dest = Path(web_row["destination"])
    old_dest.unlink()
    for side in old_dest.parent.glob("S01E01*"):
        side.unlink()
    bd_dir = tmp_path / "downloads" / "bd_s01"
    bd_dir.mkdir(parents=True)
    bd_file = bd_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_file.write_bytes(b"bdrip-video-content-002-larger")
    bd_assets = [
        {
            "path": str(bd_file),
            "relative": bd_file.name,
            "size": bd_file.stat().st_size,
            "release": "[VCB-Studio] Hoshi Archive [BDRip 1080p]",
            "transfer_id": "tr_bd",
            "tier": "bdrip",
        }
    ]
    bd_plan = workflow.build_plan(tmp_path, cfg, c, bd_assets, c["decisions"])
    bd_row = bd_plan["rows"][0]
    assert bd_row["tier"] == "bdrip"
    assert bd_row["version_id"].startswith("ver:")
    assert bd_row["version_id"] != ledger.legacy_version_id(cid, "S01E01")
    # WEB waiver and WEB subtitle selection MUST NOT leak onto BD candidate!
    assert bd_row["waived"] is False
    assert bd_row["subtitle"] is None

    # Record a BD-scoped waiver during gate (before apply_plan) via lib.decide.
    report_bd, _ = lib._record(c, {"transfers": []}, bd_plan, [])
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report_bd), cid))
    c = lib.decide(cid, "waive", {"key": "S01E01"})

    # Re-plan and apply BD -> old WEB row becomes superseded, new BD row becomes installed!
    bd_plan2 = workflow.build_plan(tmp_path, cfg, c, bd_assets, c["decisions"])
    assert bd_plan2["rows"][0]["version_id"] == bd_row["version_id"]
    assert bd_plan2["rows"][0]["waived"] is True
    res_bd = publish.apply_plan(tmp_path, cfg, c, bd_plan2)
    assert res_bd["published"] == ["S01E01"]
    assert res_bd["issues"] == []

    with operations_db(tmp_path) as db:
        all_vers = {
            r["id"]: dict(r)
            for r in db.execute(
                "SELECT * FROM episode_versions WHERE collection=? AND target='S01E01'",
                (cid,),
            ).fetchall()
        }
    assert len(all_vers) == 2
    assert all_vers[ledger.legacy_version_id(cid, "S01E01")]["state"] == "superseded"
    assert all_vers[ledger.legacy_version_id(cid, "S01E01")]["tier"] == "web"
    assert all_vers[bd_row["version_id"]]["state"] == "installed"
    assert all_vers[bd_row["version_id"]]["tier"] == "bdrip"

    # 3. Same-tier redownload after library file lost preserves BD version_id & BD waiver!
    Path(bd_plan2["rows"][0]["destination"]).unlink()
    bd_redl_dir = tmp_path / "downloads" / "bd_s01_redl"
    bd_redl_dir.mkdir(parents=True)
    bd_redl = bd_redl_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_redl.write_bytes(b"bdrip-video-content-002-larger")
    redl_plan = workflow.build_plan(
        tmp_path,
        cfg,
        c,
        [
            {
                "path": str(bd_redl),
                "relative": bd_redl.name,
                "size": bd_redl.stat().st_size,
                "release": "[VCB-Studio] Hoshi Archive [BDRip 1080p]",
                "transfer_id": "tr_bd_2",
                "tier": "bdrip",
            }
        ],
        c["decisions"],
    )
    assert redl_plan["rows"][0]["version_id"] == bd_row["version_id"]
    assert redl_plan["rows"][0]["waived"] is True


def test_settings_phase0_validation_and_private_retention_option_a(tmp_path):
    base = defaults(tmp_path, "demo")
    assert base["bd_tracking_enabled"] is False
    assert base["bd_tracking_mode"] == "full_auto"
    assert base["auto_download_private"] is False
    assert base["private_seed_ratio"] == 0.0
    assert base["private_seed_hours"] == 0
    assert base["quarantine_hours"] == 72

    ok = validated(
        base,
        {
            "bd_tracking_enabled": True,
            "bd_tracking_mode": "full_auto",
            "bd_disk_budget_gb": 500,
            "quarantine_hours": 168,
            "auto_download_private": True,
            "private_seed_ratio": 1.5,
            "private_seed_hours": 72,
            "plex_path_mappings": [
                {"remote": "/data/tv", "local": str(tmp_path / "TV Shows")}
            ],
        },
    )
    assert ok["bd_tracking_enabled"] is True
    assert ok["private_seed_ratio"] == 1.5

    assert resolve_private_retention({"private_seed_ratio": 0, "private_seed_hours": 0}) == {
        "retention_mode": "retire_on_publish",
        "seed_ratio": 0.0,
        "seed_hours": 0,
    }
    assert resolve_private_retention({"private_seed_ratio": 0, "private_seed_hours": 72}) == {
        "retention_mode": "seed_until",
        "seed_ratio": 0.0,
        "seed_hours": 72,
    }
    assert resolve_private_retention({"private_seed_ratio": 1.5, "private_seed_hours": 0}) == {
        "retention_mode": "seed_until",
        "seed_ratio": 1.5,
        "seed_hours": 0,
    }

    for bad_patch in [
        {"bd_tracking_enabled": "yes"},
        {"bd_tracking_mode": "invalid"},
        {"quarantine_hours": True},
        {"quarantine_hours": 721},
        {"private_seed_ratio": True},
        {"private_seed_ratio": float("nan")},
        {"private_seed_ratio": -0.1},
        {"private_seed_hours": -1},
        {"plex_path_mappings": [{"remote": "/data", "local": "relative/path"}]},
    ]:
        with pytest.raises(HTTPException) as exc:
            validated(base, bad_patch)
        assert exc.value.status_code == 422


def test_submit_validation_and_shared_torrent_category_update(tmp_path):
    lib = Library(tmp_path, "demo")
    c1 = lib.create(_work("900001"), "aired", _targets(1, 1, 1), {"preview": True})
    c2 = lib.create(_work("900002"), "aired", _targets(1, 1, 1), {"preview": True})
    h = "c" * 40
    magnet = f"magnet:?xt=urn:btih:{h}&dn=Show+Complete"
    cfg = lib.config()

    for bad_body in [
        {"magnet": magnet, "seed_ratio": "bad"},
        {"magnet": magnet, "seed_ratio": True},
        {"magnet": magnet, "seed_ratio": float("nan")},
        {"magnet": magnet, "seed_ratio": -1},
        {"magnet": magnet, "seed_ratio": 101},
        {"magnet": magnet, "seed_hours": "bad"},
        {"magnet": magnet, "seed_hours": True},
        {"magnet": magnet, "seed_hours": 1.5},
        {"magnet": magnet, "seed_hours": -1},
        {"magnet": magnet, "seed_hours": 8761},
        {"magnet": magnet, "qb_category": 123},
        {"magnet": magnet, "qb_category": "x" * 65},
    ]:
        with pytest.raises(TransferError) as exc:
            transfer_service.submit(tmp_path, cfg, c1, bad_body)
        assert exc.value.status == 422

    # First collection submits with empty category; second collection reuses same torrent and sets category.
    t1 = transfer_service.submit(tmp_path, cfg, c1, {"magnet": magnet, "qb_category": ""})
    t2 = transfer_service.submit(
        tmp_path, cfg, c2, {"magnet": magnet, "qb_category": "hoshi-bd"}
    )
    assert t1["id"] == t2["id"]
    with transfer_db(tmp_path, "demo") as conn:
        cat = conn.execute(
            "SELECT qb_category FROM transfers WHERE id=?", (t1["id"],)
        ).fetchone()[0]
        assert cat == "hoshi-bd"

    # Existing non-empty category is preserved if another link passes a different one.
    c3 = lib.create(_work("900003"), "aired", _targets(1, 1, 1), {"preview": True})
    transfer_service.submit(
        tmp_path, cfg, c3, {"magnet": magnet, "qb_category": "hoshi-other"}
    )
    with transfer_db(tmp_path, "demo") as conn:
        cat2 = conn.execute(
            "SELECT qb_category FROM transfers WHERE id=?", (t1["id"],)
        ).fetchone()[0]
        assert cat2 == "hoshi-bd"


def test_qbittorrent_share_limits_deferred_to_retirement_and_handles_errors(
    tmp_path, monkeypatch
):
    class StubHttp:
        def __init__(self):
            self.calls = []

        def send(self, url, data, headers):
            self.calls.append((url, data, headers))
            return b"Ok."

    qb = QBittorrent({"qb_url": "http://127.0.0.1:8080", "qb_api_key": "qbt_" + "a" * 28})
    qb.http = StubHttp()
    payload = Payload(
        hashes=("a" * 40,),
        private=False,
        name="Test Ep 01",
        magnet="magnet:?xt=urn:btih:" + "a" * 40,
        category="hoshi-rss",
    )
    qb.add(payload, "animebd-1")
    url, body, _ = qb.http.calls[-1]
    assert url.endswith("/torrents/add")
    assert b'name="category"\r\n\r\nhoshi-rss' in body

    qb.set_share_limits("a" * 40, ratio_limit=1.5, seeding_time_limit=4320)
    url, body, _ = qb.http.calls[-1]
    assert url.endswith("/torrents/setShareLimits")
    parsed = parse_qs(body.decode())
    assert parsed["hashes"] == ["a" * 40]
    assert parsed["ratioLimit"] == ["1.5000"]
    assert parsed["seedingTimeLimit"] == ["4320"]

    # 1. During _poll_one (before publish), seed_until MUST NOT stop AND MUST NOT set share limits yet!
    class PollFakeQB:
        def __init__(self):
            self.controls = []
            self.limits = []

        def control(self, cmd, ident):
            self.controls.append((cmd, ident))

        def set_share_limits(self, ident, *, ratio_limit=-1.0, seeding_time_limit=-1):
            self.limits.append((ident, ratio_limit, seeding_time_limit))

        def files(self, ident):
            return []

    cfg = {"mode": "live", "qb_url": "http://127.0.0.1:8080", "stop_completed": True}
    cli_key = transfer_service.client_key(cfg)
    h = "b" * 40
    remote = {
        "hash": h,
        "tags": "animebd-t1",
        "state": "uploading",
        "progress": 1.0,
        "size": 100,
        "amount_left": 0,
        "ratio": 0.1,
        "seeding_time": 60,
        "ratio_limit": -2,
        "seeding_time_limit": -2,
    }
    base_row = {
        "id": "t1",
        "title": "Show",
        "source": "u2",
        "scope": "u2:abc",
        "client": cli_key,
        "hashes": dumps([h]),
        "tag": "animebd-t1",
        "status": "downloading",
        "message": "",
        "progress": 0.5,
        "raw": b"",
        "magnet": "",
        "recipe": "",
        "remote_hash": h,
        "qb_category": "hoshi-bd",
    }

    fqb1 = PollFakeQB()
    transfer_service._poll_one(
        tmp_path, cfg, {**base_row, "retention_mode": "retire_on_publish"}, fqb1, [remote], {}
    )
    assert fqb1.controls == [("stop", h)]
    assert fqb1.limits == []

    fqb2 = PollFakeQB()
    transfer_service._poll_one(
        tmp_path, cfg, {**base_row, "retention_mode": "keep_seeding"}, fqb2, [remote], {}
    )
    assert fqb2.controls == []
    assert fqb2.limits == []

    fqb3 = PollFakeQB()
    transfer_service._poll_one(
        tmp_path,
        cfg,
        {**base_row, "retention_mode": "seed_until", "seed_ratio": 0.0, "seed_hours": 72},
        fqb3,
        [remote],
        {},
    )
    assert fqb3.controls == []
    assert fqb3.limits == []  # Deferred until after publish proof in retirement.process!

    # 2. In retirement.process(), share limits ARE pushed strictly AFTER source-proof & output check,
    #    and TransferError from set_share_limits is caught gracefully without failing the cycle.
    lib = Library(tmp_path, "live")
    c = lib.create(_work(), "aired", _targets(1, 1, 1), {"preview": False})
    cid = c["id"]
    dl_file = tmp_path / "downloads" / "e01.mkv"
    dl_file.parent.mkdir(parents=True, exist_ok=True)
    dl_file.write_bytes(b"video-bytes")
    lib_file = tmp_path / "TV Shows" / "S01E01.mkv"
    lib_file.parent.mkdir(parents=True, exist_ok=True)
    lib_file.write_bytes(b"video-bytes")

    with transfer_db(tmp_path, "live") as conn:
        conn.execute(
            """INSERT INTO transfers(
                   id, title, source, scope, client, hashes, tag, status, message,
                   progress, raw, magnet, recipe, remote_hash, tier, retention_mode,
                   seed_ratio, seed_hours, qb_category
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "t_seed",
                "Show BD",
                "u2",
                "u2:xyz",
                cli_key,
                dumps([h]),
                "animebd-t_seed",
                "ready",
                "ok",
                1.0,
                b"",
                "",
                "",
                h,
                "bdrip",
                "seed_until",
                0.0,
                72,
                "hoshi-bd",
            ),
        )
        conn.execute(
            "INSERT INTO links(collection, transfer_id, role, target_keys) VALUES(?,?,?,?)",
            (cid, "t_seed", "pack", '["S01E01"]'),
        )

    proof_data = {
        "outputs": {str(lib_file): stamp(lib_file)},
        "covered": {str(dl_file): stamp(dl_file)},
        "destinations": {str(dl_file): [str(lib_file)]},
        "library": c["library_root"],
        "extras": [],
        "keys": ["S01E01"],
    }
    monkeypatch.setattr(retirement, "_proof", lambda *a, **kw: proof_data)

    remote_seed = {**remote, "tags": "animebd-t_seed"}
    pushed = []

    class RetireQB:
        fail_limits = False

        def __init__(self, _cfg):
            pass

        def torrents(self):
            return [remote_seed]

        def set_share_limits(self, ident, *, ratio_limit=-1.0, seeding_time_limit=-1):
            pushed.append((ident, ratio_limit, seeding_time_limit))
            if self.fail_limits:
                raise TransferError("UPSTREAM_HTTP", "qB error", 502)

        def control(self, *args):
            raise AssertionError("must not delete while seeding")

    monkeypatch.setattr(retirement, "QBittorrent", RetireQB)
    report = {"complete": True, "rows": [], "transfers": [], "issues": []}
    plan = {"rows": [], "files": [], "extras": []}

    out = retirement.process(lib, cfg, c, [], plan, report)
    assert out["status"] == "seeding"
    assert pushed == [(h, -1.0, 72 * 60)]
    # Verify source-proof receipt was written BEFORE share limits were pushed.
    assert retirement._stored(tmp_path, cid, "source-proof:t_seed") is not None

    # TransferError from set_share_limits must be caught gracefully (still returns seeding).
    RetireQB.fail_limits = True
    out2 = retirement.process(lib, cfg, c, [], plan, report)
    assert out2["status"] == "seeding"
    assert len(pushed) == 2


def test_retirement_tracking_granularity_and_seeding_guards():
    report = {
        "complete": False,
        "rows": [
            {"key": "S01E01", "published": True, "covering_transfers": ["t1"]},
            {"key": "S01E02", "published": False, "covering_transfers": []},
        ],
        "issues": [],
    }
    row = {"id": "t1", "link_target_keys": '["S01E01"]'}
    assert retirement._transfer_ready({"kind": "archive"}, row, report) is False
    assert retirement._transfer_ready({"kind": "tracking"}, row, report) is True

    assert retirement._seeding_satisfied({"retention_mode": "retire_on_publish"}, {}) is True
    assert retirement._seeding_satisfied({"retention_mode": "keep_seeding"}, {"ratio": 99}) is False
    assert (
        retirement._seeding_satisfied(
            {"retention_mode": "seed_until", "seed_ratio": 1.5, "seed_hours": 0},
            {"ratio": 1.2, "seeding_time": 999999},
        )
        is False
    )
    assert (
        retirement._seeding_satisfied(
            {"retention_mode": "seed_until", "seed_ratio": 1.5, "seed_hours": 0},
            {"ratio": 1.5, "seeding_time": 10},
        )
        is True
    )
    assert (
        retirement._seeding_satisfied(
            {"retention_mode": "seed_until", "seed_ratio": 0.0, "seed_hours": 24},
            {"ratio": 0.0, "seeding_time": 24 * 3600},
        )
        is True
    )
    assert (
        retirement._seeding_satisfied(
            {"retention_mode": "seed_until", "seed_ratio": 0.0, "seed_hours": 0},
            {"ratio": 0.0, "seeding_time": 0},
        )
        is True
    )


def test_needs_search_skips_web_tier_only_for_tracking_and_manual_clock(
    tmp_path, monkeypatch
):
    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 1)
    archive_col = lib.create(work, "aired", targets, {"preview": True}, kind="archive")
    tracking_col = lib.create(
        _work("900099"), "aired", targets, {"preview": True}, kind="tracking"
    )

    searched = []

    def fake_search_online(_folder, _cfg, col, _assets, _decisions):
        searched.append(col["id"])
        return {"issues": []}

    def make_compute(tier_by_cid):
        def _compute(col):
            tier = tier_by_cid[col["id"]]
            plan = {
                "collection_id": col["id"],
                "rows": [
                    {
                        "key": "S01E01",
                        "title": "Ep 1",
                        "version_id": ledger.legacy_version_id(col["id"], "S01E01"),
                        "tier": tier,
                        "downloaded": True,
                        "subtitle_satisfied": False,
                        "subtitle_published": False,
                        "waived": False,
                        "published": False,
                        "status": "ready",
                        "source": str(tmp_path / "downloads/e01.mkv"),
                        "destination": str(tmp_path / "TV Shows/e01.mkv"),
                        "subtitle": None,
                        "issues": [],
                        "candidates": [],
                        "covering_transfers": [],
                    }
                ],
                "extras": [],
                "files": [],
                "issues": [],
                "progress": {
                    "total": 1,
                    "downloaded": 1,
                    "subtitled": 0,
                    "published": 0,
                    "waived": 0,
                },
                "plan_version": "pv1",
            }
            return lib._config_for(col), {"assets": [], "transfers": [], "issues": []}, plan, []

        return _compute

    from backend import media as media_pkg

    monkeypatch.setattr(media_pkg, "search_online", fake_search_online)
    monkeypatch.setattr(
        lib,
        "compute",
        make_compute({archive_col["id"]: "web", tracking_col["id"]: "web"}),
    )

    # Process both collections: archive+web MUST search; tracking+web MUST skip!
    assert lib._work_once() is True
    assert lib._work_once() is True
    assert searched == [archive_col["id"]]

    # Advance ManualClock past next_run and switch tracking collection to bdrip -> MUST search!
    assert lib._claim("tok-early") is None
    clock.advance(400)
    monkeypatch.setattr(
        lib,
        "compute",
        make_compute({archive_col["id"]: "web", tracking_col["id"]: "bdrip"}),
    )
    assert lib._work_once() is True
    assert lib._work_once() is True
    assert searched == [archive_col["id"], archive_col["id"], tracking_col["id"]]


def test_tracking_web_assumes_embedded_subtitles_while_bd_and_archive_still_require_subs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )
    lib = Library(tmp_path, "demo")
    targets = _targets(1, 1, 1)
    tracking_col = lib.create(
        _work("900010"), "aired", targets, {"preview": False}, kind="tracking"
    )
    archive_col = lib.create(
        _work("900011"), "aired", targets, {"preview": False}, kind="archive"
    )

    dl_dir = tmp_path / "downloads" / "fansub_ep1"
    dl_dir.mkdir(parents=True)
    web_file = dl_dir / "[ANi] Hoshi Archive - 01 [1080P][Baha][WEB-DL].mp4"
    web_file.write_bytes(b"hardsubbed-web-mp4")
    web_asset = [
        {
            "path": str(web_file),
            "relative": web_file.name,
            "size": web_file.stat().st_size,
            "release": web_file.stem,
            "transfer_id": "tr_web_1",
            "tier": "web",
        }
    ]

    # 1. Tracking + WEB: fansub hardsubbed video with NO sidecar/softsub is auto-satisfied.
    cfg_t = lib._config_for(tracking_col)
    plan_t = workflow.build_plan(tmp_path, cfg_t, tracking_col, web_asset, {})
    row_t = plan_t["rows"][0]
    assert row_t["subtitle_satisfied"] is True
    assert row_t["subtitle_assumed"] == "hardsub_zh_hans"
    assert [f["kind"] for f in plan_t["files"]] == ["video"]
    res_t = publish.apply_plan(tmp_path, cfg_t, tracking_col, plan_t)
    assert res_t["published"] == ["S01E01"]

    # After publish, subtitle_published is True and subtitles_pending is empty.
    plan_t_after = workflow.build_plan(tmp_path, cfg_t, tracking_col, web_asset, {})
    assert plan_t_after["rows"][0]["subtitle_published"] is True
    report_t, _ = lib._record(tracking_col, {"transfers": []}, plan_t_after, [])
    assert report_t["subtitles_pending"] == []

    # 2. Same tracking collection upgrading to BD raw STILL requires BD subtitles!
    Path(row_t["destination"]).unlink()
    bd_file = dl_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_file.write_bytes(b"raw-bdrip-mkv")
    plan_bd = workflow.build_plan(
        tmp_path,
        cfg_t,
        tracking_col,
        [
            {
                "path": str(bd_file),
                "relative": bd_file.name,
                "size": bd_file.stat().st_size,
                "release": bd_file.stem,
                "transfer_id": "tr_bd_1",
                "tier": "bdrip",
            }
        ],
        {},
    )
    assert plan_bd["rows"][0]["tier"] == "bdrip"
    assert plan_bd["rows"][0]["subtitle_satisfied"] is False
    assert "subtitle_assumed" not in plan_bd["rows"][0]

    # 3. Normal archive collection + WEB without subtitles STILL requires subtitles (no regression).
    cfg_a = lib._config_for(archive_col)
    plan_a = workflow.build_plan(tmp_path, cfg_a, archive_col, web_asset, {})
    assert plan_a["rows"][0]["subtitle_satisfied"] is False
    assert "subtitle_assumed" not in plan_a["rows"][0]

