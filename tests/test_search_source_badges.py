"""作品搜索结果携带已入库 BD/WEB 片源状态（Plex、本应用台账与手动标注）。"""

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.library import Library
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from tests.plex_fixtures import settled
from tests.test_plex import plex_server

pytestmark = pytest.mark.integration


def _episode(n, path, season=1):
    return {
        "ratingKey": f"{season}{n:02d}",
        "grandparentRatingKey": "1",
        "parentIndex": season,
        "index": n,
        "Media": [{"Part": [{"exists": 1, "file": path}]}],
    }


def _states(client, provider="tmdb", q="星轨"):
    response = client.get("/api/works", params={"q": q, "provider": provider})
    assert response.status_code == 200, response.text
    return {
        (item["kind"], item["source_id"]): item["library_state"]
        for item in response.json()["items"]
    }


def test_search_results_carry_plex_source_tier_and_follow_manual_override(tmp_path):
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        before = _states(client)
        assert before[("tv", "900001")]["in_library"] is False
        assert before[("tv", "900001")]["library_source"] is None

        state["episodes"] = [
            _episode(1, "/media/TV/Hoshi/[VCB-Studio] Hoshi [BDRip 1080p]/Hoshi - S01E01.mkv"),
            _episode(2, "/media/TV/Hoshi/[VCB-Studio] Hoshi [BDRip 1080p]/Hoshi - S01E02.mkv"),
            # 特典的 WEB 片源不把正片拉成 BD/WEB 混合。
            _episode(1, "/media/TV/Hoshi/Specials/Hoshi - S00E01 [WEB-DL 1080p].mp4", season=0),
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"

        tmdb = _states(client)
        show = tmdb[("tv", "900001")]
        assert show["in_library"] is True and show["plex_downloaded"] is True
        assert show["library_source"] == "bd"
        assert show["library_source_reason"] == "filename_bd"
        assert show["library_count"] == 2
        # Plex 里的电影没有可识别的片源特征：已入库，片源待确认。
        assert tmdb[("movie", "900002")]["in_library"] is True
        assert tmdb[("movie", "900002")]["library_source"] == "unknown"
        assert tmdb[("tv", "900003")]["in_library"] is False

        # TVDB 结果通过外部 TMDB ID 对上同一部 Plex 剧集。
        assert _states(client, "tvdb")[("tv", "810001")]["library_source"] == "bd"

        # 条目 3301 整季映射到 900001 S01：手动标注 WEB 后搜索结果随之变化。
        client.put(
            "/api/discovery/3301/source-tier", json={"tier": "web"}
        ).raise_for_status()
        overridden = _states(client)[("tv", "900001")]
        assert overridden["library_source"] == "web"
        assert overridden["library_source_reason"] == "manual"

        client.put(
            "/api/discovery/3301/source-tier", json={"tier": "auto"}
        ).raise_for_status()
        assert _states(client)[("tv", "900001")]["library_source"] == "bd"


def test_search_results_use_app_ledger_and_merge_with_plex(tmp_path):
    with (
        plex_server() as (base, state),
        TestClient(create_app(tmp_path, "demo", start_worker=False)) as client,
    ):
        lib: Library = client.app.state.library
        work = {
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "900001",
            "title": "星轨档案",
            "original_title": "星軌の記録",
            "year": "2023",
        }
        targets = [
            {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"Ep {n}"}
            for n in (3, 4)
        ]
        collection = lib.create(work, "aired", targets, {}, kind="archive", lifecycle="archived")
        with operations_db(lib.folder) as db:
            for key in ("S01E03", "S01E04"):
                ledger.record_installed_version(
                    db, collection["id"], key, source=f"/dl/{key}.mp4", dest=f"/tv/{key}.mp4", tier="web"
                )

        # 未连接 Plex：仅凭本应用入库台账识别为 WEB。
        local_only = _states(client)[("tv", "900001")]
        assert local_only["in_library"] is True
        assert local_only["plex_downloaded"] is False
        assert local_only["library_source"] == "web"
        assert local_only["library_count"] == 2

        # Plex 另有 BD 剧集：同一部作品汇总为 BD/WEB 混合。
        state["episodes"] = [
            _episode(1, "/media/TV/Hoshi/[VCB-Studio] Hoshi [BDRip 1080p]/Hoshi - S01E01.mkv"),
        ]
        client.put(
            "/api/settings", json={"plex_url": base, "plex_token": state["auth"]}
        ).raise_for_status()
        assert settled(client)["state"] == "ready"
        merged = _states(client)[("tv", "900001")]
        assert merged["library_source"] == "mixed"
        assert merged["library_count"] == 3


def test_split_cour_override_only_covers_its_own_cour(tmp_path, monkeypatch):
    """A season-only community mapping of half a season never spreads an override over it."""
    import json

    from backend import plex
    from backend.catalog import matching
    from backend.catalog.common import db_at
    from backend.catalog.work_library import works_library_states

    monkeypatch.setattr(matching, "_update_background", lambda *a, **kw: None)
    show = {
        "kind": "tv",
        "section_key": "1",
        "ids": ["tmdb:777001"],
        "titles": ["Split Cour Show"],
        "year": "2023",
        "seasons": {"1": list(range(1, 25))},
        "season_ep_parts": {
            "1": {
                str(i): [[f"/tv/Show/S01E{i:02d}.mkv", "bd", "lossless_audio"]]
                for i in range(1, 25)
            }
        },
        "episode_ids": {},
    }
    monkeypatch.setattr(
        plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [show])
    )
    cards = [
        {
            "subject_id": sid,
            "title": title,
            "original_title": title,
            "date": date,
            "type": "TV",
            "episode_count": 12,
        }
        for sid, title, date in (
            (88001, "Split Cour Show", "2023-04-01"),
            (88002, "Split Cour Show Part 2", "2024-01-01"),
        )
    ]
    with db_at(tmp_path) as conn:
        conn.execute(
            "INSERT INTO years VALUES(?,?,?,?,?)",
            ("live", 2023, "test", 0, json.dumps(cards, ensure_ascii=False)),
        )
        for card in cards:
            conn.execute(
                "INSERT OR REPLACE INTO community VALUES(?,?)",
                (
                    card["subject_id"],
                    json.dumps({"targets": [{"type": "tv", "id": 777001, "season": 1}]}),
                ),
            )
        # 上半季手动标成 WEB：只改第 1-12 集，下半季仍是 Plex 识别的 BD。
        conn.execute(
            "INSERT INTO source_overrides VALUES('live', 88001, 'web', 0)"
        )
    work = {"provider": "tmdb", "kind": "tv", "source_id": "777001", "external_ids": {}}
    [state] = works_library_states(tmp_path, {"mode": "live", "tmdb_token": "tok"}, [work])
    assert state["library_count"] == 24
    assert state["library_source"] == "mixed"
