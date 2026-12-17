"""Plex shows numbered by TheTVDB match community TMDB mappings through episode GUIDs."""

import json
import threading
import time

import pytest

from backend import plex
from backend.catalog import matching, plex_matches
from backend.catalog.common import compact, db_at

TMDB_ID = 280906


def _work(positions, ordering="tvdbAiring", tier="web"):
    """A Plex show whose episodes sit at ``positions`` = {(plex season, ep): tmdb episode id}."""
    seasons, parts, episode_ids = {}, {}, {}
    for (season, ep), epid in positions.items():
        seasons.setdefault(str(season), []).append(ep)
        parts.setdefault(str(season), {})[str(ep)] = [
            [f"/tv/Show/S{season:02}E{ep:02}.mkv", tier, f"filename_{tier}"]
        ]
        if epid is not None:
            episode_ids[f"tmdb:{epid}"] = [season, ep]
    work = {
        "kind": "tv",
        "section_key": "31",
        "section_locations": ["/tv"],
        "ids": [f"tmdb:{TMDB_ID}", "tvdb:447951"],
        "titles": ["灰色：幻影扳机"],
        "year": "2025",
        "seasons": {s: sorted(eps) for s, eps in seasons.items()},
        "season_ep_parts": parts,
        "episode_ids": episode_ids,
        "rating_key": "77",
    }
    if ordering:
        work["show_ordering"] = ordering
    return work


def _tmdb_rows(layout):
    """TMDB episode rows for ``layout`` = {season: count}; episode ids are season*1000+ep."""
    return [
        {
            "key": f"S{s:02}E{e:02}",
            "season": s,
            "episode": e,
            "provider_episode_id": str(s * 1000 + e),
            "date": f"{2024 + s}-01-0{min(e, 9)}",
        }
        for s, count in layout.items()
        for e in range(1, count + 1)
    ]


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(matching, "_update_background", lambda *a, **kw: None)
    warmed = []
    monkeypatch.setattr(
        plex_matches, "_warm_tmdb_episodes", lambda config, ids: warmed.append(set(ids))
    )
    cfg = {"mode": "live", "tmdb_token": "tok", "data_dir": tmp_path}

    def setup(work, targets, subject=371829, rows=None, updated=None, watch=None):
        monkeypatch.setattr(
            plex, "snapshot", lambda *a, **kw: ({"state": "ready", "updated": 0}, [work])
        )
        monkeypatch.setattr(plex, "watch_index", lambda *a, **kw: watch or {})
        with db_at(tmp_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO community VALUES(?,?)",
                (subject, json.dumps({"targets": targets})),
            )
            if rows is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata_cache VALUES(?,?,?,?)",
                    (
                        plex_matches._credential_hash(cfg),
                        compact(["episodes", "tmdb", "tv", str(TMDB_ID), "aired"]),
                        compact(rows),
                        time.time() if updated is None else updated,
                    ),
                )

    def run(card):
        warmed.clear()
        return plex_matches.annotate(tmp_path, cfg, [card])[1][0]

    return setup, run, warmed


def _card(subject=371829, date="2025-01-01", count=13):
    return {
        "subject_id": subject,
        "title": "灰色：幻影扳机",
        "original_title": "グリザイア：ファントムトリガー",
        "date": date,
        "type": "TV",
        "episode_count": count,
    }


def test_tvdb_ordered_show_matches_through_episode_guids(live):
    setup, run, warmed = live
    work = _work({(1, e): 1000 + e for e in range(1, 14)})
    setup(work, [{"type": "tv", "id": TMDB_ID, "season": 1}], rows=_tmdb_rows({1: 13}))

    card = run(_card())

    assert card["plex_downloaded"] is True
    assert card["plex_count"] == 13
    assert card["plex_source_tier"] == "web"
    assert card["_plex_starts"] == {1: 1}
    assert warmed == [set()]


def test_tvdb_merged_season_maps_tmdb_second_season_by_guid(live):
    """TheTVDB runs TMDB's season 2 on as S01E14-E26; only those files count for season 2."""
    setup, run, _ = live
    positions = {(1, e): 1000 + e for e in range(1, 14)}
    positions.update({(1, 13 + e): 2000 + e for e in range(1, 14)})
    watched_at_plex = {(1, 14): {"watched": True}, (1, 2): {"watched": True}}
    setup(
        _work(positions),
        [{"type": "tv", "id": TMDB_ID, "season": 2}],
        subject=500002,
        rows=_tmdb_rows({1: 13, 2: 13}),
        watch={"77": watched_at_plex},
    )

    card = run(_card(subject=500002, date="2026-01-01"))

    assert card["plex_count"] == 13
    assert set(card["_plex_slot_tiers"]) == {(2, e) for e in range(1, 14)}
    files = {f for files in card["_plex_slot_files"].values() for f, _, _ in files}
    assert files == {f"/tv/Show/S01E{e:02}.mkv" for e in range(14, 27)}
    # Plex's watch state is read at its own position (S01E14), reported as TMDB's S02E01.
    assert card["plex_watched"] == 1
    assert card["_plex_watched_slots"] == [(2, 1)]
    assert card["_plex_starts"] == {2: 1}


def test_tvdb_ordered_show_without_cached_episode_list_waits_for_prefetch(live):
    setup, run, warmed = live
    setup(_work({(1, e): 1000 + e for e in range(1, 14)}), [{"type": "tv", "id": TMDB_ID, "season": 1}])

    card = run(_card())

    assert card["plex_downloaded"] is False
    assert warmed == [{str(TMDB_ID)}]


def test_stale_episode_list_still_matches_and_is_refreshed(live):
    setup, run, warmed = live
    setup(
        _work({(1, e): 1000 + e for e in range(1, 14)}),
        [{"type": "tv", "id": TMDB_ID, "season": 1}],
        rows=_tmdb_rows({1: 13}),
        updated=time.time() - 2 * 86400,
    )

    card = run(_card())

    assert card["plex_count"] == 13
    assert warmed == [{str(TMDB_ID)}]


def test_tvdb_ordered_episodes_without_tmdb_guid_are_not_guessed_by_number(live):
    setup, run, _ = live
    setup(
        _work({(1, e): None for e in range(1, 14)}),
        [{"type": "tv", "id": TMDB_ID, "season": 1}],
        rows=_tmdb_rows({1: 13}),
    )

    assert run(_card())["plex_downloaded"] is False


def test_tvdb_ordered_partial_guids_count_only_bridged_episodes(live):
    setup, run, _ = live
    positions = {(1, e): (1000 + e if e <= 10 else None) for e in range(1, 14)}
    setup(_work(positions), [{"type": "tv", "id": TMDB_ID, "season": 1}], rows=_tmdb_rows({1: 13}))

    assert run(_card())["plex_count"] == 10


def test_tvdb_ordered_explicit_episode_range(live):
    setup, run, _ = live
    setup(
        _work({(1, e): 1000 + e for e in range(1, 25)}),
        [{"type": "tv", "id": TMDB_ID, "season": 1, "episode": 13, "episodeEnd": 24}],
        subject=500013,
        rows=_tmdb_rows({1: 24}),
    )

    card = run(_card(subject=500013, date="2025-04-01", count=12))

    assert set(card["_plex_slot_tiers"]) == {(1, e) for e in range(13, 25)}
    assert card["_plex_starts"] == {1: 13}


def test_tvdb_ordered_whole_season_keeps_split_cour_guard(live):
    """TMDB's season holds 24 episodes but the entry has 12: the first cour takes 1-12 only."""
    setup, run, _ = live
    setup(
        _work({(1, e): 1000 + e for e in range(1, 25)}),
        [{"type": "tv", "id": TMDB_ID, "season": 1}],
        rows=_tmdb_rows({1: 24}),
    )

    card = run(_card(count=12))

    assert set(card["_plex_slot_tiers"]) == {(1, e) for e in range(1, 13)}


def test_tmdb_ordered_show_still_matches_by_number(live):
    setup, run, warmed = live
    setup(_work({(1, e): None for e in range(1, 14)}, ordering=""), [{"type": "tv", "id": TMDB_ID, "season": 1}])

    card = run(_card())

    assert card["plex_count"] == 13
    assert warmed == [set()]


def test_prefetch_fetches_once_and_backs_off_after_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(plex_matches, "BACKGROUND", True)
    monkeypatch.setattr(plex_matches, "_warm_failed", {})
    monkeypatch.setattr(plex_matches, "_warm_inflight", set())
    calls, release = [], threading.Event()

    def fetch(config, provider, kind, source_id, order):
        calls.append((provider, kind, source_id, order))
        release.wait(5)
        raise plex_matches.CatalogError("TMDB 超时", 502)

    monkeypatch.setattr(plex_matches.metadata, "get_episodes", fetch)
    cfg = {"mode": "live", "tmdb_token": "tok", "data_dir": str(tmp_path)}

    plex_matches._warm_tmdb_episodes(cfg, {"280906"})
    plex_matches._warm_tmdb_episodes(cfg, {"280906"})  # already queued
    release.set()
    deadline = time.monotonic() + 5
    while plex_matches._warm_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    plex_matches._warm_tmdb_episodes(cfg, {"280906"})  # failed recently: wait
    time.sleep(0.05)

    assert calls == [("tmdb", "tv", "280906", "aired")]
    assert (str(tmp_path), "280906") in plex_matches._warm_failed


def test_prefetch_needs_a_cache_and_a_token(tmp_path, monkeypatch):
    monkeypatch.setattr(plex_matches, "BACKGROUND", True)
    queued = []
    monkeypatch.setattr(plex_matches._warm_queue, "put", queued.append)

    plex_matches._warm_tmdb_episodes({"tmdb_token": "tok"}, {"1"})
    plex_matches._warm_tmdb_episodes({"data_dir": str(tmp_path)}, {"1"})

    assert queued == []
