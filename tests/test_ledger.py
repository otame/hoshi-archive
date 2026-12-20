"""片库台账根据入库回执、下载记录和历史报告汇总来源与集数。"""

import json
import sqlite3

import pytest

from backend.db import TRANSFER
from backend.media import ledger
from backend.media.subtitles import database as operations_db

pytestmark = pytest.mark.integration


def _proof(db, collection, tid, result):
    db.execute(
        "INSERT INTO requests(collection, id, state, result, updated) VALUES(?,?,'done',?,0)",
        (
            collection,
            "source-proof:" + tid,
            result if isinstance(result, str) else json.dumps(result),
        ),
    )


def _transfer_db(folder, rows):
    conn = sqlite3.connect(folder / TRANSFER)
    try:
        conn.execute("CREATE TABLE transfers (id TEXT PRIMARY KEY, title TEXT, tier TEXT)")
        conn.executemany("INSERT INTO transfers VALUES(?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_summaries_per_episode_receipts_transfers_and_destinations(tmp_path):
    cid = "c-proofs"
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/dl/a01.mkv", dest="/tv/Show/S01E01.mkv"
        )
        # 按输出路径对上的回执。
        _proof(db, cid, "tp_out", {"outputs": {"/tv/Show/S01E01.mkv": "x"}, "keys": ["S01E01"]})
        # 只按集号对上、且只有一个传输覆盖这一集的回执。
        _proof(db, cid, "t_key", {"keys": ["S01E02"]})
        # 下面三条都不算数：空传输 ID、内容不是对象、keys 不是列表。
        db.execute(
            "INSERT INTO requests(collection, id, state, result, updated) VALUES(?,?,'done',?,0)",
            (cid, "source-proof:", json.dumps({"keys": ["S01E02"]})),
        )
        _proof(db, cid, "t_bad", '["S01E02"]')
        _proof(db, cid, "t_k", {"keys": "S01E02"})
    _transfer_db(
        tmp_path,
        [
            ("t_key", "Some Show 02", "bdrip"),
            ("t_merge", "DB title", "remux"),
            ("t_cov", "[Sub] Show - 04 [WEB-DL]", None),
        ],
    )
    collection = {
        "id": cid,
        "kind": "archive",
        "report": {
            "transfers": [
                {"id": "tp_out", "title": "[Group] Show [WEB-DL 1080p]"},
                {"id": "t_merge", "title": "Plain Title"},
                {"id": "t_rep", "title": "[Sub] Show - 04 [WEB-DL]"},
            ],
            "rows": [
                "junk",
                {"key": "S01E02", "published": True},
                {
                    "key": "S01E03",
                    "published": True,
                    "transfer_id": "t_merge",
                    "destination": " /tv/Show/S01E03.mkv ",
                },
                {"key": "S01E04", "published": True, "covering_transfers": ["t_rep", ""]},
                {"key": "S01E05", "published": True, "covering_transfers": ["t_a", "t_b"]},
                {
                    "key": "S01E06",
                    "published": True,
                    "mapping": "previous",
                    "covering_transfers": ["t_rep"],
                },
                # 只出现在 covering_transfers 里的传输不会去传输数据库里查。
                {"key": "S01E07", "published": True, "covering_transfers": ["t_cov"]},
            ],
        },
    }

    summaries = ledger.collection_library_summaries(tmp_path, [collection])

    assert summaries == {
        cid: {
            "installed_keys": [
                "S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06", "S01E07",
            ],
            "published_count": 7,
            "source_tier": "mixed",
            "episode_tiers": {
                "S01E01": "web",
                "S01E02": "bd",
                "S01E03": "bd",
                "S01E04": "web",
                "S01E05": "unknown",
                "S01E06": "unknown",
                "S01E07": "unknown",
            },
            "episode_dests": {
                "S01E01": "/tv/Show/S01E01.mkv",
                "S01E03": "/tv/Show/S01E03.mkv",
            },
        }
    }
    assert ledger.collection_source_tiers(tmp_path, [collection]) == {cid: "mixed"}


def test_summaries_ledger_rows_and_untrusted_report_rows(tmp_path):
    cid = "c-ledger"
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/dl/x01.mkv", dest="/tv/X/S01E01.mkv", tier="web",
        )
        ledger.record_installed_version(
            db, cid, "S01E02", source="/dl/x02.mkv", dest="/tv/X/S01E02.mkv",
        )
        ledger.record_installed_version(
            db, cid, "S01E03", source="/dl/x03.mkv", dest="/tv/X/S01E03.mkv",
            transfer_id="t_ev",
        )
        db.execute(
            "INSERT INTO replaced(collection, item, tier) VALUES(?,?,?)",
            (cid, "S01E04", "bdrip"),
        )
        db.execute(
            "INSERT INTO replaced(collection, item, tier) VALUES(?,?,?)",
            (cid, "extra:S01E99", "bdrip"),
        )
    collection = {
        "id": cid,
        "kind": "tracking",
        "library_root": "/tv/X",
        "report": json.dumps(
            {
                "progress": {"published": 9},
                "transfers": [{"id": "t_ev", "title": "[VCB-Studio] X [BDRip 1080p]", "tier": ""}],
                "rows": [
                    # 来源和账本不一致的行不可信，不能用它的片源。
                    {"key": "S01E02", "published": True, "source": "/dl/other.mkv", "tier": "bdrip"},
                    {"key": "S01E04", "published": True, "tier": "bdrip"},
                    {"key": "S01E05", "published": True, "status": "mapping_conflict", "tier": "bdrip"},
                    {"key": "S01E06", "published": True, "replaced": True},
                    {"key": "S01E07", "published": True, "relative": "[VCB-Studio] X 07 [BDRip].mkv"},
                ],
            }
        ),
    }

    summaries = ledger.collection_library_summaries(tmp_path, [collection], roots=["/dl"])

    assert summaries == {
        cid: {
            "installed_keys": ["S01E01", "S01E02", "S01E03", "S01E05", "S01E07"],
            "published_count": 7,
            "source_tier": "mixed",
            "episode_tiers": {
                "S01E01": "web",
                "S01E02": "web",
                "S01E03": "bd",
                "S01E05": "web",
                "S01E07": "bd",
            },
            "episode_dests": {
                "S01E01": "/tv/X/S01E01.mkv",
                "S01E02": "/tv/X/S01E02.mkv",
                "S01E03": "/tv/X/S01E03.mkv",
            },
        }
    }


def test_summaries_report_only_published_count_fallbacks(tmp_path):
    collections = [
        {"id": "r-bd", "kind": "archive", "report": {"progress": {"published": 3}, "source_tier": "bd"}},
        {
            "id": "r-track",
            "kind": "tracking",
            "report": json.dumps({"progress": {"published": 2}, "source_tier": "bogus"}),
        },
        {"id": "r-arch", "report": {"progress": {"published": 1}}},
        {
            "id": "r-gone",
            "report": {
                "progress": {"published": 1},
                "rows": [{"key": "S01E01", "published": True, "replaced": True}],
            },
        },
        {
            "id": "r-gone-partial",
            "report": {
                "progress": {"published": 3},
                "source_tier": "web",
                "rows": [{"key": "S01E01", "replaced": True}, {"key": "S01E02"}],
            },
        },
        {"id": "r-badprog", "report": {"progress": 5, "rows": {"S01E01": {}}}},
        {"id": "r-none", "report": None},
    ]

    summaries = ledger.collection_library_summaries(tmp_path, collections)

    def empty(count, tier):
        return {
            "installed_keys": [],
            "published_count": count,
            "source_tier": tier,
            "episode_tiers": {},
            "episode_dests": {},
        }

    assert summaries == {
        "r-bd": empty(3, "bd"),
        "r-track": empty(2, "web"),
        "r-arch": empty(1, "unknown"),
        "r-gone": empty(0, None),
        "r-gone-partial": empty(2, "web"),
        "r-badprog": empty(0, None),
        "r-none": empty(0, None),
    }
    assert ledger.collection_library_summaries(tmp_path, []) == {}
    assert ledger.collection_library_summaries(tmp_path, None) == {}
