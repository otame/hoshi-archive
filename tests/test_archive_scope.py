from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_bd_structure import YABAI_RELEASE, order, yabai_order, yabai_pack
from test_manifest_coverage import KEYS, REF, FakeDownloader, torrent
from test_media import MOVIE, SRT
from test_pack_review import pack

from backend import archive_scope, selection
from backend.app import create_app
from backend.media import apply_plan, build_plan
from backend.media.core import season_continuations, source_keys, special_by_title
from backend.media.retirement import _transfer_ready
from backend.transfers import season_pack, service
from backend.transfers.store import db
from tests.transfer_fixtures import advance_downloads


def test_scope_uses_the_part_saved_with_each_download():
    c = {**order(1, range(26, 51)), "decisions": {}}
    c["work"] = {"kind": "tv", "title": "香格里拉边境", "english_title": "Shangri-La Frontier"}
    release = "[DBD-Raws][香格里拉边境 第二季][01-25TV全集+SP][1080P][BDRip]"
    part = {"season": 1, "index": 2, "label": 2, "first": 26, "last": 50}
    paths = [
        f"{release}/[DBD-Raws][Shangri-La Frontier S2][{n:02d}][1080P][BDRip].mkv"
        for n in range(1, 26)
    ] + [
        f"{release}/特别动画/[Shangri-La Frontier S2][SP Anime][{n:02d}][1080P].mkv"
        for n in range(1, 9)
    ]
    assets = [
        {"relative": p, "release": release, "transfer_id": "pack", "parts": [part]}
        for p in paths
    ]
    batch = {"assets": assets.copy()}
    archive_scope.prepare(c, batch)
    assert not batch.get("scope_candidates")
    assert batch["assets"] == assets
    unrelated = {**assets[0], "transfer_id": "other", "parts": []}
    found = archive_scope.discover(c, {"assets": [*assets, unrelated]})
    assert [item["asset_id"] for item in found] == ["other:" + paths[0]]


def test_shorts_do_not_inherit_the_tv_season_or_use_local_numbers():
    c = {**order(4, range(1, 20)), "decisions": {}}
    c["work"] = {"kind": "tv", "title": "Re：从零开始的异世界生活"}
    release = "[DBD-Raws][Re：从零开始的异世界生活 第四季][01-19TV全集+SP]"
    # 同一包中多个短篇目录都从 01 开始，不能合并，也不能按正片集号认领。
    paths = sorted(
        f"{release}/{directory}/[DBD-Raws][Re Zero Kara Hajimeru Break Time {title}][01][1080P].mkv"
        for directory, title in (("SP", "Cheers for Me"), ("小劇場", "Golden Lion & The Sword Saint"),
                                 ("ミニアニメ", "Special"), ("Short Anime", "Short"))
    )
    files = [f"{release}/S04E01.mkv", *paths, f"{release}/SP/NCOP.mkv", f"{release}/SP/PV01.mkv"]
    batch = {"pack_manifests": {("tid", release): files}}
    found = archive_scope.discover(c, batch)
    assert [(f["relative"], f["season"], f["keys"]) for f in found] == [
        (path, 0, []) for path in paths
    ]
    assert source_keys(files[0], c)[0] == ["S04E01"]
    assert not source_keys(paths[0], c)[0]
    special = {"key": "S00E84", "season": 0, "episode": 84, "title": "Cheers for Me"}
    assert special_by_title(paths[0], [special], c["work"]) == ["S00E84"]
    assert not special_by_title(paths[0], [special, {**special, "episode": 85}], c["work"])
    c["targets"].append(special)
    c["decisions"]["mappings"] = {found[0]["asset_id"]: ["S00E84"]}
    assert archive_scope.discover(c, batch) == found[1:]


@pytest.mark.integration
@pytest.mark.slow
def test_partial_special_review_reuses_pack_and_keeps_sidecars(tmp_path, monkeypatch):
    from backend.transfers import demo

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        cid = api.post("/api/collections", json={"work_ref": REF, "keys": KEYS}).json()["id"]
        url = f"/api/collections/{cid}"
        task = api.post(url + "/transfers", json={
            "magnet": "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=Show+Complete",
            "demo_recipe": "full:1",
        }).json()
        original = demo.materialize

        def mixed(root, row, col):
            files = original(root, row, col)
            folder = Path(files[0]["path"]).parent
            for name in ("Alpha", "Beta", "Gamma"):
                path = folder / "Show S01" / "迷你动画" / f"Break Time {name} [01].mkv"
                path.parent.mkdir(parents=True, exist_ok=True)
                for p, data in ((path, MOVIE.read_bytes()), (path.with_suffix(".chs.srt"), SRT)):
                    if not p.exists():
                        p.write_bytes(data)
                    files.append({
                        "relative": p.relative_to(folder).as_posix(), "path": str(p),
                        "transfer_id": row["id"], "release": row["title"], "size": len(data),
                        "index": len(files),
                    })
            return files

        monkeypatch.setattr(demo, "materialize", mixed)
        assert library._work_once()
        report = library.collection(cid)["report"]
        assert report["progress"]["published"] == 12
        assert len(report["scope_candidates"]) == 3
        assert not _transfer_ready(library.collection(cid), task, report)
        assert not any("Break Time" in i["relative"] for i in report["extras"])
        url += "/archive-scope"
        a, b, d = [f["asset_id"] for f in report["scope_candidates"]]
        preview = api.get(url).json()
        body = {"token": preview["token"]}
        for invalid in ({a: "S01E01"}, {a: "S00E99"}, {a: "S00E02", b: "S00E02"}, {"fake": "extra"}):
            assert api.post(url, json={**body, "review": invalid}).status_code == 422
        request = {**body, "review": {a: "S00E02"}}
        assert api.post(url, json=request).is_success
        assert api.post(url, json=request).status_code == 409
        assert library._work_once()
        c = library.collection(cid)
        assert [t["key"] for t in c["targets"]] == ["S00E02", *KEYS]
        report = c["report"]
        assert report["progress"]["published"] == 13, report["issues"]
        assert not _transfer_ready(c, task, report)
        assert [f["asset_id"] for f in report["scope_candidates"]] == [b, d]
        assert Path(report["rows"][0]["destination"]).parent.name == "S00"
        preview = api.get(url).json()
        assert [t["key"] for g in preview["items"] if g["season"] == 0 for t in g["targets"]] == ["S00E01"]
        assert api.post(url, json={
            "token": preview["token"], "review": {b: "extra", d: "ignore"},
        }).is_success
        assert library._work_once()
        report = library.collection(cid)["report"]
        assert report["complete"], report["issues"]
        assert report["progress"]["total"] == 13
        assert not report.get("scope_candidates")
        assert any("Beta" in x["relative"] and x.get("published") for x in report["extras"])
        assert not any("Gamma" in x["relative"] for x in report["extras"])


@pytest.mark.integration
@pytest.mark.slow
def test_old_unassigned_conflict_can_be_reviewed_without_scope_hint(tmp_path, monkeypatch):
    from backend.transfers import demo

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        keys = ["S02E01", "S02E02"]
        cid = api.post("/api/collections", json={"work_ref": REF, "keys": keys}).json()["id"]
        url = f"/api/collections/{cid}"
        api.post(url + "/transfers", json={
            "magnet": "magnet:?xt=urn:btih:" + "f" * 40 + "&dn=Show+Complete",
            "demo_recipe": "full:2",
        }).raise_for_status()
        monkeypatch.setattr(demo, "_numbers", lambda *_: ([1, 2], []))
        original = demo.materialize

        def conflict(root, row, col):
            files = original(root, row, col)
            for item in files:
                if item["relative"] == "NCOP01.mkv":
                    item["relative"] = "[Group][Unknown Short][01].mkv"
                    source = Path(item["path"])
                    item["path"] = str(source.replace(source.with_name(item["relative"])))
            return files

        monkeypatch.setattr(demo, "materialize", conflict)
        assert library._work_once()
        report = library.collection(cid)["report"]
        assert not report.get("scope_candidates")
        issue = next(i for i in report["issues"] if i["code"] == "MAPPING_CONFLICT")
        preview = api.get(url + "/archive-scope").json()
        assert [v["asset_id"] for v in preview["unassigned"]] == [issue["asset_id"]]
        api.post(url + "/archive-scope", json={
            "token": preview["token"], "review": {issue["asset_id"]: "S00E01"},
        }).raise_for_status()
        assert library._work_once()
        c = library.collection(cid)
        assert c["progress"]["total"] == len(keys) + 1
        assert c["report"]["rows"][0]["key"] == "S00E01"
        assert c["report"]["rows"][0]["downloaded"]


def test_regular_and_named_special_use_independent_evidence():
    c = yabai_order(specials=(1,))
    paths = yabai_pack()
    c["targets"][0]["title"] = "Twi-Yaba"
    assert season_pack.manifest_status(paths, c, release=YABAI_RELEASE) == "season"
    assert season_pack.manifest_status(paths[:25], c, release=YABAI_RELEASE) == "specials_pending"
    cont = season_continuations(paths, c, YABAI_RELEASE)
    assert source_keys(paths[25], c, release=YABAI_RELEASE, continuations=cont) == (
        ["S00E01"],
        "special_title",
    )
    assert source_keys("SP01.mkv", c, release="Show S01")[0] == ["S00E01"]
    assert not source_keys("Other show - Twi-Yaba.mkv", c)[0]
    c["targets"][0]["title"] = "番外"
    assert season_pack.manifest_status(paths, c, release=YABAI_RELEASE) == "specials_pending"
    c["decisions"] = {"mappings": {"test:" + paths[25]: ["S00E01"]}}
    assert (
        season_pack.manifest_status(paths, c, release=YABAI_RELEASE, transfer_id="test") == "season"
    )
    assert (
        season_pack.manifest_status(paths, c, release=YABAI_RELEASE, transfer_id="other")
        != "season"
    )
    regular = {**yabai_order(), "decisions": {}}
    found = archive_scope.discover(regular, {"pack_manifests": {("tid", YABAI_RELEASE): paths}})
    assert [f["relative"] for f in found] == [paths[25]]


@pytest.mark.integration
def test_magnet_suggests_only_selected_files_when_metadata_arrives(tmp_path, monkeypatch):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    collection = {**yabai_order(), "id": "test", "decisions": {}}
    qb = FakeDownloader()
    monkeypatch.setattr(service, "QBittorrent", lambda _: qb)
    service.submit(
        tmp_path,
        config,
        collection,
        {
            "magnet": "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Show+Complete",
        },
    )
    initial = advance_downloads(tmp_path, config, collection)
    assert not archive_scope.discover(collection, initial)
    qb.rows[0]["state"] = "downloading"
    qb.paths = [(p, 1) for p in yabai_pack()] + [("SP02.mkv", 0), ("SP01.mkv", 1)]
    batch = advance_downloads(tmp_path, config, collection)
    archive_scope.prepare(collection, batch)
    assert len(qb.rows) == 1 and not batch["assets"] and not batch["issues"]
    assert {item["relative"] for item in batch["scope_candidates"]} == {
        yabai_pack()[25],
        "SP01.mkv",
    }
    # An OVA series confirmed as regular episodes must not be proposed as an extra season.
    assert not archive_scope.discover(
        collection,
        {
            "assets": [
                {"relative": "OVA01.mkv", "specials_as_episodes": True, "transfer_id": "pack"}
            ]
        },
    )


@pytest.mark.integration
@pytest.mark.slow
def test_yabai_sample_publishes_twenty_five_and_special_without_duplicate_extras(tmp_path):
    c = yabai_order(specials=(1,))
    c["id"] = "yabai"
    c["targets"][0]["title"] = "Twi-Yaba"
    c["work"].update(provider="tmdb", source_id="900001", year=2023)
    downloads = tmp_path / "downloads"
    config = {"mode": "demo", "download_root": str(downloads), "tv_root": str(tmp_path / "TV")}
    assets = []
    # An unfamiliar name can appear before all the episodes in the manifest.
    paths = ["SPs/A message from the cast.mkv", *yabai_pack()]
    for relative in paths:
        path = downloads / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        for file, data in ((path, MOVIE.read_bytes()), (path.with_suffix(".chs.srt"), SRT)):
            file.write_bytes(data)
            assets.append(
                {
                    "relative": file.relative_to(downloads).as_posix(),
                    "path": str(file),
                    "transfer_id": "pack",
                    "release": YABAI_RELEASE,
                }
            )
    plan = build_plan(tmp_path, config, c, assets)
    assert not plan["issues"], plan["issues"]
    assert plan["progress"]["subtitled"] == 26
    # SPs 里没有编号的视频归为特典：列出来可以逐个决定去留，但不占集号，也不算正片。
    listed = {video["relative"]: video["keys"] for video in plan["videos"]}
    reels = {v["relative"]: v["keys"] for v in plan["videos"] if v["mapping"] == "extra"}
    assert reels == {p: [] for p in paths if "SPs" in Path(p).parts}
    assert sorted(key for keys in listed.values() for key in keys) == sorted(t["key"] for t in c["targets"])
    assert not apply_plan(tmp_path, config, c, plan)["issues"]
    done = build_plan(tmp_path, config, c, assets)
    assert done["progress"]["published"] == 26
    assert all(f["mode"] == "existing" for f in done["files"])
    videos = list((tmp_path / "TV").rglob("*.mkv"))
    assert len([v for v in videos if v.parent.name == "S01"]) == 25
    assert len([v for v in videos if v.parent.name == "S00"]) == 1
    extras = [v for v in videos if v.parent.name == "Other"]
    expected = [Path(p).name for p in paths if "SPs" in Path(p).parts]
    assert sorted(v.name for v in extras) == sorted(expected)
    assert all(video.with_suffix(".zh.srt").is_file() for video in extras)
    assert not list((tmp_path / "TV").rglob("Subtitles/*.srt"))


@pytest.mark.integration
def test_specials_named_s00_in_a_season_pack_are_not_held_for_review(tmp_path):
    # As in [7³ACG] Sousou no Frieren S01 | 29-38+SPx11: the specials sit beside the
    # episodes in the season's folder, named S00E15 and so on.
    release = "[Group] Demon Lord 2099 S01 | 13-14+SPx2 BDrip 1080p"
    folder = "[BDrip] Demon Lord 2099 S01 [Group]"
    names = {
        f"S0{season}E{n}": f"{folder}/Demon Lord 2099 2024 S0{season}E{n}-[1080p][BDRIP].mkv"
        for season, n in ((1, 13), (1, 14), (0, 15), (0, 16))
    }
    c = order(episodes=range(13, 15))
    c["id"] = "dl2099"
    c["work"].update(provider="tmdb", source_id="900003", year=2024)
    assert source_keys(names["S00E15"], c, release=release) == (["S00E15"], "explicit")
    assert source_keys(names["S01E13"], c, release=release) == (["S01E13"], "explicit")
    # Only a special leaves the pack's season; another season's number still conflicts.
    other = names["S01E13"].replace("S01E13", "S02E01")
    assert source_keys(other, c, release=release) == ([], "MAPPING_CONFLICT")

    downloads = tmp_path / "downloads"
    config = {"mode": "demo", "download_root": str(downloads), "tv_root": str(tmp_path / "TV")}
    assets = []
    for relative in names.values():
        path = downloads / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        for file, data in ((path, MOVIE.read_bytes()), (path.with_suffix(".chs.srt"), SRT)):
            file.write_bytes(data)
            assets.append(
                {
                    "relative": file.relative_to(downloads).as_posix(),
                    "path": str(file),
                    "transfer_id": "pack",
                    "release": release,
                }
            )
    plan = build_plan(tmp_path, config, c, assets)
    assert not plan["issues"], plan["issues"]
    assert not apply_plan(tmp_path, config, c, plan)["issues"]
    done = build_plan(tmp_path, config, c, assets)
    assert not done["issues"] and done["progress"]["published"] == 2
    assert sorted(v.parent.name for v in (tmp_path / "TV").rglob("*.mkv")) == ["S01", "S01"]
    # The specials are offered for the collection instead.
    manifests = {"pack_manifests": {("pack", release): list(names.values())}}
    found = archive_scope.discover({**c, "decisions": {}}, manifests)
    assert [(f["season"], f["keys"]) for f in found] == [(0, ["S00E15"]), (0, ["S00E16"])]


@pytest.mark.integration
def test_subtitle_preview_distinguishes_identical_episode_numbers(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        c = api.post(
            "/api/collections",
            json={"work_ref": REF, "keys": KEYS + ["S00E01", "S00E02", "S02E01", "S02E02"]},
        ).json()
        names = ["S01E01.chs.srt", "S02E01.chs.srt", "SP01.chs.srt", "02.chs.srt", "NCOP.chs.srt"]
        preview = api.post(f"/api/collections/{c['id']}/subtitle-packs/preview", files=pack(names))
        selected = {
            row["key"]: row["selected"] for row in preview.json()["rows"] if row["selected"]
        }
        assert set(selected) == {"S00E01", "S01E01", "S02E01"}
        assert len(set(selected.values())) == 3


@pytest.mark.integration
@pytest.mark.slow
def test_mixed_search_creation_and_same_number_across_seasons(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        body = {
            "work_ref": REF,
            "keys": KEYS + ["S02E01", "S02E02", "S00E01", "S00E02"],
            "subject_id": 3303,
            "sources": ["nyaa"],
        }
        library = api.app.state.library
        with pytest.raises(HTTPException):
            selection.resolve(library, body)  # RSS remains single-season.
        for route in ["/api/collections", "/api/work-searches"]:
            assert api.post(route, json={**body, "keys": body["keys"][:-1]}).status_code == 422
        search = api.post("/api/work-searches", json=body).json()
        item = next(i for i in search["items"] if i["type"] == "bdrip")
        url = "/api/work-searches/" + search["id"] + "/download"
        packet = {"release_id": item["id"], "origin_id": item["origins"][0]["id"]}
        result = api.post(url, json=packet)
        assert result.status_code == 202, result.text
        assert api.post(url, json=packet).json() == result.json()
        cid = result.json()["collection_id"]
        c = library.collection(cid)
        assert len(c["targets"]) == 16 and c["link_source"] is None
        paths = [k + ".mkv" for k in body["keys"]]
        assert season_pack.manifest_status(paths, c) == "season"
        assert season_pack.manifest_status(paths[:12] + paths[14:], c) == "incompatible"
        assert season_pack.manifest_status(paths[:14], c) == "specials_pending"
        assert library._work_once()
        report = library.collection(cid)["report"]
        assert len(report["transfers"]) == 1
        assert report["progress"]["downloaded"] == report["progress"]["published"] == 16, report[
            "issues"
        ]
        assert {Path(r["destination"]).parent.name for r in report["rows"]} == {"S00", "S01", "S02"}
        assert all(r["key"] in r["destination"] for r in report["rows"])


@pytest.mark.integration
@pytest.mark.slow
def test_discover_expand_and_reprocess_existing_download(tmp_path, monkeypatch):
    from backend.transfers import demo

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        body = {"work_ref": REF, "keys": KEYS}
        c = api.post("/api/collections", json=body).json()
        cid = c["id"]
        url = f"/api/collections/{cid}"
        task = api.post(
            url + "/transfers",
            json={
                "magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Show+Complete",
                "demo_recipe": "full:1",
            },
        ).json()
        original = demo.materialize

        def mixed(root, row, col):
            all_targets = selection.resolve(
                library, {**body, "keys": KEYS + ["S00E01", "S00E02"]}, archive=True
            )["targets"]
            # Use the demo pack with Chinese subtitles for every episode, so
            # the only thing holding the order open is the extra season.
            work = {**col["work"], "source_id": "900013"}
            return original(root, {**row, "recipe": "full:0,1"}, {**col, "work": work, "targets": all_targets})

        monkeypatch.setattr(demo, "materialize", mixed)
        assert library._work_once()
        report = library.collection(cid)["report"]
        assert report["progress"]["published"] == 12, report["issues"]
        assert len(report["scope_candidates"]) == 2
        assert not report["complete"] and not _transfer_ready(c, task, report)
        assert not report["issues"]
        todo, = api.get("/api/pending").json()["items"]
        assert todo["collection_id"] == cid and "2 个视频" in todo["message"]
        summary = api.get("/api/collections").json()["items"][0]
        assert summary["readiness"]["ready"] == 12
        assert not summary["readiness"]["done"]
        assert not api.get(url).json()["readiness"]["done"]
        review = next(
            e for e in api.get("/api/activity").json()["items"] if e["label"] == "入库范围待核对"
        )
        assert review["attention"] and "2 个视频" in review["detail"]
        old_paths = {
            r["destination"]: Path(r["destination"]).stat().st_mtime_ns for r in report["rows"]
        }
        url += "/archive-scope"
        preview = api.get(url).json()
        group = next(g for g in preview["items"] if g["season"] == 0)
        assert group["covered"] == 2
        submit = {"token": preview["token"], "seasons": [0]}
        assert api.post(url, json={**submit, "seasons": [False]}).status_code == 422
        assert api.post(url, json={**submit, "mappings": {"fake": "S00E01"}}).status_code == 422
        assert api.post(url, json=submit).is_success
        assert api.post(url, json=submit).status_code == 409
        assert library._work_once()
        c = library.collection(cid)
        assert c["progress"]["published"] == 14, c["report"]["issues"]
        assert not c["report"].get("scope_candidates")
        assert api.get("/api/pending").json() == {"items": [], "total": 0}
        assert api.get("/api/collections").json()["items"][0]["readiness"]["done"]
        history = api.get("/api/activity").json()["items"]
        assert not next(e for e in history if e["id"] == review["id"])["attention"]
        assert [t["id"] for t in c["report"]["transfers"]] == [task["id"]]
        assert all(Path(path).stat().st_mtime_ns == stamp for path, stamp in old_paths.items())
        assert (
            api.post("/api/collections", json={**body, "keys": KEYS + ["S00E01", "S00E02"]}).json()[
                "id"
            ]
            == cid
        )
        with db(library.folder, "demo") as conn:
            conn.execute("UPDATE transfers SET status='retired'")
        assert api.get(url).status_code == 409


@pytest.mark.integration
def test_raw_manifest_review_and_dismissal(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        c = api.post("/api/collections", json={"work_ref": REF, "keys": KEYS}).json()
        cid = c["id"]
        url = f"/api/collections/{cid}"
        paths = [k + ".mkv" for k in KEYS] + ["Twi-Yaba.mkv", "NCOP.mkv", "SP02.mkv"]
        assert api.post(
            url + "/transfers", json={"torrent_base64": torrent("Show S01 Complete", paths, False)}
        ).is_success
        assert library._work_once()
        preview = api.get(url + "/archive-scope").json()
        files = next(s["files"] for s in preview["items"] if s["season"] == 0)
        assert {f["relative"] for f in files} == {"Twi-Yaba.mkv", "SP02.mkv"}
        assert api.post(
            url + "/archive-scope", json={"token": preview["token"], "dismiss": True}
        ).is_success
        assert library._work_once()
        assert not library.collection(cid)["report"].get("scope_candidates")


@pytest.mark.integration
def test_an_identified_first_episode_outside_the_segment_can_join_alone(tmp_path):
    """分段从第 7 集起，包里还有第 6 集：只补这一集，不必追加整季。"""
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        library = api.app.state.library
        c = api.post(
            "/api/collections", json={"work_ref": REF, "subject_id": 3304, "keys": KEYS[6:]}
        ).json()
        url = f"/api/collections/{c['id']}"
        paths = [k + ".mkv" for k in KEYS[5:]]
        assert api.post(
            url + "/transfers", json={"torrent_base64": torrent("Show S01", paths, False)}
        ).is_success
        assert library._work_once()
        preview = api.get(url + "/archive-scope").json()
        extra, = (f for group in preview["items"] for f in group["files"])
        assert (extra["relative"], extra["season"], extra["keys"]) == ("S01E06.mkv", 1, ["S01E06"])
        assert api.post(url + "/archive-scope", json={
            "token": preview["token"], "review": {extra["asset_id"]: "S01E06"},
        }).is_success
        assert library._work_once()
        c = library.collection(c["id"])
        assert [t["key"] for t in c["targets"]] == KEYS[5:]
        assert len(c["report"]["transfers"]) == 1 and not c["report"].get("scope_candidates")


@pytest.mark.integration
def test_specials_cross_check_title_date_runtime_and_never_occupy_regular(tmp_path, monkeypatch):
    """未确认特别篇显式停在待核状态、绝不占用正片 S01+ 集号；候选匹配交叉核对标题、播出日期和片长。"""
    from backend import catalog
    from backend.media import media_review

    work = {
        "provider": "tmdb",
        "kind": "tv",
        "source_id": "990040",
        "title": "星轨巡航",
        "english_title": "Starlight Patrol",
        "year": 2025,
        "date": "2025-01-05",
        "orders": ["aired"],
        "external_ids": {},
    }
    regular = [
        {
            "key": f"S01E{n:02d}",
            "season": 1,
            "episode": n,
            "provider_episode_id": str(770000 + n),
            "title": f"正片第 {n} 集",
            "date": f"2025-01-{n:02d}",
            "runtime": 24,
        }
        for n in range(1, 4)
    ]
    specials = [
        {
            "key": "S00E01",
            "season": 0,
            "episode": 1,
            "provider_episode_id": "770901",
            "title": "Harbor Lights",
            "date": "2025-03-28",
            "runtime": 24,
        },
        {
            "key": "S00E02",
            "season": 0,
            "episode": 2,
            "provider_episode_id": "770902",
            "title": "Station Interlude",
            "date": "2025-04-12",
            "runtime": 4,
        },
    ]

    # 1. 未选 S00 时，任何 SP/OVA/短片文件绝不能占用 S01+ 集号。
    s01_only = {"work": work, "targets": regular, "order": "aired", "decisions": {}}
    for rel in (
        "SP01.mkv",
        "OVA 01.mkv",
        "SP/Starlight Patrol [01].mkv",
        "Shorts/Starlight Patrol [01].mkv",
        "Specials/Starlight Patrol - 02.mkv",
    ):
        assert source_keys(rel, s01_only)[0] == [], rel

    # 2. 交叉核对标题、播出日期和片长：全部吻合才建议，任一项冲突清空建议并写明原因。
    good = media_review.match_special(
        "SP/Starlight Patrol [Harbor Lights][2025-03-28].mkv", specials, work, duration=1450.0
    )
    assert good["suggested_key"] == "S00E01"
    assert good["checks"] == {"title": "match", "date": "match", "runtime": "match"}

    bad_date = media_review.match_special(
        "SP/Starlight Patrol [Harbor Lights][2025-05-01].mkv", specials, work, duration=1450.0
    )
    assert bad_date["suggested_key"] is None and bad_date["checks"]["date"] == "mismatch"

    bad_runtime = media_review.match_special(
        "SP/Starlight Patrol [Harbor Lights][2025-03-28].mkv", specials, work, duration=210.0
    )
    assert bad_runtime["suggested_key"] is None and bad_runtime["checks"]["runtime"] == "mismatch"

    by_date_rt = media_review.match_special(
        "SP/Starlight Patrol Bonus [2025-04-12].mkv", specials, work, duration=235.0
    )
    assert by_date_rt["suggested_key"] == "S00E02"
    assert by_date_rt["checks"] == {"title": "none", "date": "match", "runtime": "match"}

    bad_tentative = media_review.match_special(
        "SP01.mkv", specials, work, duration=180.0, tentative_key="S00E01"
    )
    assert bad_tentative["suggested_key"] is None and bad_tentative["checks"]["runtime"] == "mismatch"

    # 3. 端到端接口：未确认 SP 显式留在 pending（待核）队列中，不占用 S01E01。
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        lib = client.app.state.library
        monkeypatch.setattr(catalog, "get_episodes", lambda *a, **kw: [*specials, *regular])
        c = lib.create(work, "aired", regular, {"preview": False, "season_pack": True})
        cid = c["id"]
        downloads = Path(lib.folder) / "downloads" / "SPPack"
        (downloads / "SP").mkdir(parents=True, exist_ok=True)
        files = {
            "SP/Starlight Patrol [Harbor Lights][2025-03-28].mkv": 1450.0,
            "SP/Starlight Patrol [Harbor Lights][2025-09-09].mkv": 210.0,
        }
        assets = []
        for rel, _ in files.items():
            p = downloads / rel
            p.write_bytes(MOVIE.read_bytes())
            assets.append({"relative": f"SPPack/{rel}", "path": str(p), "transfer_id": "t1"})
        scope_cands = [
            {"asset_id": f"t1:SPPack/{rel}", "relative": f"SPPack/{rel}", "season": 0, "keys": []}
            for rel in files
        ]
        with lib.store.tx() as run:
            run(
                "UPDATE collections SET report=? WHERE id=?",
                (
                    __import__("json").dumps(
                        {"scope_candidates": scope_cands, "rows": [], "videos": [], "transfers": []},
                        ensure_ascii=False,
                    ),
                    cid,
                ),
            )
        monkeypatch.setattr(
            media_review, "load_assets", lambda *a, **kw: {"assets": assets, "transfers": [], "issues": []}
        )
        monkeypatch.setattr(
            media_review,
            "probe",
            lambda path, config: {
                "format": {"duration": str(files["SP/" + Path(path).name])},
                "streams": [{"codec_type": "video"}],
                "chapters": [],
            },
        )
        resp = client.get(f"/api/collections/{cid}/media-review")
        assert resp.status_code == 200, resp.text
        queue = resp.json()["specials"]
        assert len(queue) == 2 and all(i["status"] == "pending" for i in queue)
        by_name = {Path(i["relative"]).name: i for i in queue}
        assert by_name["Starlight Patrol [Harbor Lights][2025-03-28].mkv"]["suggested_key"] == "S00E01"
        mismatch = by_name["Starlight Patrol [Harbor Lights][2025-09-09].mkv"]
        assert mismatch["suggested_key"] is None and mismatch["checks"]["date"] == "mismatch"
        assert mismatch["checks"]["runtime"] == "mismatch"
