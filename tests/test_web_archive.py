"""整季 WEB 搜索、下载、入库、原片单洗版。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.clock import ManualClock
from backend.media import ledger, retirement
from backend.schemas.responses import ReleaseSearch, WebAccepted
from backend.tracking import feeds
from backend.transfers import cloud_jobs, demo, search, service, sources, web
from backend.transfers.torrents import TransferError

KEYS = [f"S01E{ep:02d}" for ep in range(1, 13)]
SELECTION = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
    "keys": KEYS,
}
MIKAN = {"sources": ["mikan"], "bangumi_id": "9001", "subgroup_id": "382"}


@pytest.fixture
def app(tmp_path):
    return create_app(
        data_dir=tmp_path / "state",
        mode="demo",
        start_worker=False,
        clock=ManualClock(1_791_000_000.0),
    )


def find(client, options, cid=None):
    path = f"/api/collections/{cid}/searches" if cid else "/api/work-searches"
    response = client.post(path, json={**({} if cid else SELECTION), "target": "web", **options})
    assert response.status_code == 200, response.text
    ReleaseSearch.model_validate(response.json())
    return response.json()


def pick(item):
    return {
        "release_id": item["id"],
        "origin_id": item["origins"][0]["id"],
        "target_key": item.get("target_key"),
    }


def submit(client, result, picks, status=202, **options):
    response = client.post(
        f"/api/searches/{result['id']}/web-download", json={"picks": picks, **options}
    )
    assert response.status_code == status, response.text
    if status == 202:
        WebAccepted.model_validate(response.json())
    return response.json()


@pytest.mark.parametrize("source,loose", [(MIKAN, True), ({}, False)])
def test_web_archive_upgrade_in_place(app, tmp_path, source, loose, monkeypatch):
    client = TestClient(app)
    lib, scan = app.state.library, app.state.upgrade_scanner
    tracking = tmp_path / "tracking"
    tracking.mkdir()
    assert client.put(
        "/api/settings", json={"tracking_root": str(tracking), "upgrade_web": "any"}
    ).is_success
    result = find(client, source)
    assert result["items"][0]["web_role"] == "pack"
    assert result["sources"][0]["source"] == ("mikan" if source else "dmhy")
    assert "_download" not in str(result)
    if loose:
        episodes = {i["target_key"]: i for i in result["items"] if i.get("revision") == 1}
        episodes[KEYS[0]] = next(i for i in result["items"] if i.get("revision") == 2)
        picks = [pick(episodes[key]) for key in KEYS]
    else:
        picks = [pick(result["items"][0])]
    assumption = "hardsub_zh_hant" if loose else "hardsub_zh_hans"
    accepted = submit(client, result, picks, subtitle_assumption=assumption)
    assert accepted == submit(client, result, picks, subtitle_assumption=assumption)
    cid = accepted["collection_id"]
    collection = lib.collection(cid)
    assert collection["kind"] == "archive" and collection["library_root"] == lib.config()["tv_root"]
    assert collection["decisions"]["web_subtitle_assumption"] == assumption
    assert not lib.store.one("SELECT 1 FROM subscriptions")
    assert lib.find_equivalent(**scan._selection(collection))["id"] == cid
    assert scan.assess(collection)["busy"]
    tasks = service.list_transfers(lib.folder, lib.config(), cid)
    assert len(tasks) == (12 if loose else 1)
    assert all(
        t["tier"] == "web" and t["link_role"] == ("episode" if loose else "pack") for t in tasks
    )
    if loose:
        assert tasks[0]["revision"] == 2
    with monkeypatch.context() as patch:
        patch.setattr("backend.media.search_online", lambda *a: pytest.fail("硬字幕无需联网查找"))
        lib._work_once()
    archive = client.get(f"/api/collections/{cid}").json()
    assert archive["source_tier"] == "web", archive["report"].get("issues")
    assert archive["progress"]["published"] == 12
    assert archive["lifecycle"] == "archived"
    assert all(
        r["subtitle_satisfied"] and r["subtitle_assumed"] == assumption
        for r in archive["report"]["rows"]
    )
    assert not list(tracking.rglob("*.mkv"))
    assert scan.assess(lib.collection(cid))["want"]["rule"] == "web"
    # 另有一部 2001 年同名剧，只有注明年份的蓝光包才应被自动选中。
    original = demo.search

    def dated_pack(*args):
        rows, more = original(*args)
        for row in rows:
            row["title"] = row["title"].replace("星轨档案", "星轨档案 (2023)")
        return rows, more

    monkeypatch.setattr(demo, "search", dated_pack)
    hit = scan.check(cid)
    assert hit.get("target_collection") == cid, hit
    for _ in range(3):
        lib._work_once()
    bd = client.get(f"/api/collections/{cid}").json()
    assert bd["source_tier"] == "bd"
    assert not any(r.get("subtitle_assumed") for r in bd["report"]["rows"])
    assert not scan.assess(lib.collection(cid))["busy"]
    versions = ledger.active_versions(lib.folder, cid)
    assert len(versions) == 12 and all(v["tier"] == "bdrip" for v in versions.values())
    assert all(Path(v["dest"]).is_file() for v in versions.values())
    assert not lib.store.one("SELECT 1 FROM collections WHERE id<>?", (cid,))


def test_partial_fill_and_validation(app):
    client, lib = TestClient(app), app.state.library
    result = find(client, {**MIKAN, "subgroup_id": "370"})
    assert all(i.get("web_role") == "episode" for i in result["items"])
    first = pick(next(i for i in result["items"] if i.get("target_key") == "S01E01"))
    submit(client, result, [first, first], 422)
    submit(client, result, [first], 422, episode_offset=1)
    submit(client, result, [first], 422, downloader="115")
    submit(client, result, [first], 422, subtitle_assumption="always")
    submit(client, result, [{**first, "origin_id": "forged"}], 422)
    assert not lib.store.one("SELECT 1 FROM collections")
    cid = submit(client, result, [first], subtitle_assumption="detect")["collection_id"]
    repeated = find(client, {})
    assert repeated["occupied_keys"] == [KEYS[0]]
    assert repeated["subtitle_assumption"] == "detect"
    conflict = next(i for i in repeated["items"] if i.get("target_key") == "S01E01")
    submit(client, repeated, [pick(conflict)], 409)
    lib._work_once()
    row = lib.collection(cid)["report"]["rows"][0]
    assert row["tier"] == "web" and not row.get("subtitle_assumed")
    dmhy = find(client, {}, cid)
    assert all("BDRip" not in q for q in dmhy["sources"][0]["queries"])
    second = pick(next(i for i in dmhy["items"] if i.get("target_key") == "S01E02"))
    assert submit(client, dmhy, [second])["collection_id"] == cid
    assert len(service.list_transfers(lib.folder, lib.config(), cid)) == 2
    manual = {
        "magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Test%20E03",
        "role": "episode",
        "target_keys": ["S01E03"],
        "subtitle_assumption": "detect",
    }
    url = f"/api/collections/{cid}/transfers"
    assert client.post(url, json={**manual, "target_keys": ["S04E01"]}).status_code == 422
    assert client.post(url, json={**manual, "target_keys": ["S01E04"]}).status_code == 422
    assert client.post(url, json=manual).json()["tier"] == "web"


def test_web_source_restrictions_and_cross_search(app):
    client = TestClient(app)
    for options in (
        {"sources": ["u2"]},
        {"sources": ["mikan"]},
        {**MIKAN, "subgroup_id": "1/2"},
        {**MIKAN, "sources": ["mikan", "dmhy"]},
        {"keys": [*KEYS, "S02E01", "S02E02"]},
        {
            "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
            "keys": ["movie"],
        },
    ):
        response = client.post("/api/work-searches", json={**SELECTION, "target": "web", **options})
        assert response.status_code == 422, response.text
    mikan = find(client, MIKAN)
    both = find(client, {"sources": ["dmhy", "nyaa"]})
    assert both["items"][0]["sources"] == ["dmhy", "nyaa"]
    submit(client, both, [pick(mikan["items"][0])], 422)
    submit(client, both, [pick(both["items"][0]), pick(both["items"][1])], 422)
    submit(client, both, [pick(both["items"][0])], 422, policy={"preview": "false"})
    assert not app.state.library.store.one("SELECT 1 FROM collections")


def test_mikan_cloud_public_pack_only(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cloud_jobs.openlist, "read", lambda root: {"id": "test", "folder": "/archive"}
    )
    config = {"mode": "live", "download_root": str(tmp_path)}
    for source in ("mikan", "dmhy"):
        for scope, role in (("public", "episode"), ("private", "pack")):
            with pytest.raises(TransferError):
                cloud_jobs.check(tmp_path, config, source, scope, ["a" * 40], role)
        assert (
            cloud_jobs.check(tmp_path, config, source, "public", ["a" * 40], "pack")[0] == "a" * 40
        )


def test_web_match_offset_and_exclusions():
    c = {
        "work": {"kind": "tv", "title": "示例"},
        "policy": {"season_pack": True},
        "targets": [{"season": 1, "episode": i, "key": f"S01E{i}"} for i in range(13, 25)],
    }
    title = "[字幕组] 示例 [01v2][简体内嵌][1080p]"
    assert web.analyze({"title": title}, c, 12)["target_key"] == "S01E13"
    assert web.analyze({"title": title}, c)["target_key"] is None
    for suffix in ("[01.5]", "[总集篇 01]", "[01][BDRip]", "[01][Remux]", "S02E01", "[01-03]"):
        assert "web_role" not in web.analyze({"title": "示例 " + suffix}, c, 12)
    assert sources.classify("示例 [01-12 合集][简体内嵌]") == "web"
    for source in ("nyaa", "dmhy"):
        terms = search.source_terms(source, {"title": "Example"}, season=1, target="web")
        assert "Example" in terms and "BDRip" not in str(terms)
    with pytest.raises(TransferError):
        web.require_archive({**c, "kind": "tracking"}, {})
    with pytest.raises(TransferError):
        cloud_jobs.check(None, {"mode": "live"}, "mikan", "public", ["a" * 40], "episode")
    report = {"complete": False, "rows": [{"key": "S01E13", "published": True}]}
    link = {"id": "t", "link_target_keys": '["S01E13"]'}
    assert retirement._transfer_ready(c, {**link, "link_role": "episode"}, report)
    assert not retirement._transfer_ready(c, {**link, "link_role": "pack"}, report)


def test_mikan_full_table_and_allowlist(monkeypatch):
    class Fake:
        def get(self, url, params):
            assert params["take"] > feeds.MIKAN_RELEASES_SHOWN
            return """<table><tbody><tr><td><input data-magnet="magnet:?xt=urn:btih:HASH"></td>
                <td><a class="magnet-link-wrap" href="/Home/Episode/1">示例 [01]</a></td>
                <td>340 MB</td><td>2026/11/01 10:20</td></tr>
                <tr><td><a class="magnet-link-wrap" href="/Home/Episode/2">示例 [02]</a>
                <a href="/Download/20261201/test.torrent"></a></td></tr>
                <tr><td><a class="magnet-link-wrap" href="/Home/Episode/3">示例 [03]</a>
                <a href="https://127.0.0.1/Download/bad.torrent"></a></td></tr></tbody></table>""".replace(
                "HASH", "a" * 40
            ).encode()

    monkeypatch.setattr(feeds, "_mikan_http", lambda cfg: Fake())
    a, b = sources.mikan_items("1", "382", {})
    assert a["origins"][0]["_hash"] == "a" * 40
    assert a["size_bytes"] == 340 * 1024**2 and a["published"].startswith("2026-11-01")
    assert b["origins"][0]["detail_url"] == "https://mikanani.me/Home/Episode/2"
    assert b["origins"][0]["_download"] == "https://mikanani.me/Download/20261201/test.torrent"
    with pytest.raises(TransferError, match="HTTPS"):
        service.prepare(
            None,
            {"mode": "live"},
            {"id": "x"},
            {"release_id": b["id"]},
            resolved=(b, {**b["origins"][0], "_download": "https://127.0.0.1/evil.torrent"}),
        )
