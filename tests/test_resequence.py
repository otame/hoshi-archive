"""把一个下载任务里的文件按顺序整批对到片单的连续几集上。"""

import time
from pathlib import Path

from fastapi.testclient import TestClient
from test_acceptance import create, request, search, submit, wait_progress
from test_bd_structure import YABAI_RELEASE, yabai_order, yabai_pack
from test_media import MOVIE, SRT, library  # noqa: F401

from backend.app import create_app
from backend.media import apply_plan, build_plan
from backend.media.decisions import clear_mappings, record_sequence, sequence_from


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
    assert sequence_from(listed, "S01E01")[0] == "S01E01"
    assert "S00E01" not in sequence_from(listed, "S01E01")
    # 片单里的顺序不影响结果；不在片单里的集、电影都没有顺序可言。
    assert sequence_from(listed[::-1], "S01E03") == ["S01E03", "S02E01", "S02E02"]
    assert sequence_from(listed, "S03E01") is None
    assert sequence_from([{"key": "movie", "season": None, "episode": None}], "movie") is None


def test_recorded_runs_can_be_forgotten_again():
    decisions = record_sequence({}, ["t:a.mkv", "t:b.mkv"], ["S01E07", "S01E08", "S01E09"])
    assert decisions["mappings"] == {"t:a.mkv": ["S01E07"], "t:b.mkv": ["S01E08"]}
    decisions["mappings"]["a.mkv"] = ["S01E01"]
    clear_mappings(decisions, ["t:a.mkv", "a.mkv", "t:missing.mkv"])
    assert decisions["mappings"] == {"t:b.mkv": ["S01E08"]}
    assert clear_mappings({}, ["t:a.mkv"]) == {}


def test_resequenced_files_publish_under_the_chosen_episodes(library):  # noqa: F811
    """A pack counted from 01 whose name gives no hint that it is the later half."""
    data, cfg, c, video = library
    c["work"]["romanized_titles"] = ["Hoshi Kiroku"]
    c["targets"] += [
        {"key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"S01E{n:02d}"}
        for n in range(1, 7)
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
    restored = build_plan(data, cfg, c, assets, clear_mappings(decisions, files))
    assert [v["keys"] for v in restored["videos"]] == [
        [f"S01E{n:02d}"] for n in range(1, 5)
    ]


def wait_for(client, cid, ready, timeout=25):
    deadline = time.monotonic() + timeout
    while True:
        item = request(client, "GET", "/collections/" + cid)
        if ready(item):
            return item
        assert time.monotonic() < deadline, item["report"].get("videos")
        time.sleep(0.2)


def test_reels_filed_as_bonus_material_are_not_offered_for_resequencing(tmp_path):
    """A season with its special: the unnumbered videos in the pack's "SPs" folder are
    filed as bonus material, so they are not main videos to put in order."""
    c = yabai_order(specials=(1,))
    c["id"] = "yabai"
    c["targets"][0]["title"] = "Twi-Yaba"
    c["work"].update(provider="tmdb", source_id="900001", year=2023)
    downloads = tmp_path / "downloads"
    config = {"mode": "demo", "download_root": str(downloads), "tv_root": str(tmp_path / "TV")}
    assets = []
    for relative in yabai_pack():
        path = downloads / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MOVIE.read_bytes())
        assets.append(
            {
                "relative": relative,
                "path": str(path),
                "transfer_id": "pack",
                "release": YABAI_RELEASE,
            }
        )
    plan = build_plan(tmp_path, config, c, assets)
    assert not plan["issues"], plan["issues"]
    listed = {video["relative"]: video["keys"] for video in plan["videos"]}
    assert not [relative for relative in listed if "SPs" in Path(relative).parts]
    assert sorted(key for keys in listed.values() for key in keys) == sorted(
        t["key"] for t in c["targets"]
    )


def test_resequence_through_the_collection_page_action(tmp_path):
    with TestClient(create_app(tmp_path, "demo")) as client:
        keys = [f"S01E{n:02d}" for n in range(1, 14)]
        cid = create(client, "900013", keys)["id"]
        pack = next(i for i in search(client, cid)["items"] if i["type"] == "bdrip")
        submit(client, cid, pack)
        # 演示的 BD 包只有前十二集。
        videos = wait_progress(client, cid, (12, 12, 12))["report"]["videos"]
        assert [v["keys"] for v in videos] == [[key] for key in keys[:12]]
        last = videos[-1]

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
            ({"files": every, "start": "S01E03"}, 422),
            ({"files": [every[0], "gone:missing.mkv"], "start": "S01E01"}, 409),
        ]
        for body, status in refused:
            assert resolve(**body).status_code == status, body
        assert "只有 11 集" in resolve(files=every, start="S01E03").json()["detail"]
        library_ = client.app.state.library
        assert not library_.collection(cid)["decisions"].get("mappings")

        assert resolve(files=[last["asset_id"]], start="S01E13").status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == {
            last["asset_id"]: ["S01E13"]
        }
        moved = wait_for(
            client,
            cid,
            lambda item: (item["report"].get("videos") or [{}])[-1].get("mapping")
            == "manual",
        )
        assert moved["report"]["videos"][-1]["keys"] == ["S01E13"]
        row = next(r for r in moved["report"]["rows"] if r["key"] == "S01E13")
        assert row["relative"] == last["relative"] and row["mapping"] == "manual"
        # 记到片单记录里，和单个文件的映射用同一个名目。
        assert "map" in [entry["action"] for entry in moved["history"][:3]]

        # 不给起始集就是恢复自动识别；按相对路径存的旧式对应一并清掉。
        library_.decide(
            cid, "map", {"relative": last["relative"], "keys": ["S01E13"]}
        )
        assert resolve(files=[last["asset_id"]]).status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == {}
        restored = wait_for(
            client,
            cid,
            lambda item: (item["report"].get("videos") or [{}])[-1].get("mapping")
            != "manual",
        )
        assert restored["report"]["videos"][-1]["keys"] == ["S01E12"]


def test_files_can_be_placed_or_ignored_one_by_one(tmp_path):
    """包里多带了一个版本时，逐个指定哪个文件对哪一集、哪个不要。"""
    with TestClient(create_app(tmp_path, "demo")) as client:
        keys = [f"S01E{n:02d}" for n in range(1, 14)]
        cid = create(client, "900013", keys)["id"]
        pack = next(i for i in search(client, cid)["items"] if i["type"] == "bdrip")
        submit(client, cid, pack)
        videos = wait_progress(client, cid, (12, 12, 12))["report"]["videos"]
        first, second, last = (videos[n]["asset_id"] for n in (0, 1, -1))

        def resolve(mappings):
            return client.post(
                f"/api/issues/{cid}.manual/resolve",
                json={"action": "resequence", "mappings": mappings},
            )

        library_ = client.app.state.library
        refused = [
            ({}, 422),
            ({first: "S01E01"}, 422),
            ({first: ["S09E01"]}, 422),
            ({first: ["S01E02"], second: ["S01E02"]}, 422),
            ({first: ["S01E01"], "gone:missing.mkv": []}, 409),
        ]
        for body, status in refused:
            assert resolve(body).status_code == status, body
        assert not library_.collection(cid)["decisions"].get("mappings")

        wanted = {first: ["S01E02"], second: ["S01E01"], last: []}
        assert resolve(wanted).status_code == 200
        assert library_.collection(cid)["decisions"]["mappings"] == wanted
        placed = wait_for(
            client,
            cid,
            lambda item: (item["report"].get("videos") or [{}])[-1].get("mapping")
            == "manual",
        )
        listed = {v["asset_id"]: v for v in placed["report"]["videos"]}
        assert {name: listed[name]["keys"] for name in wanted} == wanted
        assert all(listed[name]["mapping"] == "manual" for name in wanted)
