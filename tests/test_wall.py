import json
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest

from backend.catalog import discovery
from backend.catalog.common import db_at
from scripts.build_bangumi_index import build


@pytest.fixture(autouse=True)
def isolated_index(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery.bundled, "PATH", tmp_path / "bundled.sqlite3")


def browse(root, **filters):
    params = dict(
        year=2020,
        months="",
        types="TV,WEB",
        score_min=None,
        score_max=None,
        votes_min=0,
        sort="score_desc",
        limit=24,
        cursor=None,
        force=False,
    )
    return discovery.listed(root, {"mode": "live"}, **{**params, **filters})


def wait_for(root, check, **filters):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        result = browse(root, **filters)
        if check(result):
            return result
        time.sleep(0.015)
    raise AssertionError(result)


def test_regions_require_explicit_evidence_and_support_coproduction():
    regions = discovery.production_regions
    assert regions({"meta_tags": ["TV", "日本", "日本"]}) == ["JP"]
    assert regions({"meta_tags": ["美国", "欧美"]}) == ["US"]
    assert regions({"name": "日本の旅", "meta_tags": ["日本语配音", "日本风"]}) == []
    assert regions(
        {
            "meta_tags": ["法国"],
            "infobox": [{"key": "制片国家/地区", "value": [{"v": "日本 / 中国"}]}],
        }
    ) == ["CN", "JP"]
    assert regions({"meta_tags": ["欧美"]}) == ["OTHER"]
    assert regions({"meta_tags": ["中国香港"]}) == ["HK"]
    assert regions(
        {"infobox": [{"key": "Country of origin", "value": "Spain / Japan"}]}
    ) == ["JP", "OTHER"]


def test_live_first_page_preview_until_complete_deduplicates_and_caches(
    tmp_path, monkeypatch
):
    template = discovery.fixtures.cards(2026)[0]
    calls = Counter()
    page_barrier = threading.Barrier(3)
    allow_finish = threading.Event()

    def fetch(config, year, offset):
        calls[offset] += 1
        if offset:
            page_barrier.wait(timeout=5)
            assert allow_finish.wait(timeout=5)
        rows = [
            {
                **template,
                "subject_id": i,
                "date": "2020-04-01",
                "score": i / 100,
                "regions": ["JP"] if i % 2 == 0 else (["US"] if i % 3 == 0 else []),
            }
            for i in range(offset, min(400, offset + 100))
        ]
        return rows, 400, len(rows)

    monkeypatch.setattr(discovery, "year_page", fetch)
    try:
        preview = wait_for(tmp_path, lambda r: bool(r["preview_items"]))
        # 预览期间直接复用正在刷新的任务，无需先读一个可能马上过期的快照。
        with monkeypatch.context() as blocked:
            blocked.setattr(discovery, "db_at", lambda _: pytest.fail("重复检查缓存"))
            config = {"mode": "live"}
            pending = discovery.refresh(tmp_path, config, 2020, False)
            assert pending is not None and not pending.is_set()
            assert discovery.refresh(tmp_path, config, 2020, True) is pending
        assert (
            preview["items"] == []
            and not preview["next_cursor"]
            and not preview["complete"]
        )
        assert all(r["regions"] == ["JP"] for r in preview["preview_items"])
        preview_id = preview["preview_items"][0]["subject_id"]
        assert (
            discovery.subject(tmp_path, config, preview_id)["subject_id"]
            == preview_id
        )
        assert browse(tmp_path)["snapshot"] is None
    finally:
        allow_finish.set()
    ready = wait_for(tmp_path, lambda r: r["status"] == "ready")
    assert ready["items"][0]["subject_id"] == 398 and ready["total"] == 200
    assert browse(tmp_path, region="ALL")["total"] == 400
    assert browse(tmp_path, region="UNKNOWN")["total"] == 133
    assert browse(tmp_path, region="US")["total"] == 67
    assert calls == {0: 1, 100: 1, 200: 1, 300: 1}


def test_legacy_cache_refreshes_even_when_fresh(tmp_path, monkeypatch):
    card = {**discovery.fixtures.cards(2026)[0], "date": "2020-01-13"}
    legacy = dict(card)
    legacy.pop("regions")
    with db_at(tmp_path) as con:
        con.execute(
            "INSERT INTO years VALUES (?,?,?,?,?)",
            ("live", 2020, "old-format", time.time(), json.dumps([legacy])),
        )
    release = threading.Event()

    def fetch(config, year, offset):
        assert release.wait(timeout=5)
        return [card], 1, 1

    monkeypatch.setattr(discovery, "year_page", fetch)
    try:
        assert browse(tmp_path)["items"] == []
        assert (
            browse(tmp_path, region="ALL")["items"][0]["subject_id"]
            == card["subject_id"]
        )
    finally:
        release.set()
    result = wait_for(tmp_path, lambda r: r["status"] == "ready")
    assert result["snapshot"] != "old-format" and result["items"][0]["regions"] == [
        "JP"
    ]


def test_bundled_archive_filters_and_pages_on_first_request_without_network(
    tmp_path, monkeypatch
):
    archive = tmp_path / "archive.zip"
    updated = datetime.now(UTC)
    # Include a separate film, production region, WEB, excluded adult and non-anime.
    records = [
        {
            "id": i,
            "name": f"作品{i}",
            "type": 2,
            "platform": 1,
            "date": "2020-04-02",
            "meta_tags": ["日本"],
            "infobox": "|别名=Star\n|话数=12",
            "score": 8.5,
            "score_details": {"8": 1, "9": 1},
        }
        for i in range(1, 10)
    ]
    records += [
        {**records[0], "id": n, **change}
        for n, change in enumerate(
            [
                {"platform": 3},
                {"infobox": "|制片国家/地区=英国"},
                {"platform": 5},
                {"nsfw": True},
                {"type": 4},
                {"date": ""},
                {"date": "2020-10-02"},
            ],
            start=10,
        )
    ]
    with ZipFile(archive, "w") as z:
        z.writestr("subject.jsonlines", "\n".join(json.dumps(r) for r in records))
    build(archive, discovery.bundled.PATH, updated)
    monkeypatch.setattr(
        discovery, "year_page", lambda *a: pytest.fail("cold request went to upstream")
    )
    first = browse(tmp_path, types="TV", months="4", limit=3)
    assert first["complete"] and first["total"] == 9 and first["total_pages"] == 3
    assert [r["subject_id"] for r in first["items"]] == [1, 2, 3]
    last = browse(tmp_path, types="TV", months="4", limit=3, page=3)
    assert [r["subject_id"] for r in last["items"]] == [7, 8, 9]
    assert last["page"] == 3 and last["next_cursor"] is None
    assert browse(tmp_path, types="TV", months="4", limit=3, page=99) == last
    empty = browse(tmp_path, year=1990)
    assert empty["complete"] and empty["total_pages"] == 0
    card = discovery.subject(tmp_path, {"mode": "live"}, 1)
    assert card["aliases"] == ["Star"] and card["score"] == 8.5 and card["votes"] == 2
    assert card["episode_count"] == 12 and "/1/image" in card["poster"]
    with db_at(tmp_path) as con:
        con.execute(
            "INSERT INTO years VALUES (?,?,?,?,?)",
            ("live", 2020, "regions1-new", updated.timestamp() + 1, json.dumps([card])),
        )
    assert browse(tmp_path, types="TV")["total"] == 1
