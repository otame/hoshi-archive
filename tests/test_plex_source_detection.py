"""Tests for multi-layer Plex BD/WEB source detection, section mapping, and manual overrides."""

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from backend import plex
from backend.app import create_app
from backend.catalog.common import db_at
from backend.media import ledger
from backend.settings import known_media_roots
from tests.http_fixtures import serve_http
from tests.plex_fixtures import PlexHandler, settled


@contextmanager
def rich_plex_server():
    """Local mock Plex server supporting sections with titles/locations and batched /library/metadata."""
    state = {
        "auth": "rich-plex-token",
        "sections": [
            {
                "key": "1",
                "type": "show",
                "title": "BD 番剧收藏",
                "Location": [{"id": 1, "path": "/media/TV Shows"}],
            },
            {
                "key": "2",
                "type": "movie",
                "title": "剧场版",
                "Location": [{"id": 2, "path": "/media/Movies"}],
            },
        ],
        "shows": {
            "1": [
                {
                    "ratingKey": "100",
                    "title": "星轨档案",
                    "year": 2023,
                    "Guid": [{"id": "tmdb://900001"}],
                }
            ]
        },
        "episodes": {"1": []},
        "movies": {"2": []},
        "metadata": {},
        "metadata_status": 200,
        "metadata_calls": [],
    }

    class Handler(PlexHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if self.headers.get("X-Plex-Token") != state["auth"]:
                self.send_error(401)
                return

            if url.path == "/library/sections":
                body = {"size": len(state["sections"]), "Directory": state["sections"]}
            elif url.path.startswith("/library/metadata/"):
                raw_keys = url.path[len("/library/metadata/") :]
                keys = [k for k in raw_keys.split(",") if k]
                state["metadata_calls"].append(keys)
                if state["metadata_status"] != 200:
                    self.send_error(state["metadata_status"])
                    return
                rows = [state["metadata"][k] for k in keys if k in state["metadata"]]
                body = {"size": len(rows), "Metadata": rows}
            elif url.path.startswith("/library/sections/") and url.path.endswith("/all"):
                sec_key = url.path.split("/")[3]
                kind = query.get("type", [""])[0]
                if kind == "1":
                    rows = state["movies"].get(sec_key, [])
                elif kind == "2":
                    rows = state["shows"].get(sec_key, [])
                elif kind == "4":
                    rows = state["episodes"].get(sec_key, [])
                else:
                    self.send_error(404)
                    return
                return self.send_page(rows, query, default_size=200)
            else:
                self.send_error(404)
                return
            self.send_container(body)

    with serve_http(Handler) as base:
        yield base, state


def _sync_plex(root, config, sections=None):
    done = threading.Event()
    plex.sync.request_sync(root, config, lambda *_: done.set(), sections=sections)
    assert done.wait(5)
    status, works = plex.snapshot(root, config, with_works=True, cached_only=True)
    assert status["state"] == "ready"
    return works


@pytest.mark.integration
def test_partial_sync_rechecks_season_folder_evidence_across_sections(tmp_path):
    with rich_plex_server() as (base, state):
        cfg = {"plex_url": base, "plex_token": state["auth"]}
        state["sections"][1].update(type="show", title="续作")
        state["shows"]["2"] = [{**state["shows"]["1"][0], "ratingKey": "200"}]
        part = {
            "exists": 1, "container": "mp4", "file": "/media/TV Shows/[VCB-Studio] 星轨/S01/E01.mp4",
            "Stream": [{"streamType": 1, "codec": "h264"}, {"streamType": 2, "codec": "aac"}],
        }
        state["episodes"]["1"] = [{
            "ratingKey": "101", "grandparentRatingKey": "100", "parentIndex": 1, "index": 1,
            "Media": [{"container": "mp4", "audioCodec": "aac", "Part": [part]}],
        }]
        first, = _sync_plex(tmp_path, cfg)
        assert first["season_tiers"]["1"]["1"] == "bd"

        # 同一 TMDB 剧在另一个库里多了一季，第一季的剧名目录不能再作为 BD 证据。
        state["episodes"]["2"] = [{
            "ratingKey": "201", "grandparentRatingKey": "200", "parentIndex": 2, "index": 1,
            "Media": [{"Part": [{"exists": 1, "file": "/media/Movies/星轨/S02/E01.mkv"}]}],
        }]
        updated = _sync_plex(tmp_path, cfg, {"2"})
        assert next(w for w in updated if w["section_key"] == "1")["season_tiers"]["1"]["1"] == "web"
        refreshed = _sync_plex(tmp_path, cfg, {"1"})
        assert next(w for w in refreshed if w["section_key"] == "1")["season_tiers"]["1"]["1"] == "web"


@pytest.mark.integration
def test_partial_sync_drops_removed_section_and_its_watch_state(tmp_path):
    with rich_plex_server() as (base, state):
        cfg = {"plex_url": base, "plex_token": state["auth"]}
        state["movies"]["2"] = [{
            "ratingKey": "300", "title": "旧电影", "viewCount": 1,
            "Media": [{"Part": [{"exists": 1, "file": "/media/Movies/Film.mkv"}]}],
        }]
        assert len(_sync_plex(tmp_path, cfg)) == 1
        assert plex.watch_index(tmp_path, cfg)["300"]["movie"]["watched"]
        state["sections"].pop()
        assert _sync_plex(tmp_path, cfg, {"1"}) == []
        assert plex.watch_index(tmp_path, cfg) == {}


def test_enhanced_group_and_encode_signature_classification():
    cases = (
        # Known BD groups & encode signatures without literal "BD"/"BDRip"
        ("[VCB-Studio] Demon Lord 2099 [01][Ma10p_1080p][x265_flac].mkv", "bd"),
        ("[VCB-Studio] Demon Lord 2099 [01].mkv", "bd"),
        ("[Moozzi2] Show - 01.mkv", "bd"),
        ("[Snow-Raws,Rev] true tears - 01.mkv", "bd"),
        ("[Beatrice-Raws] Frieren - 01 [1080p].mkv", "bd"),
        ("[Group] Show - 01 [Ma10p_1080p][x265_aac].mkv", "bd"),
        ("[Group] Show - 01 [1080p x265 FLAC].mkv", "bd"),
        # Known WEB groups, streaming platforms, and CN hardsub tags
        ("[ANi] 潮汐电台 - 01 [1080P][Baha][AAC AVC][CHT].mp4", "web"),
        ("[ANi] 潮汐电台 - 08 總集篇 [1080p].mp4", "web"),
        ("[SubsPlease] Shiosai Radio - 08v2 (1080p) [DEADBEEF].mkv", "web"),
        ("[Erai-raws] Shiosai Radio - 09 [1080p][Multiple Subtitle].mkv", "web"),
        ("[桜都字幕组] 潮汐电台 [04v3][1080p][简体内嵌].mp4", "web"),
        ("[星空字幕组] 潮汐电台 第10话 [1080p][简中内嵌].mp4", "web"),
        ("[北宇治字幕组] 潮汐电台 [07][HEVC_AAC][简日内嵌].mkv", "web"),
        ("[Lilith-Raws] Shiosai Radio - 06 [Baha][1080p][AVC AAC][CHT].mp4", "web"),
        ("[SweetSub] Show - 01 [B-Global 1080p].mkv", "web"),
        # Explicit WEB still overrides known BD group name
        ("[VCB-Studio] Show - 01 [WEB-DL 1080p].mkv", "web"),
        # Explicit DVD is classified as dvd even when audio codec or group name suggests BD
        ("[ReinForce] Show OAD (DVDRip 844x480 x264 FLAC).mkv", "dvd"),
        ("[VCB-Studio] Show [R2JDVD Remux 480p FLAC]/01.mkv", "dvd"),
        ("[杀戮都市][GANTZ][ガンツ][DVDRIP][704x396][TV1 01-13+TV2 14-26+SP Fin][MKV][FOSKYFans&TGF_内封]", "dvd"),
        ("[Group] Show (DVD order) [01][Ma10p_1080p][x265_flac].mkv", "bd"),
        # Ambiguous/dual-tier groups and plain renamed files stay unknown at text layer
        ("[LoliHouse] Show - 01 [1080p].mkv", "unknown"),
        ("[BD-Sub] Show - 01 [1080p].mkv", "unknown"),
        ("/media/TV Shows/Show (2024)/S01/S01E01 - Show (2024).mkv", "unknown"),
    )
    for sample, expected in cases:
        assert ledger.classify_source_text(sample) == expected, sample

    # Strip the tracking root before using folder names to identify releases.
    roots = known_media_roots({
        "download_root": "/dl", "tv_root": "/tv", "movie_root": "/movies",
        "tracking_root": "/shows/WEB-DL", "tracking_tv_root": "/wrong",
    })
    assert roots == ["/dl", "/tv", "/movies", "/shows/WEB-DL"]
    path = "/shows/WEB-DL/01.mkv"
    assert ledger.classify_source_text(path) == "web"
    assert ledger.classify_source_text(path, roots=roots) == "unknown"


@pytest.mark.integration
def test_plex_stream_inspection_tracking_root_and_section_tiers(tmp_path):
    tracking_dir = (tmp_path / "Bangumi").resolve()
    tracking_dir.mkdir(parents=True, exist_ok=True)
    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        # 3303 maps S01E01-E06, 3304 maps S01E07-E12, 3301 maps whole S01 (1..12).
        # E01: renamed MKV + external sidecar subtitle (fetched via /library/metadata) -> bd (mkv_external_sub)
        # E02: renamed MKV + FLAC audio (fast pass, NO metadata call needed) -> bd (lossless_audio)
        # E07: renamed MP4 + 0 subtitle streams (hardsub) -> web (mp4_hardsub)
        # E08: renamed MKV + AAC + embedded softsub -> web (mkv_softsub)
        # E09: renamed MKV inside tracking_root -> web (tracking_root, fast pass)
        state["episodes"]["1"] = [
            {
                "ratingKey": "101",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 1,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "bitrate": 4200,
                        "height": 1080,
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E01 - Show (2023).mkv",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "102",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 2,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "flac",
                        "bitrate": 8500,
                        "height": 1080,
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E02 - Show (2023).mkv",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "107",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 7,
                "Media": [
                    {
                        "container": "mp4",
                        "audioCodec": "aac",
                        "bitrate": 2400,
                        "height": 1080,
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mp4",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E07 - Show (2023).mp4",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "108",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 8,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "bitrate": 3100,
                        "height": 1080,
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E08 - Show (2023).mkv",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "109",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 9,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": str(tracking_dir / "Show (2023)" / "S01" / "S01E09 - Show.mkv"),
                            }
                        ],
                    }
                ],
            },
        ]
        # Movie 3202 (tmdb:900002): renamed MKV with PGS subtitle stream -> bd (pgs_subtitle)
        state["movies"]["2"] = [
            {
                "ratingKey": "201",
                "title": "银翼巡航",
                "year": 2025,
                "Guid": [{"id": "tmdb://900002"}],
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "bitrate": 6000,
                        "height": 1080,
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/Movies/Film (2025)/Film (2025).mkv",
                            }
                        ],
                    }
                ],
            }
        ]
        # Full stream metadata returned by batched /library/metadata/{keys}
        state["metadata"] = {
            "101": {
                **state["episodes"]["1"][0],
                "Media": [
                    {
                        **state["episodes"]["1"][0]["Media"][0],
                        "Part": [
                            {
                                **state["episodes"]["1"][0]["Media"][0]["Part"][0],
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {
                                        "streamType": 3,
                                        "codec": "ass",
                                        "key": "/library/streams/5001",
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
            "107": {
                **state["episodes"]["1"][2],
                "Media": [
                    {
                        **state["episodes"]["1"][2]["Media"][0],
                        "Part": [
                            {
                                **state["episodes"]["1"][2]["Media"][0]["Part"][0],
                                "Stream": [
                                    {"streamType": 1, "codec": "h264"},
                                    {"streamType": 2, "codec": "aac"},
                                ],
                            }
                        ],
                    }
                ],
            },
            "108": {
                **state["episodes"]["1"][3],
                "Media": [
                    {
                        **state["episodes"]["1"][3]["Media"][0],
                        "Part": [
                            {
                                **state["episodes"]["1"][3]["Media"][0]["Part"][0],
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {"streamType": 3, "codec": "ass"},
                                ],
                            }
                        ],
                    }
                ],
            },
            "201": {
                **state["movies"]["2"][0],
                "Media": [
                    {
                        **state["movies"]["2"][0]["Media"][0],
                        "Part": [
                            {
                                **state["movies"]["2"][0]["Media"][0]["Part"][0],
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {"streamType": 3, "codec": "pgs"},
                                ],
                            }
                        ],
                    }
                ],
            },
        }

        save = client.put(
            "/api/settings",
            json={
                "plex_url": base,
                "plex_token": state["auth"],
                "tracking_root": str(tracking_dir),
            },
        )
        assert save.status_code == 200, save.text
        status = settled(client)
        assert status["state"] == "ready"
        assert [s["title"] for s in status["sections"]] == ["BD 番剧收藏", "剧场版"]
        # Fast-pass items (102 lossless_audio, 109 tracking_root) were NOT sent to /library/metadata
        fetched_keys = {k for call in state["metadata_calls"] for k in call}
        assert fetched_keys == {"101", "107", "108", "201"}

        cards = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        # Cour 1 (3303, E01 mkv_external_sub + E02 lossless_audio) -> bd
        assert cards[3303]["library_source"] == "bd"
        assert cards[3303]["library_source_reason"] == "lossless_audio"
        # Cour 2 (3304, E07 mp4_hardsub + E08 mkv_softsub + E09 tracking_root) -> web
        assert cards[3304]["library_source"] == "web"
        assert cards[3304]["library_source_reason"] == "tracking_root"
        # Full season (3301, E01..E09) -> mixed
        assert cards[3301]["library_source"] == "mixed"
        assert cards[3301]["library_source_reason"] == "mixed"

        movies = client.get("/api/discovery?year=2025&types=Movie").json()["items"]
        movie_3202 = next(m for m in movies if m["subject_id"] == 3202)
        assert movie_3202["library_source"] == "bd"
        assert movie_3202["library_source_reason"] == "pgs_subtitle"

        # Dynamic plex_section_tiers applies IMMEDIATELY without re-syncing Plex!
        calls_before = len(state["metadata_calls"])
        put_sec = client.put(
            "/api/settings",
            json={"plex_section_tiers": {"1": "bd", "2": "web", "99": "auto"}},
        )
        assert put_sec.status_code == 200, put_sec.text
        assert put_sec.json()["plex_section_tiers"] == {"1": "bd", "2": "web"}
        assert len(state["metadata_calls"]) == calls_before

        cards_after_sec = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        assert cards_after_sec[3304]["library_source"] == "bd"
        assert cards_after_sec[3304]["library_source_reason"] == "plex_section"
        assert cards_after_sec[3301]["library_source"] == "bd"

        movie_after = next(
            m
            for m in client.get("/api/discovery?year=2025&types=Movie").json()["items"]
            if m["subject_id"] == 3202
        )
        assert movie_after["library_source"] == "web"
        assert movie_after["library_source_reason"] == "plex_section"

        # Invalid plex_section_tiers rejected with 422
        assert (
            client.put("/api/settings", json={"plex_section_tiers": {"abc": "bd"}}).status_code
            == 422
        )
        assert (
            client.put("/api/settings", json={"plex_section_tiers": {"1": "remux"}}).status_code
            == 422
        )

        # Manual per-subject override beats section rule, then restores cleanly on "auto"
        ov = client.put("/api/discovery/3304/source-tier", json={"tier": "web"})
        assert ov.status_code == 200, ov.text
        body = ov.json()
        assert body["library_source"] == "web"
        assert body["library_source_auto"] == "bd"
        assert body["library_source_override"] == "web"
        assert body["library_source_reason"] == "manual"

        # Verify wall, filter, subject detail, episodes endpoint, and activity feed reflect override
        web_only = client.get("/api/discovery?year=2023&source_tier=web").json()["items"]
        assert [c["subject_id"] for c in web_only] == [3304]
        detail = client.get("/api/discovery/3304").json()
        assert detail["library_state"]["library_source"] == "web"
        assert detail["library_state"]["library_source_override"] == "web"
        eps = client.get("/api/works/tmdb/tv/900001/episodes?subject_id=3304").json()
        assert eps["subject_library"]["library_source"] == "web"
        assert eps["subject_library"]["library_source_reason"] == "manual"
        feed = client.get("/api/activity").json()["items"]
        assert any(e["label"] == "调整片源标注" and "WEB" in e["detail"] for e in feed)

        # Manual DVD override & discovery source_tier=dvd filter
        ov_dvd = client.put("/api/discovery/3304/source-tier", json={"tier": "dvd"})
        assert ov_dvd.status_code == 200, ov_dvd.text
        assert ov_dvd.json()["library_source"] == "dvd"
        assert ov_dvd.json()["library_source_override"] == "dvd"
        dvd_only = client.get("/api/discovery?year=2023&source_tier=dvd").json()["items"]
        assert [c["subject_id"] for c in dvd_only] == [3304]

        # Restore auto
        reset = client.put("/api/discovery/3304/source-tier", json={"tier": "auto"})
        assert reset.status_code == 200
        assert reset.json()["library_source"] == "bd"
        assert reset.json()["library_source_override"] is None
        assert reset.json()["library_source_reason"] == "plex_section"

        # Invalid tier -> 422
        assert (
            client.put("/api/discovery/3304/source-tier", json={"tier": "unknown"}).status_code
            == 422
        )

        # Changing plex_url clears stale plex_section_tiers automatically
        with rich_plex_server() as (other, _):
            changed = client.put("/api/settings", json={"plex_url": other})
            assert changed.status_code == 200
            assert changed.json()["plex_section_tiers"] == {}
            assert settled(client)["state"] == "error"


@pytest.mark.integration
def test_plex_metadata_error_graceful_fallback_and_legacy_v1_cache_upgrade(tmp_path):
    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        state["metadata_status"] = 500
        state["episodes"]["1"] = [
            {
                "ratingKey": "107",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 7,
                "Media": [
                    {
                        "container": "mp4",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mp4",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E07.mp4",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "108",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 8,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/Show (2023)/S01/S01E08.mkv",
                            }
                        ],
                    }
                ],
            },
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        status = settled(client)
        # Sync succeeds even when /library/metadata fails, falling back cleanly via audioCodec
        assert status["state"] == "ready"
        cards = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        assert cards[3304]["library_source"] == "web"

        # Simulate legacy v1 plex.sqlite3 row (schema_version=0) -> snapshot auto-triggers upgrade sync
        data_dir = client.app.state.library.folder
        with closing(sqlite3.connect(data_dir / "plex.sqlite3")) as conn, conn:
            conn.execute("UPDATE library SET schema_version=0, sections='[]'")
        state["metadata_status"] = 200
        res = client.get("/api/plex/status").json()
        assert res["syncing"] is True or len(res["sections"]) == 2
        upgraded = settled(client)
        assert len(upgraded["sections"]) == 2


@pytest.mark.integration
def test_catalog_v2_to_v3_migration_and_unowned_override_does_not_fabricate_library(tmp_path):
    # Pre-seed a v2 catalog.sqlite3 without source_overrides
    state_dir = tmp_path / "demo"
    state_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state_dir / "catalog.sqlite3")) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE years(namespace TEXT, year INTEGER, version TEXT, updated REAL, cards TEXT, PRIMARY KEY(namespace, year));
            CREATE TABLE imports(namespace TEXT, year INTEGER, offset INTEGER, total INTEGER, draft TEXT, error TEXT, attempted REAL, PRIMARY KEY(namespace, year));
            CREATE TABLE decisions(namespace TEXT, subject INTEGER, provider TEXT, ordering TEXT, kind TEXT, work_id TEXT, scope TEXT, action TEXT, work TEXT, checked TEXT, PRIMARY KEY(namespace, subject, provider, ordering, kind, work_id, scope));
            CREATE TABLE mapping_version(id INTEGER PRIMARY KEY, version TEXT, refreshed REAL);
            CREATE TABLE community(subject INTEGER PRIMARY KEY, payload TEXT);
            CREATE TABLE decision_sources(namespace TEXT, subject INTEGER, provider TEXT, ordering TEXT, signature TEXT, PRIMARY KEY(namespace, subject, provider, ordering));
            CREATE TABLE metadata_cache(namespace TEXT, cache_key TEXT, value TEXT, updated REAL, PRIMARY KEY(namespace, cache_key));
            CREATE TABLE catalog_watched(namespace TEXT, year INTEGER, PRIMARY KEY(namespace, year));
            CREATE TABLE catalog_schedule(namespace TEXT PRIMARY KEY, interval_days INTEGER NOT NULL DEFAULT 7, next_run REAL NOT NULL, last_success REAL, started REAL, status TEXT NOT NULL DEFAULT 'idle', pending TEXT NOT NULL DEFAULT '[]', total INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
            PRAGMA user_version=2;
            """
        )

    with db_at(state_dir) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "source_overrides" in tables
        assert "artwork_overrides" in tables
        assert "artwork_season_overrides" in tables
        assert "subjects" in tables
        assert "community_targets" in tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        # Setting an override on an item NOT in Plex/library must NOT fabricate in_library=True
        res = client.put("/api/discovery/3101/source-tier", json={"tier": "bd"})
        assert res.status_code == 200
        assert res.json()["in_library"] is False
        assert res.json()["library_source"] is None
        assert res.json()["library_source_override"] == "bd"
        # Clean up override
        res2 = client.put("/api/discovery/3101/source-tier", json={"tier": "auto"})
        assert res2.status_code == 200
        assert res2.json()["library_source_override"] is None


@pytest.mark.integration
def test_multi_season_isolation_no_cross_season_bd_web_bleed(tmp_path):
    """Season 1 BD and Season 2 WEB under the same Plex show folder stay strictly isolated
    per season; BD/WEB (mixed) only appears when the SAME season contains both."""
    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        # Even if the shared show folder name carries [VCB-Studio], Season 2 WEB MP4
        # must NOT inherit BD from the show root folder, and Season 1 BD must NOT turn mixed.
        state["episodes"]["1"] = [
            {
                "ratingKey": "301",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 1,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "flac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/[VCB-Studio] 星轨档案/S01/S01E01.mkv",
                            }
                        ],
                    }
                ],
            },
            {
                "ratingKey": "302",
                "grandparentRatingKey": "100",
                "parentIndex": 2,
                "index": 1,
                "Media": [
                    {
                        "container": "mp4",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mp4",
                                "file": "/media/TV Shows/[VCB-Studio] 星轨档案/S02/S02E01.mp4",
                            }
                        ],
                    }
                ],
            },
        ]
        state["metadata"] = {
            "302": {
                **state["episodes"]["1"][1],
                "Media": [
                    {
                        **state["episodes"]["1"][1]["Media"][0],
                        "Part": [
                            {
                                **state["episodes"]["1"][1]["Media"][0]["Part"][0],
                                "Stream": [
                                    {"streamType": 1, "codec": "h264"},
                                    {"streamType": 2, "codec": "aac"},
                                ],
                            }
                        ],
                    }
                ],
            }
        }
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        # 3301 maps Season 1 -> strictly BD (not mixed with Season 2 WEB!)
        cards_2023 = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        assert cards_2023[3301]["library_source"] == "bd"
        assert cards_2023[3301]["library_source_reason"] == "lossless_audio"

        # Confirm a separate Bangumi subject (3101) to Season 2 -> strictly WEB (not BD, not mixed!)
        confirm = client.put(
            "/api/discovery/3101/matches",
            json={
                "provider": "tmdb",
                "kind": "tv",
                "source_id": "900001",
                "order": "aired",
                "keys": ["S02E01"],
                "action": "confirm",
            },
        )
        assert confirm.status_code == 200, confirm.text
        cards_2026 = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2026&months=10,11,12").json()["items"]
        }
        assert cards_2026[3101]["plex_downloaded"] is True
        assert cards_2026[3101]["library_source"] == "web"
        assert cards_2026[3101]["library_source_reason"] == "mp4_hardsub"

        # Now add a BD episode into Season 2 itself -> ONLY Season 2 becomes mixed, Season 1 stays BD
        state["episodes"]["1"].append(
            {
                "ratingKey": "303",
                "grandparentRatingKey": "100",
                "parentIndex": 2,
                "index": 2,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "flac",
                        "Part": [
                            {
                                "exists": 1,
                                "container": "mkv",
                                "file": "/media/TV Shows/[VCB-Studio] 星轨档案/S02/S02E02.mkv",
                            }
                        ],
                    }
                ],
            }
        )
        client.put(
            "/api/discovery/3101/matches",
            json={
                "provider": "tmdb",
                "kind": "tv",
                "source_id": "900001",
                "order": "aired",
                "keys": ["S02E01", "S02E02"],
                "action": "confirm",
            },
        ).raise_for_status()
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"
        cards_2023_after = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023&sort=date_asc").json()["items"]
        }
        cards_2026_after = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2026&months=10,11,12").json()["items"]
        }
        assert cards_2023_after[3301]["library_source"] == "bd"
        assert cards_2026_after[3101]["library_source"] == "mixed"


@pytest.mark.integration
def test_stale_web_ledger_replaced_by_bd_and_bd_aac_not_false_mixed(tmp_path):
    """Replaced local WEB files and Hoshi-archived BD AAC files must never create false BD/WEB."""
    from backend.media import ledger as ledger_mod
    from backend.media.subtitles import database as ops_db

    tv_dir = tmp_path / "TV Shows"
    track_dir = tmp_path / "Tracking"
    (tv_dir / "Show" / "S01").mkdir(parents=True)
    (track_dir / "Show" / "S01").mkdir(parents=True)

    # E01: old tracking WEB .mp4 was deleted on disk and replaced with BD FLAC .mkv in TV dir
    old_e01_web = track_dir / "Show" / "S01" / "Show - S01E01.mp4"
    new_e01_bd = tv_dir / "Show" / "S01" / "Show - S01E01.mkv"
    new_e01_bd.write_bytes(b"bd1")

    # E02: old tracking WEB .mkv overwritten in place with BD FLAC .mkv (same filename)
    e02_file = tv_dir / "Show" / "S01" / "Show - S01E02.mkv"
    e02_file.write_bytes(b"bd2")

    # E03: Hoshi-archived BD .mkv with AAC + embedded softsub (Plex weak heuristic guesses WEB)
    e03_file = tv_dir / "Show" / "S01" / "Show - S01E03.mkv"
    e03_file.write_bytes(b"bd3")

    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        lib = client.app.state.library
        state["episodes"]["1"] = [
            {
                "ratingKey": "501",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"container": "mkv", "audioCodec": "flac", "Part": [{"id": 1, "exists": 1, "file": str(new_e01_bd)}]}],
            },
            {
                "ratingKey": "502",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 2,
                "Media": [{"container": "mkv", "audioCodec": "flac", "Part": [{"id": 2, "exists": 1, "file": str(e02_file)}]}],
            },
            {
                "ratingKey": "503",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 3,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "id": 3,
                                "exists": 1,
                                "file": str(e03_file),
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {"streamType": 3, "codec": "ass"},
                                ],
                            }
                        ],
                    }
                ],
            },
        ]
        client.put(
            "/api/settings",
            json={
                "plex_url": base,
                "plex_token": state["auth"],
                "tv_root": str(tv_dir),
                "tracking_root": str(track_dir),
            },
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        # Seed local collections: stopped tracking WEB for E01 & E02, archived BD for E03 on 3303
        work_ref = {
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "900001",
            "title": "星轨档案",
            "original_title": "星軌の記録",
            "year": "2023",
            "aliases": [],
        }
        targets = [
            {"key": f"S01E{i:02d}", "season": 1, "episode": i, "title": f"Ep {i}"}
            for i in range(1, 7)
        ]
        c_web = lib.create(work_ref, "aired", targets, {}, link_source="3303", kind="tracking", lifecycle="tracking")
        c_bd = lib.create(work_ref, "aired", targets, {}, link_source="3303", kind="archive", lifecycle="archived")
        with ops_db(lib.folder) as db:
            ledger_mod.record_installed_version(
                db, c_web["id"], "S01E01", source="/dl/e01.mp4", dest=str(old_e01_web), tier="web"
            )
            ledger_mod.record_installed_version(
                db, c_web["id"], "S01E02", source="/dl/e02.mkv", dest=str(e02_file), tier="web"
            )
            ledger_mod.record_installed_version(
                db, c_bd["id"], "S01E03", source="/dl/e03.mkv", dest=str(e03_file), tier="bdrip"
            )

        cards = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023").json()["items"]
        }
        assert cards[3303]["library_source"] == "bd"
        assert cards[3303]["library_source_count"] == 3
        # 3301 covers the same files, but both collections are bound to 3303.
        assert cards[3301]["library_source"] == "bd"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("ledger_work", "source", "reason"),
    [("900001", "bd", "app_ledger"), ("900003", "web", "mkv_softsub")],
    ids=["same-work", "same-file-name-in-another-work"],
)
def test_unbound_ledger_corrects_plex_guess_for_its_own_work_only(
    tmp_path, ledger_work, source, reason
):
    """A renamed BD with AAC and embedded subtitles looks like WEB to Plex; the ledger knows better."""
    from backend.media.subtitles import database as ops_db

    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        state["episodes"]["1"] = [
            {
                "ratingKey": "508",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 8,
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "id": 8,
                                "exists": 1,
                                "file": "/media/TV Shows/Show/S01/S01E08.mkv",
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {"streamType": 3, "codec": "ass"},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        # Reaches past Season 1, so title and year cannot tie it to any subject.
        lib = client.app.state.library
        collection = lib.create(
            {"provider": "tmdb", "kind": "tv", "source_id": ledger_work, "title": "星轨档案", "year": "2023"},
            "aired",
            [
                {"key": "S01E08", "season": 1, "episode": 8, "title": "Ep 8"},
                {"key": "S02E01", "season": 2, "episode": 1, "title": "Ep 1"},
            ],
            {},
            kind="archive",
            lifecycle="archived",
        )
        with ops_db(lib.folder) as db:
            # Same file as Plex's, seen through another mount.
            ledger.record_installed_version(
                db, collection["id"], "S01E08", source="/dl/e08.mkv", dest="/tv/Show/S01/S01E08.mkv", tier="bdrip"
            )

        card = next(
            c
            for c in client.get("/api/discovery?year=2023").json()["items"]
            if c["subject_id"] == 3304
        )
        assert (card["library_source"], card["library_source_reason"]) == (source, reason)
        assert card["library_source_count"] == 1
        # Evidence about a file is not a claim on the subject.
        assert "archive_badge" not in card


@pytest.mark.integration
def test_whole_season_does_not_rebind_a_rejected_or_reassigned_subject(tmp_path):
    from backend import selection
    from backend.catalog import matching

    lib = create_app(tmp_path, "demo", start_worker=False).state.library
    args = (lib.folder, lib.config(), 3303, "tmdb", "tv")
    keys = [f"S01E{i:02d}" for i in range(1, 13)]
    request = dict(work_ref=dict(provider="tmdb", kind="tv", source_id="900001"),
                   order="aired", keys=keys, subject_id=3303)
    matching.decide(*args, "900003", "aired", keys[:6], "confirm")
    assert selection.resolve(lib, request)["link_source"] is None
    matching.decide(*args, "900003", "aired", keys[:6], "reject")
    matching.decide(*args, "900001", "aired", keys[:6], "reject")
    assert selection.resolve(lib, request)["link_source"] is None
    matching.decide(*args, "900001", "aired", keys, "confirm")
    assert selection.resolve(lib, request)["link_source"] == 3303


@pytest.mark.integration
def test_direct_bound_whole_season_detaches_and_trims_to_cour_scope(tmp_path):
    """Whole-season collection created from Cour 1 detaches link_source; legacy bound full-S01 trims to Cour 1."""
    from backend import selection
    from backend.media import ledger as ledger_mod
    from backend.media.subtitles import database as ops_db

    app = create_app(tmp_path, "demo", start_worker=False)
    client = TestClient(app)
    lib = app.state.library

    # 1. Creating a full S01 (E01-E12) selection from Cour 1 (subject 3303, verified E01-E06) detaches link_source
    full_s01 = selection.resolve(
        lib,
        {
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
            "subject_id": 3303,
        },
    )
    assert full_s01["link_source"] is None

    # Creating matching Cour 1 (E01-E06) keeps link_source
    cour1 = selection.resolve(
        lib,
        {
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "order": "aired",
            "keys": [f"S01E{i:02d}" for i in range(1, 7)],
            "subject_id": 3303,
        },
    )
    assert cour1["link_source"] == 3303

    # 2. Even if an older DB collection is directly bound to 3303 with full S01 targets (E01 BD + E07 WEB),
    # discovery trims it to 3303's verified E01-E06 scope -> strictly BD, not mixed!
    work_ref = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "900001",
        "title": "星轨档案",
        "original_title": "星軌の記録",
        "year": "2023",
        "aliases": [],
    }
    c_legacy = lib.create(
        work_ref,
        "aired",
        [{"key": f"S01E{i:02d}", "season": 1, "episode": i, "title": f"Ep {i}"} for i in range(1, 13)],
        {},
        link_source="3303",
        kind="archive",
        lifecycle="archived",
    )
    with ops_db(lib.folder) as db:
        ledger_mod.record_installed_version(
            db, c_legacy["id"], "S01E01", source="/dl/e1.mkv", dest="/tv/e1.mkv", tier="bdrip"
        )
        ledger_mod.record_installed_version(
            db, c_legacy["id"], "S01E07", source="/dl/e7.mp4", dest="/tv/e7.mp4", tier="web"
        )
    cards = {
        c["subject_id"]: c
        for c in client.get("/api/discovery?year=2023").json()["items"]
    }
    assert cards[3303]["library_source"] == "bd"
    assert cards[3303]["library_source_count"] == 1


@pytest.mark.integration
def test_live_split_cour_community_and_title_fallback_isolation(tmp_path, monkeypatch):
    """Live whole-season community mappings and title fallback do not merge two cours into BD/WEB."""
    from backend.catalog import matching as matching_mod
    from backend.catalog import plex_matches
    from backend.catalog.common import compact
    from backend.catalog.plex_matches import _credential_hash, annotate

    monkeypatch.setattr(matching_mod, "_update_background", lambda *a, **kw: None)
    cfg = {"mode": "live", "tmdb_token": "tok"}
    work = {
        "kind": "tv",
        "section_key": "1",
        "section_locations": ["/tv"],
        "ids": ["tmdb:777001"],
        "titles": ["Split Cour Show"],
        "year": "2023",
        "seasons": {"1": list(range(1, 25))},
        "season_tiers": {
            "1": {str(i): ("bd" if i <= 12 else "web") for i in range(1, 25)}
        },
        "season_ep_parts": {
            "1": {
                str(i): [
                    [
                        f"/tv/Show/S01E{i:02d}.{'mkv' if i <= 12 else 'mp4'}",
                        "bd" if i <= 12 else "web",
                        "lossless_audio" if i <= 12 else "mp4_hardsub",
                    ]
                ]
                for i in range(1, 25)
            }
        },
        "episode_ids": {},
    }
    monkeypatch.setattr(
        plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [work])
    )
    cour1 = {
        "subject_id": 88001,
        "title": "Split Cour Show",
        "original_title": "Split Cour Show",
        "date": "2023-04-01",
        "type": "TV",
        "episode_count": 12,
    }
    cour2 = {
        "subject_id": 88002,
        "title": "Split Cour Show Part 2",
        "original_title": "Split Cour Show Part 2",
        "date": "2024-01-01",
        "type": "TV",
        "episode_count": 12,
    }
    with db_at(tmp_path) as conn:
        for sid in (88001, 88002):
            conn.execute(
                "INSERT OR REPLACE INTO community VALUES(?,?)",
                (sid, json.dumps({"targets": [{"type": "tv", "id": 777001, "season": 1}]})),
            )

    # Without metadata_cache: Cour 1 trims to 1..12 -> BD; Cour 2 (different year, unverified offset) stays unmerged
    _, marked = annotate(tmp_path, cfg, [cour1, cour2])
    by_sid = {c["subject_id"]: c for c in marked}
    assert by_sid[88001]["plex_source_tier"] == "bd"
    assert by_sid[88001]["plex_count"] == 12
    assert by_sid[88002]["plex_downloaded"] is False

    # With cached TMDB episode premiere dates: Cour 1 -> BD (1..12), Cour 2 -> WEB (13..24)
    tmdb_eps = [
        {"season": 1, "episode": i, "date": "2023-04-01" if i == 1 else ("2024-01-01" if i == 13 else "2023-05-01")}
        for i in range(1, 25)
    ]
    with db_at(tmp_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO metadata_cache VALUES(?,?,?,?)",
            (
                _credential_hash(cfg),
                compact(["episodes", "tmdb", "tv", "777001", "aired"]),
                compact(tmdb_eps),
                9999999999.0,
            ),
        )
    _, marked2 = annotate(tmp_path, cfg, [cour1, cour2])
    by_sid2 = {c["subject_id"]: c for c in marked2}
    assert by_sid2[88001]["plex_source_tier"] == "bd"
    assert by_sid2[88002]["plex_source_tier"] == "web"
    assert by_sid2[88002]["plex_count"] == 12

    # A mapping that calls Cour 2 "season 2", which TMDB does not have, lands on the same episodes;
    # until the episode list is cached it stays unmatched and asks for that list.
    warmed = []
    monkeypatch.setattr(plex_matches, "_warm_tmdb_episodes", lambda config, ids: warmed.extend(ids))
    with db_at(tmp_path) as conn:
        for sid, tmdb_id in ((88003, 777001), (88004, 777002)):
            conn.execute(
                "INSERT OR REPLACE INTO community VALUES(?,?)",
                (sid, json.dumps({"targets": [{"type": "tv", "id": tmdb_id, "season": 2}]})),
            )
    work["ids"].append("tmdb:777002")
    _, renamed = annotate(tmp_path, cfg, [{**cour2, "subject_id": sid} for sid in (88003, 88004)])
    assert [(c["plex_source_tier"], c["plex_count"]) for c in renamed] == [("web", 12), (None, 0)]
    assert renamed[0]["_plex_starts"] == {1: 13}
    assert "777002" in warmed

    # Title fallback on unmapped subject with episode_count=12 -> trims to 1..12 (BD, not mixed)
    title_card = {
        "subject_id": 88099,
        "title": "Split Cour Show",
        "original_title": "Split Cour Show",
        "date": "2023-04-01",
        "type": "TV",
        "episode_count": 12,
    }
    _, marked3 = annotate(tmp_path, cfg, [title_card])
    assert marked3[0]["plex_source_tier"] == "bd"
    assert marked3[0]["plex_count"] == 12


@pytest.mark.integration
def test_overlapping_libraries_dvd_order_and_partial_guid(tmp_path, monkeypatch):
    """Overlapping libraries on one physical file never produce mixed; DVD ordering blocks TMDB aired numbers;
    partial episode GUIDs do not suppress number fallback for siblings lacking GUIDs."""
    from backend.catalog.plex_matches import annotate

    shared_file = "/media/anime/BD/Show - S01E01.mkv"
    work_all = {
        "kind": "tv",
        "section_key": "1",
        "section_locations": ["/media/anime"],
        "ids": ["tmdb:900001"],
        "titles": ["Same Show"],
        "year": "2023",
        "seasons": {"1": [1]},
        "season_ep_parts": {"1": {"1": [[shared_file, "unknown", "unknown"]]}},
        "episode_ids": {},
    }
    work_bd = {
        "kind": "tv",
        "section_key": "2",
        "section_locations": ["/media/anime/BD"],
        "ids": ["tmdb:900001"],
        "titles": ["Same Show"],
        "year": "2023",
        "seasons": {"1": [1]},
        "season_ep_parts": {"1": {"1": [[shared_file, "unknown", "unknown"]]}},
        "episode_ids": {},
    }
    monkeypatch.setattr(
        plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [work_all, work_bd])
    )
    cfg = {"mode": "demo", "plex_section_tiers": {"1": "web", "2": "bd"}}
    card_3303 = {
        "subject_id": 3303,
        "title": "星路观察局",
        "original_title": "",
        "date": "2023-04-01",
        "type": "TV",
    }
    _, marked = annotate(tmp_path, cfg, [card_3303])
    # More specific library (/media/anime/BD) resolves conflict on the same file -> BD, NEVER mixed
    assert marked[0]["plex_source_tier"] == "bd"
    assert marked[0]["plex_source_reason"] == "plex_section"

    # Title fallback deduplicates two libraries that share external IDs (tmdb:900001)
    title_only = {
        "subject_id": 99991,
        "title": "Same Show",
        "original_title": "Same Show",
        "date": "2023-04-01",
        "type": "TV",
    }
    _, marked_title = annotate(tmp_path, cfg, [title_only])
    assert marked_title[0]["plex_downloaded"] is True
    assert marked_title[0]["plex_source_tier"] == "bd"

    # DVD-ordered Plex show does NOT match TMDB aired community proposals by number
    work_dvd = {
        **work_bd,
        "show_ordering": "tvdbDvd",
    }
    monkeypatch.setattr(
        plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [work_dvd])
    )
    _, marked_dvd = annotate(tmp_path, cfg, [card_3303])
    assert marked_dvd[0]["plex_downloaded"] is False

    # Partial episode GUIDs: E01 has tmdb:1001 (BD), E02 lacks GUID (WEB) -> BOTH matched cleanly
    work_partial = {
        "kind": "tv",
        "section_key": "1",
        "section_locations": ["/media"],
        "ids": ["tmdb:900001"],
        "titles": ["Show"],
        "year": "2023",
        "seasons": {"1": [1, 2]},
        "season_ep_parts": {
            "1": {
                "1": [["/media/e1.mkv", "bd", "lossless_audio"]],
                "2": [["/media/e2.mp4", "web", "mp4_hardsub"]],
            }
        },
        "episode_ids": {"tmdb:1001": [1, 1]},
    }
    monkeypatch.setattr(
        plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [work_partial])
    )
    with db_at(tmp_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO decisions(
                   namespace, subject, provider, ordering, kind, work_id, scope, action, work, checked
               ) VALUES('demo', 3303, 'tmdb', 'aired', 'tv', '900001', 's1', 'confirm', ?, ?)""",
            (
                json.dumps({"external_ids": {}}),
                json.dumps([["S01E01", "1001", "Ep 1"], ["S01E02", "1002", "Ep 2"]]),
            ),
        )
    _, marked_partial = annotate(tmp_path, {"mode": "demo"}, [card_3303])
    assert marked_partial[0]["plex_count"] == 2
    assert marked_partial[0]["plex_source_tier"] == "mixed"


@pytest.mark.integration
def test_flat_shared_show_folder_and_explicit_priority_rss_isolation(tmp_path):
    """Flat shared show folders never bleed across seasons; explicit markers beat weak tags;
    weak heuristics (FLAC/group) never alter RSS BD-blocking or has_bd_or_disc_source."""
    from backend.tracking import rules as tracking_rules

    # P1-7 & P2-3 & P2-5 & P2-14
    assert ledger.classify_release_source("Group Show [BDRip][简中内嵌].mkv") == "bd"
    assert ledger.has_bd_or_disc_source("Group Show [BDRip][简中内嵌].mkv") is True
    # 写在末尾、自己带连字符的组名和方括号里的一样认得出。
    assert ledger.classify_release_source("Show.S01E01.1080p-VCB-Studio.mkv") == "bd"

    assert ledger.classify_release_source("Show [1080p FLAC].mkv") == "bd"
    assert ledger.classify_release_source("Show [1080p FLAC].mkv", explicit_only=True) == "unknown"
    assert ledger.has_bd_or_disc_source("Show [1080p FLAC].mkv") is False
    assert ledger.classify_source_text("/Show [WEB-DL]/[VCB-Studio] 01.mkv") == "web"
    assert ledger.classify_release_source("[Baha] Show 01.mkv") == "web"
    assert plex.path_under_prefix("/mnt/anime/a.mkv", "/mnt/Anime") is False
    assert plex.path_under_prefix("D:\\Anime\\a.mkv", "d:\\anime") is True
    # Bounded O(n) check on adversarial repeated tokens
    long_title = "Show " + ("1080p-" * 200) + "SubsPlease.mkv"
    assert ledger.classify_release_source(long_title) in {"web", "unknown"}

    # RSS rule check: explicit BDRip+简中内嵌 blocked; weak 1080p FLAC NOT blocked as BD
    sub = {"id": "s1", "rules": {}, "episode_offset": 0, "start_episode": 1, "skip_specials": True}
    col = {"work": {"kind": "tv"}, "targets": [{"key": "S01E01", "season": 1, "episode": 1}]}
    res_bd = tracking_rules.evaluate_item(
        {"title": "[Group] Show - 01 [BDRip][简中内嵌].mkv"}, sub, col
    )
    assert res_bd["verdict"] == "skipped_bd_source"
    res_flac = tracking_rules.evaluate_item(
        {"title": "[Group] Show - 01 [1080p FLAC].mkv"}, sub, col
    )
    assert res_flac["verdict"] != "skipped_bd_source"

    # P1-6: Flat shared show folder /[VCB-Studio] Show/S02E01.mp4 must NOT inherit BD
    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        state["episodes"]["1"] = [
            {
                "ratingKey": "601",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"container": "mkv", "audioCodec": "flac", "Part": [{"id": 1, "exists": 1, "file": "/media/TV Shows/[VCB-Studio] Show/S01E01.mkv"}]}],
            },
            {
                "ratingKey": "602",
                "grandparentRatingKey": "100",
                "parentIndex": 2,
                "index": 1,
                "Media": [
                    {
                        "container": "mp4",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "id": 2,
                                "exists": 1,
                                "file": "/media/TV Shows/[VCB-Studio] Show/S02E01.mp4",
                                "Stream": [
                                    {"streamType": 1, "codec": "h264"},
                                    {"streamType": 2, "codec": "aac"},
                                ],
                            }
                        ],
                    }
                ],
            },
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"
        client.put(
            "/api/discovery/3101/matches",
            json={
                "provider": "tmdb",
                "kind": "tv",
                "source_id": "900001",
                "order": "aired",
                "keys": ["S02E01"],
                "action": "confirm",
            },
        ).raise_for_status()
        cards_2026 = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2026&months=10,11,12").json()["items"]
        }
        assert cards_2026[3101]["library_source"] == "web"
        assert cards_2026[3101]["library_source_reason"] == "mp4_hardsub"


@pytest.mark.integration
def test_remote_plex_tracking_root_and_media_codecs_v1_migration_and_idempotency(tmp_path):
    """End-to-end plex_tracking_root via PUT /api/settings, accurate codec/part reasons,
    true 6-column legacy v1 plex.sqlite3 migration, stream_cache failure resilience, and idempotent overrides."""
    # 1. True legacy 6-column plex.sqlite3 (user_version=0, no sections/schema_version/config_hash)
    legacy_dir = tmp_path / "legacy_v1"
    legacy_dir.mkdir()
    with closing(sqlite3.connect(legacy_dir / "plex.sqlite3")) as conn, conn:
        conn.execute(
            """CREATE TABLE library (
                   server TEXT PRIMARY KEY, updated REAL DEFAULT 0, attempted REAL DEFAULT 0,
                   error TEXT DEFAULT '', counts TEXT DEFAULT '{}', works TEXT DEFAULT '[]'
               )"""
        )
        conn.execute(
            "INSERT INTO library VALUES('srv1', 100.0, 100.0, '', '{}', '[]')"
        )
    with closing(plex._db(legacy_dir)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(library)").fetchall()}
        assert {"sections", "schema_version", "config_hash"} <= cols
        assert conn.execute("SELECT server FROM library").fetchone()[0] == "srv1"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert "item_revision" in {row[1] for row in conn.execute("PRAGMA table_info(watch)")}
        assert "ix_watch_parent" in {row[1] for row in conn.execute("PRAGMA index_list(watch)")}

    # 2. P2-2 (stacked CD1+CD2 in 1 Media) & P2-4 (codec/subtitle accuracy) & P2-8 (infinite bitrate)
    stacked = {
        "ratingKey": "901",
        "Media": [
            {
                "container": "mkv",
                "audioCodec": "aac",
                "bitrate": "inf",
                "Part": [
                    {"id": 1, "exists": 1, "file": "/movies/Film [BDRip 1080p] CD1.mkv"},
                    {
                        "id": 2,
                        "exists": 1,
                        "file": "/movies/Film CD2.mkv",
                        "Stream": [{"streamType": 1, "codec": "hevc"}, {"streamType": 2, "codec": "aac"}, {"streamType": 3, "codec": "ass"}],
                    },
                ],
            }
        ],
    }
    t_stack, r_stack, _ = plex._item_classify(stacked)
    assert (t_stack, r_stack) == ("bd", "filename_bd")

    assert plex._classify_audio_codec("dca-ma") == "lossless_audio"
    assert plex._classify_audio_codec("dca", "hra") == "bd_audio"
    vobsub_tier, vobsub_reason = plex._classify_part_streams(
        {"container": "mkv"},
        {"container": "mkv", "Stream": [{"streamType": 1, "codec": "h264"}, {"streamType": 3, "codec": "vobsub"}]},
    )
    assert (vobsub_tier, vobsub_reason) == ("bd", "bitmap_subtitle")
    mp4_ext_tier, mp4_ext_reason = plex._classify_part_streams(
        {"container": "mp4"},
        {"container": "mp4", "Stream": [{"streamType": 1, "codec": "h264"}, {"streamType": 3, "codec": "srt", "key": "/streams/1"}]},
    )
    assert (mp4_ext_tier, mp4_ext_reason) == ("web", "lossy_stream_web")
    mp4_soft_tier, mp4_soft_reason = plex._classify_part_streams(
        {"container": "mp4"},
        {"container": "mp4", "Stream": [{"streamType": 1, "codec": "h264"}, {"streamType": 3, "codec": "mov_text"}]},
    )
    assert (mp4_soft_tier, mp4_soft_reason) == ("web", "mp4_softsub")

    # 3. End-to-end plex_tracking_root + P2-1 per-episode reason isolation + P2-7 cache + P2-13 idempotency + P2-17 URL switch
    with (
        rich_plex_server() as (base, state),
        TestClient(create_app(tmp_path / "app", "demo", start_worker=False)) as client,
    ):
        state["episodes"]["1"] = [
            # Cour 1 E01 in remote Plex tracking root -> web (tracking_root)
            {
                "ratingKey": "701",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 1,
                "Media": [{"container": "mkv", "audioCodec": "aac", "Part": [{"id": 1, "exists": 1, "file": "/remote/tracking/Show/S01E01.mkv"}]}],
            },
            # Cour 2 E07 MP4 hardsub (must NOT inherit Cour 1's tracking_root reason!)
            {
                "ratingKey": "707",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 7,
                "Media": [
                    {
                        "container": "mp4",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "id": 7,
                                "exists": 1,
                                "file": "/media/TV Shows/Show/S01E07.mp4",
                                "Stream": [{"streamType": 1, "codec": "h264"}, {"streamType": 2, "codec": "aac"}],
                            }
                        ],
                    }
                ],
            },
            # Cour 2 E08 MKV with PGS fetched via /library/metadata
            {
                "ratingKey": "708",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 8,
                "Media": [{"container": "mkv", "audioCodec": "aac", "Part": [{"id": 8, "exists": 1, "size": 12345, "file": "/media/TV Shows/Show/S01E08.mkv"}]}],
            },
        ]
        state["metadata"] = {
            "708": {
                "ratingKey": "708",
                "Media": [
                    {
                        "container": "mkv",
                        "audioCodec": "aac",
                        "Part": [
                            {
                                "id": 8,
                                "exists": 1,
                                "size": 12345,
                                "file": "/media/TV Shows/Show/S01E08.mkv",
                                "Stream": [
                                    {"streamType": 1, "codec": "hevc"},
                                    {"streamType": 2, "codec": "aac"},
                                    {"streamType": 3, "codec": "pgs"},
                                ],
                            }
                        ],
                    }
                ],
            }
        }
        # Reject invalid plex_tracking_root
        assert client.put("/api/settings", json={"plex_tracking_root": "relative/dir"}).status_code == 422
        assert client.put("/api/settings", json={"plex_tracking_root": "/"}).status_code == 422

        save = client.put(
            "/api/settings",
            json={
                "plex_url": base,
                "plex_token": state["auth"],
                "plex_tracking_root": "/remote/tracking",
            },
        )
        assert save.status_code == 200, save.text
        assert settled(client)["state"] == "ready"

        cards = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023").json()["items"]
        }
        assert cards[3303]["library_source"] == "web"
        assert cards[3303]["library_source_reason"] == "tracking_root"
        # Cour 2 has E07 (web mp4_hardsub) + E08 (bd pgs_subtitle) -> mixed
        assert cards[3304]["library_source"] == "mixed"

        # Now drop E08 and check Cour 2 E07 alone does NOT inherit Cour 1's tracking_root reason (P2-1)
        state["episodes"]["1"] = [state["episodes"]["1"][0], state["episodes"]["1"][1]]
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"
        cards_no_e08 = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023").json()["items"]
        }
        assert cards_no_e08[3304]["library_source"] == "web"
        assert cards_no_e08[3304]["library_source_reason"] == "mp4_hardsub"

        # Re-add E08 and fail /library/metadata with 500 -> stream_cache preserves PGS BD (P2-7)!
        state["episodes"]["1"].append(
            {
                "ratingKey": "708",
                "grandparentRatingKey": "100",
                "parentIndex": 1,
                "index": 8,
                "Media": [{"container": "mkv", "audioCodec": "aac", "Part": [{"id": 8, "exists": 1, "size": 12345, "file": "/media/TV Shows/Show/S01E08.mkv"}]}],
            }
        )
        state["metadata_status"] = 500
        client.post("/api/plex/sync").raise_for_status()
        assert settled(client)["state"] == "ready"
        cards_cached = {
            c["subject_id"]: c
            for c in client.get("/api/discovery?year=2023").json()["items"]
        }
        assert cards_cached[3304]["library_source"] == "mixed"

        # P2-13: Repeated same-value override PUT is idempotent (only 1 activity entry)
        assert client.put("/api/discovery/3304/source-tier", json={"tier": "bd"}).status_code == 200
        assert client.put("/api/discovery/3304/source-tier", json={"tier": "bd"}).status_code == 200
        ov_events = [
            ev
            for ev in client.get("/api/activity").json()["items"]
            if ev["label"] == "调整片源标注"
        ]
        assert len(ov_events) == 1

        # P2-17: Switching plex_url clears plex_section_tiers even if stale map sent in same PUT
        client.put("/api/settings", json={"plex_section_tiers": {"1": "bd"}}).raise_for_status()
        with rich_plex_server() as (other, _):
            switched = client.put(
                "/api/settings",
                json={"plex_url": other, "plex_section_tiers": {"1": "bd"}},
            )
            assert switched.status_code == 200
            assert switched.json()["plex_section_tiers"] == {}
            assert settled(client)["state"] == "error"

