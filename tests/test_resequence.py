"""把一个下载任务里的文件按顺序整批对到片单的连续几集上。"""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_acceptance import create, request, search, submit, wait_progress
from test_media import MOVIE, SRT, library  # noqa: F401

from backend.app import create_app
from backend.media import apply_plan, build_plan
from backend.media.decisions import (
    clear_mappings,
    record_mappings,
    record_parts,
    record_sequence,
    sequence_from,
)
from backend.media.duplicates import inspect as duplicate_versions
from backend.media.ledger import active_versions
from backend.media.retirement import _proof


def targets(*seasons):
    return [
        {"key": f"S{season:02d}E{n:02d}", "season": season, "episode": n}
        for season, count in seasons
        for n in range(1, count + 1)
    ]


def test_a_run_follows_the_provider_order_from_its_first_episode():
    listed = targets((0, 2), (1, 3), (2, 2))
    assert sequence_from(listed, "S01E02") == ["S01E02", "S01E03", "S02E01", "S02E02"]
    assert sequence_from(listed, "S02E02") == ["S02E02"]
    # 从特别篇开始的只在特别篇里排，正片也不会排进特别篇。
    assert sequence_from(listed, "S00E01") == ["S00E01", "S00E02"]
    assert sequence_from(listed, "S01E01") == ["S01E01", "S01E02", "S01E03", "S02E01", "S02E02"]
    # 片单里的顺序不影响结果；不在片单里的集、电影都没有顺序可言。
    assert sequence_from(listed[::-1], "S01E03") == ["S01E03", "S02E01", "S02E02"]
    assert sequence_from(listed, "S03E01") is None
    assert sequence_from([{"key": "movie", "season": None, "episode": None}], "movie") is None


@pytest.mark.integration
def test_resequenced_files_publish_under_the_chosen_episodes(library):  # noqa: F811
    """A pack counted from 01 whose name gives no hint that it is the later half."""
    data, cfg, c, video = library
    c["work"]["romanized_titles"] = ["Hoshi Kiroku"]
    c["targets"] += [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"S01E{n:02d}"}
        for n in (*range(1, 7), 11)  # 集序长于文件清单，多出的目标不应写入映射。
    ]
    release = "[Orbit] Hoshi Kiroku [BDRip 1080p]"
    root = Path(cfg["download_root"])
    assets, stems = [], []
    for n in range(7, 11):
        stem = f"[Orbit] Hoshi Kiroku - {n - 6:02d} [1080p]"
        stems.append(stem)
        episode = video(n, name=f"pack/{stem}.mkv")
        subtitle = root / "pack" / f"{stem}.sc.ass"
        subtitle.write_bytes(SRT)
        assets += [
            {**episode, "release": release},
            {
                "path": str(subtitle),
                "relative": f"pack/{subtitle.name}",
                "release": release,
                "transfer_id": "torrent",
            },
        ]

    def placed(plan, kind):
        return {
            Path(f["destination"]).name.split(" ")[0]: Path(f["source"]).name
            for f in plan["files"]
            if f["kind"] == kind
        }

    automatic = build_plan(data, cfg, c, assets)
    # 每个正片视频都列出来，连同它现在对上的集。
    assert [(v["relative"], v["keys"]) for v in automatic["videos"]] == [
        (f"pack/{stem}.mkv", [f"S01E{n:02d}"]) for n, stem in enumerate(stems, 1)
    ]
    assert all(
        v["asset_id"] == "torrent:" + v["relative"]
        and v["transfer_id"] == "torrent"
        and v["mapping"] != "manual"
        for v in automatic["videos"]
    )
    files = [v["asset_id"] for v in automatic["videos"]]
    decisions = record_sequence({}, files, sequence_from(c["targets"], "S01E07"))
    mappings = {file: [f"S01E{n:02d}"] for n, file in enumerate(files, 7)}
    assert decisions["mappings"] == mappings
    plan = build_plan(data, cfg, c, assets, decisions)
    wanted = {f"S01E{n:02d}": stem for n, stem in enumerate(stems, 7)}
    assert placed(plan, "video") == {k: v + ".mkv" for k, v in wanted.items()}
    # 同名字幕跟着视频走。
    assert placed(plan, "subtitle") == {k: v + ".sc.ass" for k, v in wanted.items()}
    assert [(v["keys"], v["mapping"]) for v in plan["videos"]] == [
        ([key], "manual") for key in wanted
    ]
    assert not plan["issues"] and not apply_plan(data, cfg, c, plan)["issues"]
    published = sorted(p.name[:6] for p in Path(cfg["tv_root"]).rglob("S01E*.mkv"))
    assert published == sorted(wanted)
    # 忽略的文件也留在清单里；清掉手动对应后回到按文件名识别。
    ignored = build_plan(data, cfg, c, assets, {"mappings": {files[0]: []}})
    assert (ignored["videos"][0]["keys"], ignored["videos"][0]["mapping"]) == (
        [],
        "manual",
    )
    # 只恢复第一个文件时，连同它的旧式相对路径一起清除，不影响其他文件。
    relative = automatic["videos"][0]["relative"]
    decisions["mappings"][relative] = ["S01E01"]
    clear_mappings(decisions, [files[0], relative, "torrent:missing.mkv"])
    assert decisions["mappings"] == {file: mappings[file] for file in files[1:]}
    assert clear_mappings({}, files) == {}
    restored = build_plan(data, cfg, c, assets, clear_mappings(decisions, files))
    assert [v["keys"] for v in restored["videos"]] == [
        [f"S01E{n:02d}"] for n in range(1, 5)
    ]


@pytest.mark.integration
def test_split_episode_is_published_kept_and_cleaned_up_as_one(library):  # noqa: F811
    """一集由两个文件连续组成：两段一起入库，哪一段都不能被当成多余的旧文件清掉。"""
    data, cfg, c, video = library
    stems = [f"[Orbit] 星轨档案 {n:02d} [BDRip]" for n in (1, 2, 3)]
    assets = [
        video(n, ".chs.srt" if n != 2 else None, name=f"pack/{stem}.mkv")
        for n, stem in enumerate(stems, 1)
    ]
    assets += [
        {**assets[n], "path": str(side), "relative": f"pack/{side.name}"}
        for n in (0, 2)
        for side in [Path(assets[n]["path"]).with_name(stems[n] + ".chs.full.srt")]
    ]
    files = ["torrent:" + a["relative"] for a in assets[:3]]
    c["targets"] = c["targets"][:2]
    decisions = record_mappings({}, {files[0]: ["S01E01"], files[1]: ["S01E02"], files[2]: ["S01E02"]})
    # 没有说明是分段时，仍然是两个版本抢同一集。
    assert build_plan(data, cfg, c, assets, decisions)["rows"][1]["status"] == "mapping_conflict"
    record_parts(decisions, {"S01E02": files[1:]})

    # 少一段时整集都不入库，免得半集被当成整集。
    short = build_plan(data, cfg, c, [a for a in assets if stems[2] not in a["path"]], decisions)
    assert [i["code"] for i in short["rows"][1]["issues"]] == ["EPISODE_PART_MISSING"]
    assert {f["key"] for f in short["files"]} == {"S01E01"}

    plan = build_plan(data, cfg, c, assets, decisions)
    row = plan["rows"][1]
    assert [p["name"].rpartition(" - ")[2] for p in row["parts"]] == ["pt1.mkv", "pt2.mkv"]
    assert [p["satisfied"] for p in row["parts"]] == [False, True] and not row["subtitle_satisfied"]
    assert not plan["issues"] and not apply_plan(data, cfg, c, plan)["issues"]
    first, second = sorted(Path(cfg["tv_root"]).rglob("S01E02*.mkv"))
    assert first.stem.endswith(" - pt1") and second.stem.endswith(" - pt2")
    assert second.with_suffix(".zh.srt").is_file()
    installed = active_versions(data, "c1")["S01E02"]
    assert installed["dest"] == str(first) and str(second) in installed["sidecars"]

    # 重新核对时两段都已入库，BD 规则不把第二段列为要清掉的旧版本；清理下载源时每一段都有依据。
    done = build_plan(data, cfg, c, assets, decisions)
    assert done["rows"][1]["published"] and all(f["mode"] == "existing" for f in done["files"])
    assert not any(f.get("replaces") for f in done["files"])
    proof = _proof(data, {**c, "library_root": cfg["tv_root"]}, done, assets, "torrent")
    assert {a["path"] for a in assets} <= set(proof["covered"])
    assert duplicate_versions(data, cfg, {**c, "library_root": cfg["tv_root"], "decisions": decisions})["groups"] == []

    # 下载源清理以后仍然认得两段；丢了一段要报出来。
    for asset in assets:
        Path(asset["path"]).unlink()
    kept = build_plan(data, cfg, c, [], decisions)["rows"][1]
    assert kept["published"] and [p["name"] for p in kept["parts"]] == [first.name, second.name]
    second.unlink()
    assert [i["code"] for i in build_plan(data, cfg, c, [], decisions)["rows"][1]["issues"]] == [
        "MOVIE_PART_MISSING"
    ]


def episodes_of(item):
    """报告里的正片。附加视频（演示包里的 NCOP）也列在 videos 里，另外核对。"""
    return [v for v in item["report"].get("videos") or [] if not v.get("bonus")]


def wait_for_mapping(client, cid, asset_ids, mapping, last_keys, timeout=25):
    deadline = time.monotonic() + timeout
    while True:
        item = request(client, "GET", "/collections/" + cid)
        videos = episodes_of(item)
        # 下载清单重新核对期间保留上一份结果，不能暂时变空。
        assert [v["asset_id"] for v in videos] == asset_ids
        if (
            videos[-1]["mapping"] == mapping
            and videos[-1]["keys"] == last_keys
        ):
            return item
        assert time.monotonic() < deadline, videos
        time.sleep(0.2)


@pytest.mark.integration
@pytest.mark.slow
def test_resequence_through_the_collection_page_action(tmp_path):
    with TestClient(create_app(tmp_path, "demo")) as client:
        keys = [f"S01E{n:02d}" for n in range(1, 14)]
        cid = create(client, "900013", keys)["id"]
        pack = next(i for i in search(client, cid)["items"] if i["type"] == "bdrip")
        submit(client, cid, pack)
        # 演示的 BD 包只有前十二集。
        ready = wait_progress(client, cid, (12, 12, 12))
        videos = episodes_of(ready)
        [reel] = [v for v in ready["report"]["videos"] if v.get("bonus")]
        assert (reel["mapping"], reel["bonus"], reel["keys"]) == ("extra", "credits", [])
        assert [v["keys"] for v in videos] == [[key] for key in keys[:12]]
        last = videos[-1]
        assert last["mapping"] and last["mapping"] != "manual"

        def resolve(**body):
            return client.post(
                f"/api/issues/{cid}.manual/resolve",
                json={"action": "resequence", **body},
            )

        every = [v["asset_id"] for v in videos]
        refused = [
            ({"files": [], "start": "S01E01"}, 422),
            ({"files": [every[0], every[0]], "start": "S01E01"}, 422),
            ({"files": every[:2], "start": "S09E01"}, 422),
            ({"files": [every[0], "gone:missing.mkv"], "start": "S01E01"}, 409),
        ]
        for body, status in refused:
            assert resolve(**body).status_code == status, body
        too_many = resolve(files=every, start="S01E03")
        assert too_many.status_code == 422 and "只有 11 集" in too_many.json()["detail"]
        library_ = client.app.state.library
        assert not library_.collection(cid)["decisions"].get("mappings")

        cursor = library_.store.one("SELECT MAX(seq) AS seq FROM audit")["seq"]
        assert resolve(files=[last["asset_id"]], start="S01E13").status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == {
            last["asset_id"]: ["S01E13"]
        }
        moved = wait_for_mapping(client, cid, every, "manual", ["S01E13"])
        assert episodes_of(moved)[-1]["keys"] == ["S01E13"]
        row = next(r for r in moved["report"]["rows"] if r["key"] == "S01E13")
        assert row["relative"] == last["relative"] and row["mapping"] == "manual"
        # 进度等异步记录可以先于页面刷新到达。只核对这次操作的新增记录。
        [saved] = library_.store.all(
            "SELECT time FROM audit WHERE collection_id=? AND seq>? AND action='map'", (cid, cursor)
        )
        assert any(entry["action"] == "map" and entry["time"] == saved["time"] for entry in moved["history"])

        # 不给起始集就是恢复自动识别；按相对路径存的旧式对应一并清掉。
        library_.decide(
            cid, "map", {"relative": last["relative"], "keys": ["S01E13"]}
        )
        assert resolve(files=[last["asset_id"]]).status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == {}
        restored = wait_for_mapping(client, cid, every, last["mapping"], last["keys"])
        videos = episodes_of(restored)
        assert [v["keys"] for v in videos] == [[key] for key in keys[:12]]

        # 恢复整包自动识别后，再单独互换前两集并忽略最后一个文件。
        first, second, last = (videos[n]["asset_id"] for n in (0, 1, -1))
        refused = [
            ({}, 422),
            ({first: "S01E01"}, 422),
            ({first: ["S09E01"]}, 422),
            ({first: ["S01E02"], second: ["S01E02"]}, 422),
            ({first: ["S01E01"], "gone:missing.mkv": []}, 409),
        ]
        for body, status in refused:
            assert resolve(mappings=body).status_code == status, body
        assert not library_.collection(cid)["decisions"].get("mappings")

        wanted = {first: ["S01E02"], second: ["S01E01"], last: []}
        assert resolve(mappings=wanted).status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == wanted
        placed = wait_for_mapping(client, cid, every, "manual", [])
        listed = {v["asset_id"]: v for v in placed["report"]["videos"]}
        assert {name: listed[name]["keys"] for name in wanted} == wanted
        assert all(listed[name]["mapping"] == "manual" for name in wanted)


def _chapter_media(lengths, *, titles=None):
    chapters, pos = [], 0.0
    for idx, length in enumerate(lengths):
        title = titles[idx] if titles else f"Chapter {idx + 1:02d}"
        chapters.append(
            {
                "start_time": f"{pos:.3f}",
                "end_time": f"{pos + length:.3f}",
                "tags": {"title": title},
            }
        )
        pos += length
    return {"format": {"duration": f"{pos:.3f}"}, "chapters": chapters, "streams": [{"codec_type": "video"}]}


def test_partial_chapters_do_not_extrapolate_across_volumes():
    """多卷合集里只有两卷带有效章节时，绝不按这两卷外推整季，缺章节或接不上的卷保持待核。"""
    from backend.media import volumes

    ep_targets = [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"银翼第{n}章", "runtime": 24}
        for n in range(1, 17)
    ]
    four_ep_media = _chapter_media([1440, 1435, 1445, 1440])
    empty_media = {"format": {"duration": "5760.0"}, "chapters": [], "streams": [{"codec_type": "video"}]}

    # 场景 A：4 卷里只有前 2 卷有章节 -> 只给前 2 卷预排，后 2 卷保持 pending 不外推。
    sp1, r1 = volumes.split(four_ep_media, ep_targets)
    sp2, r2 = volumes.split(four_ep_media, ep_targets)
    sp3, r3 = volumes.split(empty_media, ep_targets)
    sp4, r4 = volumes.split(empty_media, ep_targets)
    assert sp1 and sp1.count == 4 and sp2 and sp2.count == 4
    assert sp3 is None and r3 == "没有可用的章节" and sp4 is None
    pack_a = [
        {"number": 1, "season": 1, "split": sp1, "reason": r1, "fixed": []},
        {"number": 2, "season": 1, "split": sp2, "reason": r2, "fixed": []},
        {"number": 3, "season": 1, "split": sp3, "reason": r3, "fixed": []},
        {"number": 4, "season": 1, "split": sp4, "reason": r4, "fixed": []},
    ]
    volumes.place(pack_a, ep_targets)
    assert [v["status"] for v in pack_a] == ["ready", "ready", "pending", "pending"]
    assert pack_a[0]["keys"] == [f"S01E{n:02d}" for n in range(1, 5)]
    assert pack_a[1]["keys"] == [f"S01E{n:02d}" for n in range(5, 9)]
    assert pack_a[2]["keys"] == [] and pack_a[3]["keys"] == []

    # 场景 B：第 1、3 卷有章节，第 2 卷无章节 -> 第 3 卷只知集数（position），起始集需手动选。
    pack_b = [
        {"number": 1, "season": 1, "split": sp1, "reason": r1, "fixed": []},
        {"number": 2, "season": 1, "split": None, "reason": "没有可用的章节", "fixed": []},
        {"number": 3, "season": 1, "split": sp2, "reason": r2, "fixed": []},
        {"number": 4, "season": 1, "split": None, "reason": "没有可用的章节", "fixed": []},
    ]
    volumes.place(pack_b, ep_targets)
    assert [v["status"] for v in pack_b] == ["ready", "pending", "position", "pending"]
    assert pack_b[2]["keys"] == [] and "手动选" in pack_b[2]["reason"]

    # 人工补齐第 2 卷后，第 3 卷自动接上，第 4 卷仍保持 pending。
    pack_b[1]["fixed"] = [f"S01E{n:02d}" for n in range(5, 9)]
    volumes.place(pack_b, ep_targets)
    assert [v["status"] for v in pack_b] == ["ready", "fixed", "ready", "pending"]
    assert pack_b[2]["keys"] == [f"S01E{n:02d}" for n in range(9, 13)]
    assert pack_b[3]["keys"] == []

    # 边界切分（每集多章 OP/A/B/ED）与标题切分也能准确识别。
    multi_ch = _chapter_media([90, 600, 660, 90] * 3)
    boundary, _ = volumes.split(multi_ch, ep_targets)
    assert boundary and boundary.count == 3 and boundary.starts == (0.0, 1440.0, 2880.0)
    titled = _chapter_media([1440, 1440], titles=["第10话", "第11话"])
    by_title, _ = volumes.split(titled, ep_targets)
    assert by_title and by_title.count == 2 and by_title.first == 10


@pytest.mark.integration
def test_merged_volumes_chapter_candidates_and_batch_confirmation(tmp_path, monkeypatch):
    """3 卷合并视频按章节各含 9/9/8 集（共 26 集）：生成章节候选、校验边界并批量确认入库。"""
    from backend import catalog
    from backend.media import media_review

    season26 = [
        {
            "key": f"S01E{n:02d}",
            "season": 1,
            "episode": n,
            "provider_episode_id": str(880000 + n),
            "title": f"银翼星尘 第 {n} 话",
            "date": f"2025-04-{(n - 1) % 28 + 1:02d}",
            "runtime": 24,
        }
        for n in range(1, 27)
    ]
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        lib = client.app.state.library
        work = {
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "990026",
            "title": "银翼星尘",
            "original_title": "Silver Wing",
            "year": 2025,
            "date": "2025-04-01",
            "orders": ["aired"],
            "external_ids": {},
        }
        monkeypatch.setattr(catalog, "get_episodes", lambda *a, **kw: list(season26))
        c = lib.create(work, "aired", season26, {"preview": False, "season_pack": True})
        cid = c["id"]

        downloads = Path(lib.folder) / "downloads" / "Silver Wing BD"
        downloads.mkdir(parents=True, exist_ok=True)
        counts = {"Vol.01.mkv": 9, "Vol.02.mkv": 9, "Vol.03.mkv": 8}
        assets = []
        for name in counts:
            p = downloads / name
            p.write_bytes(MOVIE.read_bytes())
            p.with_suffix(".chs.srt").write_bytes(SRT)
            assets.append(
                {
                    "relative": f"Silver Wing BD/{name}",
                    "path": str(p),
                    "transfer_id": "bdpack",
                    "release": "[Fictional] Silver Wing [BDRip]",
                }
            )
            assets.append(
                {
                    "relative": f"Silver Wing BD/{p.with_suffix('.chs.srt').name}",
                    "path": str(p.with_suffix(".chs.srt")),
                    "transfer_id": "bdpack",
                    "release": "[Fictional] Silver Wing [BDRip]",
                }
            )

        cfg = lib._config_for(c)
        initial = build_plan(lib.folder, cfg, c, assets)
        with lib.store.tx() as run:
            run(
                "UPDATE collections SET report=? WHERE id=?",
                (
                    __import__("json").dumps(
                        {
                            "videos": initial["videos"],
                            "rows": initial["rows"],
                            "transfers": [{"id": "bdpack", "title": "Silver Wing BD", "status": "ready"}],
                            "issues": initial["issues"],
                        },
                        ensure_ascii=False,
                    ),
                    cid,
                ),
            )

        monkeypatch.setattr(
            media_review,
            "load_assets",
            lambda *a, **kw: {"assets": assets, "transfers": [], "issues": []},
        )
        monkeypatch.setattr(
            media_review,
            "probe",
            lambda path, config: _chapter_media([1440] * counts[Path(path).name]),
        )

        review = client.get(f"/api/collections/{cid}/media-review")
        assert review.status_code == 200, review.text
        data = review.json()
        assert len(data["volumes"]) == 1 and data["volumes"][0]["ready_count"] == 3
        items = data["volumes"][0]["items"]
        assert [(i["volume_number"], i["status"], i["episode_count"], len(i["chapters"])) for i in items] == [
            (1, "ready", 9, 9),
            (2, "ready", 9, 9),
            (3, "ready", 8, 8),
        ]
        assert items[0]["keys"] == [f"S01E{n:02d}" for n in range(1, 10)]
        assert items[1]["keys"] == [f"S01E{n:02d}" for n in range(10, 19)]
        assert items[2]["keys"] == [f"S01E{n:02d}" for n in range(19, 27)]

        # 非连续集号被拒绝
        bad = client.post(
            f"/api/collections/{cid}/media-review/volumes",
            json={"mappings": {items[0]["asset_id"]: ["S01E01", "S01E03"]}},
        )
        assert bad.status_code == 422

        # 批量确认 3 卷共 26 集，再生成计划核实成品名
        confirmed = client.post(
            f"/api/collections/{cid}/media-review/volumes",
            json={"mappings": {i["asset_id"]: i["keys"] for i in items}},
        )
        assert confirmed.status_code == 200 and confirmed.json() == {"confirmed": 3, "episodes": 26}
        updated = lib.collection(cid)
        planned = build_plan(lib.folder, cfg, updated, assets, updated["decisions"])
        assert not planned["issues"]
        dests = sorted({Path(r["destination"]).name for r in planned["rows"]})
        assert dests == [
            "S01E01-E09 - 银翼星尘 (2025).mkv",
            "S01E10-E18 - 银翼星尘 (2025).mkv",
            "S01E19-E26 - 银翼星尘 (2025).mkv",
        ]
