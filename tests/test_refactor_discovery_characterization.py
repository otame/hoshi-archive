"""拆分海报墙长函数前的特征测试：钉住 _attach_library_state 与 listed 的现有行为。"""

import json
import re
import sqlite3
from types import SimpleNamespace

import pytest

from backend.catalog import discovery, fixtures, matching
from backend.catalog.common import CatalogError, db_at
from backend.media import ledger

DEMO = {"mode": "demo"}


def _library(folder, collections):
    """A stand-in Library whose store answers the two collection queries from memory."""
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute(
        """CREATE TABLE collections(
               id TEXT PRIMARY KEY, kind TEXT, lifecycle TEXT, state TEXT, cancelled INTEGER,
               link_source TEXT, work TEXT, ordering TEXT, targets TEXT, library_root TEXT,
               report TEXT)"""
    )
    for col in collections:
        row = {
            "kind": "archive",
            "lifecycle": "collecting",
            "state": "active",
            "cancelled": 0,
            "link_source": None,
            "ordering": "aired",
            "library_root": "",
            "report": {},
            "targets": [],
            **col,
        }
        con.execute(
            "INSERT INTO collections VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["id"],
                row["kind"],
                row["lifecycle"],
                row["state"],
                row["cancelled"],
                row["link_source"],
                json.dumps(row["work"]),
                row["ordering"],
                json.dumps(row["targets"]),
                row["library_root"],
                json.dumps(row["report"]),
            ),
        )
    queries = []

    def all_rows(sql, args=()):
        queries.append((" ".join(sql.split()), tuple(args)))
        return con.execute(sql, args).fetchall()

    return SimpleNamespace(folder=folder, store=SimpleNamespace(all=all_rows), queries=queries)


@pytest.fixture
def summaries(monkeypatch):
    table = {}
    calls = []

    def fake(data_dir, collections, *, roots=()):
        calls.append(
            {
                "data_dir": data_dir,
                "collections": sorted(collections, key=lambda c: c["id"]),
                "roots": list(roots),
            }
        )
        return {c["id"]: table[c["id"]] for c in collections if c["id"] in table}

    monkeypatch.setattr(ledger, "collection_library_summaries", fake)
    return SimpleNamespace(table=table, calls=calls)


def _summary(tiers=None, *, published=None, source_tier=None, dests=None):
    tiers = dict(tiers or {})
    return {
        "installed_keys": sorted(tiers),
        "published_count": len(tiers) if published is None else published,
        "source_tier": source_tier,
        "episode_tiers": tiers,
        "episode_dests": dests if dests is not None else {k: f"/lib/{k}.mkv" for k in tiers},
    }


def _tv(source_id, title, year, **extra):
    return {"provider": "tmdb", "kind": "tv", "source_id": source_id, "title": title, "year": year, **extra}


def _eps(season, first, last):
    return [{"key": f"S{season:02d}E{n:02d}", "season": season, "episode": n} for n in range(first, last + 1)]


def _confirm(root, subject, work_id, keys):
    with db_at(root) as con:
        con.execute(
            """INSERT INTO decisions(namespace, subject, provider, ordering, kind, work_id, scope,
                                     action, work, checked)
               VALUES('demo',?,'tmdb','aired','tv',?,'','confirm','{}',?)""",
            (subject, work_id, json.dumps([[k, True] for k in keys])),
        )


def _override(root, subject, tier):
    with db_at(root) as con:
        con.execute("INSERT INTO source_overrides VALUES('demo',?,?,0)", (subject, tier))


def _state(card, *, in_library=False, source=None, auto=None, override=None, reason=None, count=None, badge=None):
    out = {
        **card,
        "in_library": in_library,
        "library_source": source,
        "library_source_auto": auto,
        "library_source_override": override,
        "library_source_reason": reason,
        "library_source_count": count,
    }
    if badge is not None:
        out["archive_badge"] = badge
    return out


def _badge(cid, *, published, total, source_tier, kind="archive", lifecycle="collecting"):
    return {
        "collection_id": cid,
        "kind": kind,
        "lifecycle": lifecycle,
        "published": published,
        "total": total,
        "source_tier": source_tier,
    }


def test_empty_cards_short_circuit(tmp_path, summaries):
    lib = _library(tmp_path / "lib", [])
    assert discovery._attach_library_state(tmp_path / "data", [], DEMO, lib) == []
    assert lib.queries == []
    assert summaries.calls == []


def test_unbound_movie_matches_by_alias_and_year_but_not_tv_or_ambiguous(tmp_path, summaries):
    root = tmp_path / "data"
    lib = _library(
        tmp_path / "lib",
        [
            {
                "id": "m1",
                "lifecycle": "archived",
                "work": {
                    "provider": "tmdb",
                    "kind": "movie",
                    "source_id": "501",
                    "title": "Star Movie",
                    "original_title": "!!!",
                    "year": "2024",
                    "aliases": ["星之电影"],
                },
                "targets": [{"key": "movie"}],
                "library_root": "/lib/movies",
                "report": {"progress": {"total": 1}},
            },
            {
                "id": "m2",
                "work": {"provider": "tmdb", "kind": "movie", "source_id": "801", "title": "Twin", "year": "2024"},
                "targets": [{"key": "movie"}],
            },
            {
                "id": "m3",
                "work": {"provider": "tmdb", "kind": "movie", "source_id": "802", "title": "Twin", "year": "2024-05-01"},
                "targets": [{"key": "movie"}],
            },
            {
                "id": "m4",
                "work": {"provider": "tmdb", "kind": "movie", "source_id": "803", "title": "No Year"},
                "targets": [{"key": "movie"}],
            },
        ],
    )
    summaries.table["m1"] = _summary({"movie": "bd"}, source_tier="bd", dests={"movie": "/lib/movies/Star.mkv"})
    summaries.table["m2"] = _summary({"movie": "web"}, source_tier="web")
    cards = [
        {"subject_id": 71001, "title": "星之电影", "original_title": None, "date": "2024-05-01", "type": "Movie"},
        {"subject_id": 71002, "title": "Twin", "date": "2024-01-01", "type": "Movie"},
        {"subject_id": 71003, "title": "Star Movie", "date": "2024-02-01", "type": "TV"},
        {"subject_id": 71004, "title": "No Year", "date": "", "type": "Movie"},
    ]

    out = discovery._attach_library_state(root, cards, DEMO, lib)

    assert out == [
        _state(
            cards[0],
            in_library=True,
            source="bd",
            auto="bd",
            reason="app_ledger",
            count=1,
            badge=_badge("m1", published=1, total=1, source_tier="bd", lifecycle="archived"),
        ),
        _state(cards[1]),
        _state(cards[2]),
        _state(cards[3]),
    ]
    assert [q[0].split(" FROM ")[0] for q in lib.queries] == [
        "SELECT id, kind, lifecycle, state, cancelled, link_source, work, ordering, targets, library_root",
        "SELECT id, report",
    ]
    assert lib.queries[1][1] == ("m1",)
    assert summaries.calls == [
        {
            "data_dir": tmp_path / "lib",
            "collections": [
                {"id": "m1", "kind": "archive", "library_root": "/lib/movies", "report": {"progress": {"total": 1}}}
            ],
            "roots": [],
        }
    ]


def test_unbound_tv_fallback_respects_verified_scope_and_trims_episodes(tmp_path, summaries):
    root = tmp_path / "data"
    _confirm(root, 72001, "600", ["S01E01", "S01E02"])
    lib = _library(
        tmp_path / "lib",
        [
            {
                "id": "t1",
                "work": _tv("600", "Split Cour", "2025"),
                "targets": [*_eps(1, 1, 3), {"key": "SP1", "season": "x"}, {"season": 0}],
                "library_root": "/lib/tv",
                "report": {"progress": {"total": 9}},
            },
            {
                "id": "t2",
                "work": _tv("600", "Split Cour", "2025"),
                "targets": _eps(1, 7, 8),
            },
            {
                "id": "u1",
                "work": _tv("650", "Open Season", "2025", aliases=["", "开放季"]),
                "targets": _eps(1, 1, 2),
                "report": {"progress": {"total": 12}},
            },
            {
                "id": "s2",
                "work": _tv("660", "Second Season", "2025"),
                "targets": [*_eps(1, 1, 1), *_eps(2, 1, 1)],
            },
        ],
    )
    summaries.table["t1"] = _summary(
        {"S01E01": "web", "S01E02": "bd", "S01E03": "bd"},
        published=3,
        source_tier="mixed",
        dests={"S01E01": "/lib/tv/e1.mkv", "S01E02": "/lib/tv/e2.mkv"},
    )
    summaries.table["t2"] = _summary({"S01E07": "bd"}, source_tier="bd")
    summaries.table["u1"] = _summary({"S01E01": "bd", "S01E02": "bd"}, source_tier="bd")
    summaries.table["s2"] = _summary({"S01E01": "bd"}, source_tier="bd")
    cards = [
        {"subject_id": 72001, "title": "Split Cour", "original_title": None, "date": "2025-04-02", "type": "TV"},
        {"subject_id": 72002, "title": "开放季", "date": "2025-07-01", "type": "TV"},
        {"subject_id": 72003, "title": "Second Season", "date": "2025-01-01", "type": "TV"},
    ]

    out = discovery._attach_library_state(root, cards, DEMO, lib)

    assert out == [
        _state(
            cards[0],
            in_library=True,
            source="mixed",
            auto="mixed",
            reason="mixed",
            badge=_badge("t1", published=2, total=2, source_tier="mixed"),
        ),
        _state(
            cards[1],
            in_library=True,
            source="bd",
            auto="bd",
            reason="app_ledger",
            count=2,
            badge=_badge("u1", published=2, total=12, source_tier="bd"),
        ),
        _state(cards[2]),
    ]
    assert lib.queries[1][1] == ("t1", "u1")
    assert [c["id"] for c in summaries.calls[0]["collections"]] == ["t1", "u1"]


def test_rejection_blocks_title_fallback_but_keeps_bound_cour(tmp_path, summaries):
    show = _tv("900001", "Split", "2023")
    film = {**show, "kind": "movie", "source_id": "900002", "title": "Film"}
    cards = [
        {"subject_id": 3303, "title": "Split", "date": "2023-04-01", "type": "TV"},
        {"subject_id": 3202, "title": "Film", "date": "2023-04-01", "type": "Movie"},
    ]
    for card, work in zip(cards, [show, film]):
        sid = card["subject_id"]
        keys = matching.choices(tmp_path, DEMO, sid, "tmdb", "aired")["items"][0]["keys"]
        matching.decide(tmp_path, DEMO, sid, "tmdb", work["kind"], work["source_id"], "aired", keys, "reject")

    rows = [
        {"id": "later", "work": show, "targets": _eps(1, 7, 12)},
        {"id": "film", "work": film, "targets": [{"key": "movie"}]},
    ]
    lib = _library(tmp_path, rows)
    assert discovery._attach_library_state(tmp_path, cards, DEMO, lib) == [_state(c) for c in cards]

    rows.append({"id": "bound", "link_source": "3303", "work": show, "targets": _eps(1, 1, 12)})
    summaries.table["bound"] = _summary({t["key"]: "bd" for t in _eps(1, 1, 12)})
    first = discovery._attach_library_state(tmp_path, cards, DEMO, _library(tmp_path, rows))[0]
    assert first["archive_badge"] == _badge("bound", published=6, total=6, source_tier="bd")


def test_bound_fallback_counts_plex_only_variants_and_manual_overrides(tmp_path, summaries):
    root = tmp_path / "data"
    _override(root, 73006, "web")
    _override(root, 73007, "bd")
    lib = _library(
        tmp_path / "lib",
        [
            {"id": "f1", "kind": "tracking", "lifecycle": "aired", "link_source": "73001", "work": _tv("1", "A", "2023"), "targets": _eps(1, 1, 2)},
            {"id": "f2", "link_source": '"73008"', "work": _tv("2", "B", "2023"), "targets": _eps(1, 1, 2), "report": {"progress": 5}},
            {"id": "f3", "link_source": "73010", "work": _tv("3", "C", "2023"), "targets": _eps(1, 1, 1)},
            {"id": "j1", "link_source": "73006", "work": _tv("4", "D", "2023"), "targets": _eps(1, 1, 1)},
            {"id": "l1", "link_source": "73009", "work": _tv("5", "E", "2023"), "targets": _eps(1, 1, 1)},
        ],
    )
    summaries.table["f1"] = _summary({}, published=2, source_tier="web")
    summaries.table["f2"] = _summary({}, published=1, source_tier=None)
    summaries.table["f3"] = _summary({}, published=1, source_tier="unknown")
    summaries.table["j1"] = _summary({"S01E01": "bd"}, source_tier="bd")
    summaries.table["l1"] = _summary({"S01E01": "unknown"}, source_tier="unknown")
    cards = [
        {"subject_id": 73001, "title": "Fallback Only", "date": "2023-01-01", "type": "TV"},
        {
            "subject_id": 73002,
            "title": "Plex Tiers",
            "date": "2023-02-01",
            "type": "TV",
            "plex_downloaded": True,
            "plex_count": 3,
            "plex_source_tier": "bd",
            "plex_source_reason": "plex_section",
            "_plex_slot_tiers": {(1, 1): "bd", (1, 2): "bd", (1, 3): "unknown"},
        },
        {
            "subject_id": 73003,
            "title": "Plex Web Filename",
            "date": "2023-02-01",
            "type": "TV",
            "plex_downloaded": True,
            "plex_count": 1,
            "plex_source_tier": "web",
            "plex_source_reason": None,
            "_plex_slot_tiers": {(1, 1): "web"},
        },
        {
            "subject_id": 73004,
            "title": "Plex Mixed Only",
            "date": "2023-03-01",
            "type": "TV",
            "plex_downloaded": True,
            "plex_count": 5,
            "plex_source_tier": "mixed",
            "plex_source_reason": None,
        },
        {
            "subject_id": 73005,
            "title": "Plex BD Only",
            "date": "2023-03-01",
            "type": "TV",
            "plex_downloaded": True,
            "plex_count": 4,
            "plex_source_tier": "bd",
            "plex_source_reason": "bd_audio",
        },
        {
            "subject_id": 73011,
            "title": "Not Downloaded",
            "date": "2023-03-01",
            "type": "TV",
            "plex_downloaded": False,
            "plex_count": 9,
            "plex_source_tier": "bd",
            "plex_source_reason": "plex_section",
        },
        {"subject_id": 73006, "title": "Manual", "date": "2023-04-01", "type": "TV"},
        {"subject_id": 73007, "title": "Manual Not In Library", "date": "2023-04-01", "type": "TV"},
        {"subject_id": 73008, "title": "No Tier", "date": "2023-04-01", "type": "TV"},
        {"subject_id": 73009, "title": "Unknown Ledger", "date": "2023-04-01", "type": "TV"},
        {"subject_id": 73010, "title": "Unknown Fallback", "date": "2023-04-01", "type": "TV"},
    ]

    out = discovery._attach_library_state(root, cards, {"mode": "demo", "tv_root": str(tmp_path / "missing")}, lib)

    assert out == [
        _state(
            cards[0],
            in_library=True,
            source="web",
            auto="web",
            reason="app_ledger",
            count=2,
            badge=_badge("f1", published=2, total=2, source_tier="web", kind="tracking", lifecycle="aired"),
        ),
        _state(cards[1], in_library=True, source="bd", auto="bd", reason="plex_section"),
        _state(cards[2], in_library=True, source="web", auto="web", reason="filename_web", count=1),
        _state(cards[3], in_library=True, source="mixed", auto="mixed", reason="mixed"),
        _state(cards[4], in_library=True, source="bd", auto="bd", reason="bd_audio"),
        _state(cards[5]),
        _state(
            cards[6],
            in_library=True,
            source="web",
            auto="bd",
            override="web",
            reason="manual",
            badge=_badge("j1", published=1, total=1, source_tier="bd"),
        ),
        _state(cards[7], override="bd"),
        _state(
            cards[8],
            in_library=True,
            source="unknown",
            auto="unknown",
            reason="unknown",
            badge=_badge("f2", published=1, total=2, source_tier=None),
        ),
        _state(
            cards[9],
            in_library=True,
            source="unknown",
            auto="unknown",
            reason="unknown",
            badge=_badge("l1", published=1, total=1, source_tier="unknown"),
        ),
        _state(
            cards[10],
            in_library=True,
            source="unknown",
            auto="unknown",
            reason="unknown",
            badge=_badge("f3", published=1, total=1, source_tier="unknown"),
        ),
    ]
    assert summaries.calls[0]["roots"] == [str(tmp_path / "missing")]
    assert [c["id"] for c in summaries.calls[0]["collections"]] == ["f1", "f2", "f3", "j1", "l1"]


def test_badge_ranking_cancelled_and_direct_bound_scope_trimming(tmp_path, summaries):
    root = tmp_path / "data"
    _confirm(root, 74001, "700", ["S01E01", "S01E02"])
    lib = _library(
        tmp_path / "lib",
        [
            {
                "id": "b1",
                "lifecycle": "archived",
                "link_source": "74001",
                "work": _tv("700", "Badge Show", "2026"),
                "targets": _eps(1, 1, 4),
                "report": {"progress": {"total": 4}},
            },
            {
                "id": "b2",
                "kind": "tracking",
                "lifecycle": "tracking",
                "link_source": "74001",
                "work": _tv("701", "Badge Show S2", "2026"),
                "targets": _eps(2, 1, 3),
                "report": {"progress": {"total": 5}},
            },
            {
                "id": "b3",
                "lifecycle": "tracking",
                "cancelled": 1,
                "link_source": "74001",
                "work": _tv("700", "Badge Show", "2026"),
                "targets": _eps(1, 1, 2),
            },
            {
                "id": "b4",
                "lifecycle": "tracking",
                "link_source": "74001",
                "work": _tv("700", "Badge Show", "2026"),
                "targets": _eps(1, 5, 5),
            },
            {"id": "n1", "kind": None, "lifecycle": None, "ordering": None, "link_source": "74002", "work": _tv("800", "Tie", "2026"), "targets": _eps(1, 1, 1)},
            {"id": "n2", "kind": None, "lifecycle": None, "link_source": "74002", "work": _tv("800", "Tie", "2026"), "targets": _eps(1, 1, 1)},
            {"id": "n3", "lifecycle": "weird", "link_source": "74002", "work": _tv("800", "Tie", "2026"), "targets": _eps(1, 1, 5)},
            {"id": "n4", "state": "deleted", "lifecycle": "tracking", "link_source": "74002", "work": _tv("800", "Tie", "2026"), "targets": _eps(1, 1, 9)},
        ],
    )
    summaries.table["b1"] = _summary({f"S01E0{n}": "bd" for n in range(1, 5)}, source_tier="bd")
    summaries.table["b2"] = _summary({f"S02E0{n}": "web" for n in range(1, 4)}, source_tier="web")
    summaries.table["b4"] = _summary({"S01E05": "web"}, source_tier="web")
    summaries.table["n1"] = _summary({"S01E01": "web"}, source_tier="web", dests={"S01E01": "/lib/n1.mkv"})
    summaries.table["n2"] = _summary({"S01E01": "web"}, source_tier="web", dests={"S01E01": "/lib/n2.mkv"})
    summaries.table["n3"] = _summary({f"S01E0{n}": "web" for n in range(1, 6)}, source_tier="web")
    summaries.table["n4"] = _summary({f"S01E0{n}": "bd" for n in range(1, 10)}, source_tier="bd")
    cards = [
        {"subject_id": 74001, "title": "Badge Show", "date": "2026-01-01", "type": "TV"},
        {"subject_id": 74002, "title": "Tie", "date": "2026-01-01", "type": "TV"},
    ]

    out = discovery._attach_library_state(root, cards, DEMO, lib)

    assert out == [
        _state(
            cards[0],
            in_library=True,
            source="mixed",
            auto="mixed",
            reason="mixed",
            badge=_badge("b2", published=3, total=5, source_tier="web", kind="tracking", lifecycle="tracking"),
        ),
        _state(
            cards[1],
            in_library=True,
            source="web",
            auto="web",
            reason="app_ledger",
            count=5,
            badge=_badge("n1", published=1, total=1, source_tier="web"),
        ),
    ]
    assert [c["id"] for c in summaries.calls[0]["collections"]] == ["b1", "b2", "b3", "b4", "n1", "n2", "n3"]


def test_scope_trimmed_badge_total_counts_only_in_scope_targets(tmp_path, summaries):
    root = tmp_path / "data"
    _confirm(root, 75001, "900", ["S01E02", "S01E03"])
    lib = _library(
        tmp_path / "lib",
        [
            {
                "id": "c1",
                "link_source": "75001",
                "work": _tv("900", "Scoped", "2026"),
                "targets": _eps(1, 1, 4),
                "report": {"progress": {"total": 40}},
            }
        ],
    )
    summaries.table["c1"] = _summary({"S01E01": "bd", "S01E02": "bd"}, source_tier="bd")
    card = {
        "subject_id": 75001,
        "title": "Scoped",
        "date": "2026-01-01",
        "type": "TV",
        "plex_downloaded": True,
        "plex_count": 1,
        "plex_source_tier": "bd",
        "plex_source_reason": "filename_bd",
        "_plex_slot_tiers": {(1, 2): "bd"},
        "_plex_slot_files": {(1, 2): [("/plex/Scoped/Season 01/Scoped - S01E02.mkv", "bd", "filename_bd")]},
    }

    out = discovery._attach_library_state(root, [card], DEMO, lib)

    assert out == [
        _state(
            card,
            in_library=True,
            source="bd",
            auto="bd",
            reason="filename_bd",
            count=1,
            badge=_badge("c1", published=1, total=2, source_tier="bd"),
        )
    ]


_LISTED = dict(
    year=2026,
    months="",
    types="",
    score_min=None,
    score_max=None,
    votes_min=0,
    sort="score_desc",
    limit=20,
    cursor=None,
    force=False,
)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"downloaded": "maybe", "source_tier": "bogus"}, "Plex 下载状态筛选无效"),
        ({"source_tier": "bogus", "months": "x"}, "入库片源筛选无效"),
        ({"months": "1,a", "region": "XX"}, "月份必须为 1 至 12 的整数"),
        ({"region": "XX", "months": "13"}, "动画地区无效"),
        ({"months": "13"}, "月份或动画类型无效"),
        ({"types": "TV,anime"}, "月份或动画类型无效"),
        ({"score_min": 8.0, "score_max": 7.0, "sort": "random"}, "最低评分不能高于最高评分"),
        ({"sort": "random", "page": 0}, "排序方式无效"),
        ({"page": 0}, "页码必须为正数，且不能与游标同时指定"),
        ({"cursor": "abc", "page": 2}, "页码必须为正数，且不能与游标同时指定"),
    ],
)
def test_listed_rejects_invalid_filters_in_order_before_any_io(tmp_path, overrides, message):
    root = tmp_path / "never-created"
    with pytest.raises(CatalogError) as exc:
        discovery.listed(root, DEMO, **{**_LISTED, **overrides})
    assert str(exc.value) == message
    assert exc.value.status == 422
    assert not root.exists()


def test_listed_filters_sorts_and_paginates_demo_year(tmp_path):
    params = {**_LISTED, "region": "jp", "types": " web , tv ", "months": "1,,9,10", "limit": 3}
    expected = [
        c["subject_id"]
        for c in sorted(
            (
                c
                for c in fixtures.cards(2026)
                if re.match(r"^\d{4}-\d{2}", c["date"])
                and int(c["date"][5:7]) in {1, 9, 10}
                and c["type"].lower() in {"tv", "web"}
                and "JP" in c.get("regions", [])
            ),
            key=lambda c: (c["score"] is None, -(c["score"] or 0), -c["votes"], c["subject_id"]),
        )
    ]
    assert len(expected) > 6

    first = discovery.listed(tmp_path, DEMO, **params)
    assert [i["subject_id"] for i in first["items"]] == expected[:3]
    assert first["total"] == len(expected)
    assert first["total_pages"] == (len(expected) + 2) // 3
    assert (first["complete"], first["status"], first["page"], first["preview_items"]) == (True, "ready", 1, [])
    assert (first["syncing"], first["message"], first["progress"]) == (False, "", None)
    assert first["snapshot"].startswith("regions1-")
    assert first["plex"]["state"] == "unconfigured"
    assert set(first["items"][0]) == {
        "subject_id", "title", "original_title", "date", "type", "score", "votes", "regions",
        "in_library", "library_source", "library_source_auto", "library_source_override",
        "library_source_reason", "library_source_count", "poster",
    }

    second = discovery.listed(tmp_path, DEMO, **{**params, "cursor": first["next_cursor"]})
    assert [i["subject_id"] for i in second["items"]] == expected[3:6]
    assert second["page"] == 2
    by_page = discovery.listed(tmp_path, DEMO, **{**params, "page": 2})
    assert by_page["items"] == second["items"]
    assert by_page["next_cursor"] == second["next_cursor"]
    last = discovery.listed(tmp_path, DEMO, **{**params, "page": 99})
    assert last["page"] == first["total_pages"]
    assert [i["subject_id"] for i in last["items"]] == expected[(first["total_pages"] - 1) * 3 :]
    assert last["next_cursor"] is None

    tampered = discovery.listed(tmp_path, DEMO, **{**params, "votes_min": 1})["next_cursor"]
    with pytest.raises(CatalogError) as exc:
        discovery.listed(tmp_path, DEMO, **{**params, "cursor": tampered})
    assert (str(exc.value), exc.value.status) == ("快照或筛选条件已改变，请从第一页继续", 409)
