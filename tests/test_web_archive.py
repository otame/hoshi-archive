"""电影和整季 WEB 搜索、下载、入库、原片单洗版。"""

import base64
import hashlib
import json
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_manifest_coverage import torrent
from test_release_seasons import season

from backend import release_seasons
from backend.app import create_app
from backend.catalog import fixtures, matching
from backend.clock import ManualClock
from backend.media import ledger, retirement, source_files
from backend.media.core import season_continuations, source_keys
from backend.schemas.responses import ReleaseSearch, WebAccepted
from backend.tracking import feeds
from backend.transfers import cloud_jobs, demo, search, season_pack, service, sources, web
from backend.transfers.store import db
from backend.transfers.torrents import TransferError

KEYS = [f"S01E{ep:02d}" for ep in range(1, 13)]
SELECTION = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
    "keys": KEYS,
}
MOVIE = {
    "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
    "keys": ["movie"],
}
MIKAN = {"sources": ["mikan"], "bangumi_id": "9001", "subgroup_id": "382"}


@pytest.fixture
def split(monkeypatch):
    episodes = [
        {**e, "provider_episode_id": e["key"], "title": e["key"]}
        for e in season(1, 1, 23, "2022-10-14") + season(1, 24, 23, "2024-01-12")
    ]
    monkeypatch.setattr(fixtures, "targets", lambda work, order="aired": episodes)
    monkeypatch.setattr(release_seasons, "_failed", {})
    scope = {
        "work": {"title": "福星小子", "kind": "tv"},
        "targets": episodes,
        "policy": {"season_pack": True},
    }
    return {**scope, "parts": release_seasons.parts(scope, episodes)}


@pytest.mark.parametrize(
    "label,first",
    [
        ("S2 [01-23 合集]", 24),
        ("Part 2 [01-23]", 1),
        ("[24-46 合集]", 24),
    ],
)
def test_web_part_uses_local_or_absolute_numbers(split, label, first):
    title = "福星小子 " + label
    item = web.analyze({"title": title}, split)
    assert item["web_role"] == "pack" and item["pack_status"] == "season"
    assert item["pack_part"] == {"first": 24, "last": 46, "label": 2}
    scope = season_pack.web_scope(split, title)
    season_pack.require(title, scope)
    paths = [f"[{n:02d}].mkv" for n in range(first, first + 23)]
    season_pack.require_manifest(paths, scope, release=title)
    continued = season_continuations(paths, scope, title)
    assert [
        source_keys(p, scope, release=title, continuations=continued)[0] for p in paths
    ] == [[f"S01E{n:02d}"] for n in range(24, 47)]
    with pytest.raises(TransferError, match="未覆盖"):
        season_pack.require_manifest(paths[:-1], scope, release=title)


def test_split_cannot_fall_back_to_first_half_even_with_unknown_files(split):
    assert "web_role" not in web.analyze({"title": "福星小子 S03E01"}, split, 23)
    title = "福星小子 [01-23 合集]"
    scope = season_pack.web_scope(split, title, 23)
    paths = [f"{n:02d}.mkv" for n in range(1, 25)] + ["未标集号.mkv"]
    with pytest.raises(TransferError, match="未覆盖"):
        season_pack.require_manifest(paths, scope, release=title, confirmed=True)
    asset = {"release": title, "pack_part": scope["pack_part"]}
    assert source_files._inferred_keys(asset, "01.mkv", split, {}, False) == ([], "MAPPING_CONFLICT")


@pytest.mark.parametrize("suffix", ["第二季 [01]", "S02E24"])
def test_web_later_part_episode_offset_once(split, suffix):
    title = "福星小子 " + suffix
    for offset in (0, 23):
        item = web.analyze({"title": title}, split, offset)
        assert item["target_key"] == "S01E24" and item["web_role"] == "episode"
        delta = item["fixed_offset"]
        for path in ("福星小子 S02E01.mkv", "[01].mkv", "[24].mkv"):
            season_pack.require_single_episode(
                [path], split, "S01E24", episode_offset=delta, release=title
            )
            asset = {
                "link_target_keys": ["S01E24"],
                "parts": split["parts"],
                "release": title,
                "episode_offset": delta,
            }
            assert source_files._linked_episode_keys(asset, path, split, {})[0] == ["S01E24"]
        for path in ("福星小子 S03E01.mkv", "[02].mkv", "[01.5].mkv"):
            with pytest.raises(TransferError):
                season_pack.require_single_episode(
                    [path], split, "S01E24", episode_offset=delta, release=title
                )


def _split_items(collection, source, query, page):
    rows = []
    for title in ("S1 [01-23 合集]", "第二季 [01-23 合集]", "[全23话]", "S02E01"):
        title = f"星轨档案 {title} [1080p]"
        h = hashlib.sha1(title.encode()).hexdigest()
        row = sources.make_item(
            source, title, "/Home/Episode/" + h, "magnet:?xt=urn:btih:" + h + "&dn=" + quote(title)
        )
        rows.append({**row, "_recipe": "web_archive"})
    return rows, False


@pytest.mark.integration
@pytest.mark.slow
def test_split_draft_publishes_second_half_first_after_restart(tmp_path, split, monkeypatch):
    monkeypatch.setattr(demo, "web_search", _split_items)
    selection = {**SELECTION, "keys": [t["key"] for t in split["targets"]]}
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        res = client.post("/api/work-searches", json={**selection, "target": "web", **MIKAN})
        assert res.status_code == 200, res.text
        result = client.get("/api/searches/" + res.json()["id"]).json()
        second = next(i for i in result["items"] if "第二季" in i["title"])
        assert second["pack_part"]["first"] == 24
        ambiguous = next(i for i in result["items"] if "全23话" in i["title"])
        assert ambiguous["web_role"] == "pack" and ambiguous["pack_status"] == "season"
        assert [p["first"] for p in ambiguous["pack_options"]] == [1, 24]
        assert ambiguous["pack_options"][1] == {"first": 24, "last": 46, "label": 2}
        cid = submit(client, result, [pick(ambiguous)], episode_offset=23)["collection_id"]
        submit(client, result, [pick(ambiguous)], 409, episode_offset=0)

    def local_files(root, row, collection):
        # 两个包在不同的种子目录，成员名完全相同，均不带季号。
        folder = Path(root) / "downloads" / row["id"]
        folder.mkdir(exist_ok=True, parents=True)
        fixture = Path(demo.__file__).parents[1] / "media/fixtures/sample.mkv"
        files = []
        for n in range(1, 24):
            path = folder / f"{n:02d}.mkv"
            if not path.exists():
                path.write_bytes(fixture.read_bytes())
            files.append(
                dict(
                    path=str(path),
                    relative=path.name,
                    size=path.stat().st_size,
                    index=n - 1,
                    transfer_id=row["id"],
                    release=row["title"],
                )
            )
        return files

    monkeypatch.setattr(demo, "materialize", local_files)
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        lib = client.app.state.library
        (task,) = service.list_transfers(lib.folder, lib.config(), cid)
        assert task["link_episode_offset"] == 23
        pack = service._pack_scope(task, lib.collection(cid))
        assert pack["pack_part"] == pack["parts"][1]
        paths = [f"{n:02d}.mkv" for n in range(1, 24)]
        season_pack.require_manifest(paths, pack, release=task["title"])
        with pytest.raises(TransferError, match="未覆盖"):
            season_pack.require_manifest(paths[:-1], pack, release=task["title"])
        lib._work_once()
        c = lib.collection(cid)
        assert c["library_root"] == lib.config()["tv_root"]
        assert [(r["key"], r["relative"]) for r in c["report"]["rows"] if r.get("published")] == list(
            zip(selection["keys"][23:], paths, strict=True)
        )
        result = find(client, MIKAN, cid)
        first = next(i for i in result["items"] if "S1 " in i["title"])
        assert submit(client, result, [pick(first)])["collection_id"] == cid
        lib._work_once()
        assert lib.collection(cid)["progress"]["published"] == 46


@pytest.mark.integration
def test_bd_draft_preserves_parts_through_download(app, split, monkeypatch):
    def bd_items(collection, source, query, page):
        title = "星轨档案 S2 [01-23] [BDRip 1080p]"
        row = sources.make_item(
            source, title, "/view/123", "magnet:?xt=urn:btih:" + "f" * 40 + "&dn=" + quote(title)
        )
        return [row], False

    monkeypatch.setattr(demo, "search", bd_items)
    client = TestClient(app)
    result = client.post(
        "/api/work-searches",
        json={
            **SELECTION,
            "keys": [t["key"] for t in split["targets"]],
            "sources": ["nyaa"],
        },
    ).json()
    assert any("S2" in q for q in result["sources"][0]["queries"])
    (item,) = result["items"]
    assert item["pack_part"] == {"first": 24, "last": 46, "label": 2}
    # 草稿一旦保存，重新打开和提交不依赖节目站当时是否能取回集表。
    monkeypatch.setattr(fixtures, "targets", lambda *args: [])
    endpoint = "/api/work-searches/" + result["id"] + "/download"
    response = client.post(endpoint, json=pick(item))
    assert response.status_code == 202, response.text
    lib = app.state.library
    (row,) = service.list_transfers(lib.folder, lib.config(), response.json()["collection_id"])
    assert service._link_meta(row)["parts"] == split["parts"]


@pytest.mark.integration
def test_split_work_import_and_mapped_range(app, split, monkeypatch):
    client = TestClient(app)
    keys = [t["key"] for t in split["targets"]]
    paths = [f"[{n:02d}].mkv" for n in range(1, 24)]
    for label, options in [
        ("S2 [01-23] [BDRip]", {}),
        ("第二季 [01-23 合集]", {"subtitle_assumption": "detect"}),
        ("[01-23 合集]", {"episode_offset": 23, "subtitle_assumption": "detect"}),
    ]:
        req = {**SELECTION, "keys": keys, **options, "torrent_base64": torrent(label, paths, False)}
        res = client.post("/api/work-transfers", json=req)
        assert res.status_code == 202, res.text
    monkeypatch.setattr(matching, "season_mapping", lambda *args: keys[23:])
    res = client.post(
        "/api/work-transfers",
        json={
            **SELECTION,
            "keys": keys[23:],
            "subject_id": "100",
            "subtitle_assumption": "detect",
            "torrent_base64": torrent("[全23话]", paths, False),
        },
    )
    assert res.status_code == 202, res.text
    lib = app.state.library
    (row,) = service.list_transfers(lib.folder, lib.config(), res.json()["collection_id"])
    assert service._link_meta(row)["pack_part"]["first"] == 24
    assert row["link_episode_offset"] == 23


@pytest.mark.integration
def test_split_loose_episode_saved_scope(app, split, monkeypatch):
    monkeypatch.setattr(demo, "web_search", _split_items)
    client = TestClient(app)
    result = client.post(
        "/api/work-searches",
        json={
            **SELECTION,
            "keys": [t["key"] for t in split["targets"]],
            "target": "web",
            **MIKAN,
        },
    ).json()
    ep = next(i for i in result["items"] if "S02E01" in i["title"])
    assert ep["target_key"] == "S01E24"
    submit(client, result, [{**pick(ep), "target_key": "S01E01", "episode_offset": 0}], 422)
    cid = submit(client, result, [pick(ep)], episode_offset=23)["collection_id"]
    lib = app.state.library
    (task,) = service.list_transfers(lib.folder, lib.config(), cid)
    assert task["link_episode_offset"] == 23
    assert service._link_meta(task)["parts"] == split["parts"]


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


@pytest.mark.integration
def test_unnumbered_web_pack_requires_full_manifest(app, monkeypatch):
    title = "[Orbit] 星轨档案 春之章 ／ Hoshi Kiroku - Haru [WEBRip 1080p HEVC-10bit AAC][简繁内封]"
    release = sources.make_item("mikan", title, "/Home/Episode/1", "/Download/1.torrent")
    monkeypatch.setattr(demo, "web_search", lambda *args: ([release], False))
    client = TestClient(app)
    result = find(client, MIKAN)
    (item,) = result["items"]
    assert item.get("web_role") == "pack" and item["pack_status"] == "review"
    assert not item.get("target_key") and not item.get("skip_reason")

    paths = [f"{key}.mkv" for key in KEYS[:-1]]
    monkeypatch.setattr(
        feeds, "fetch_torrent_bytes", lambda *args: base64.b64decode(torrent(title, paths, False))
    )
    rejected = submit(client, result, [pick(item)], 422)
    assert rejected["detail"]["code"] == "NOT_SEASON_PACK"
    assert not app.state.library.store.one("SELECT 1 FROM collections")
    paths.append(f"{KEYS[-1]}.mkv")
    accepted = submit(client, result, [pick(item)])
    lib = app.state.library
    (task,) = service.list_transfers(lib.folder, lib.config(), accepted["collection_id"])
    assert task["link_role"] == "pack" and task["tier"] == "web"


@pytest.mark.integration
def test_web_specials_are_downloaded_alone_and_never_take_regular_episodes(app, monkeypatch):
    titles = {
        "pack": "[Orbit] Hoshi Kiroku OVA [01-02] [WEB-DL 1080p][CHS]",
        "single": "[Orbit] Hoshi Kiroku SP02 [WEB-DL 1080p][CHS]",
        "regular": "[Orbit] Hoshi Kiroku [01-13] [WEB-DL 1080p][CHS]",
        "mixed": "[Orbit] Hoshi Kiroku TV [01-13]+SP [WEB-DL 1080p][CHS]",
        "named": "[Orbit] Hoshi Kiroku SP Anniversary [WEB-DL 1080p][CHS]",
        "labelled": "[Orbit] Hoshi Kiroku [特別篇] - 02 [1080P][WEB-DL][AAC AVC][CHT][MP4]",
        "trailing": "[Orbit] Hoshi Kiroku - 02 特别篇 [1080P][WEB-DL][CHS]",
    }
    releases = [
        sources.make_item("mikan", title, f"/Home/Episode/{n}", f"/Download/{n}.torrent")
        for n, title in enumerate(titles.values(), 1)
    ]
    monkeypatch.setattr(demo, "web_search", lambda *args: (releases, False))
    client, lib = TestClient(app), app.state.library
    mixed = {**SELECTION, **MIKAN, "keys": ["S00E01", "S00E02", *KEYS], "target": "web"}
    refused = client.post("/api/work-searches", json=mixed)
    assert refused.status_code == 422 and "分开选" in refused.json()["detail"]["message"]

    result = find(client, {**MIKAN, "keys": ["S00E01", "S00E02"]})
    items = {name: next(i for i in result["items"] if i["title"] == t) for name, t in titles.items()}
    assert items["pack"]["pack_status"] == "season"
    assert items["single"]["target_key"] == items["labelled"]["target_key"] == "S00E02"
    # 编号写在前面的是正篇第 2 集，不能当成特别篇。
    assert items["trailing"]["skip_reason"]
    regular = find(client, MIKAN)["items"]
    labelled = next(i for i in regular if i["title"] == titles["labelled"])
    assert "特别篇" in labelled["skip_reason"] and not labelled.get("target_key")
    assert items["regular"]["skip_reason"] and items["mixed"]["skip_reason"]
    paths = [f"[{n:02d}].mkv" for n in range(1, 14)]
    monkeypatch.setattr(
        feeds, "fetch_torrent_bytes", lambda *args: base64.b64decode(torrent("Pack", paths, False))
    )
    # 标题写特别篇，清单却是正篇的 01–13：前两集不能当成特别篇。
    rejected = submit(client, result, [pick(items["pack"])], 422)
    assert rejected["detail"]["code"] == "NOT_SEASON_PACK"
    assert not lib.store.one("SELECT 1 FROM collections")
    paths[:] = ["SP01.mkv", "SP02.mkv"]
    accepted = submit(client, result, [pick(items["pack"])])
    order = lib.collection(accepted["collection_id"])
    assert [t["key"] for t in order["targets"]] == ["S00E01", "S00E02"]

    # 只有标题没有编号的单个特别篇：看过文件后指定是哪一集，不要求凑齐全部特别篇。
    assert client.delete(f"/api/collections/{order['id']}").is_success
    result = find(client, {**MIKAN, "keys": ["S00E01", "S00E02"]})
    named = pick(next(i for i in result["items"] if i["title"] == titles["named"]))
    paths[:] = ["SP Anniversary.mkv"]
    body = {k: named[k] for k in ("release_id", "origin_id")} | {"target_keys": ["S00E02"]}
    url = f"/api/work-searches/{result['id']}/download"
    unclear = client.post(url, json=body)
    assert unclear.status_code == 422
    assert unclear.json()["detail"]["coverage"]["files"][0]["state"] == "unknown"
    accepted = client.post(url, json={**body, "files": {paths[0]: "S00E02"}})
    assert accepted.is_success, accepted.text
    task, = client.get(f"/api/collections/{accepted.json()['collection_id']}/transfers").json()["items"]
    assert task["selected_keys"] == ["S00E02"]


@pytest.mark.integration
def test_web_movie_download_publishes_one_feature_and_reuses_the_archive(app):
    client, lib = TestClient(app), app.state.library
    result = find(client, {**MOVIE, **MIKAN, "sources": ["nyaa", "dmhy", "mikan"]})
    (feature,) = result["items"]
    assert feature["sources"] == ["dmhy", "mikan", "nyaa"]
    assert feature["web_role"] == "pack" and feature["match_level"] == "exact"
    assert not feature.get("target_key") and not feature.get("pack_status")
    assert not lib.store.one("SELECT 1 FROM collections")
    options = {"subtitle_assumption": "hardsub_zh_hant"}
    accepted = submit(client, result, [pick(feature)], **options)
    cid = accepted["collection_id"]
    repeated = find(client, {}, cid)
    assert submit(client, repeated, [pick(repeated["items"][0])], **options) == accepted
    lib._work_once()
    archive = client.get(f"/api/collections/{cid}").json()
    assert archive["kind"] == "archive" and archive["source_tier"] == "web"
    assert archive["progress"]["published"] == 1
    assert [e["message"] for e in archive["history"] if e["action"] == "published"] == ["电影已入库"]
    (row,) = archive["report"]["rows"]
    assert row["key"] == "movie" and row["subtitle_assumed"] == "hardsub_zh_hant"
    dest = Path(ledger.active_versions(lib.folder, cid)["movie"]["dest"])
    assert dest.is_file() and dest.is_relative_to(lib.config()["movie_root"])
    assert not lib.store.one("SELECT 1 FROM subscriptions")


@pytest.mark.integration
def test_web_movie_rechecks_search_results_and_rejects_episode_picks(app, monkeypatch):
    excluded = [
        "星轨档案 [01] [WEB-DL]",
        "星轨档案 剧场版 [BDRip]",
        "星轨档案 剧场版 PV [WEB-DL]",
        "星轨档案 剧场版 [RAW]",
    ]

    def releases(collection, source, query, page):
        # 同一种子在动漫花园未标来源，Nyaa 的标题才写明 WEBRip。
        titles = (
            ["星轨档案 [1080p]"] if source == "dmhy"
            else ["Hoshi.Kiroku.Movie.2025.WEBRip.1080p", *excluded]
        )
        return [
            sources.make_item(source, title, f"/view/{i}", "magnet:?xt=urn:btih:" + str(i) * 40)
            for i, title in enumerate(titles, 1)
        ], False

    monkeypatch.setattr(demo, "web_search", releases)
    client = TestClient(app)
    result = find(client, {**MOVIE, "sources": ["dmhy", "nyaa"]})
    movie, *skipped = result["items"]
    assert movie["sources"] == ["dmhy", "nyaa"] and movie["web_role"] == "pack"
    assert movie["match_level"] == "exact"
    assert {item["title"] for item in skipped} == set(excluded)
    for item in skipped:
        assert item["skip_reason"] and "web_role" not in item
        submit(client, result, [pick(item)], 422)
    submit(client, result, [{**pick(movie), "target_key": "movie"}], 422)
    submit(client, result, [pick(movie)], 422, episode_offset=1)
    submit(client, result, [{**pick(movie), "episode_offset": 1}], 422)
    submit(client, result, [pick(movie)], 422, files={"film.mkv": "S01E01"})
    lib = app.state.library
    assert not lib.store.one("SELECT 1 FROM collections")
    files = {"HEVC.mkv": "movie", "AVC.mkv": ""}
    accepted = submit(client, result, [pick(movie)], files=files)
    assert accepted["transfers"][0]["tier"] == "web"
    assert submit(client, result, [pick(movie)], files=files) == accepted
    task, = service.list_transfers(lib.folder, lib.config(), accepted["collection_id"])
    assert service._link_meta(task)["selected"]["files"] == files


@pytest.mark.integration
def test_web_movie_manual_import_checks_the_torrent_before_creating_an_archive(app):
    client = TestClient(app)
    body = {**MOVIE, "subtitle_assumption": "detect"}
    url = "/api/work-transfers"
    tv = torrent("星轨档案 剧场版 [WEB-DL]", ["S01E01.mkv"], False)
    assert client.post(url, json={**body, "torrent_base64": tv}).status_code == 422
    film = torrent("星轨档案 剧场版 [WEB-DL]", ["星轨档案 剧场版.mkv"], False)
    body["torrent_base64"] = film
    episode = {**body, "role": "episode", "target_keys": ["movie"]}
    assert client.post(url, json=episode).status_code == 422
    assert not app.state.library.store.one("SELECT 1 FROM collections")
    accepted = client.post(url, json=body)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["transfer"]["tier"] == "web"


@pytest.mark.integration
@pytest.mark.slow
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
        patch.setattr("backend.media.network.search_episode", lambda *a, **kw: pytest.fail("硬字幕无需联网查找"))
        lib._work_once()
        assert lib.online._step() > 0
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


@pytest.mark.integration
def test_web_continuous_numbers_and_manual_pick_publish_together(app, monkeypatch):
    def releases(collection, source, query, page):
        items = []
        for number in (50, 53):
            title = f"【示例组】【星轨档案】【{number}】【GB_MP4】【1920X1080】"
            h = hashlib.sha1(title.encode()).hexdigest()
            item = sources.make_item(source, title, "/Home/Episode/" + h, "magnet:?xt=urn:btih:" + h)
            items.append({**item, "_recipe": f"rss_ep:1:{number}:1"})
        return items, False

    monkeypatch.setattr(demo, "web_search", releases)
    client, lib = TestClient(app), app.state.library
    result = find(client, MIKAN)
    episodes = {item["raw_episode"]: item for item in result["items"]}
    assert all(item["target_key"] is None for item in episodes.values())
    # 全局偏移将 50 对到第 1 集，单独把跳号的 53 对到第 2 集。
    first = {**pick(episodes[50]), "target_key": KEYS[0]}
    second = {**pick(episodes[53]), "target_key": KEYS[1], "episode_offset": -51}
    accepted = submit(client, result, [second, first], episode_offset=-49)
    lib._work_once()
    rows = lib.collection(accepted["collection_id"])["report"]["rows"]
    assert [row["key"] for row in rows if row.get("published")] == KEYS[:2]


@pytest.mark.integration
def test_partial_fill_and_validation(app):
    client, lib = TestClient(app), app.state.library
    result = find(client, {**MIKAN, "subgroup_id": "370"})
    assert all(i.get("web_role") == "episode" for i in result["items"])
    first = pick(next(i for i in result["items"] if i.get("target_key") == "S01E01"))
    submit(client, result, [first, first], 422)
    submit(client, result, [first, {**first, "target_key": KEYS[1], "episode_offset": 1}], 422)
    submit(client, result, [first], 422, episode_offset=1)
    submit(client, result, [{**first, "episode_offset": False}], 422)
    submit(client, result, [{**first, "episode_offset": 1}], 422)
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

    # 只补几集的整包不能悄悄换掉已入库或正在下载的集。确认替换后，入库前先停下预览。
    def fill(keys, name="Show S01", **options):
        paths = [f"Show {key}.mkv" for key in keys]
        body = {"torrent_base64": torrent(name, paths, False), "target_keys": keys, **options}
        return client.post(url, json=body)

    busy = fill([KEYS[1], KEYS[4]], replace_published=True)
    assert busy.status_code == 409 and busy.json()["detail"]["code"] == "DUPLICATE"
    published = fill([KEYS[0], KEYS[4]])
    assert published.status_code == 409 and published.json()["detail"]["code"] == "TARGET_PUBLISHED"
    assert not lib.collection(cid)["decisions"].get("preview_once")
    assert fill([KEYS[4], KEYS[5]]).status_code == 202
    assert fill([KEYS[0], KEYS[6]], "Show S01 v2", replace_published=True).status_code == 202
    assert lib.collection(cid)["decisions"]["preview_once"]


@pytest.mark.integration
def test_requested_preview_holds_an_automatic_order_until_confirmed(app):
    """自动入库的片单补集和同号替换：请求先预览就都停在写入前，确认以后设置照旧。"""
    client, lib = TestClient(app), app.state.library

    def work():
        while lib._work_once():
            pass

    def files():
        return {
            p.name: p.read_bytes()
            for p in Path(lib.config()["tv_root"]).rglob("*.mkv")
        }

    def confirm(cid):
        plan = lib.preview(cid)
        assert lib.apply(plan["id"], plan["plan_version"])["scheduled"]
        work()

    def episode(key, **options):
        result = find(client, {**MIKAN, "subgroup_id": "370"})
        item = next(i for i in result["items"] if i.get("target_key") == key)
        return submit(client, result, [pick(item)], **options)

    first = episode(KEYS[0])
    cid = first["collection_id"]
    assert first["entry"] == {"preview": False, "once": False}
    work()
    before = files()
    assert len(before) == 1

    # 作品页带着「入库前预览」补一集：仍加到原片单，但不自动写入。
    added = episode(KEYS[1], policy={"preview": True})
    assert added["collection_id"] == cid and added["entry"] == {"preview": True, "once": True}
    work()
    assert files() == before
    (listed,) = client.get("/api/collections").json()["items"]
    assert listed["awaiting_preview"] and listed["policy"]["preview"] is False
    confirm(cid)
    both = files()
    assert len(both) == 2 and lib.collection(cid)["entry"] == {"preview": False, "once": False}

    # 片单页用蓝光版替换同一集。
    replaced = client.post(
        f"/api/collections/{cid}/transfers",
        json={
            "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
            "title": "[Orbit] 星轨档案 S01E01 [BDRip 1080p]",
            "role": "episode",
            "target_keys": KEYS[:1],
            "tier": "bdrip",
            "demo_recipe": "rss_ep:1:1:1",
            "policy": {"preview": True},
        },
    )
    assert replaced.status_code == 202 and replaced.json()["entry"]["once"]
    work()
    row = lib.collection(cid)["report"]["rows"][0]
    assert files() == both and row["tier"] == "bdrip" and not row["published"]
    confirm(cid)
    assert lib.collection(cid)["report"]["rows"][0]["published"] and files() != both

    # 确认只管这两次，之后照旧自动入库。
    assert not episode(KEYS[2])["entry"]["preview"]
    work()
    assert len(files()) == 3


@pytest.mark.integration
def test_saved_numbers_keep_the_last_results_until_the_files_are_checked_again(app):
    """整包分三次改集号：重算期间进度不归零，也不写入，保存了几个、核对到几个分开显示。"""
    client, lib = TestClient(app), app.state.library
    result = find(client, {**MIKAN, "subgroup_id": "382"})
    pack = next(i for i in result["items"] if i.get("web_role") == "pack")
    accepted = submit(client, result, [pick(pack)], policy={"preview": True})
    cid = accepted["collection_id"]

    def detail():
        return client.get(f"/api/collections/{cid}").json()

    def pass_without_review():
        with lib.store.tx() as run:
            run("UPDATE collections SET lease='lag',lease_until=?,next_run=-1 WHERE id=?", (lib.now() + 120, cid))
        lib.refresh(cid, "lag")

    while lib._work_once():
        pass
    before = detail()
    files = [v["asset_id"] for v in before["report"]["videos"]]
    assert len(files) == before["progress"]["downloaded"] == len(KEYS)
    assert before["mapping_progress"] == {"saved": 0, "checked": 0, "updating": False}

    # 前两个互换，再换两个，最后把剩下的一起提交。
    swapped = [KEYS[n ^ 1] for n in range(len(KEYS))]
    checked = 0
    for first, last in ((0, 2), (2, 4), (4, len(KEYS))):
        lib.decide(cid, "resequence", {"mappings": {files[n]: [swapped[n]] for n in range(first, last)}})
        pass_without_review()
        now = detail()
        assert now["progress"] == before["progress"] and now["report"]["rows"] == before["report"]["rows"]
        assert now["mapping_progress"] == {"saved": last, "checked": checked, "updating": True}
        with pytest.raises(HTTPException) as busy:
            lib.preview(cid)
        assert busy.value.status_code == 409 and busy.value.headers["Retry-After"]
        while lib._work_once():
            pass
        before, checked = detail(), last
        assert before["mapping_progress"] == {"saved": last, "checked": last, "updating": False}
        assert before["progress"]["downloaded"] == len(KEYS)
    assert [v["keys"] for v in before["report"]["videos"]] == [[key] for key in swapped]
    assert not list(Path(lib.config()["tv_root"]).rglob("*.mkv"))

    # 下载器迟迟没有返回清单时不再等，照常说明在等什么。
    lib.decide(cid, "resequence", {"mappings": {files[0]: []}})
    lib.clock.advance(61)
    pass_without_review()
    assert "WAIT_FILES" in [i["code"] for i in detail()["report"]["issues"]]


@pytest.mark.integration
def test_a_corrected_number_frees_the_released_one(app):
    """异组把第 10、11 集错编成 11、12：改正以后按实际集号判断占用，真正的第 12 集能补。"""
    client, lib = TestClient(app), app.state.library

    def episode(key, group, status=202):
        result = find(client, {**MIKAN, "subgroup_id": group})
        item = next(i for i in result["items"] if i.get("target_key") == key)
        return submit(client, result, [pick(item)], status, policy={"preview": True})

    def settle():
        while lib._work_once():
            pass
        return lib.collection(cid)["report"]

    cid = episode(KEYS[9], "370")["collection_id"]
    for key in KEYS[10:]:
        episode(key, "382")
    report = settle()
    ids = {v["keys"][0]: v["asset_id"] for v in report["videos"]}
    refused = episode(KEYS[11], "370", 409)["detail"]["message"]
    assert KEYS[11] in refused and "已有下载任务" in refused and "发布编号" not in refused

    lib.decide(cid, "resequence", {"mappings": {ids[KEYS[10]]: [], ids[KEYS[11]]: [KEYS[10]]}})
    settle()
    transfers = client.get(f"/api/collections/{cid}").json()["report"]["transfers"]
    assert [(t["target_keys"], t["effective_keys"]) for t in transfers] == [
        ([KEYS[9]], [KEYS[9]]), ([KEYS[10]], []), ([KEYS[11]], [KEYS[10]]),
    ]
    refused = episode(KEYS[10], "370", 409)["detail"]["message"]
    assert f"发布编号是 {KEYS[11]}" in refused and "移除这个下载" in refused

    episode(KEYS[11], "370")
    settle()
    for _ in range(2):  # 反复预览也只有三个不同的成品。
        plan = lib.preview(cid)
        videos = [f for f in plan["files"] if f["kind"] == "video"]
        assert sorted(f["key"] for f in videos) == KEYS[9:]
        assert len({f["source"] for f in videos}) == 3


@pytest.mark.integration
def test_web_source_restrictions_and_cross_search(app):
    client = TestClient(app)
    for options in (
        {"sources": ["u2"]},
        {"sources": ["mikan"]},
        {**MIKAN, "subgroup_id": "1/2"},
        {"sources": ["mikan", "dmhy"], "bangumi_id": "9001"},
        {**MIKAN, "sources": ["nyaa", "mikan"], "bangumi_id": "1:2"},
        {"keys": [*KEYS, "S02E01", "S02E02"]},
        {**MOVIE, "sources": ["u2"]},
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
    # 同一发行包只有这次也勾选了蜜柑，才能从蜜柑下载。片名搜索词不替代字幕组编号。
    mixed = find(client, {**MIKAN, "sources": ["mikan", "dmhy", "nyaa"], "query": "Hoshi Kiroku"})
    assert {s["source"]: s["queries"] for s in mixed["sources"]} == {
        "dmhy": ["Hoshi Kiroku"], "mikan": [], "nyaa": ["Hoshi Kiroku"],
    }
    assert mixed["items"][0]["sources"] == ["dmhy", "mikan", "nyaa"]
    accepted = submit(client, mixed, [pick(mikan["items"][0])])
    assert accepted["transfers"][0]["source"] == "mikan"


@pytest.fixture
def web_cloud_search(tmp_path, monkeypatch):
    def submit_immediately(fn, *args, **kwargs):
        # 同步执行并直接暴露异常，成功时保留线程池返回 Future 的契约。
        task = Future()
        task.set_result(fn(*args, **kwargs))
        return task

    targets = [{"season": 1, "episode": n, "key": KEYS[n - 1]} for n in (1, 2)]
    items = [
        sources.make_item("mikan", f"[Group] Show [{n}]", f"/Home/Episode/{n}",
                          f"magnet:?xt=urn:btih:{n:040x}")
        for n in (50, 53)
    ]
    monkeypatch.setattr("backend.catalog.metadata.get_episodes", lambda *args: targets)
    monkeypatch.setattr(search, "mikan_items", lambda *args: items)
    monkeypatch.setattr(search._pool, "submit", submit_immediately)
    monkeypatch.setattr(cloud_jobs.openlist, "read", lambda root: {"id": "test", "folder": "/archive"})
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        lib = client.app.state.library
        lib.configure({"download_root": str(tmp_path / "downloads"), "tv_root": str(tmp_path / "tv")})
        c = lib.create(
            {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "5", "year": 2026},
            "aired", targets, {"season_pack": True},
        )
        result = find(client, MIKAN, c["id"])
        episodes = {i["raw_episode"]: i for i in result["items"]}
        picks = [
            {**pick(episodes[50]), "target_key": KEYS[0]},
            {**pick(episodes[53]), "target_key": KEYS[1], "episode_offset": -51},
        ]
        yield client, lib, c, result, picks


@pytest.mark.integration
def test_web_cloud_episodes_keep_individual_offsets_and_jobs(web_cloud_search):
    client, lib, c, result, picks = web_cloud_search
    options = {"episode_offset": -49, "downloader": "115"}
    accepted = submit(client, result, picks, **options)
    assert accepted == submit(client, result, picks, **options)
    assert [t["target_keys"] for t in accepted["transfers"]] == [[KEYS[0]], [KEYS[1]]]
    rows = service.list_transfers(lib.folder, lib.config(), c["id"])
    assert [r["link_episode_offset"] for r in rows] == [-49, -51]
    jobs = [cloud_jobs.job_for(lib.folder, r["id"]) for r in rows]
    assert [j["kind"] for j in jobs] == ["direct", "direct"]
    assert len({j["folder"] for j in jobs}) == 2
    for job, number in zip(jobs, (50, 53), strict=True):
        assert job["btih"] == f"{number:040x}"
        cloud_jobs.update(
            lib.folder, job["transfer_id"], phase="review",
            manifest=json.dumps([{"name": f"Show [{number}].mkv"}]),
        )
    lib.downloads.step()
    batch = service.load_assets(lib.folder, lib.config(), c)
    assert not batch["issues"] and "pack_manifests" not in batch
    assert [t["cloud"]["phase"] for t in batch["transfers"]] == ["sync", "sync"]
    assert not any(t["boostable"] for t in batch["transfers"])


@pytest.mark.integration
def test_web_cloud_batch_rolls_back_on_later_qb_conflict(web_cloud_search):
    client, lib, c, result, picks = web_cloud_search
    lib.configure({"qb_url": "http://localhost:18913"})
    qb = submit(client, result, [picks[1]])["transfers"][0]
    conflict = submit(client, result, picks, 409, episode_offset=-49, downloader="115")
    assert conflict["detail"]["code"] == "DUPLICATE"
    url = f"/api/collections/{c['id']}/transfers"
    (remaining,) = client.get(url).json()["items"]
    assert remaining["id"] == qb["id"] and remaining["boostable"]
    with db(lib.folder, "live") as conn:
        assert not conn.execute("SELECT 1 FROM cloud_jobs").fetchone()


def test_mikan_cloud_pack_and_web_episode_require_public_source(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cloud_jobs.openlist, "read", lambda root: {"id": "test", "folder": "/archive"}
    )
    config = {"mode": "live", "download_root": str(tmp_path)}
    for source in ("mikan", "dmhy"):
        with pytest.raises(TransferError):
            cloud_jobs.check(tmp_path, config, source, "private", ["a" * 40], "pack")
        with pytest.raises(TransferError, match="公开"):
            cloud_jobs.check(tmp_path, config, source, "private", ["a" * 40], "episode", tier="web")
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
    assert web.analyze({"title": "示例 #01 [WEBRip]"}, c, 12)["target_key"] == "S01E13"
    for label in ("S02", "剧场版", "PV", "[01.5]", "#01 #03"):
        assert "web_role" not in web.analyze({"title": f"示例 {label} [WEBRip]"}, c), label
    assert "web_role" not in web.analyze({"title": "示例 [1080p][简繁内封]"}, c)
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


def test_web_search_rejects_year_conflicts_and_other_works_while_keeping_valid_sequels():
    # 第 5 季（2022 播）搜索中，14 条第 3 季（2017 播，带副标题）全部提示年份冲突。
    s5 = {
        "work": {"kind": "tv", "title": "Pedal Road", "aliases": ["Pedal Road Limit Break"]},
        "policy": {"season_pack": True},
        "targets": [
            {"key": f"S05E{i:02d}", "season": 5, "episode": i, "date": f"2022-10-{i:02d}"}
            for i in range(1, 15)
        ],
    }
    for ep in range(1, 15):
        old_s3 = web.analyze(
            {
                "title": f"[SubGroup] Pedal Road New Generation - {ep:02d} [1080p]",
                "published": f"2017-01-{ep:02d}T12:00:00Z",
            },
            s5,
        )
        assert "web_role" not in old_s3 and "年份冲突" in old_s3["skip_reason"], old_s3

    # S2 - 01..12 与 3rd Season - 01..12 全部指向指定季；第一季、合集、总集篇和其他作品均被排除。
    s2 = {
        "work": {"kind": "tv", "title": "Star Runner", "aliases": []},
        "policy": {"season_pack": True},
        "targets": [
            {"key": f"S02E{i:02d}", "season": 2, "episode": i, "date": f"2026-04-{i:02d}"}
            for i in range(1, 13)
        ],
    }
    for ep in range(1, 13):
        hit = web.analyze({"title": f"[SubGroup] Star Runner S2 - {ep:02d} [1080p]"}, s2)
        assert hit.get("web_role") == "episode" and hit.get("target_key") == f"S02E{ep:02d}", hit
    s3 = {
        "work": {"kind": "tv", "title": "Vending Bot", "aliases": []},
        "policy": {"season_pack": True},
        "targets": [
            {"key": f"S03E{i:02d}", "season": 3, "episode": i, "date": f"2026-07-{i:02d}"}
            for i in range(1, 13)
        ],
    }
    for ep in range(1, 13):
        hit = web.analyze({"title": f"[SubGroup] Vending Bot 3rd Season - {ep:02d} [1080p]"}, s3)
        assert hit.get("web_role") == "episode" and hit.get("target_key") == f"S03E{ep:02d}", hit
    wrong_s1 = web.analyze({"title": "[SubGroup] Star Runner S1 - 03 [1080p]"}, s2)
    assert "web_role" not in wrong_s1 and "S1" in wrong_s1["skip_reason"]
    assert "web_role" not in web.analyze({"title": "[SubGroup] Star Runner S2 - 03 总集篇 [1080p]"}, s2)
    assert "web_role" not in web.analyze({"title": "[SubGroup] Unrelated Show S2 - 03 [1080p]"}, s2)
    batch_s2 = web.analyze({"title": "[SubGroup] Star Runner S2 [01-12 合集] [1080p]"}, s2)
    assert batch_s2.get("web_role") == "pack"

    # 含「1/2」和「2024」的 25–36 集正确对应且不产生第 1、2 集，旧版（1989）被年份冲突排除。
    half = {
        "work": {"kind": "tv", "title": "Koma 1/2", "original_title": "コマ½", "aliases": ["Koma 1/2 (2024)"]},
        "policy": {"season_pack": True},
        "targets": [
            {
                "key": f"S01E{i:02d}",
                "season": 1,
                "episode": i,
                "date": f"2024-10-{i:02d}" if i <= 12 else (f"2025-10-{i - 12:02d}" if i <= 24 else f"2026-10-{i - 24:02d}"),
            }
            for i in range(1, 37)
        ],
    }
    got_keys = []
    for ep in range(25, 37):
        res = web.analyze(
            {
                "title": f"[SubGroup] Koma 1/2 (2024) - {ep:02d} [1080p]",
                "published": f"2026-10-{ep - 24:02d}T12:00:00Z",
            },
            half,
        )
        assert res.get("web_role") == "episode" and res.get("target_key") == f"S01E{ep:02d}", res
        got_keys.append(res["target_key"])
        season_pack.require_single_episode(
            [f"[SubGroup] Koma 1/2 (2024) - {ep:02d} [1080p].mkv"],
            half,
            f"S01E{ep:02d}",
            release=f"[SubGroup] Koma 1/2 (2024) - {ep:02d} [1080p]",
        )
    assert "S01E01" not in got_keys and "S01E02" not in got_keys
    old_half = web.analyze(
        {"title": "[OldGroup] Koma 1/2 (1989) - 25 [1080p]", "published": "2020-01-01T00:00:00Z"},
        half,
    )
    assert "web_role" not in old_half and "年份冲突" in old_half["skip_reason"]


def test_part2_pack_with_full_season_files_reports_published_first_half_overlap(tmp_path, monkeypatch):
    # 最终季搜索中 2021 旧版估为 0，2026 新包估为 12；标题写 Part 2 但实际含 24 集时提示前半重复。
    targets = [
        {"key": f"S03E{i:02d}", "season": 3, "episode": i, "date": f"2024-12-{i:02d}"}
        for i in range(1, 13)
    ] + [
        {"key": f"S03E{i:02d}", "season": 3, "episode": i, "date": f"2026-03-{i - 12:02d}"}
        for i in range(13, 25)
    ]
    scope = {
        "id": "final-s3",
        "work": {"kind": "tv", "title": "Wild Stage", "aliases": []},
        "policy": {"season_pack": True},
        "targets": targets[12:],  # 只选后半 13–24 集
        "report": {"rows": [{"key": f"S03E{i:02d}", "published": True} for i in range(1, 13)]},
    }

    def fake_search(collection, source, query, page):
        if page:
            return [], False
        return [
            sources.make_item(
                source,
                "[OldGroup] Wild Stage S03 (2021) [13-24] [BDRip 1080p]",
                "/view/1",
                "/download/1.torrent",
                published="2021-06-01T00:00:00Z",
                seeds=50,
            ),
            sources.make_item(
                source,
                "[NewGroup] Wild Stage Final Season S03 (2026) (13-24) [BDRip 1080p]",
                "/view/2",
                "/download/2.torrent",
                published="2026-04-01T00:00:00Z",
                seeds=10,
            ),
        ], False

    monkeypatch.setattr(demo, "search", fake_search)
    res = search.start(tmp_path, {"mode": "demo"}, scope, {"sources": ["nyaa"]})
    by_title = {item["title"]: item for item in res["items"]}
    old_item = by_title["[OldGroup] Wild Stage S03 (2021) [13-24] [BDRip 1080p]"]
    new_item = by_title["[NewGroup] Wild Stage Final Season S03 (2026) (13-24) [BDRip 1080p]"]
    assert old_item["estimated_targets"] == 0 and "年份" in old_item["match_reason"]
    assert new_item["estimated_targets"] == 12
    assert res["items"][0]["id"] == new_item["id"]

    # 季号明确但集号范围不符时，422 列出被解析的起止集和差异。
    with pytest.raises(TransferError, match=r"第 1–6 集.*第 13–24 集"):
        season_pack.require("[Group] Wild Stage S03 [01-06] [BDRip]", scope)

    # 标题写 Part 2 但包内实际有 24 集（含已入库的前 12 集）时，清单核对标出前半重复，避免重复下载。
    full_24 = [f"[NewGroup] Wild Stage S03E{i:02d}.mkv" for i in range(1, 25)]
    check = service.inspect(
        tmp_path,
        {"mode": "demo"},
        scope,
        {"torrent_base64": torrent("[NewGroup] Wild Stage S03 Part 2", full_24, False)},
    )
    assert not check["ok"]
    assert check["already_published"] == [f"S03E{i:02d}" for i in range(1, 13)]
    assert "已在媒体库" in check["message"]
