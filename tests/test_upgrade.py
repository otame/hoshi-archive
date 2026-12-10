"""自动洗版：WEB 扫到 BD 就换成 BD，BD 换成指定压制组。"""

import hashlib
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.clock import ManualClock
from backend.media import ledger, publish, workflow
from backend.settings import defaults, validated
from backend.transfers import demo
from backend.transfers.sources import make_item
from backend.upgrade import rules, scanner as scanner_mod

FRIEREN = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "209867",
    "title": "葬送的芙莉莲",
    "original_title": "葬送のフリーレン",
    "english_title": "Frieren: Beyond Journey's End",
    "romanized_titles": ["Sousou no Frieren"],
    "year": 2023,
}


def _season(work, season, count, year=2023):
    return {
        "work": work,
        "policy": {"season_pack": work["kind"] == "tv"},
        "targets": [
            {
                "key": f"S{season:02d}E{i:02d}",
                "season": season,
                "episode": i,
                "date": f"{year}-10-01",
            }
            for i in range(1, count + 1)
        ],
    }


def _item(title, seeders=5, digest_seed=None):
    infohash = hashlib.sha1((digest_seed or title).encode()).hexdigest()
    return make_item(
        "nyaa", title, "/view/1", "magnet:?xt=urn:btih:" + infohash, infohash, 1, seeders
    )


@pytest.fixture(autouse=True)
def _probe(monkeypatch):
    import shutil

    if not shutil.which("ffprobe"):
        fake = lambda path, cfg, require_video=True: {  # noqa: E731
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        }
        monkeypatch.setattr(workflow, "probe", fake)
        monkeypatch.setattr(publish, "probe", fake, raising=False)


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------


def test_groups_are_canonical_ordered_and_required_when_a_rule_needs_them(tmp_path):
    assert rules.parse_groups("vcb studio， Moozzi2、自家压制\nVCB-Studio") == [
        "VCB-Studio",
        "Moozzi2",
        "自家压制",
    ]
    config = defaults(tmp_path, "demo")
    assert (config["upgrade_web"], config["upgrade_bd"], config["upgrade_groups"]) == (
        "off",
        False,
        "",
    )
    saved = validated(config, {"upgrade_bd": True, "upgrade_groups": "mozzi2, vcb-studio"})
    assert saved["upgrade_groups"] == "Moozzi2, VCB-Studio"
    for patch in ({"upgrade_bd": True}, {"upgrade_web": "groups"}, {"upgrade_web": "bd"}):
        with pytest.raises(HTTPException):
            validated(config, patch)
    assert validated(config, {"upgrade_web": "any"})["upgrade_web"] == "any"


# ---------------------------------------------------------------------------
# 要不要洗
# ---------------------------------------------------------------------------


def test_wanted_follows_the_two_rules():
    web = {"S01E01": "web", "S01E02": "web"}
    bd = {"S01E01": "bd", "S01E02": "bd"}
    none = {}
    off = {"upgrade_web": "off", "upgrade_bd": False, "upgrade_groups": ""}
    assert rules.wanted(off, web, none)[0] is None

    any_bd = {**off, "upgrade_web": "any", "upgrade_groups": "VCB-Studio"}
    want, _ = rules.wanted(any_bd, web, none)
    assert want == {"rule": "web", "accept": None, "prefer": ["VCB-Studio"]}
    # 有一集还是 WEB 就算 WEB。
    assert rules.wanted(any_bd, {**bd, "S01E02": "web"}, none)[0]["rule"] == "web"
    # 已经是 BD：没开「BD 换指定组」就不动。
    assert rules.wanted(any_bd, bd, none)[0] is None

    only = {**off, "upgrade_web": "groups", "upgrade_groups": "VCB-Studio, Moozzi2"}
    assert rules.wanted(only, web, none)[0]["accept"] == ["VCB-Studio", "Moozzi2"]

    regroup = {**off, "upgrade_bd": True, "upgrade_groups": "VCB-Studio, Moozzi2, Snow-Raws"}
    key = rules.group_keys
    # 不在名单里的组：换成名单里任意一个。
    groups = {k: set(key(["Orbit"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == [
        "VCB-Studio",
        "Moozzi2",
        "Snow-Raws",
    ]
    # 在名单第二位：只换成排在它前面的。
    groups = {k: set(key(["Moozzi2"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == ["VCB-Studio"]
    # 已经是首选，或者其中一集落后，按最落后的那一集算。
    groups = {k: set(key(["VCB-Studio"])) for k in bd}
    assert rules.wanted(regroup, bd, groups)[0] is None
    groups["S01E02"] = set(key(["Snow-Raws"]))
    assert rules.wanted(regroup, bd, groups)[0]["accept"] == ["VCB-Studio", "Moozzi2"]
    # 认不出片源的不动。
    assert rules.wanted(regroup, {"S01E01": "unknown"}, none)[0] is None


# ---------------------------------------------------------------------------
# 挑哪一个发行包
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "[VCB-Studio] Sousou no Frieren [Ma10p_1080p]",
        "[VCB-Studio] Sousou no Frieren / 葬送的芙莉莲 / 葬送のフリーレン 10-bit 1080p HEVC BDRip [Fin]",
        "[Moozzi2] Sousou no Frieren [ x265-10Bit Ver. ] - TV + SP",
        "[DBD-Raws][葬送的芙莉莲/Sousou no Frieren/葬送のフリーレン][01-28TV全集][1080P][BDRip][HEVC-10bit][FLAC][MKV]",
        "Frieren.Beyond.Journeys.End.S01.1080p.BluRay.x265-Group",
        "[Judas] Sousou no Frieren (Frieren: Beyond Journey's End) (Season 1) [BD 1080p][HEVC x265 10bit] (Batch)",
        "[EMBER] Sousou no Frieren (2023-2024) (Season 1) [BDRip] [1080p Dual Audio HEVC 10 bits DDP]",
        "[ANK-Raws] 葬送のフリーレン (BDrip 1920x1080 HEVC-YUV420P10 FLAC)",
    ],
)
def test_first_season_packs_of_the_work_are_accepted(title):
    assert rules.reject_reason(_item(title), _season(FRIEREN, 1, 28)) is None


@pytest.mark.parametrize(
    "title, reason",
    [
        # 多出一截名字的是另一部作品或续作。
        ("[Group] Sousou no Frieren Gaiden [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Sousou no Frieren 2 [01-28] [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Another Show [01-28] [BDRip 1080p]", "标题和作品名对不上"),
        ("[Group] Sousou no Frieren 2nd Season [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Sousou no Frieren S1-S2 [BDRip 1080p]", "标题里的季或集数需要人工核对"),
        ("[Group] Sousou no Frieren [01-12] [BDRip 1080p]", "没有覆盖整季"),
        ("[Group] Sousou no Frieren (2011) [BDRip 1080p]", "标题里的年份和播出年份对不上"),
        ("[Group] Sousou no Frieren [WEB-DL 1080p]", "不是 BDRip 或 BD Remux"),
        ("[Group] Sousou no Frieren [BDMV]", "不是 BDRip 或 BD Remux"),
        ("[SubsPlease] Sousou no Frieren [01-28] (1080p)", "不是 BDRip 或 BD Remux"),
        ("[Group] Sousou no Frieren [BDRip 720p]", "分辨率低于 1080p"),
    ],
)
def test_wrong_or_doubtful_packs_are_rejected(title, reason):
    assert rules.reject_reason(_item(title), _season(FRIEREN, 1, 28)) == reason


def test_later_seasons_must_be_named_in_the_title():
    second = _season(FRIEREN, 2, 12, year=2026)
    assert (
        rules.reject_reason(_item("[VCB-Studio] Sousou no Frieren [Ma10p_1080p]"), second)
        == "标题没有写明是第几季"
    )
    for title in (
        "[VCB-Studio] Sousou no Frieren S2 [Ma10p_1080p]",
        "[Group] Sousou no Frieren 2nd Season [BDRip 1080p]",
        "[Group] 葬送的芙莉莲第二季 [BDRip 1080p]",
    ):
        assert rules.reject_reason(_item(title), second) is None, title


def test_dead_torrents_tried_ones_and_other_groups_are_skipped():
    season = _season(FRIEREN, 1, 28)
    vcb = _item("[VCB-Studio] Sousou no Frieren [Ma10p_1080p]")
    assert rules.reject_reason(_item(vcb["title"], seeders=0), season) == "没有做种"
    assert rules.reject_reason(vcb, season, skip={vcb["id"]}) == "已经试过"
    assert rules.reject_reason(vcb, season, accept=["Moozzi2"]) == "不是指定压制组"
    assert rules.reject_reason(vcb, season, accept=["vcb studio"]) is None


def test_a_number_in_the_work_title_is_not_a_year_and_slash_titles_match():
    demon = {"kind": "tv", "title": "魔王2099", "original_title": "魔王2099", "year": 2024}
    assert (
        rules.reject_reason(_item("[Group] 魔王2099 [01-12] [BDRip 1080p]"), _season(demon, 1, 12, 2024))
        is None
    )
    fate = {"kind": "tv", "title": "Fate/stay night", "year": 2006}
    assert rules.names_work("[Group] Fate/stay night [BDRip 1080p]", fate)
    assert not rules.names_work("[Group] Fate/Zero [BDRip 1080p]", fate)


def test_movies_reject_series_packs_of_the_same_name():
    movie = {"kind": "movie", "title": "星轨档案 剧场版", "aliases": ["Hoshi Kiroku Movie"], "year": 2025}
    scope = {"work": movie, "policy": {"season_pack": False}, "targets": [{"key": "movie"}]}
    assert rules.reject_reason(_item("[Orbit] Hoshi Kiroku Movie [BDRip 1080p]"), scope) is None
    assert (
        rules.reject_reason(_item("[Orbit] Hoshi Kiroku Movie [01-12] [BDRip 1080p]"), scope)
        == "标题像是剧集而不是电影"
    )
    assert (
        rules.reject_reason(_item("[Orbit] Hoshi Kiroku [BDRip 1080p]"), scope)
        == "标题和作品名对不上"
    )


def test_pick_puts_the_preferred_group_first():
    season = _season(FRIEREN, 1, 28)
    items = [
        _item("[Moozzi2] Sousou no Frieren [ x265-10Bit Ver. ] - TV + SP", seeders=90),
        _item("[VCB-Studio] Sousou no Frieren [Ma10p_1080p]", seeders=3),
        _item("[Group] Sousou no Frieren [WEB-DL 1080p]", seeders=500),
    ]
    best = rules.pick(items, season, prefer=["VCB-Studio", "Moozzi2"])
    assert [i["groups"][0] for i in best] == ["VCB-Studio", "Moozzi2"]
    # 没有偏好时看做种数。
    assert rules.pick(items, season)[0]["groups"] == ["Moozzi2"]


# ---------------------------------------------------------------------------
# 整条链路（演示模式）
# ---------------------------------------------------------------------------


def _app(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock)
    return app, TestClient(app), clock


def _web_season(client, keys):
    """追更下载一季 WEB 并入库，然后取消订阅（相当于已完结）。"""
    res = client.post(
        "/api/subscriptions",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
            "order": "aired",
            "keys": keys,
            "feeds": [
                {
                    "type": "mikan",
                    "bangumi_id": "9004",
                    "subgroup_id": "382",
                    "subgroup_name": "喵萌奶茶屋",
                    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                }
            ],
            "rules": {"skip_batches": True},
        },
    )
    assert res.status_code == 200, res.text
    cid = res.json()["collection"]["id"]
    done = client.post(
        "/api/demo/tracking/advance",
        json={
            "collection_id": cid,
            "action": "fin",
            "episode": len(keys),
            "poll": True,
            "run_worker": True,
        },
    )
    assert done.status_code == 200, done.text
    assert done.json()["collection"]["progress"]["published"] == len(keys)
    return cid


def _drain(library, rounds=6):
    for _ in range(rounds):
        library._work_once()


@pytest.mark.parametrize("separate_tracking_root", [False, True])
def test_web_season_is_replaced_by_a_bd_pack_once_tracking_ends(
    tmp_path, separate_tracking_root
):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    if separate_tracking_root:
        # 追番目录和剧集库分开：BD 进剧集库的新片单，追番目录里的 WEB 被清掉。
        bangumi = tmp_path / "Bangumi"
        bangumi.mkdir()
        saved = client.put("/api/settings", json={"tracking_root": str(bangumi)})
        assert saved.status_code == 200, saved.text
    keys = [f"S01E{i:02d}" for i in range(1, 7)]
    cid = _web_season(client, keys)
    assert client.get(f"/api/collections/{cid}").json()["source_tier"] == "web"

    # 没开洗版：什么都不做。
    assert scan.run_once() == []
    assert client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["enabled"] is False

    assert client.put("/api/settings", json={"upgrade_web": "any"}).status_code == 200
    # 还在追更的不洗。
    waiting = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert waiting["rule"] is None and "追更" in waiting["text"]
    assert not any(r.get("searched") for r in scan.run_once())

    assert client.delete(f"/api/collections/{cid}/subscription").status_code == 200
    clock.advance(scanner_mod.IDLE_INTERVAL + 1)
    assert client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["rule"] == "web"
    hit = [r for r in scan.run_once() if r.get("submitted")]
    assert len(hit) == 1 and hit[0]["collection_id"] == cid
    assert "BDRip" in hit[0]["title"]
    busy = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert busy["state"] == "submitted" and busy["busy"] is True

    # 下载没入库之前再扫也不会重复下。
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("submitted") for r in scan.run_once(limit=5))

    _drain(library)
    target = hit[0]["target_collection"]
    bd = client.get(f"/api/collections/{target}").json()
    assert bd["source_tier"] == "bd"
    assert bd["progress"]["published"] == len(keys)
    versions = ledger.active_versions(library.folder, target)
    assert {v["tier"] for v in versions.values()} == {"bdrip"}
    for version in versions.values():
        assert Path(version["dest"]).is_file()
    assert (target != cid) is separate_tracking_root
    labels = [e["label"] for e in client.get("/api/activity").json()["items"]]
    assert "洗版命中新版本" in labels
    if separate_tracking_root:
        old = client.get(f"/api/collections/{cid}").json()
        assert all(r.get("replaced") for r in old["report"]["rows"])
        assert not ledger.active_versions(library.folder, cid)
        assert "BD 替换旧版本" in labels
        assert not [p for p in bangumi.rglob("*") if p.suffix in {".mkv", ".mp4"}]
    # 旧的 WEB 文件已经不在媒体库里。
    folder = Path(next(iter(versions.values()))["dest"]).parent
    assert sorted(p.suffix for p in folder.iterdir() if p.suffix in {".mkv", ".mp4"}) == [
        ".mkv"
    ] * len(keys)

    done = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert done["busy"] is False and done["rule"] is None
    assert done["state"] == "done" and done["text"].startswith("已换成")

    # 已经是 BD，之后不再找。
    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("searched") for r in scan.run_once(limit=5))


def _with_group_pack(monkeypatch, group):
    """演示片源里多放一个指定组的 BD 整季包。"""
    real = demo.search

    def search(collection, source, query, page):
        rows, more = real(collection, source, query, page)
        if rows and page == 0:
            season = collection["targets"][0]["season"]
            title = f"[{group}] {collection['work']['title']} S{season:02d} [01-12] [BDRip 1080p HEVC 10bit]"
            infohash = hashlib.sha1(title.encode()).hexdigest()
            row = make_item(
                source,
                title,
                "/view/424242" if source == "nyaa" else "/topics/view/424242.html",
                "magnet:?xt=urn:btih:" + infohash + "&dn=" + quote(title),
                infohash,
                30 * 1024**3,
                7,
                "2026-05-01T10:00:00+00:00",
            )
            row["_recipe"], row["_season"] = "full", season
            rows.append(row)
        return rows, more

    monkeypatch.setattr(demo, "search", search)

    # 演示文件都是同一份样片；另一个组的压制字节必然不同，这里也让它不同。
    produce = demo.materialize
    mark = b"\xec" + bytes([0x80 | len(group)]) + group.encode("ascii")

    def materialize(data_dir, row, collection):
        files = produce(data_dir, row, collection)
        if row["title"].startswith(f"[{group}]"):
            for entry in files:
                path = Path(entry["path"])
                if path.suffix == ".mkv" and not path.read_bytes().endswith(mark):
                    path.write_bytes(path.read_bytes() + mark)
                    entry["size"] = path.stat().st_size
        return files

    monkeypatch.setattr(demo, "materialize", materialize)


def _bd_season(client, library):
    """手动下载一季 Orbit 组的 BD 并入库。"""
    keys = [f"S01E{i:02d}" for i in range(1, 13)]
    found = client.post(
        "/api/work-searches",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "sources": ["nyaa"],
            "keys": keys,
        },
    ).json()
    chosen = next(i for i in found["items"] if i["type"] == "bdrip")
    accepted = client.post(
        f"/api/work-searches/{found['id']}/download",
        json={"release_id": chosen["id"], "origin_id": chosen["origins"][0]["id"]},
    )
    assert accepted.status_code == 202, accepted.text
    cid = accepted.json()["collection_id"]
    _drain(library)
    assert client.get(f"/api/collections/{cid}").json()["progress"]["published"] == 12
    return cid


def test_bd_is_replaced_by_the_named_group_and_then_left_alone(tmp_path, monkeypatch):
    app, client, clock = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    before = ledger.active_versions(library.folder, cid)
    assert {v["release_group"] for v in before.values()} == {"Orbit"}

    saved = client.put(
        "/api/settings", json={"upgrade_bd": True, "upgrade_groups": "vcb-studio"}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["upgrade_groups"] == "VCB-Studio"
    info = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
    assert info["rule"] == "group" and info["accept"] == ["VCB-Studio"]

    # 片源里还没有 VCB 的包：搜过但不下，也不会把同组的包再下一遍。
    first = scan.run_once()
    assert [r["searched"] for r in first] == [True] and not first[0]["submitted"]
    assert "还没有找到" in client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["text"]

    _with_group_pack(monkeypatch, "VCB-Studio")
    # 没到下次检查时间不会重搜；点「立即检查」可以提前。
    assert scan.run_once() == []
    assert client.post(f"/api/collections/{cid}/upgrade/check").status_code == 202
    hit = scan.run_once()
    assert hit[0]["submitted"] and hit[0]["title"].startswith("[VCB-Studio]")
    assert hit[0]["target_collection"] == cid
    _drain(library)

    after = ledger.active_versions(library.folder, cid)
    assert set(after) == set(before)
    assert {v["release_group"] for v in after.values()} == {"VCB-Studio"}
    assert {v["transfer_id"] for v in after.values()} == {hit[0]["transfer_id"]}
    for version in after.values():
        assert Path(version["dest"]).is_file()
    final = client.get(f"/api/collections/{cid}").json()
    assert final["progress"]["published"] == 12
    assert final["upgrade_watch"]["rule"] is None
    assert final["upgrade_watch"]["state"] == "done"

    clock.advance(scanner_mod.CHECK_INTERVAL + 1)
    assert not any(r.get("searched") for r in scan.run_once(limit=5))


def test_one_collection_can_opt_out_and_overview_counts(tmp_path, monkeypatch):
    app, client, _ = _app(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    cid = _bd_season(client, library)
    _with_group_pack(monkeypatch, "VCB-Studio")
    assert client.post("/api/upgrade/scan").status_code == 409
    client.put("/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio"})
    overview = client.get("/api/upgrade").json()
    assert overview["enabled"] and overview["waiting"] == 1 and overview["downloading"] == 0

    off = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": True})
    assert off.status_code == 200 and off.json()["disabled"] is True
    assert scan.run_once() == []
    assert client.get("/api/upgrade").json()["waiting"] == 0

    on = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": False})
    assert on.json()["rule"] == "group"
    assert client.post("/api/upgrade/scan").status_code == 202
    assert scan.run_once()[0]["submitted"]
    assert client.get("/api/upgrade").json()["downloading"] == 1
