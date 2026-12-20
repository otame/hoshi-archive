"""Tests for BD upgrade removal (0008 + legacy config) and BD/WEB source tier distinction."""

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from backend import plex
from backend.app import create_app
from backend.catalog.plex_matches import annotate
from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.transfers import service as transfer_service
from backend.transfers.torrents import TransferError
from tests.plex_fixtures import settled
from tests.test_plex import plex_server

pytestmark = pytest.mark.integration


def _work(source_id="900001", kind="tv", title="星轨档案", year="2023"):
    return {
        "provider": "tmdb",
        "kind": kind,
        "source_id": source_id,
        "title": title,
        "original_title": title,
        "year": year,
    }


def _targets(season=1, count=2):
    return [
        {
            "key": f"S{season:02d}E{n:02d}",
            "season": season,
            "episode": n,
            "title": f"Ep {n}",
        }
        for n in range(1, count + 1)
    ]


# ---------------------------------------------------------------------------
# Task 1: Migration 0008, retired settings compatibility, and role cleanup
# ---------------------------------------------------------------------------


def test_alembic_0008_drops_release_watches_and_normalizes_legacy_lifecycles(tmp_path):
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations")
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_0007.sqlite3'}")
    tv_root = str((tmp_path / "TV Shows").resolve())

    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0007")

        for cid, kind, lifecycle, report, upg in (
            ("c_watch", "tracking", "watching_bd", '{"complete":false}', '{"watch_bd":true}'),
            ("c_acq", "tracking", "acquiring", '{"complete":false}', "{bad"),
            ("c_gated", "tracking", "gated", '{"complete":true}', "{}"),
            ("c_upg_track", "tracking", "upgrading", '{"complete":true}', "{}"),
            ("c_track_active", "tracking", "watching_bd", '{"complete":false}', "{}"),
            ("c_upg_arch_done", "archive", "upgrading", '{"complete":true}', '{"watch_bd":true}'),
            ("c_watch_arch_inc", "archive", "watching_bd", '{"complete":false}', "{}"),
            ("c_bad_json", "archive", "gated", "{not-json", "{bad-upg"),
            ("c_arr_json", "archive", "upgrading", "[]", "{}"),
            ("c_keep_track", "tracking", "tracking", '{"complete":false}', "{}"),
        ):
            conn.exec_driver_sql(
                """INSERT INTO collections(
                       id, identity, work, ordering, targets, policy, library_root,
                       created, updated, report, state, kind, lifecycle, upgrade
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    "id_" + cid,
                    json.dumps(_work(cid)),
                    "aired",
                    json.dumps(_targets(1, 2)),
                    "{}",
                    tv_root,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    report,
                    "active",
                    kind,
                    lifecycle,
                    upg,
                ),
            )
        conn.exec_driver_sql(
            """INSERT INTO subscriptions(
                   id, collection_id, enabled, status, feeds, rules, created, updated
               ) VALUES('s_active', 'c_track_active', 1, 'active', '[]', '{}',
                        '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )
        conn.exec_driver_sql(
            """INSERT INTO release_watches(collection_id, enabled, state, updated)
               VALUES('c_watch', 1, 'candidate_ready', '2026-01-02T00:00:00+00:00')"""
        )

        # Upgrade to head (0008)
        command.upgrade(cfg, "head")

    with engine.connect() as conn:
        tables = {
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        indices = {
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        col_names = {
            r[1] for r in conn.exec_driver_sql("PRAGMA table_info(collections)").fetchall()
        }
        assert "release_watches" not in tables
        assert "ix_release_watches_due" not in indices
        assert "upgrade" not in col_names
        assert {"subscriptions", "feed_items"} <= tables

        rows_after = {
            r["id"]: dict(r)
            for r in conn.exec_driver_sql("SELECT id, lifecycle, report FROM collections").mappings().all()
        }
        assert {cid: r["lifecycle"] for cid, r in rows_after.items()} == {
            "c_watch": "aired",
            "c_acq": "aired",
            "c_gated": "aired",
            "c_upg_track": "aired",
            "c_track_active": "tracking",
            "c_upg_arch_done": "archived",
            "c_watch_arch_inc": "collecting",
            "c_bad_json": "collecting",
            "c_arr_json": "collecting",
            "c_keep_track": "tracking",
        }
        assert rows_after["c_bad_json"]["report"] == "{}"
        assert rows_after["c_arr_json"]["report"] == "{}"

    # Downgrade to 0007 restores schema (release_watches columns/defaults/FK/index + collections.upgrade)
    # while leaving collections & subscriptions data completely intact.
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0007")

    with engine.connect() as conn:
        rw_info = {
            r[1]: {"type": r[2], "notnull": r[3], "dflt": r[4], "pk": r[5]}
            for r in conn.exec_driver_sql("PRAGMA table_info(release_watches)").fetchall()
        }
        assert set(rw_info.keys()) == {
            "collection_id",
            "enabled",
            "state",
            "anchor_date",
            "next_check_at",
            "last_checked_at",
            "attempts",
            "candidates",
            "rejected_hashes",
            "chosen_transfer_id",
            "policy_snapshot",
            "last_error",
            "updated",
        }
        assert rw_info["collection_id"]["pk"] == 1
        assert rw_info["enabled"]["dflt"] == "1"
        assert rw_info["state"]["dflt"] == "'idle'"
        assert rw_info["candidates"]["dflt"] == "'[]'"
        fks = conn.exec_driver_sql("PRAGMA foreign_key_list(release_watches)").fetchall()
        assert any(fk[2] == "collections" and fk[3] == "collection_id" and fk[4] == "id" for fk in fks)
        indices = {
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "ix_release_watches_due" in indices
        col_info = {
            r[1]: {"type": r[2], "notnull": r[3], "dflt": r[4]}
            for r in conn.exec_driver_sql("PRAGMA table_info(collections)").fetchall()
        }
        assert "upgrade" in col_info
        assert col_info["upgrade"]["dflt"] == "'{}'"
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM collections").scalar() == 10
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM subscriptions").scalar() == 1

    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
    engine.dispose()


def test_legacy_bd_upgrade_settings_silently_ignored_and_stripped_on_save(tmp_path):
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        library = client.app.state.library
        legacy_payload = {
            "release_group": "VCB-Studio",
            "mikan_base_url": "https://mikanime.tv",
            "rss_v2_enabled": True,
            "bd_tracking_enabled": True,
            "bd_tracking_mode": "full_auto",
            "bd_disk_budget_gb": 500,
            "quarantine_hours": 72,
            "auto_download_private": True,
            "private_seed_ratio": 1.5,
            "private_seed_hours": 48,
            "plex_path_mappings": [{"remote": "/tv", "local": str(tmp_path / "TV Shows")}],
        }
        with library.store.tx() as run:
            run(
                "INSERT OR REPLACE INTO settings(id, value) VALUES(1,?)",
                (json.dumps(legacy_payload),),
            )

        cfg = library.config()
        assert cfg["release_group"] == "VCB-Studio"
        assert cfg["mikan_base_url"] == "https://mikanime.tv"
        assert cfg["rss_v2_enabled"] is True
        for retired in (
            "bd_tracking_enabled",
            "bd_tracking_mode",
            "bd_disk_budget_gb",
            "quarantine_hours",
            "auto_download_private",
            "private_seed_ratio",
            "private_seed_hours",
            "plex_path_mappings",
        ):
            assert retired not in cfg

        res = client.get("/api/settings")
        assert res.status_code == 200
        body = res.json()
        assert body["mikan_base_url"] == "https://mikanime.tv"
        assert "bd_tracking_enabled" not in body
        assert "plex_path_mappings" not in body

        # Saving an unrelated setting must succeed and scrub retired keys from SQLite.
        save = client.put("/api/settings", json={"rss_default_category": "anime-rss"})
        assert save.status_code == 200, save.text
        stored = json.loads(
            library.store.one("SELECT value FROM settings WHERE id=1")["value"]
        )
        assert stored["rss_default_category"] == "anime-rss"
        assert "bd_tracking_enabled" not in stored
        assert "quarantine_hours" not in stored
        assert "plex_path_mappings" not in stored

        # Submitting a retired key via API returns 422.
        assert client.put("/api/settings", json={"bd_tracking_enabled": True}).status_code == 422


def test_transfer_submit_rejects_upgrade_role(tmp_path):
    lib = Library(tmp_path, "demo")
    c = lib.create(_work("900001"), "aired", _targets(1, 1), {"preview": True})
    magnet = f"magnet:?xt=urn:btih:{'a' * 40}&dn=Show+Complete"
    with pytest.raises(TransferError) as exc:
        transfer_service.submit(tmp_path, lib.config(), c, {"magnet": magnet, "role": "upgrade"})
    assert exc.value.status == 422


def test_tracking_dashboard_summary_and_completion_log_clean(tmp_path):
    from backend.tracking import service as tracking_service

    clock = ManualClock(1_798_000_000.0)
    app = create_app(tmp_path, "demo", start_worker=False, clock=clock)
    client = TestClient(app)
    lib: Library = app.state.library

    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "subject_id": "3103",
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    )
    assert res.status_code == 200, res.text
    cid = res.json()["collection"]["id"]
    with operations_db(lib.folder) as db:
        for n in range(1, 7):
            key = f"S01E{n:02d}"
            ledger.record_installed_version(
                db,
                cid,
                key,
                source=f"/dl/{key}.mp4",
                dest=f"/tv/{key}.mp4",
                tier="web",
                now=clock.now() - 8 * 86400,
            )
    sub = tracking_service.get_subscription(lib, cid, include_items=False)
    comp = tracking_service.evaluate_completion(lib, sub, lib.collection(cid))
    assert comp["completed"] is True
    assert "蓝光" not in comp["reason"]

    dash = client.get("/api/tracking/dashboard").json()
    assert "bd_radar" not in dash
    summary = dash["tracking_summary"]
    assert summary["aired_count"] == 1
    assert summary["aired_items"][0]["collection_id"] == cid
    assert summary["aired_items"][0]["lifecycle"] == "aired"
    badges = client.get("/api/tracking/badges").json()
    assert badges == {"tracking_decisions": 0, "collections_issues": 0}


# ---------------------------------------------------------------------------
# Task 2: Source tier classification (app ledger + Plex) and discovery filters
# ---------------------------------------------------------------------------


def test_source_tier_helpers_and_path_isolation():
    assert ledger.summarize_tier([]) is None
    assert ledger.summarize_tier(["bdrip", "remux"]) == "bd"
    assert ledger.summarize_tier(["web", "tv"]) == "web"
    assert ledger.summarize_tier(["bdrip", "web"]) == "mixed"
    assert ledger.summarize_tier(["unknown"]) == "unknown"
    assert ledger.summarize_tier(["bdrip", "unknown"]) == "bd"

    # Metadata alias normalization (P1-5)
    for raw, expected in (
        ("WEB-DL", "web"),
        ("WEBRip", "web"),
        ("TVRip", "web"),
        ("HDTV", "web"),
        ("BluRay", "bd"),
        ("Blu-Ray", "bd"),
        ("BDRip", "bd"),
        ("Remux", "bd"),
        ("BD-Remux", "bd"),
        ("disc", "unknown"),
        ("unknown", "unknown"),
    ):
        assert ledger.normalize_source_tier(raw) == expected, raw

    # Table-driven path & title classification without cross-segment BD + resolution leaks (P1-5)
    for sample, expected in (
        ("D:/anime bd/Show/01 [1080p].mkv", "unknown"),
        ("D:/anime bd/Show/Season 01/01 [1080p].mkv", "unknown"),
        ("D:/anime bd/Season 01/01 [1080p].mkv", "unknown"),
        ("Show.BluRay.mkv", "bd"),
        ("Show.Blu-Ray.mkv", "bd"),
        ("Show.Remux.1080p.mkv", "bd"),
        ("Show.Remux.mkv", "bd"),
        ("Show [BDRip].mkv", "bd"),
        ("Show.WEB-DL.mkv", "web"),
        ("Show.WEBRip.mkv", "web"),
        ("Show.TVRip.mkv", "web"),
        ("[BD-Sub] Show - 01 [WEB-DL 1080p].mkv", "web"),
        ("[BD-Sub] Show - 01 [1080p].mkv", "unknown"),
        ("[BluRay-Fans] Show - 01 [WEBRip 1080p].mkv", "web"),
        ("/downloads/[VCB-Studio] Frieren [BDRip 1080p HEVC]/Frieren - 01.mkv", "bd"),
        ("/downloads/[VCB-Studio] Frieren [BDRip 1080p]/Season 01/01.mkv", "bd"),
        ("/media/TV Shows/Frieren (2023)/Season 01/Frieren - S01E01 [WEB-DL 1080p].mp4", "web"),
        ("/media/Movies/Film (2024)/Film (2024) [Blu-ray Remux 1080p].mkv", "bd"),
        ("/volume1/anime bd/TV Shows/Frieren (2023)/Season 01/Frieren - S01E01 [1080p].mkv", "unknown"),
        ("C:\\tmp\\test_bd_1080p0\\downloads\\Plain Show - 01 [1080p].mkv", "unknown"),
        ("/downloads/Show/BDMV/STREAM/00001.m2ts", "unknown"),
        ("Show [BDISO].iso", "unknown"),
    ):
        assert ledger.classify_source_text(sample) == expected, sample

    # BDMV/ISO preserves disc semantics in classify_release_source
    assert ledger.classify_release_source("Show [BDMV]") == "disc"
    assert ledger.classify_release_source("Show.BD-ISO.iso") == "disc"
    assert ledger.classify_release_source("[Group] Show - 01 [原盘]") == "disc"
    # Stripping known media/download root avoids root-folder false positives
    assert (
        ledger.classify_source_text(
            "D:/My BDRip Archive/Show/01.mkv", roots=("D:/My BDRip Archive",)
        )
        == "unknown"
    )
    assert (
        ledger.classify_source_text(
            "D:/My BDRip Archive/Show [BDRip]/01.mkv", roots=("D:/My BDRip Archive",)
        )
        == "bd"
    )


def test_collection_source_tiers_batch_resolution_priorities(tmp_path):
    lib = Library(tmp_path, "demo")
    c_bd = lib.create(_work("900001"), "aired", _targets(1, 2), {})
    c_web = lib.create(_work("900002"), "aired", _targets(1, 2), {})
    c_mix = lib.create(_work("900003"), "aired", _targets(1, 2), {})
    c_path_bd = lib.create(_work("900004"), "aired", _targets(1, 1), {})
    c_track_unk = lib.create(
        _work("900005"), "aired", _targets(1, 1), {}, kind="tracking", lifecycle="tracking"
    )
    c_arch_tr = lib.create(_work("900006"), "aired", _targets(1, 1), {})
    c_unk = lib.create(_work("900007"), "aired", _targets(1, 1), {})
    c_unpub = lib.create(_work("900008"), "aired", _targets(1, 1), {})

    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, c_bd["id"], "S01E01", source="/dl/ep1.mkv", dest="/tv/e1.mkv", tier="bdrip"
        )
        ledger.record_installed_version(
            db, c_bd["id"], "S01E02", source="/dl/ep2.mkv", dest="/tv/e2.mkv", tier="remux"
        )
        ledger.record_installed_version(
            db, c_web["id"], "S01E01", source="/dl/w1.mp4", dest="/tv/w1.mp4", tier="web"
        )
        ledger.record_installed_version(
            db, c_mix["id"], "S01E01", source="/dl/m1.mkv", dest="/tv/m1.mkv", tier="bdrip"
        )
        ledger.record_installed_version(
            db, c_mix["id"], "S01E02", source="/dl/m2.mp4", dest="/tv/m2.mp4", tier="web"
        )
        # tier='unknown' falls back to classify(source)
        ledger.record_installed_version(
            db,
            c_path_bd["id"],
            "S01E01",
            source="/dl/[VCB-Studio] Show [BDRip 1080p]/Show - 01.mkv",
            dest="/tv/Show - S01E01.mkv",
            tier="unknown",
        )
        # tracking with unknown tier & source falls back to 'web'
        ledger.record_installed_version(
            db,
            c_track_unk["id"],
            "S01E01",
            source="/dl/SubGroup - 01.mp4",
            dest="/tv/Track - S01E01.mp4",
            tier="unknown",
        )
        # archive with unknown tier & source falls back to report transfer title
        ledger.record_installed_version(
            db,
            c_arch_tr["id"],
            "S01E01",
            source="/dl/01.mkv",
            dest="/tv/Arch - S01E01.mkv",
            tier="unknown",
            transfer_id="t_bd",
        )
        # archive with no source evidence -> 'unknown'
        ledger.record_installed_version(
            db,
            c_unk["id"],
            "S01E01",
            source="/dl/plain_01.mkv",
            dest="/tv/Plain - S01E01.mkv",
            tier="unknown",
        )

    c_arch_tr["report"] = {
        "transfers": [{"id": "t_bd", "title": "[VCB-Studio] Show [BDRip 1080p]"}],
        "rows": [{"key": "S01E01", "published": True, "covering_transfers": ["t_bd"]}],
    }

    tiers = ledger.collection_source_tiers(
        tmp_path,
        [c_bd, c_web, c_mix, c_path_bd, c_track_unk, c_arch_tr, c_unk, c_unpub],
    )
    assert tiers == {
        c_bd["id"]: "bd",
        c_web["id"]: "web",
        c_mix["id"]: "mixed",
        c_path_bd["id"]: "bd",
        c_track_unk["id"]: "web",
        c_arch_tr["id"]: "bd",
        c_unk["id"]: "unknown",
        c_unpub["id"]: None,
    }


def test_plex_file_path_source_tier_and_legacy_cache_compatibility(tmp_path, monkeypatch):
    def ep_with_file(n, season, path):
        return {
            "ratingKey": f"{season}{n}",
            "grandparentRatingKey": "1",
            "parentIndex": season,
            "index": n,
            "Media": [{"Part": [{"exists": 1, "file": path}]}],
        }

    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        # In fixtures: 3303 maps S01E01-E06 (ep 1 BD -> bd),
        # 3304 maps S01E07-E12 (ep 8 WEB -> web), 3301 maps whole S01 (ep 1 BD + ep 8 WEB -> mixed).
        state["episodes"] = [
            ep_with_file(1, 1, "/media/TV/Hoshi/[VCB-Studio] Hoshi [BDRip 1080p]/Hoshi - S01E01.mkv"),
            ep_with_file(8, 1, "/media/TV/Hoshi/Season 01/Hoshi - S01E08 [WEB-DL 1080p].mp4"),
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        cards = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        assert cards[3303]["plex_downloaded"] is True
        assert cards[3303]["plex_source_tier"] == "bd"
        assert cards[3303]["library_source"] == "bd"
        assert cards[3303]["in_library"] is True

        assert cards[3304]["plex_downloaded"] is True
        assert cards[3304]["plex_source_tier"] == "web"
        assert cards[3304]["library_source"] == "web"

        assert cards[3301]["plex_downloaded"] is True
        assert cards[3301]["plex_source_tier"] == "mixed"
        assert cards[3301]["library_source"] == "mixed"

        # Filtering by source_tier includes mixed in both bd and web!
        bd_ids = {
            c["subject_id"]
            for c in client.get("/api/discovery?year=2023&source_tier=bd").json()["items"]
        }
        web_ids = {
            c["subject_id"]
            for c in client.get("/api/discovery?year=2023&source_tier=web").json()["items"]
        }
        none_ids = {
            c["subject_id"]
            for c in client.get("/api/discovery?year=2023&source_tier=none").json()["items"]
        }
        assert bd_ids == {3301, 3303}
        assert web_ids == {3301, 3304}
        assert none_ids == set()

        # Legacy Plex movie without file path -> unknown
        movies = client.get("/api/discovery?year=2025&types=Movie&source_tier=unknown").json()["items"]
        assert [m["subject_id"] for m in movies] == [3202]
        assert movies[0]["plex_source_tier"] == "unknown"
        assert movies[0]["library_source"] == "unknown"

    # Direct annotate compatibility when cached plex.sqlite3 lacks source_tier / season_tiers.
    legacy_work = {
        "ids": ["tmdb:900001"],
        "kind": "tv",
        "titles": ["星轨档案"],
        "year": "2023",
        "seasons": {"1": [7]},
    }
    monkeypatch.setattr(plex, "snapshot", lambda *a, **kw: ({"state": "ready"}, [legacy_work]))
    _, marked = annotate(
        tmp_path,
        {"mode": "demo"},
        [{"subject_id": 3301, "title": "星轨档案", "original_title": "", "date": "2023-04-01", "type": "TV"}],
    )
    assert marked[0]["plex_downloaded"] is True
    assert marked[0]["plex_source_tier"] == "unknown"


def test_discovery_and_airing_source_tier_filter_without_plex_and_cursor_signature(tmp_path):
    """Local collections drive source_tier filters even with Plex completely unconfigured,
    app ledger overrides Plex 'unknown', and cursor signatures guard source_tier changes."""
    clock = ManualClock(1_791_000_000.0)
    app = create_app(tmp_path, "demo", start_worker=False, clock=clock)
    client = TestClient(app)
    lib: Library = app.state.library
    data_dir = lib.folder

    # Create 4 local collections for 2026 Autumn JP TV subjects (3101, 3102, 3103, 3104):
    # 3101 -> BD, 3102 -> WEB, 3103 -> mixed, 3104 -> unknown; leave other subjects un-published.
    def seed_collection(subject_id, source_id, title, kind, lifecycle, ep_tiers):
        c = lib.create(
            _work(source_id, "tv", title, "2026"),
            "aired",
            _targets(1, len(ep_tiers)),
            {},
            link_source=str(subject_id),
            kind=kind,
            lifecycle=lifecycle,
        )
        rows = []
        with operations_db(data_dir) as db:
            for idx, tier in enumerate(ep_tiers, 1):
                key = f"S01E{idx:02d}"
                ledger.record_installed_version(
                    db, c["id"], key, source=f"/dl/{source_id}_{key}.mkv", dest=f"/tv/{source_id}_{key}.mkv", tier=tier
                )
                rows.append({"key": key, "published": True, "tier": tier})
        report = {
            "progress": {"total": len(ep_tiers), "downloaded": len(ep_tiers), "subtitled": len(ep_tiers), "published": len(ep_tiers), "waived": 0},
            "rows": rows,
            "complete": lifecycle == "archived",
        }
        with lib.store.tx() as run:
            run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"]))
        return c["id"]

    cid_bd = seed_collection(3101, "900020", "白银航路", "archive", "archived", ["bdrip", "bdrip"])
    cid_web = seed_collection(3102, "900021", "风见町日记", "tracking", "tracking", ["web", "web"])
    cid_mix = seed_collection(3103, "900022", "潮汐电台", "archive", "collecting", ["bdrip", "web"])
    cid_unk = seed_collection(3104, "900023", "星尘列车", "archive", "archived", ["unknown"])

    # /api/collections and /api/collections/{cid} expose accurate source_tier
    cols = {c["id"]: c for c in client.get("/api/collections").json()["items"]}
    assert cols[cid_bd]["source_tier"] == "bd"
    assert cols[cid_web]["source_tier"] == "web"
    assert cols[cid_mix]["source_tier"] == "mixed"
    assert cols[cid_unk]["source_tier"] == "unknown"
    assert client.get(f"/api/collections/{cid_bd}").json()["source_tier"] == "bd"

    # Without Plex configured, /api/discovery filters accurately by source_tier
    base_q = "/api/discovery?year=2026&months=10,11,12&region=JP&types=TV,WEB"
    all_res = client.get(base_q).json()
    assert all_res["plex"]["state"] == "unconfigured"
    assert all_res["total"] == 6

    bd_res = client.get(base_q + "&source_tier=bd").json()
    assert {c["subject_id"] for c in bd_res["items"]} == {3101, 3103}

    web_res = client.get(base_q + "&source_tier=web").json()
    assert {c["subject_id"] for c in web_res["items"]} == {3102, 3103}

    unk_res = client.get(base_q + "&source_tier=unknown").json()
    assert {c["subject_id"] for c in unk_res["items"]} == {3104}

    none_res = client.get(base_q + "&source_tier=none").json()
    assert {c["subject_id"] for c in none_res["items"]} == {3105, 3106}

    # Invalid source_tier -> 422 on both /api/discovery and /api/discovery/airing
    assert client.get(base_q + "&source_tier=bluray").status_code == 422
    assert client.get("/api/discovery/airing?source_tier=bluray").status_code == 422

    # /api/discovery/airing also supports source_tier without Plex
    airing_bd = client.get("/api/discovery/airing?types=TV,WEB&region=JP&source_tier=bd").json()
    assert {c["subject_id"] for c in airing_bd["items"]} == {3101, 3103}
    assert all(c["library_source"] in {"bd", "mixed"} for c in airing_bd["items"])

    airing_web = client.get("/api/discovery/airing?types=TV,WEB&region=JP&source_tier=web").json()
    assert {c["subject_id"] for c in airing_web["items"]} == {3102, 3103}
    assert all(c["library_source"] in {"web", "mixed"} for c in airing_web["items"])

    # Pagination cursor signature includes source_tier AND local filtered inventory (P1-11).
    # Always pass ALL query parameters via `params={...}` (httpx2 replaces URL query strings when params is given).
    base_params = {
        "year": 2026,
        "months": "10,11,12",
        "region": "JP",
        "types": "TV,WEB",
        "limit": 1,
    }
    page1_bd = client.get("/api/discovery", params={**base_params, "source_tier": "bd"}).json()
    assert page1_bd["next_cursor"]
    # Same params + cursor -> 200 with page 2
    page2_bd = client.get(
        "/api/discovery",
        params={**base_params, "source_tier": "bd", "cursor": page1_bd["next_cursor"]},
    )
    assert page2_bd.status_code == 200
    assert page2_bd.json()["items"][0]["subject_id"] != page1_bd["items"][0]["subject_id"]
    # Changing only source_tier with old cursor -> 409
    changed_tier = client.get(
        "/api/discovery",
        params={**base_params, "source_tier": "web", "cursor": page1_bd["next_cursor"]},
    )
    assert changed_tier.status_code == 409
    # Adding a new local BD collection between pages invalidates the cursor -> 409
    seed_collection(3105, "900024", "夜航笔记", "archive", "archived", ["bdrip"])
    stale_after_local_change = client.get(
        "/api/discovery",
        params={**base_params, "source_tier": "bd", "cursor": page1_bd["next_cursor"]},
    )
    assert stale_after_local_change.status_code == 409


def test_app_ledger_source_tier_overrides_plex_unknown(tmp_path):
    """When Plex only has standard renamed files (no BD/WEB tags), the app ledger's BD tier wins."""
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        # Plex reports standard renamed file with no BD/WEB tag -> plex_source_tier='unknown'
        state["episodes"] = [
            {
                "ratingKey": "17",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 7,
                "Media": [{"Part": [{"exists": 1, "file": "/tv/Hoshi Archive (2023)/Season 01/Hoshi Archive - S01E07.mkv"}]}],
            }
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        lib: Library = client.app.state.library
        c = lib.create(
            _work("900001", "tv", "星轨档案", "2023"),
            "aired",
            _targets(1, 1),
            {},
            link_source="3301",
            kind="archive",
            lifecycle="archived",
        )
        with operations_db(lib.folder) as db:
            ledger.record_installed_version(
                db, c["id"], "S01E01", source="/dl/vcb.mkv", dest="/tv/e1.mkv", tier="bdrip"
            )
        with lib.store.tx() as run:
            run(
                "UPDATE collections SET report=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "progress": {"total": 1, "downloaded": 1, "subtitled": 1, "published": 1, "waived": 0},
                            "rows": [{"key": "S01E01", "published": True, "tier": "bdrip"}],
                            "complete": True,
                        }
                    ),
                    c["id"],
                ),
            )

        cards = {
            x["subject_id"]: x
            for x in client.get("/api/discovery?year=2023").json()["items"]
        }
        assert cards[3301]["plex_downloaded"] is True
        assert cards[3301]["plex_source_tier"] == "unknown"
        assert cards[3301]["archive_badge"]["source_tier"] == "bd"
        assert cards[3301]["library_source"] == "bd"
        assert cards[3301]["in_library"] is True


# ---------------------------------------------------------------------------
# Audit counter-example regression suite (P1-1 ~ P1-13 & P2-1 ~ P2-5)
# ---------------------------------------------------------------------------


def test_p1_1_rss_blocks_bd_v2_and_allows_web_v2(tmp_path, monkeypatch):
    from backend.media import workflow as media_workflow
    from backend.tracking import feeds as feed_mod
    from backend.tracking import poller as poller_mod
    from backend.tracking import rules as rule_mod

    clock = ManualClock(1_791_000_000.0)
    app = create_app(tmp_path, "demo", start_worker=False, clock=clock)
    client = TestClient(app)
    lib: Library = app.state.library
    client.put("/api/settings", json={"rss_v2_enabled": True}).raise_for_status()

    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
            "subject_id": "3103",
            "allow_v2_replace": True,
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
        },
    )
    assert res.status_code == 200, res.text
    cid = res.json()["collection"]["id"]
    orig_web_dest = tmp_path / "TV Shows" / "ep01.mp4"
    orig_web_dest.parent.mkdir(parents=True, exist_ok=True)
    orig_web_dest.write_bytes(b"original-web-v1")

    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db,
            cid,
            "S01E01",
            source="/dl/[喵萌奶茶屋] 潮汐电台 - 01 [WEB-DL 1080p].mp4",
            dest=str(orig_web_dest),
            tier="web",
            revision=1,
            release_group="喵萌奶茶屋",
            now=clock.now(),
        )

    sub = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    col = lib.collection(cid)
    installed = ledger.active_versions(lib.folder, cid)

    # Rule engine rejects BDRip / BluRay / Remux / BDMV v2 candidates
    for bd_title in (
        "[喵萌奶茶屋] 潮汐电台 - 01v2 [BDRip 1080p]",
        "[喵萌奶茶屋] 潮汐电台 - 01v2 [BluRay 1080p]",
        "[喵萌奶茶屋] 潮汐电台 - 01v2 [Remux 1080p]",
        "[喵萌奶茶屋] 潮汐电台 - 01v2 [BDMV]",
    ):
        dec = rule_mod.evaluate_item(
            {"title": bd_title, "guid": "g_bd", "infohash": "1" * 40},
            sub,
            col,
            installed_versions=installed,
            allow_global_v2=True,
        )
        assert dec["verdict"] == "skipped_bd_source", bd_title

    # Genuine same-group WEB-DL v2 still produces submit_v2
    dec_web = rule_mod.evaluate_item(
        {
            "title": "[喵萌奶茶屋] 潮汐电台 - 01v2 [WEB-DL 1080p]",
            "guid": "g_web",
            "infohash": "2" * 40,
        },
        sub,
        col,
        installed_versions=installed,
        allow_global_v2=True,
    )
    assert dec_web["verdict"] == "submit_v2"

    # End-to-end poll with BDRip v2 creates ZERO transfers and keeps WEB file & ledger intact
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        lambda *a, **kw: {
            "status": 200,
            "items": [
                {
                    "guid": "bd-v2-1",
                    "infohash": "3" * 40,
                    "title": "[喵萌奶茶屋] 潮汐电台 - 01v2 [BDRip 1080p]",
                    "download_url": f"magnet:?xt=urn:btih:{'3' * 40}",
                    "group": "喵萌奶茶屋",
                }
            ],
        },
    )
    poller = poller_mod.RssPoller(lib, "demo")
    out_bd = poller.poll_subscription(cid, force=True)
    assert out_bd["submitted"] == 0 and out_bd["submitted_v2"] == 0
    assert transfer_service.list_transfers(lib.folder, lib.config(), cid) == []
    assert orig_web_dest.read_bytes() == b"original-web-v1"
    assert ledger.active_versions(lib.folder, cid)["S01E01"]["tier"] == "web"
    assert ledger.active_versions(lib.folder, cid)["S01E01"]["revision"] == 1

    # Direct poller._submit_episode defense-in-depth refuses BD title
    with pytest.raises(TransferError) as exc:
        poller._submit_episode(
            col,
            sub,
            sub["feeds"][0],
            {
                "guid": "direct-bd",
                "title": "[喵萌奶茶屋] 潮汐电台 - 01v2 [BDRip 1080p]",
                "download_url": f"magnet:?xt=urn:btih:{'4' * 40}",
            },
            {"parsed": {"target_key": "S01E01", "season": 1, "raw_episode": 1, "revision": 2, "group": "喵萌奶茶屋"}},
            lib.config(),
        )
    assert exc.value.status == 422

    # Workflow _qualifies_v2_swap rejects BD filename even if asset.tier lied as 'web'
    bd_file = tmp_path / "dl" / "[喵萌奶茶屋] 潮汐电台 - 01v2 [BDRip 1080p].mp4"
    bd_file.parent.mkdir(parents=True, exist_ok=True)
    bd_file.write_bytes(b"bdrip-v2")
    assert (
        media_workflow._qualifies_v2_swap(
            {
                "path": bd_file,
                "relative": bd_file.name,
                "reason": "matched",
                "asset": {
                    "tier": "web",
                    "revision": 2,
                    "release_group": "喵萌奶茶屋",
                    "release": bd_file.name,
                },
            },
            installed["S01E01"],
            True,
        )
        is False
    )

    # Genuine WEB-DL v2 poll DOES create transfer
    monkeypatch.setattr(
        feed_mod,
        "fetch_feed",
        lambda *a, **kw: {
            "status": 200,
            "items": [
                {
                    "guid": "web-v2-1",
                    "infohash": "5" * 40,
                    "title": "[喵萌奶茶屋] 潮汐电台 - 01v2 [WEB-DL 1080p]",
                    "download_url": f"magnet:?xt=urn:btih:{'5' * 40}",
                    "group": "喵萌奶茶屋",
                }
            ],
        },
    )
    out_web = poller.poll_subscription(cid, force=True)
    assert out_web["submitted_v2"] == 1
    assert len(transfer_service.list_transfers(lib.folder, lib.config(), cid)) == 1


def test_p1_2_transfer_v7_retires_legacy_upgrade_links_and_blocks_idempotent_replay(
    tmp_path, monkeypatch
):
    import sqlite3

    from backend.transfers import store as transfer_store

    lib = Library(tmp_path, "live")
    cfg = {**lib.config(), "qb_url": "http://127.0.0.1:8080"}
    col_a = lib.create(_work("900001"), "aired", _targets(1, 1), {})
    col_b = lib.create(_work("900002"), "aired", _targets(1, 1), {})

    # Build a v6 transfer.sqlite3 with an exclusive upgrade link (col_a -> t_excl)
    # and a shared torrent link (col_a upgrade + col_b pack -> t_shared).
    db_path = tmp_path / "transfer.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(transfer_store._TRANSFER_BASE_SCHEMA)
    transfer_store._migrate_transfer_v5(conn)
    transfer_store._migrate_transfer_v6(conn)
    conn.execute("PRAGMA user_version = 6")

    ckey = transfer_service.client_key(cfg)
    for tid, title, status, h in (
        ("t_excl", "Show [BDRip 1080p] Exclusive", "queued", "a" * 40),
        ("t_shared", "Show [BDRip 1080p] Shared", "ready", "b" * 40),
    ):
        conn.execute(
            """INSERT INTO transfers(
                   id, title, source, scope, client, hashes, tag, status, message,
                   progress, raw, magnet, recipe, remote_hash, tier
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tid,
                title,
                "manual",
                "public",
                ckey,
                json.dumps([h]),
                "animebd-" + tid,
                status,
                "legacy",
                0.0 if status == "queued" else 1.0,
                b"",
                f"magnet:?xt=urn:btih:{h}",
                "",
                "",
                "bdrip",
            ),
        )
        conn.execute("INSERT INTO identities VALUES(?,?,?)", (ckey, h, tid))
    conn.execute(
        "INSERT INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,?,?,?)",
        (col_a["id"], "t_excl", "upgrade", "[]", 0),
    )
    conn.execute(
        "INSERT INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,?,?,?)",
        (col_a["id"], "t_shared", "upgrade", "[]", 0),
    )
    conn.execute(
        "INSERT INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,?,?,?)",
        (col_b["id"], "t_shared", "pack", "[]", 0),
    )
    conn.execute(
        "INSERT INTO intents VALUES(?,?,?,?)", (col_a["id"], "legacy-k", "sig", "t_excl")
    )
    conn.commit()
    conn.close()

    qb_calls = []

    class FakeQB:
        def __init__(self, _cfg):
            pass

        def torrents(self):
            return []

        def add(self, payload, tag):
            qb_calls.append(("add", tag))

    monkeypatch.setattr(transfer_service, "QBittorrent", FakeQB)

    # Opening via poll_assets triggers v7 migration: exclusive upgrade never hits qB, shared pack remains intact.
    res_a = transfer_service.poll_assets(tmp_path, cfg, col_a)
    assert res_a["transfers"] == []
    assert qb_calls == []

    # Shared transfer keeps its valid 'pack' link on col_b and its identity/status untouched
    transfers_b = transfer_service.list_transfers(tmp_path, cfg, col_b["id"])
    assert len(transfers_b) == 1
    assert transfers_b[0]["id"] == "t_shared"
    assert transfers_b[0]["link_role"] == "pack"
    assert transfers_b[0]["status"] == "ready"

    with transfer_store.db(tmp_path, "live") as check_conn:
        excl = check_conn.execute("SELECT status FROM transfers WHERE id='t_excl'").fetchone()
        assert excl["status"] == "retired"
        assert check_conn.execute("SELECT COUNT(*) FROM identities WHERE transfer_id='t_excl'").fetchone()[0] == 0
        assert check_conn.execute("SELECT COUNT(*) FROM identities WHERE transfer_id='t_shared'").fetchone()[0] == 1

    # Idempotent replay changing role to 'upgrade' MUST fail with 422 before idempotency lookup
    lib_demo = Library(tmp_path / "demo_sub", "demo")
    c_demo = lib_demo.create(_work("900001"), "aired", _targets(1, 1), {})
    magnet = f"magnet:?xt=urn:btih:{'c' * 40}&dn=Show+Complete"
    first = transfer_service.submit(
        lib_demo.folder,
        lib_demo.config(),
        c_demo,
        {"magnet": magnet, "idempotency_key": "idem-role-1", "role": "pack"},
    )
    assert first["id"]
    with pytest.raises(TransferError) as exc:
        transfer_service.submit(
            lib_demo.folder,
            lib_demo.config(),
            c_demo,
            {"magnet": magnet, "idempotency_key": "idem-role-1", "role": "upgrade"},
        )
    assert exc.value.status == 422


def test_p1_3_and_p1_4_real_0007_startup_api_and_archive_completion(tmp_path):
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "backend/migrations")
    )
    state_dir = tmp_path / "demo"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_file = state_dir / "library.sqlite3"
    tv_root = str((state_dir / "TV Shows").resolve())
    Path(tv_root).mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_file}")

    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0007")
        for cid, kind, lifecycle, report, upg, link_src in (
            ("c_bad_str", "archive", "watching_bd", "{invalid", '{"watch_bd":true}', None),
            ("c_bad_arr", "archive", "gated", "[]", "{bad-upg", "3301"),
            ("c_inc_arch", "archive", "upgrading", '{"complete":false}', '{"watch_bd":true}', None),
        ):
            conn.exec_driver_sql(
                """INSERT INTO collections(
                       id, identity, work, ordering, targets, policy, library_root,
                       link_source, created, updated, report, state, kind, lifecycle, upgrade
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    "id_" + cid,
                    json.dumps(_work(cid, "tv", "星轨档案", "2023")),
                    "aired",
                    json.dumps(_targets(1, 1)),
                    json.dumps({"preview": False}),
                    tv_root,
                    json.dumps(link_src),
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    report,
                    "active",
                    kind,
                    lifecycle,
                    upg,
                ),
            )
    engine.dispose()

    # Boot real app directly on the 0007 database -> runs 0008 automatically
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        cols_res = client.get("/api/collections")
        assert cols_res.status_code == 200, cols_res.text
        assert "watch_bd" not in cols_res.text
        cols = {c["id"]: c for c in cols_res.json()["items"]}
        for cid in ("c_bad_str", "c_bad_arr", "c_inc_arch"):
            assert "upgrade" not in cols[cid]
            assert cols[cid]["lifecycle"] == "collecting"
            detail = client.get(f"/api/collections/{cid}")
            assert detail.status_code == 200, detail.text
            assert "upgrade" not in detail.json()
            assert "watch_bd" not in detail.text

        assert client.get("/api/tracking/dashboard").status_code == 200
        assert client.get("/api/discovery?year=2023").status_code == 200
        assert client.get("/api/settings").status_code == 200

        # Submit a demo pack for the migrated incomplete archive and run worker -> transitions to 'archived'
        lib: Library = client.app.state.library
        c_inc = lib.collection("c_inc_arch")
        transfer_service.submit(
            lib.folder,
            lib.config(),
            c_inc,
            {
                "magnet": f"magnet:?xt=urn:btih:{'d' * 40}&dn=Show+BDRip+1080p",
                "title": "[VCB-Studio] 星轨档案 [BDRip 1080p]",
                "demo_recipe": "full:1",
            },
        )
        # Process all due collections through the real worker loop
        processed = 0
        while lib._work_once() and processed < 10:
            processed += 1
        after = lib.collection("c_inc_arch")
        assert after["report"]["complete"] is True, after["report"]
        assert after["lifecycle"] == "archived"


def test_p1_6_per_episode_evidence_isolation_with_real_poll_assets(tmp_path):
    lib = Library(tmp_path, "demo")
    cfg = lib.config()
    col = lib.create(_work("900001"), "aired", _targets(1, 2), {})

    # Transfer 1: unknown source for E01; Transfer 2: BDRip for E02 (still queued / unpublished)
    t1 = transfer_service.submit(
        tmp_path,
        cfg,
        col,
        {
            "magnet": f"magnet:?xt=urn:btih:{'1' * 40}&dn=Show+01",
            "title": "Plain Show - 01",
            "role": "episode",
            "target_keys": ["S01E01"],
            "tier": "unknown",
        },
    )
    t2 = transfer_service.submit(
        tmp_path,
        cfg,
        col,
        {
            "magnet": f"magnet:?xt=urn:btih:{'2' * 40}&dn=Show+02+BDRip",
            "title": "[VCB-Studio] Show - 02 [BDRip 1080p]",
            "role": "episode",
            "target_keys": ["S01E02"],
            "tier": "bdrip",
        },
    )
    batch = transfer_service.poll_assets(tmp_path, cfg, col)
    # public_transfer now exposes tier
    by_tid = {t["id"]: t for t in batch["transfers"]}
    assert by_tid[t1["id"]]["tier"] == "unknown"
    assert by_tid[t2["id"]]["tier"] == "bdrip"

    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db,
            col["id"],
            "S01E01",
            source="/dl/plain_01.mkv",
            dest="/tv/Show - S01E01.mkv",
            tier="unknown",
            transfer_id=t1["id"],
        )

    # Case A: E01 published (unknown), E02 BDRip transfer exists in report -> stays 'unknown'
    report_a = {
        "transfers": batch["transfers"],
        "rows": [
            {"key": "S01E01", "published": True, "transfer_id": t1["id"], "covering_transfers": [t1["id"]]},
            {"key": "S01E02", "published": False, "covering_transfers": [t2["id"]]},
        ],
    }
    assert ledger.collection_source_tiers(tmp_path, [{**col, "report": report_a}])[col["id"]] == "unknown"

    # Case B: E01 has 2 conflicting candidates in covering_transfers and no transfer_id -> stays 'unknown'
    col2 = lib.create(_work("900002"), "aired", _targets(1, 1), {})
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, col2["id"], "S01E01", source="/dl/plain_01.mkv", dest="/tv/e1.mkv", tier="unknown", transfer_id=""
        )
    report_b = {
        "transfers": batch["transfers"],
        "rows": [
            {"key": "S01E01", "published": True, "covering_transfers": [t1["id"], t2["id"]]},
        ],
    }
    assert ledger.collection_source_tiers(tmp_path, [{**col2, "report": report_b}])[col2["id"]] == "unknown"

    # Case C: Tracking collection checks explicit transfer evidence BEFORE defaulting to 'web'
    col_tr = lib.create(_work("900003"), "aired", _targets(1, 1), {}, kind="tracking", lifecycle="tracking")
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, col_tr["id"], "S01E01", source="/dl/01.mkv", dest="/tv/t1.mkv", tier="unknown", transfer_id=t2["id"]
        )
    assert ledger.collection_source_tiers(tmp_path, [{**col_tr, "report": {"transfers": batch["transfers"], "rows": []}}])[col_tr["id"]] == "bd"

    # Case D: Historical retired transfer resolves via source-proof:<tid> receipt when ev.transfer_id is empty
    col_ret = lib.create(_work("900004"), "aired", _targets(1, 1), {})
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, col_ret["id"], "S01E01", source="/dl/retired_01.mkv", dest="/tv/ret_01.mkv", tier="unknown", transfer_id=""
        )
        db.execute(
            "INSERT OR REPLACE INTO requests(collection, id, state, result) VALUES(?, ?, 'done', ?)",
            (
                col_ret["id"],
                f"source-proof:{t2['id']}",
                json.dumps({"keys": ["S01E01"], "covered": {"/dl/retired_01.mkv": [1, 1, 10]}}),
            ),
        )
    assert ledger.collection_source_tiers(tmp_path, [{**col_ret, "report": {"rows": []}}])[col_ret["id"]] == "bd"


def test_p1_7_installed_ledger_stale_report_and_cancelled_collection_on_wall(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    client = TestClient(app)
    lib: Library = app.state.library

    c = lib.create(
        _work("900020", "tv", "白银航路", "2026"),
        "aired",
        _targets(1, 2),
        {},
        link_source="3101",
        kind="archive",
        lifecycle="collecting",
    )
    # Write installed BD ledger row while leaving report.progress.published == 0 (stale report)
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, c["id"], "S01E01", source="/dl/bd.mkv", dest="/tv/e1.mkv", tier="bdrip"
        )

    assert client.get(f"/api/collections/{c['id']}").json()["source_tier"] == "bd"
    cards = {
        x["subject_id"]: x
        for x in client.get(
            "/api/discovery",
            params={"year": 2026, "months": "10,11,12", "region": "JP", "types": "TV,WEB"},
        ).json()["items"]
    }
    assert cards[3101]["in_library"] is True
    assert cards[3101]["library_source"] == "bd"
    assert cards[3101]["archive_badge"]["published"] == 1

    # Stopping collection (cancelled=1) revokes active archive_badge while keeping library inventory
    lib.stop_collection(c["id"])
    cards_after = {
        x["subject_id"]: x
        for x in client.get(
            "/api/discovery",
            params={"year": 2026, "months": "10,11,12", "region": "JP", "types": "TV,WEB"},
        ).json()["items"]
    }
    assert "archive_badge" not in cards_after[3101]
    assert cards_after[3101]["in_library"] is True
    assert cards_after[3101]["library_source"] == "bd"


def test_p1_8_split_cour_3303_3304_and_movie_tv_isolation(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    client = TestClient(app)
    lib: Library = app.state.library

    # Bind & publish E01 BD strictly on 3303 (S01E01-E06). 3304 (S01E07-E12) must remain un-published!
    c = lib.create(
        _work("900001", "tv", "星轨档案", "2023"),
        "aired",
        _targets(1, 6),
        {},
        link_source="3303",
        kind="archive",
        lifecycle="archived",
    )
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, c["id"], "S01E01", source="/dl/ep1.mkv", dest="/tv/e1.mkv", tier="bdrip"
        )

    # Also create an unbound movie collection sharing a TV card's title & year -> must NOT match TV card
    c_movie = lib.create(
        _work("999001", "movie", "白银航路", "2026"),
        "aired",
        [{"key": "movie", "season": None, "episode": None, "title": "Movie"}],
        {},
        link_source=None,
        kind="archive",
        lifecycle="archived",
    )
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, c_movie["id"], "movie", source="/dl/mov.mkv", dest="/movies/m.mkv", tier="bdrip"
        )

    cards_2023 = {
        x["subject_id"]: x
        for x in client.get("/api/discovery", params={"year": 2023}).json()["items"]
    }
    assert cards_2023[3303]["in_library"] is True
    assert cards_2023[3303]["library_source"] == "bd"
    assert cards_2023[3304]["in_library"] is False
    assert cards_2023[3304]["library_source"] is None
    assert "archive_badge" not in cards_2023[3304]

    cards_2026 = {
        x["subject_id"]: x
        for x in client.get(
            "/api/discovery",
            params={"year": 2026, "months": "10,11,12", "region": "JP", "types": "TV"},
        ).json()["items"]
    }
    assert cards_2026[3101]["in_library"] is False
    assert cards_2026[3101]["library_source"] is None


def test_p1_9_multi_collection_and_plex_inventory_aggregation(tmp_path):
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        lib: Library = client.app.state.library

        # Case 1: Same subject 3101 has archived BD (2 eps) + brand new 0-published tracking collection
        c_bd = lib.create(
            _work("900020", "tv", "白银航路", "2026"),
            "aired",
            _targets(1, 2),
            {"note": "bd"},
            link_source="3101",
            kind="archive",
            lifecycle="archived",
        )
        c_track = lib.create(
            _work("900020", "tv", "白银航路", "2026"),
            "aired",
            _targets(1, 12),
            {"note": "track"},
            link_source="3101",
            kind="tracking",
            lifecycle="tracking",
        )
        with operations_db(lib.folder) as db:
            for key in ("S01E01", "S01E02"):
                ledger.record_installed_version(
                    db, c_bd["id"], key, source=f"/dl/{key}.mkv", dest=f"/tv/{key}.mkv", tier="bdrip"
                )

        cards_2026 = {
            x["subject_id"]: x
            for x in client.get(
                "/api/discovery",
                params={"year": 2026, "months": "10,11,12", "region": "JP", "types": "TV"},
            ).json()["items"]
        }
        assert cards_2026[3101]["archive_badge"]["collection_id"] == c_track["id"]
        assert cards_2026[3101]["archive_badge"]["lifecycle"] == "tracking"
        assert cards_2026[3101]["in_library"] is True
        assert cards_2026[3101]["library_source"] == "bd"
        assert cards_2026[3101]["library_source_count"] == 2

        # Case 2: Local BD + Plex mixed -> library_source == 'mixed' (visible in BOTH bd & web filters)
        state["episodes"] = [
            {
                "ratingKey": "11",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"Part": [{"exists": 1, "file": "/tv/Hoshi [BDRip 1080p]/Hoshi - S01E01.mkv"}]}],
            },
            {
                "ratingKey": "12",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 2,
                "Media": [{"Part": [{"exists": 1, "file": "/tv/Hoshi/Hoshi - S01E02 [WEB-DL 1080p].mp4"}]}],
            },
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        c_local_bd = lib.create(
            _work("900001", "tv", "星轨档案", "2023"),
            "aired",
            _targets(1, 2),
            {},
            link_source="3301",
            kind="archive",
            lifecycle="archived",
        )
        with operations_db(lib.folder) as db:
            ledger.record_installed_version(
                db, c_local_bd["id"], "S01E01", source="/dl/e1.mkv", dest="/tv/e1.mkv", tier="bdrip"
            )
            ledger.record_installed_version(
                db, c_local_bd["id"], "S01E02", source="/dl/e2.mkv", dest="/tv/e2.mkv", tier="bdrip"
            )

        cards_mix = {
            x["subject_id"]: x
            for x in client.get("/api/discovery", params={"year": 2023}).json()["items"]
        }
        assert cards_mix[3301]["plex_source_tier"] == "mixed"
        assert cards_mix[3301]["library_source"] == "mixed"
        assert cards_mix[3301]["library_source_count"] is None
        web_ids = {
            x["subject_id"]
            for x in client.get(
                "/api/discovery", params={"year": 2023, "source_tier": "web"}
            ).json()["items"]
        }
        assert 3301 in web_ids

        # Case 3: Local 2 BD eps + Plex 12 unknown eps -> library_source=='bd', library_source_count is None
        state["episodes"] = [
            {
                "ratingKey": f"100{n}",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": n,
                "Media": [{"Part": [{"exists": 1, "file": f"/tv/Hoshi (2023)/Season 01/Hoshi - S01E{n:02d}.mkv"}]}],
            }
            for n in range(1, 13)
        ]
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"
        cards_unproven = {
            x["subject_id"]: x
            for x in client.get("/api/discovery", params={"year": 2023}).json()["items"]
        }
        assert cards_unproven[3301]["plex_count"] == 12
        assert cards_unproven[3301]["library_source"] == "bd"
        assert cards_unproven[3301]["library_source_count"] is None


def test_p1_10_plex_malformed_parts_and_multi_episode_guid(tmp_path):
    from backend.catalog.common import db_at

    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        state["episodes"] = [
            # Malformed Media: None -> safely skipped
            {
                "ratingKey": "bad1",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 9,
                "Media": None,
            },
            # Valid BDRip Part followed by non-dict Part + invalid index2 -> safely synced as BD E01
            {
                "ratingKey": "good1",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 1,
                "index2": "not-an-int",
                "Media": [
                    "not-a-dict",
                    {
                        "Part": [
                            {"exists": 1, "file": "/tv/Show [BDRip 1080p]/Show - S01E01.mkv"},
                            "bad-part",
                            None,
                        ]
                    },
                ],
            },
            # Non-string file: 123 -> stays available with unknown source
            {
                "ratingKey": "unk8",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 8,
                "Media": [{"Part": [{"exists": 1, "file": 123}]}],
            },
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        st = settled(client)
        assert st["state"] == "ready", st

        cards = {
            x["subject_id"]: x
            for x in client.get("/api/discovery", params={"year": 2023}).json()["items"]
        }
        assert cards[3303]["plex_downloaded"] is True
        assert cards[3303]["plex_source_tier"] == "bd"
        assert cards[3304]["plex_downloaded"] is True
        assert cards[3304]["plex_source_tier"] == "unknown"

        # Multi-episode E01-E02 BDRip with GUID on primary episode only
        state["episodes"] = [
            {
                "ratingKey": "comb12",
                "grandparentRatingKey": "1",
                "parentIndex": 1,
                "index": 1,
                "index2": 2,
                "Guid": [{"id": "tmdb://1001"}],
                "Media": [{"Part": [{"exists": 1, "file": "/tv/Show [BDRip 1080p]/Show - S01E01-E02.mkv"}]}],
            }
        ]
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"

        # Insert confirmed aired decision for subject 3303 covering BOTH E01 and E02
        with db_at(client.app.state.library.folder) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO decisions(
                       namespace, subject, provider, ordering, kind, work_id, scope, action, work, checked
                   ) VALUES('demo', 3303, 'tmdb', 'aired', 'tv', '900001', 's1', 'confirm', ?, ?)""",
                (
                    json.dumps({"external_ids": {}}),
                    json.dumps([["S01E01", "1001", "Ep 1"], ["S01E02", "1002", "Ep 2"]]),
                ),
            )
            # And confirmed aired decision for subject 3304 covering ONLY E02 (second half of E01-E02 file!)
            conn.execute(
                """INSERT OR REPLACE INTO decisions(
                       namespace, subject, provider, ordering, kind, work_id, scope, action, work, checked
                   ) VALUES('demo', 3304, 'tmdb', 'aired', 'tv', '900001', 's1', 'confirm', ?, ?)""",
                (
                    json.dumps({"external_ids": {}}),
                    json.dumps([["S01E02", "1002", "Ep 2"]]),
                ),
            )

        cards_multi = {
            x["subject_id"]: x
            for x in client.get("/api/discovery", params={"year": 2023}).json()["items"]
        }
        assert cards_multi[3303]["plex_count"] == 2
        assert cards_multi[3303]["plex_source_tier"] == "bd"
        assert cards_multi[3304]["plex_count"] == 1
        assert cards_multi[3304]["plex_source_tier"] == "bd"


def test_p1_13_and_p2_2_subscription_edit_preservation_bd_guard_and_active_counts(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(tmp_path, "demo", start_worker=False, clock=clock)
    client = TestClient(app)
    lib: Library = app.state.library

    # 1. Dual-feed subscription with custom auto_complete_days / expected_total / air_weekday
    secret_url = "https://feeds.example.com/rss.xml?token=secret123"
    season6 = [f"S01E{n:02d}" for n in range(1, 7)]
    create_res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": season6,
            "subject_id": "3103",
            "auto_complete_days": 40,
            "expected_total": 20,
            "air_weekday": 4,
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                },
                {"type": "custom_rss", "url": secret_url},
            ],
        },
    )
    assert create_res.status_code == 200, create_res.text
    cid = create_res.json()["collection"]["id"]
    initial = client.get(f"/api/collections/{cid}/subscription").json()["subscription"]
    assert len(initial["feeds"]) == 2
    assert initial["feeds"][1]["has_secret"] is True

    # Simulate UI editing feed 0 + rules, preserving extra feeds (masked), omitting completion params
    put_res = client.put(
        f"/api/collections/{cid}/subscription",
        json={
            "feeds": [initial["feeds"][0], initial["feeds"][1]],
            "rules": {"include_regex": "CHS", "exclude_regex": "", "resolution": "1080p", "release_group": "", "skip_batches": True},
            "episode_offset": 0,
            "start_episode": 1,
            "subtitle_assumption": "hardsub_zh_hans",
            "allow_v2_replace": False,
            "skip_specials": True,
            "enabled": True,
        },
    )
    assert put_res.status_code == 200, put_res.text
    from backend.tracking import service as tracking_service

    saved = tracking_service.get_subscription(lib, cid, include_items=False, include_secrets=True)
    assert len(saved["feeds"]) == 2
    assert saved["feeds"][1]["url"] == secret_url
    assert saved["auto_complete_days"] == 40
    assert saved["expected_total"] == 20
    assert saved["air_weekday"] == 4

    # 2. Protected manual BD archive rejects BOTH POST /api/subscriptions AND PUT /api/collections/{cid}/subscription with 409
    c_bd = lib.create(
        _work("900023", "tv", "星尘列车", "2026"),
        "aired",
        _targets(1, 6),
        {},
        kind="archive",
        lifecycle="archived",
    )
    with operations_db(lib.folder) as db:
        ledger.record_installed_version(
            db, c_bd["id"], "S01E01", source="/dl/bd.mkv", dest="/tv/bd.mkv", tier="bdrip"
        )
    sub_feed = [{"type": "anibt", "keyword": "星尘列车"}]
    put_conflict = client.put(
        f"/api/collections/{c_bd['id']}/subscription",
        json={"feeds": sub_feed},
    )
    assert put_conflict.status_code == 409
    post_conflict = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900023"},
            "order": "aired",
            "keys": season6,
            "feeds": sub_feed,
        },
    )
    assert post_conflict.status_code == 409

    # 3. P2-2: Active tracking count excludes paused subscription, stopped (cancelled) collection, and aired collection
    assert client.get("/api/tracking/dashboard").json()["tracking_summary"]["tracking_count"] == 1
    # Pause subscription -> tracking_count drops to 0
    client.put(f"/api/collections/{cid}/subscription", json={"enabled": False}).raise_for_status()
    dash_paused = client.get("/api/tracking/dashboard").json()
    assert dash_paused["tracking_summary"]["tracking_count"] == 0
    assert sum(len(d["items"]) for d in dash_paused["schedule"]) == 0
    # Re-enable, then stop collection (cancelled=1) -> tracking_count drops to 0
    client.put(f"/api/collections/{cid}/subscription", json={"enabled": True}).raise_for_status()
    assert client.get("/api/tracking/dashboard").json()["tracking_summary"]["tracking_count"] == 1
    lib.stop_collection(cid)
    dash_stopped = client.get("/api/tracking/dashboard").json()
    assert dash_stopped["tracking_summary"]["tracking_count"] == 0
    assert sum(len(d["items"]) for d in dash_stopped["schedule"]) == 0
