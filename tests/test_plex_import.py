"""从 Plex 认领已有作品：建片单、把现有文件登记进台账，磁盘上的文件一个都不动。"""

import errno
import io
import json
import multiprocessing
import os
import threading
import time
import unicodedata
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from backend import plex_import
from backend.media import inventory_reorg, ledger, replace
from backend.media.core import MediaError
from backend.media.subtitles import database as operations_db
from tests.http_fixtures import serve_http
from tests.plex_fixtures import PlexHandler, settled
from tests.test_upgrade import _app, _drain, _with_group_pack

pytestmark = pytest.mark.integration

SAMPLE = Path(__file__).resolve().parents[1] / "backend/media/fixtures/sample.mkv"
SHOW = "星轨档案 (2023) {tmdb-900001}"


def _video(path, tag):
    """一个能被 ffprobe 读出来、内容各不相同的小视频。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    mark = tag.encode()
    path.write_bytes(SAMPLE.read_bytes() + b"\xec" + bytes([0x80 | len(mark)]) + mark)
    return path


@contextmanager
def fake_plex(sections):
    """按 ``sections`` 应答的 Plex：``[{key, type, title, locations, shows, episodes, movies}]``。"""

    class Handler(PlexHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if self.headers.get("X-Plex-Token") != "test-plex-token":
                self.send_error(401)
                return
            if url.path == "/library/sections":
                body = {
                    "size": len(sections),
                    "Directory": [
                        {
                            "key": s["key"],
                            "type": s["type"],
                            "title": s["title"],
                            "Location": [{"path": p} for p in s["locations"]],
                        }
                        for s in sections
                    ],
                }
            else:
                kind = query.get("type", [""])[0]
                rows = next(
                    (
                        s.get({"1": "movies", "2": "shows", "4": "episodes"}.get(kind, ""), [])
                        for s in sections
                        if url.path == f"/library/sections/{s['key']}/all"
                    ),
                    None,
                )
                if rows is None:
                    self.send_error(404)
                    return
                return self.send_page(rows, query)
            self.send_container(body)

    with serve_http(Handler) as base:
        yield base


def _show(key, title, tmdb, year=2023):
    return {"ratingKey": key, "title": title, "year": year, "Guid": [{"id": f"tmdb://{tmdb}"}]}


def _episode(show, season, number, *files):
    return {
        "ratingKey": f"{show}{season:02d}{number:02d}",
        "grandparentRatingKey": show,
        "parentIndex": season,
        "index": number,
        "Media": [{"Part": [{"exists": 1, "file": str(f)}]} for f in files],
    }


def _tree(*roots):
    """目录里每个文件的大小、修改时间和 inode：认领前后必须一模一样。"""
    found = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            if path.is_file() and path.name != ".hoshi-library":
                stat = path.stat()
                found[str(path)] = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
    return found


def _connect(client, base, **settings):
    saved = client.put(
        "/api/settings", json={"plex_url": base, "plex_token": "test-plex-token", **settings}
    )
    assert saved.status_code == 200, saved.text
    assert settled(client)["state"] == "ready"


def _adopt(client, ids, **options):
    started = client.post("/api/plex/import", json={"ids": ids, **options})
    assert started.status_code == 202, started.text
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = client.get("/api/plex/import/job").json()
        if job["state"] == "done":
            return job
        time.sleep(0.02)
    pytest.fail("认领没有结束")


def _units(client):
    return {u["id"]: u for u in client.get("/api/plex/import").json()["units"]}


def _library(tmp_path):
    """和真实媒体库一样的目录：改过名的正片、同名外挂字幕和音轨、特别篇、特典。"""
    app, client, clock = _app(tmp_path)
    config = app.state.library.config()
    tv, movies = Path(config["tv_root"]), Path(config["movie_root"])
    season = tv / SHOW / "S01"
    episodes = []
    for n in range(1, 13):
        video = _video(season / f"Hoshi Kiroku - S01E{n:02d}.mkv", f"bd-{n}")
        (season / f"Hoshi Kiroku - S01E{n:02d}.ass").write_text(
            "[Script Info]\nTitle: 简体中文\n\n[Events]\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,这是一句简体中文对白\n",
            encoding="utf-8",
        )
        (season / f"Hoshi Kiroku - S01E{n:02d}.mka").write_bytes(b"audio")
        episodes.append(_episode("1", 1, n, video))
    special = _video(tv / SHOW / "S00" / "Hoshi Kiroku - S00E01.mkv", "sp-1")
    episodes.append(_episode("1", 0, 1, special))
    _video(tv / SHOW / "S01" / "Other" / "NCOP.mkv", "ncop")
    film = _video(movies / "星轨档案 剧场版 (2025)" / "Hoshi Kiroku Movie.mkv", "film")
    sections = [
        {
            "key": "1",
            "type": "show",
            "title": "Anime",
            "locations": [str(tv)],
            "shows": [_show("1", "星轨档案", "900001")],
            "episodes": episodes,
        },
        {
            "key": "2",
            "type": "movie",
            "title": "Movie",
            "locations": [str(movies)],
            "movies": [
                {
                    "ratingKey": "50",
                    "title": "星轨档案 剧场版",
                    "year": 2025,
                    "Guid": [{"id": "tmdb://900002"}],
                    "Media": [{"Part": [{"exists": 1, "file": str(film)}]}],
                }
            ],
        },
    ]
    return app, client, clock, tv, movies, sections


@pytest.mark.slow
def test_adoption_lists_seasons_and_movies_and_leaves_every_file_alone(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        units = _units(client)
        # 正篇季、特别篇（S00）与电影各自是一个认领单位。
        assert set(units) == {
            "1:tmdb:tv:900001:0",
            "1:tmdb:tv:900001:1",
            "2:tmdb:movie:900002:movie",
        }
        season = units["1:tmdb:tv:900001:1"]
        assert (season["status"], season["count"], season["tier"]) == ("ready", 12, "bd")
        assert season["root"] == str(tv)
        assert units["1:tmdb:tv:900001:0"]["status"] == "ready"
        assert units["2:tmdb:movie:900002:movie"]["status"] == "ready"

        before = _tree(tv, movies)
        job = _adopt(client, ["1:tmdb:tv:900001:1", "2:tmdb:movie:900002:movie"])
        assert (job["imported"], job["episodes"], job["skipped"]) == (2, 13, [])
        _drain(library, rounds=8)
        assert not library.store.all("SELECT seq FROM audit WHERE action='published'")
        # 原有的文件一个都没动。认领的作品也补字幕：演示模式的在线字幕只有第 11 集对得上，
        # 补上的中文字幕写在正片旁边。
        after = _tree(tv, movies)
        assert {path: after[path] for path in before} == before
        assert sorted(Path(p).name for p in after.keys() - before.keys()) == [
            "Hoshi Kiroku - S01E11.zh.srt"
        ]

        collections = {
            c["work"]["kind"]: c for c in client.get("/api/collections").json()["items"]
        }
        show, film = collections["tv"], collections["movie"]
        assert (show["kind"], show["lifecycle"], show["source_tier"]) == ("archive", "archived", "bd")
        assert show["library_root"] == str(tv)
        assert show["progress"]["published"] == show["progress"]["total"] == 12
        # 认领的作品也补字幕：文件名没写语言的外挂字幕认不出是中文，这几集算缺字幕；
        # 缺字幕不算待处理的问题，片单照样整理完成。
        assert show["report"]["subtitles_pending"] == [
            f"S01E{n:02d}" for n in range(1, 13) if n != 11
        ]
        assert show["report"]["issues"] == []
        assert show["report"]["complete"] is True
        assert film["progress"]["published"] == 1 and film["report"]["complete"] is True

        versions = ledger.active_versions(library.folder, show["id"])
        assert {v["tier"] for v in versions.values()} == {"bdrip"}
        assert versions["S01E03"]["dest"] == str(tv / SHOW / "S01" / "Hoshi Kiroku - S01E03.mkv")
        # 认领时不再标「不再补字幕」，原来的外挂字幕照样列在候选里，可以手动选用。
        detail = client.get(f"/api/collections/{show['id']}").json()
        report = detail["report"]
        row = next(r for r in report["rows"] if r["key"] == "S01E03")
        assert row["status"] == "published" and row["waived"] is False
        assert [c["label"] for c in row["candidates"]] == ["Hoshi Kiroku - S01E03.ass"]
        assert report["progress"]["waived"] == 0
        assert detail["subtitle_autofill"]["text"] == "演示模式不连外网，不自动找整季字幕包"
        app.state.subtitle_autofill.in_demo = True
        detail = client.get(f"/api/collections/{show['id']}").json()
        assert detail["subtitle_autofill"]["state"] == "queued"

        # 再看清单：已认领的两个已经在片库里，不能重复认领；未选的 S00 仍可认领。
        again = _units(client)
        assert again["1:tmdb:tv:900001:1"]["status"] == "exists"
        assert again["2:tmdb:movie:900002:movie"]["status"] == "exists"
        assert again["1:tmdb:tv:900001:0"]["status"] == "ready"
        rejected = _adopt(client, ["1:tmdb:tv:900001:1", "2:tmdb:movie:900002:movie"])
        assert rejected["imported"] == 0 and len(rejected["skipped"]) == 2
        assert len(client.get("/api/collections").json()["items"]) == 2

        log = client.get("/api/activity").json()["items"]
        assert any(e["label"] == "从 Plex 认领" for e in log)


def test_plex_on_another_machine_reports_its_own_paths_for_the_same_files(tmp_path):
    """Plex 装在 Mac 上、经 SMB 读 NAS：报告的是 /Volumes/video/...，本机是另一条路径。
    不用设置，认领时自己对出两边的路径；macOS 报告的分解形式（NFD）假名也认得。"""
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    share = tv.parent
    assert movies.parent == share
    folder = movies / "星轨档案 剧场版 (2025)"
    kana = folder / "ほしぎろく げきじょうばん.mkv"
    assert unicodedata.normalize("NFD", kana.name) != kana.name
    (folder / "Hoshi Kiroku Movie.mkv").rename(kana)
    outside = _video(share / "Movie" / "别处的电影 (2020)" / "Elsewhere.mkv", "outside")

    def remote(path):
        return "/Volumes/video/" + Path(path).relative_to(share).as_posix()

    sections[0]["shows"].append(_show("2", "已经删掉", "900004"))
    sections[0]["episodes"].append(
        _episode("2", 1, 1, "/Volumes/video/TV Shows/Gone (2020)/S01/Gone - S01E01.mkv")
    )
    sections[1]["movies"][0]["Media"][0]["Part"][0]["file"] = str(kana)
    sections.append(
        {
            "key": "3",
            "type": "movie",
            "title": "Other",
            "locations": [str(share / "Movie")],
            "movies": [
                {
                    "ratingKey": "60",
                    "title": "别处的电影",
                    "year": 2020,
                    "Guid": [{"id": "tmdb://900003"}],
                    "Media": [{"Part": [{"exists": 1, "file": str(outside)}]}],
                }
            ],
        }
    )
    for section in sections:
        section["locations"] = [remote(loc) for loc in section["locations"]]
        for row in section.get("episodes", []) + section.get("movies", []):
            for part in (p for media in row["Media"] for p in media["Part"]):
                if not part["file"].startswith("/Volumes/"):
                    part["file"] = unicodedata.normalize("NFD", remote(part["file"]))

    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        units = _units(client)
        season, film = units["1:tmdb:tv:900001:1"], units["2:tmdb:movie:900002:movie"]
        assert (season["status"], season["root"]) == ("ready", str(tv))
        assert (film["status"], film["root"]) == ("ready", str(movies))
        gone = units["1:tmdb:tv:900004:1"]
        assert gone["status"] == "blocked" and "找不到" in gone["reason"]
        # 本机看得到、但不在星轨媒体库目录里的文件，照实说明。
        elsewhere = units["3:tmdb:movie:900003:movie"]
        assert elsewhere["status"] == "blocked" and "媒体库目录" in elsewhere["reason"]

        before = _tree(tv, movies, share / "Movie")
        job = _adopt(client, [season["id"], film["id"]])
        assert (job["imported"], job["episodes"], job["skipped"]) == (2, 13, [])
        # 台账里记的是本机路径，文件名是磁盘上的写法。
        shows = {c["work"]["kind"]: c["id"] for c in client.get("/api/collections").json()["items"]}
        versions = ledger.active_versions(library.folder, shows["tv"])
        assert versions["S01E03"]["dest"] == str(tv / SHOW / "S01" / "Hoshi Kiroku - S01E03.mkv")
        [movie] = ledger.active_versions(library.folder, shows["movie"]).values()
        assert movie["dest"] == str(kana)
        after = _tree(tv, movies, share / "Movie")
        assert {path: after[path] for path in before} == before


@pytest.mark.slow
def test_adopted_bd_is_washed_into_the_named_group_and_keeps_the_subtitles(
    tmp_path, monkeypatch
):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        _adopt(client, ["1:tmdb:tv:900001:1"])
        _drain(library, rounds=4)
        cid = client.get("/api/collections").json()["items"][0]["id"]
        saved = client.put(
            "/api/settings", json={"upgrade_bd": True, "upgrade_groups": "VCB-Studio"}
        )
        assert saved.status_code == 200, saved.text
        watch = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
        assert watch["rule"] == "group" and watch["accept"] == ["VCB-Studio"]

        season = tv / SHOW / "S01"
        old = {p.name: p.read_bytes() for p in season.glob("*.mkv")}
        others = _tree(season)
        _with_group_pack(monkeypatch, "VCB-Studio", year=2023)
        hit = scan.run_once()
        assert hit[0]["submitted"] and hit[0]["target_collection"] == cid
        _drain(library, rounds=8)

        after = ledger.active_versions(library.folder, cid)
        assert {v["release_group"] for v in after.values()} == {"VCB-Studio"}
        # 新正片沿用原来的文件名，内容换成了新版本；字幕、音轨和特典原样留着。
        assert {p.name for p in season.glob("*.mkv")} == set(old)
        assert all((season / name).read_bytes() != data for name, data in old.items())
        now = _tree(season)
        for path, stat in others.items():
            if not path.endswith(".mkv") or "/Other/" in path:
                assert now[path] == stat
        final = client.get(f"/api/collections/{cid}").json()
        assert final["progress"]["published"] == 12
        assert final["upgrade_watch"]["state"] == "done"


def test_plex_lists_one_existing_path_per_season_or_movie(tmp_path, monkeypatch):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    show = {"work": {"provider": "tmdb", "kind": "tv", "source_id": "900001"}}
    film = movies / "星轨档案 剧场版 (2025)" / "Hoshi Kiroku Movie.mkv"
    c = {"work": {"provider": "tmdb", "kind": "movie", "source_id": "900002"}}
    assert plex_import.work_files(library, c) == []  # 没连 Plex
    with fake_plex(sections) as base:
        _connect(client, base)
        found = [Path(p) for p in plex_import.work_files(library, show)]
        assert found and len({p.parent for p in found}) == len(found)
        assert {p.relative_to(tv).parts[0] for p in found} == {SHOW}
        assert plex_import.work_files(library, c) == [str(film)]
        # 同一份文件列表在同步完成之前不能当作入库或替换的依据。
        with monkeypatch.context() as syncing:
            snapshot = plex_import.plex.snapshot

            def in_progress(*args, **kwargs):
                status, works = snapshot(*args, **kwargs)
                return {**status, "state": "syncing"}, works

            syncing.setattr(plex_import.plex, "snapshot", in_progress)
            assert plex_import.work_files(library, c) == []
        assert plex_import.work_files(library, {"work": {**c["work"], "source_id": "1"}}) == []
        film.unlink()
        assert plex_import.work_files(library, c) == []


def test_a_movie_with_a_second_version_beside_it_is_not_adopted(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    stray = _video(movies / "星轨档案 剧场版 (2025)" / "[Another][星轨档案 剧场版][WEB-DL].mkv", "stray")
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"2": "bd"})
        before = _tree(tv, movies)
        job = _adopt(client, ["2:tmdb:movie:900002:movie"])
        assert job["imported"] == 0
        assert "文件夹里还有这部电影的别的文件：" + stray.name in job["skipped"][0]["reason"]
        _drain(app.state.library, rounds=4)
        assert _tree(tv, movies) == before


def test_a_season_with_a_second_copy_of_an_episode_is_not_adopted(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    # Plex 不知道的另一份第 3 集：登记成 BD 之后它会被当成旧版本清掉，所以整季不认领。
    stray = _video(tv / SHOW / "S01" / "Another Release - S01E03.mkv", "stray")
    # 另一部分段电影。
    part = _video(movies / "分段 (2025)" / "Split (2025) - pt1.mkv", "pt1")
    sections[1]["movies"].append(
        {
            "ratingKey": "51",
            "title": "轨道补录",
            "year": 2025,
            "Guid": [{"id": "tmdb://900003"}],
            "Media": [{"Part": [{"exists": 1, "file": str(part)}]}],
        }
    )
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        units = _units(client)
        split = units["2:tmdb:movie:900003:movie"]
        assert split["status"] == "blocked" and "分段电影" in split["reason"]
        before = _tree(tv, movies)
        job = _adopt(client, ["1:tmdb:tv:900001:1"])
        assert job["imported"] == 0
        assert "Another Release - S01E03.mkv" in job["skipped"][0]["reason"]
        _drain(library, rounds=4)
        assert _tree(tv, movies) == before and stray.is_file()
        assert client.get("/api/collections").json()["items"] == []
        with operations_db(library.folder) as db:
            assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 0


def test_web_seasons_in_the_tracking_folder_wait_for_a_bd(tmp_path):
    app, client, _, tv, _movies, _ = _library(tmp_path)
    library = app.state.library
    tracking = tmp_path / "bangumi"
    web = tracking / "海岬电台 (2026) {tmdb-900022}" / "S01"
    bd = tv / "白银航路 (2026) {tmdb-900023}" / "S01"
    again = tracking / "白银航路 (2026) {tmdb-900023}" / "S01"
    sections = [
        {
            "key": "24",
            "type": "show",
            "title": "Anime",
            "locations": [str(tv)],
            "shows": [_show("7", "白银航路", "900023", 2026)],
            "episodes": [
                _episode("7", 1, n, _video(bd / f"Ginro - S01E{n:02d}.mkv", f"g{n}"))
                for n in range(1, 7)
            ],
        },
        {
            "key": "25",
            "type": "show",
            "title": "bangumi",
            "locations": [str(tracking)],
            "shows": [_show("8", "海岬电台", "900022", 2026), _show("9", "白银航路", "900023", 2026)],
            "episodes": [
                *[
                    _episode("8", 1, n, _video(web / f"[LoliHouse] Misaki S01E{n:02d}.mkv", f"w{n}"))
                    for n in range(1, 5)
                ],
                # 同一季在 Anime 库里已经有 BD：这一份 WEB 不认领。
                _episode("9", 1, 1, _video(again / "[LoliHouse] Ginro S01E01.mkv", "dup")),
            ],
        },
    ]
    # 第 4 集分成两个文件，Plex 列为一集两部件：登记第一段，第二段跟着它，不算重复版本。
    split = [_video(web / f"Misaki - S01E04 - pt{n}.mkv", f"pt{n}") for n in (1, 2)]
    (web / "[LoliHouse] Misaki S01E04.mkv").unlink()
    sections[1]["episodes"][3]["Media"] = [{"Part": [{"exists": 1, "file": str(p)} for p in split]}]
    with fake_plex(sections) as base:
        _connect(
            client,
            base,
            tracking_root=str(tracking),
            plex_section_tiers={"24": "bd", "25": "web"},
            upgrade_web="any",
        )
        units = _units(client)
        assert {u["status"] for u in units.values()} == {"ready"}
        before = _tree(tv, tracking)
        job = _adopt(client, list(units))
        assert (job["imported"], job["episodes"]) == (2, 10), job["skipped"]
        assert [s["id"] for s in job["skipped"]] == ["25:tmdb:tv:900023:1"]
        assert "已经有这一季" in job["skipped"][0]["reason"]
        _drain(library, rounds=8)
        assert _tree(tv, tracking) == before

        by_root = {c["library_root"]: c for c in client.get("/api/collections").json()["items"]}
        tracked = by_root[str(tracking)]
        assert (tracked["kind"], tracked["lifecycle"], tracked["source_tier"]) == (
            "tracking",
            "collecting",  # 没追更过：不是「已完结」，缺两集也不是「已停止追更」
            "web",
        )
        # 一季 6 集里 Plex 只有 4 集：片单照整季建，缺的两集照实显示。
        assert (tracked["progress"]["published"], tracked["progress"]["total"]) == (4, 6)
        versions = ledger.active_versions(library.folder, tracked["id"])
        assert {versions[f"S01E0{n}"]["release_group"] for n in (1, 2, 3)} == {"LoliHouse"}
        assert versions["S01E04"]["dest"] == str(split[0])
        assert versions["S01E04"]["sidecars"] == [str(split[1])]
        watch = client.get(f"/api/collections/{tracked['id']}").json()["upgrade_watch"]
        assert watch["rule"] == "web"


def test_split_movie_is_adopted_whole_and_each_part_gets_its_own_subtitle(tmp_path):
    app, client, _, _, movies, sections = _library(tmp_path)
    library = app.state.library
    folder = movies / "星轨档案 剧场版 (2025)"
    (folder / "Hoshi Kiroku Movie.mkv").unlink()
    # 播放顺序由 Plex 给出，两段是同一个版本。
    parts = [_video(folder / f"Hoshi Kiroku Movie - part{n}.mkv", f"part{n}") for n in (1, 2)]
    sections[1]["movies"][0]["Media"] = [
        {"Part": [{"exists": 1, "file": str(path)} for path in parts]}
    ]

    def subtitle(*ends):
        return "\n".join(
            f"{i}\n00:00:0{end - 1},100 --> 00:00:0{end},000\n这是第{i}句简体对白\n"
            for i, end in enumerate(ends, 1)
        )

    def preview(cid, *texts):
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            for n, text in enumerate(texts, 1):
                z.writestr(f"[Orbit] Hoshi Kiroku Movie [{n:02d}].chs.srt", text)
        address = f"/api/collections/{cid}/subtitle-packs/preview"
        sent = {"file": ("剧场版.chs.zip", packed.getvalue(), "application/zip")}
        assert client.post(address, files=sent).status_code == 200
        view = client.get(f"/api/collections/{cid}/subtitle-only").json()["movie_parts"]
        assert [s["path"] for s in view["segments"]] == [str(p) for p in parts]
        return view

    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"2": "bd"})
        before = _tree(movies)
        job = _adopt(client, ["2:tmdb:movie:900002:movie"])
        assert (job["imported"], job["episodes"], job["skipped"]) == (1, 1, [])
        _drain(library)
        assert _tree(movies) == before
        [film] = client.get("/api/collections").json()["items"]
        cid = film["id"]
        assert film["report"]["subtitles_pending"] == ["movie"]

        # 三份候选对两段：只列差异，不建议也不写。
        three = preview(cid, subtitle(1), subtitle(1), subtitle(1))
        assert "2 段" in three["note"] and "3 份" in three["note"]
        assert [s["suggested"] for s in three["segments"]] == [None, None]

        send = f"/api/collections/{cid}/subtitle-only/parts"
        late = preview(cid, subtitle(1), subtitle(1, 8, 9))
        choices = {s["path"]: s["suggested"] for s in late["segments"]}
        assert late["options"][1]["fits"][str(parts[1])]["state"] == "conflict"
        refused = client.post(send, json={"choices": choices})
        assert refused.status_code == 422 and parts[1].name in str(refused.json()["detail"])
        assert _tree(movies) == before  # 有一段不合适，两段都不写。

        good = preview(cid, subtitle(1), subtitle(1, 1))
        assert [(o["start"], o["end"]) for o in good["options"]] == [(0.1, 1.0)] * 2
        # 有一条起止时间相同的中文：照样可以用，但要在这一段上说明。
        blink = "3\n00:00:00,500 --> 00:00:00,500\n这句看不到\n"
        noted = preview(cid, subtitle(1), subtitle(1) + "\n" + blink)["options"][1]["fits"][str(parts[1])]
        assert noted["state"] == "warn" and "1 条中文字幕的显示时长为 0" in noted["text"]
        good = preview(cid, subtitle(1), subtitle(1, 1))
        choices = {s["path"]: s["suggested"] for s in good["segments"]}
        assert client.post(send, json={"choices": choices}).status_code == 200
        _drain(library)
        sides = [path.with_suffix(".zh.srt") for path in parts]
        assert [side.read_text(encoding="utf-8") for side in sides] == [subtitle(1), subtitle(1, 1)]
        after = _tree(movies)
        assert {path: after[path] for path in before} == before and len(after) == len(before) + 2
        report = client.get(f"/api/collections/{cid}").json()["report"]
        assert report["subtitles_pending"] == [] and report["complete"] is True
        assert [p["name"] for p in report["rows"][0]["parts"]] == [p.name for p in parts]

        # 以后换成一份完整的新版时，两段和各自的字幕一起换下，不会留下半部电影。
        old = replace.plan_episode(
            library.folder, library.collection(cid), "movie", parts[0], folder / "New.mkv", {cid}
        )
        assert sorted(old[0]["files"]) == sorted(map(str, [*parts, *sides]))


def test_units_that_cannot_be_adopted_say_why(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    elsewhere = _video(tmp_path / "elsewhere" / "Show" / "S01" / "Show - S01E01.mkv", "x")
    twice = _video(tv / "Twice" / "S01" / "Twice - S01E01 [1080p].mkv", "a")
    again = _video(tv / "Twice" / "S01" / "Twice - S01E01 [720p].mkv", "b")
    double = _video(tv / "Double" / "S01" / "Double - S01E01-E02.mkv", "d")
    legacy = _video(tv / "Legacy" / "Season 01" / "Legacy - S01E01.mkv", "l")
    sections[0]["shows"] += [
        _show("2", "别处的作品", "900021"),
        _show("3", "两个版本", "900023"),
        {"ratingKey": "4", "title": "没有编号", "year": 2020},
        _show("5", "两集一个文件", "900022"),
        _show("6", "旧版目录", "900025"),
    ]
    sections[0]["episodes"] += [
        _episode("2", 1, 1, elsewhere),
        _episode("3", 1, 1, twice, again),
        _episode("4", 1, 1, tv / "Missing" / "S01" / "gone.mkv"),
        _episode("5", 1, 1, double),
        _episode("5", 1, 2, double),
        _episode("6", 1, 1, legacy),
    ]
    with fake_plex(sections) as base:
        _connect(client, base)
        reasons = {u["title"]: (u["status"], u["reason"]) for u in _units(client).values()}
        assert reasons["别处的作品"][0] == "blocked" and "媒体库目录" in reasons["别处的作品"][1]
        assert reasons["两个版本"][0] == "blocked" and "多个版本" in reasons["两个版本"][1]
        assert reasons["没有编号"][0] == "blocked" and "编号" in reasons["没有编号"][1]
        assert reasons["两集一个文件"][0] == "blocked" and "多集" in reasons["两集一个文件"][1]
        assert reasons["旧版目录"][0] == "blocked" and "Season 01" in reasons["旧版目录"][1]
        # 清单上说不能认领的，硬要认领也只会被跳过。
        before = _tree(tv, movies, tmp_path / "elsewhere")
        blocked = [u["id"] for u in _units(client).values() if u["status"] == "blocked"]
        job = _adopt(client, blocked)
        assert job["imported"] == 0 and len(job["skipped"]) == len(blocked) == 5
        assert _tree(tv, movies, tmp_path / "elsewhere") == before
        assert client.get("/api/collections").json()["items"] == []
        assert client.post("/api/plex/import", json={"ids": []}).status_code == 422
        assert client.post("/api/plex/import", json={"ids": ["nope"]}).status_code == 409


@pytest.mark.slow
def test_a_batch_can_be_adopted_without_joining_the_wash(tmp_path, monkeypatch):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library, scan = app.state.library, app.state.upgrade_scanner
    with fake_plex(sections) as base:
        _connect(
            client,
            base,
            plex_section_tiers={"1": "bd"},
            upgrade_bd=True,
            upgrade_groups="VCB-Studio",
        )
        assert client.get("/api/plex/import").json()["upgrade_enabled"] is True
        assert (
            client.post(
                "/api/plex/import", json={"ids": ["1:tmdb:tv:900001:1"], "hold_upgrade": "yes"}
            ).status_code
            == 422
        )
        _adopt(client, ["1:tmdb:tv:900001:1"], hold_upgrade=True)
        _drain(library, rounds=4)
        cid = client.get("/api/collections").json()["items"][0]["id"]
        assert client.get(f"/api/collections/{cid}").json()["upgrade_watch"]["disabled"] is True
        # 指定压制组的整季包就在站上，也不去动这张片单。
        before = _tree(tv, movies)
        _with_group_pack(monkeypatch, "VCB-Studio", year=2023)
        assert not [hit for hit in scan.run_once() if hit.get("submitted")]
        _drain(library, rounds=4)
        assert _tree(tv, movies) == before
        # 在片单页恢复之后照常洗版。
        resumed = client.put(f"/api/collections/{cid}/upgrade", json={"disabled": False})
        assert resumed.status_code == 200 and resumed.json()["disabled"] is False
        assert scan.run_once()[0]["submitted"]


def _split_cours(monkeypatch, starts):
    """让这几部只有一季的作品变成分割放送：``{source_id: 后半段从第几集开始}``。"""
    from datetime import date, timedelta

    from backend import plex_import

    listed = plex_import.get_episodes

    def get_episodes(config, provider, kind, source_id, order="aired"):
        rows = listed(config, provider, kind, source_id, order)
        first = starts.get(str(source_id))
        if not first:
            return rows
        return [
            {**row, "date": (date.fromisoformat(row["date"]) + timedelta(days=200)).isoformat()}
            if row["season"] == 1 and row["episode"] >= first
            else row
            for row in rows
        ]

    monkeypatch.setattr(plex_import, "get_episodes", get_episodes)


def test_a_later_cour_filed_as_its_own_season_is_matched_to_the_single_season(
    tmp_path, monkeypatch
):
    app, client, _, tv, _movies, _ = _library(tmp_path)
    library = app.state.library
    tracking = tmp_path / "bangumi"
    # 元数据里只有一季：轨道补录 13 集（后半段从第 7 集起），海岬电台 6 集（后半段从第 4 集起）。
    _split_cours(monkeypatch, {"900013": 7, "900022": 4})
    front = tv / "轨道补录 (2024) {tmdb-900013}" / "S01"
    back = tracking / "轨道补录 (2024) {tmdb-900013}" / "S02"
    radio = tracking / "海岬电台 (2026) {tmdb-900022}" / "S02"
    whole = tracking / "白银航路 (2026) {tmdb-900023}" / "S02"
    sections = [
        {
            "key": "24",
            "type": "show",
            "title": "Anime",
            "locations": [str(tv)],
            "shows": [_show("1", "轨道补录", "900013", 2024)],
            "episodes": [
                _episode("1", 1, n, _video(front / f"Hokan - S01E{n:02d}.mkv", f"f{n}"))
                for n in range(1, 7)
            ],
        },
        {
            "key": "25",
            "type": "show",
            "title": "bangumi",
            "locations": [str(tracking)],
            "shows": [
                _show("2", "轨道补录", "900013", 2024),
                _show("3", "海岬电台", "900022", 2026),
                _show("4", "白银航路", "900023", 2026),
            ],
            "episodes": [
                # 集号接着前半段往下数：S02E07 就是第 7 集。
                *[
                    _episode("2", 2, n, _video(back / f"[LoliHouse] Hokan S02E{n:02d}.mkv", f"b{n}"))
                    for n in range(7, 14)
                ],
                # 后半段重新从 1 数起：S02E01 是第 4 集。少一集，片单照实显示。
                *[
                    _episode("3", 2, n, _video(radio / f"[LoliHouse] Misaki S02E{n:02d}.mkv", f"r{n}"))
                    for n in (1, 2)
                ],
                # 没有分割放送的作品，Plex 的第 2 季对不到任何一段上。
                _episode("4", 2, 1, _video(whole / "[LoliHouse] Ginro S02E01.mkv", "w1")),
            ],
        },
    ]
    with fake_plex(sections) as base:
        _connect(
            client,
            base,
            tracking_root=str(tracking),
            plex_section_tiers={"24": "bd", "25": "web"},
            upgrade_web="any",
        )
        units = _units(client)
        before = _tree(tv, tracking)
        job = _adopt(client, list(units))
        assert (job["imported"], job["episodes"]) == (3, 15)
        assert [(s["title"], s["season"]) for s in job["skipped"]] == [("白银航路", 2)]
        assert "没有 Plex 这一季的集号" in job["skipped"][0]["reason"]
        _drain(library, rounds=8)
        assert _tree(tv, tracking) == before

        found = {
            (c["work"]["source_id"], c["library_root"]): c
            for c in client.get("/api/collections").json()["items"]
        }
        archive = found[("900013", str(tv))]
        later = found[("900013", str(tracking))]
        # 剧集库里的前半段照旧管整季；追番目录里的后半段只管它这一段。
        assert (archive["progress"]["published"], archive["progress"]["total"]) == (6, 13)
        assert [t["key"] for t in later["targets"]] == [f"S01E{n:02d}" for n in range(7, 14)]
        assert (later["kind"], later["lifecycle"], later["source_tier"]) == ("tracking", "collecting", "web")
        assert (later["progress"]["published"], later["progress"]["total"]) == (7, 7)
        versions = ledger.active_versions(library.folder, later["id"])
        assert versions["S01E07"]["dest"] == str(back / "[LoliHouse] Hokan S02E07.mkv")
        radio_list = found[("900022", str(tracking))]
        assert [t["key"] for t in radio_list["targets"]] == ["S01E04", "S01E05", "S01E06"]
        assert (radio_list["progress"]["published"], radio_list["progress"]["total"]) == (2, 3)
        versions = ledger.active_versions(library.folder, radio_list["id"])
        assert versions["S01E04"]["dest"] == str(radio / "[LoliHouse] Misaki S02E01.mkv")
        watch = client.get(f"/api/collections/{later['id']}").json()["upgrade_watch"]
        assert watch["rule"] == "web"
        # 认领过的这几段在清单里算已在片库，不会重复建片单。
        listed = _units(client)
        assert listed["25:tmdb:tv:900013:2"]["status"] == "exists"
        assert listed["25:tmdb:tv:900022:2"]["status"] == "exists"
        again = _adopt(client, ["25:tmdb:tv:900013:2"])
        assert again["imported"] == 0 and "已经有" in again["skipped"][0]["reason"]


def test_a_cour_is_only_matched_when_the_numbering_is_unambiguous():
    from datetime import date, timedelta

    from backend.plex_import import _remap

    def season(*cours):
        rows, number, day = [], 0, 0
        for size in cours:
            for _ in range(size):
                number += 1
                day += 7
                rows.append(
                    {
                        "key": f"S01E{number:02d}",
                        "season": 1,
                        "episode": number,
                        "date": (date(2024, 1, 1) + timedelta(days=day)).isoformat(),
                    }
                )
            day += 180
        return rows

    rows = season(12, 12)
    cour, mapping = _remap(2, ["S02E13", "S02E24"], rows)
    assert [r["key"] for r in cour][::11] == ["S01E13", "S01E24"]
    assert mapping == {"S01E13": "S02E13", "S01E24": "S02E24"}
    assert _remap(2, ["S02E01", "S02E12"], rows)[1] == {"S01E13": "S02E01", "S01E24": "S02E12"}
    # 一半像连续编号、一半像从 1 数起：不猜。
    assert _remap(2, ["S02E01", "S02E13"], rows) is None
    # 第 3 段不存在；Plex 的第 1 季不需要对应。
    assert _remap(3, ["S03E01"], rows) is None
    assert _remap(1, ["S01E30"], rows) is None
    # 前半段比后半段短时，第 5 集既可以是「第 5 集」也可以是「后半段第 5 集」。
    assert _remap(2, ["S02E05"], season(3, 12)) is None
    # 元数据里本来就有两季的作品不在此列。
    two = rows + [{"key": "S02E01", "season": 2, "episode": 1, "date": "2026-01-01"}]
    assert _remap(3, ["S03E01"], two) is None


def _history(client, cid):
    return [e["message"] for e in client.get(f"/api/collections/{cid}").json()["history"]]


@pytest.mark.slow
def test_a_collection_registers_the_episodes_plex_already_has(tmp_path):
    """整季下载只下了后半季，前半季 Plex 里早就有、却没认领过：片单把这几集原样登记进来，
    片库不再把它们算作未下载。Plex 那一份就是磁盘上的文件，一个都不动。"""
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    season = tv / SHOW / "S01"
    # Plex 里只有前 6 集；第 4 集另有一份 Plex 不知道的文件，登记后会被当成旧版本清掉。
    for n in range(7, 13):
        (season / f"Hoshi Kiroku - S01E{n:02d}.mkv").unlink()
    sections[0]["episodes"] = [
        e for e in sections[0]["episodes"] if not (e["parentIndex"] == 1 and e["index"] > 6)
    ]
    stray = _video(season / "Another Release - S01E04.mkv", "stray")
    keys = [f"S01E{n:02d}" for n in range(1, 13)]
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        created = client.post(
            "/api/collections",
            json={
                "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
                "keys": keys,
            },
        )
        assert created.status_code == 200, created.text
        cid = created.json()["id"]
        # 还在下载时先不登记：这几集也许就在下载的包里。
        running = {"transfers": [{"status": "ready"}, {"status": "downloading"}]}
        missing = {"rows": [{"key": k} for k in keys]}
        assert library._fill_from_plex(library.collection(cid), running, missing) is False
        # 下好了但集号全认到片单外的也一样：先等核对，不拿 Plex 里的旧文件充数。
        unread = {**missing, "issues": [{"code": "PACK_OUTSIDE"}]}
        assert library._fill_from_plex(library.collection(cid), {}, unread) is False
        assert ledger.active_versions(library.folder, cid) == {}
        before = _tree(tv, movies)
        _drain(library, rounds=6)
        assert _tree(tv, movies) == before

        detail = client.get(f"/api/collections/{cid}").json()
        rows = {r["key"]: r for r in detail["report"]["rows"]}
        here = ["S01E01", "S01E02", "S01E03", "S01E05", "S01E06"]
        assert [k for k in keys if rows[k]["published"]] == here
        assert rows["S01E03"]["destination"] == str(season / "Hoshi Kiroku - S01E03.mkv")
        versions = ledger.active_versions(library.folder, cid)
        assert sorted(versions) == here and {v["tier"] for v in versions.values()} == {"bdrip"}
        # 片库：登记过的几集不再是「未下载」，只差字幕（外挂字幕没标语言）。
        # 第 4 集登记不了，但 Plex 里能看，也不算缺。
        assert detail["readiness"]["stages"] == {"waiting": 6, "library": 1, "subtitle": 5}
        history = _history(client, cid)
        assert any(
            m.startswith("Plex 里已有 S01E01–S01E06（5 集），原样登记进片单")
            and "S01E04：季目录里同一集还有别的文件：Another Release - S01E04.mkv" in m
            for m in history
        ), history

        # 原因只说一次；Plex 再同步也不会重复登记。
        stray.unlink()
        client.post("/api/plex/sync")
        settled(client)
        library.wake(cid)
        _drain(library, rounds=6)
        versions = ledger.active_versions(library.folder, cid)
        assert sorted(versions) == keys[:6]
        assert not library.store.all("SELECT seq FROM audit WHERE action='published'")
        assert sum("原样登记进片单" in m for m in _history(client, cid)) == 2


def test_a_show_plex_orders_by_a_tmdb_episode_group_is_adopted_in_that_group(tmp_path):
    """Plex 里这部剧选了 TMDB 剧集组，季集号就是剧集组的：认领成同一个剧集组的片单。"""
    app, client, _ = _app(tmp_path)
    tv = Path(app.state.library.config()["tv_root"])
    group = "6400000000000000000a0001"  # 演示数据里把第一季分成两部分的剧集组
    episodes = [
        _episode("1", season, n, _video(tv / SHOW / f"S{season:02d}" / f"Hoshi - S{season:02d}E{n:02d}.mkv", f"g{season}{n}"))
        for season in (1, 2)
        for n in range(1, 7)
    ]
    show = {**_show("1", "星轨档案", "900001"), "showOrdering": "tmdb_" + group}
    sections = [
        {"key": "1", "type": "show", "title": "Anime", "locations": [str(tv)],
         "shows": [show], "episodes": episodes},
    ]
    with fake_plex(sections) as base:
        _connect(client, base)
        second = _units(client)["1:tmdb:tv:900001:2"]
        assert (second["status"], second["order"], second["count"]) == ("ready", "group:" + group, 6)
        job = _adopt(client, ["1:tmdb:tv:900001:2"])
        assert (job["imported"], job["episodes"], job["skipped"]) == (1, 6, [])
        (collection,) = client.get("/api/collections").json()["items"]
        assert collection["order"] == "group:" + group
        # 剧集组的第 2 季第 1 集就是播出集序的 S01E07。
        assert [t["key"] for t in collection["targets"]] == [f"S02E{n:02d}" for n in range(1, 7)]
        assert collection["targets"][0]["provider_episode_id"] == "900001-1-7"
        versions = ledger.active_versions(app.state.library.folder, collection["id"])
        assert versions["S02E01"]["dest"] == str(tv / SHOW / "S02" / "Hoshi - S02E01.mkv")


def test_relink_episode_container_change_and_transfer_removal_preview(tmp_path, monkeypatch):
    """单集由 MKV 换为 MP4 后按集重新关联，多候选保留两者待选，移除下载前列明云端与本地保留项。"""
    import json

    from backend.media import adoption as adoption_mod
    from backend.transfers import cloud_jobs, controls
    from backend.transfers.store import db as transfer_db

    app, client, _, tv, _, sections = _library(tmp_path)
    library = app.state.library
    season_dir = tv / SHOW / "S01"
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        job = _adopt(client, ["1:tmdb:tv:900001:1"])
        assert job["imported"] == 1
        _drain(library, rounds=6)
        cid = client.get("/api/collections").json()["items"][0]["id"]

        # 将 S01E02 从 MKV 换成同集 MP4，并放第二个候选文件验证多候选保护。
        old_mkv = season_dir / "Hoshi Kiroku - S01E02.mkv"
        old_mkv.unlink()
        new_mp4 = _video(season_dir / "Hoshi Kiroku - S01E02.mp4", "mp4-v1")
        alt_mp4 = _video(season_dir / "Hoshi Kiroku - S01E02 [Alt].mp4", "mp4-v2")

        monkeypatch.setattr(
            adoption_mod,
            "probe",
            lambda p, cfg: {
                "format": {"duration": "1420.5"},
                "streams": [
                    {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
                    {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}},
                ],
            },
        )
        overview = client.get(f"/api/collections/{cid}/episodes/S01E02/relink").json()
        assert overview["current"]["path"] == str(old_mkv)
        assert overview["current"]["exists"] is False
        assert overview["multiple_candidates"] is True
        assert {c["path"] for c in overview["candidates"]} == {str(new_mp4), str(alt_mp4)}
        assert overview["candidates"][0]["resolution"] == "1920x1080"
        assert overview["candidates"][0]["duration"] == 1420.5

        # 未确认内容一致时拒绝更新登记。
        refused = client.post(
            f"/api/collections/{cid}/episodes/S01E02/relink",
            json={"path": str(new_mp4), "confirm_same_content": False},
        )
        assert refused.status_code == 422

        # 确认内容一致并单独确认画面字幕：更新登记且保留另一个候选文件。
        applied = client.post(
            f"/api/collections/{cid}/episodes/S01E02/relink",
            json={
                "path": str(new_mp4),
                "confirm_same_content": True,
                "confirm_hardsub": True,
            },
        )
        assert applied.status_code == 200, applied.text
        body = applied.json()
        assert body["new_path"] == str(new_mp4)
        assert body["hardsub_confirmed"] is True
        assert body["kept_candidates"] == [str(alt_mp4)]
        assert new_mp4.is_file() and alt_mp4.is_file()
        versions = ledger.active_versions(library.folder, cid)
        assert versions["S01E02"]["dest"] == str(new_mp4)

        # 移除下载前列明云端（115）与本地各自保留哪些文件。
        search = client.post(f"/api/collections/{cid}/searches", json={"sources": ["nyaa"]}).json()
        rel = next(i for i in search["items"] if i["type"] == "bdrip")
        dl = client.post(f"/api/collections/{cid}/transfers", json={"release_id": rel["id"]}).json()
        preview = client.get(
            f"/api/collections/{cid}/transfers/{dl['id']}/removal-preview"
        ).json()
        assert preview["can_remove"] is True
        assert any("媒体库已登记成品" in s for s in preview["local_kept"])

        # 模拟 115 直下任务：明确列明云端文件与本地已下载文件都会保留。
        with transfer_db(library.folder, "demo") as con:
            con.execute(
                "UPDATE transfers SET client=?, status='downloading' WHERE id=?",
                (cloud_jobs.DIRECT, dl["id"]),
            )
            con.execute(
                """INSERT OR REPLACE INTO cloud_jobs(
                       transfer_id,kind,account,folder,root,btih,phase,message,
                       cloud_progress,done,total,manifest,journal,submitted,due,attempts
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    dl["id"],
                    "direct",
                    "acc-1",
                    "/115-offline/demo",
                    "/115-offline",
                    "deadbeef",
                    "sync",
                    "回传中",
                    1.0,
                    1,
                    1,
                    json.dumps([{"name": "S01E02.mp4", "size": 100, "sha1": "abc"}]),
                    "[]",
                    1.0,
                    0.0,
                    0,
                ),
            )
        monkeypatch.setattr(controls, "db", transfer_db)
        direct_preview = client.get(
            f"/api/collections/{cid}/transfers/{dl['id']}/removal-preview"
        ).json()
        assert any("115 云端" in s for s in direct_preview["cloud_kept"])
        assert any("本地" in s and "原处" in s for s in direct_preview["local_kept"])
        assert direct_preview["local_removed"] == []


def test_adoption_distinguishes_created_from_recognized_and_refreshes_single_item(tmp_path):
    """认领后区分「已建立片单」与「库存文件已识别」，重复看详情不建新单，支持仅刷新当前条目。"""
    app, client, _, tv, movies, sections = _library(tmp_path)
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd", "2": "bd"})
        job = _adopt(client, ["2:tmdb:movie:900002:movie"])
        assert job["imported"] == 1
        assert len(job["collections"]) == 1
        cid = job["collections"][0]["id"]
        assert job["collections"][0]["phase"] == "scanning"

        # 后台 worker 尚未跑完时：已建立片单，但库存文件尚未识别；反复打开详情不产生新片单。
        first = client.get(f"/api/collections/{cid}").json()
        second = client.get(f"/api/collections/{cid}").json()
        assert first["adoption_state"]["collection_created"] is True
        assert first["adoption_state"]["inventory_recognized"] is False
        assert first["adoption_state"]["phase"] == "scanning"
        # 文件已经在库里，不能说成「待下载」；别的作品占着后台时也一样。
        assert first["organize_progress"]["stage"] == "waiting_organize"
        assert "库存文件" in first["organize_progress"]["stage_label"]
        with app.state.library.working(cid="other", title="另一部作品", pending_files=7):
            queued = client.get(f"/api/collections/{cid}").json()["organize_progress"]
        assert "库存文件" in queued["stage_label"] and queued["holder_title"] == "另一部作品"
        assert queued["holder_since"] and queued["waiting_since"] and queued["holder_pending"] == 7
        assert second["id"] == cid
        assert len(client.get("/api/collections").json()["items"]) == 1

        # 仅刷新当前条目后，立即识别出原路径、片长与字幕状态，不建重复片单。
        refreshed = client.post(f"/api/collections/{cid}/refresh").json()
        assert refreshed["adoption_state"]["phase"] == "ready"
        assert refreshed["adoption_state"]["inventory_recognized"] is True
        row = refreshed["report"]["rows"][0]
        assert row["published"] is True
        assert row["destination"].endswith("Hoshi Kiroku Movie.mkv")
        assert len(client.get("/api/collections").json()["items"]) == 1


def test_wrong_season_remap_preview_and_apply_preserves_original_others(tmp_path, monkeypatch):
    """Plex 季号错占（S02 实际是 S03 的 13 集）先预览后执行，原季 Other 附加文件全部不动。"""
    from backend.media import inventory_reorg

    app, client, _ = _app(tmp_path)
    tv = Path(app.state.library.config()["tv_root"])
    show_dir = tv / "虚构学社 (2024) {tmdb-900050}"
    s02 = show_dir / "S02"
    others_dir = s02 / "Other"
    episodes = []
    subs_content = {}
    for n in range(1, 14):
        vid = _video(s02 / f"Fictional Club - S02E{n:02d}.mkv", f"s03-ep-{n}")
        sub = s02 / f"Fictional Club - S02E{n:02d}.zh.ass"
        body = f"[Events]\nDialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,第三季第{n}话\n"
        sub.write_text(body, encoding="utf-8")
        subs_content[n] = body
        episodes.append(_episode("10", 2, n, vid))
    other_files = []
    for i in range(1, 10):
        extra = _video(others_dir / f"S02 Extra {i:02d}.mkv", f"extra-{i}")
        other_files.append((extra, extra.read_bytes()))

    sections = [
        {
            "key": "1",
            "type": "show",
            "title": "Anime",
            "locations": [str(tv)],
            "shows": [_show("10", "虚构学社", "900050")],
            "episodes": episodes,
        }
    ]
    fake_meta_eps = [
        {"key": f"S02E{n:02d}", "season": 2, "episode": n, "title": f"第二季第{n}话", "date": f"2023-04-{n:02d}"}
        for n in range(1, 13)
    ] + [
        {"key": f"S03E{n:02d}", "season": 3, "episode": n, "title": f"第三季第{n}话", "date": f"2024-07-{n:02d}"}
        for n in range(1, 14)
    ]
    monkeypatch.setattr(inventory_reorg, "get_episodes", lambda *a, **kw: fake_meta_eps)

    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        uid = "1:tmdb:tv:900050:2"
        preview_res = client.post(
            "/api/plex/import/season-remap/preview",
            json={"unit_id": uid, "target_season": 3, "watch_policy": "keep_on_old_season"},
        )
        assert preview_res.status_code == 200, preview_res.text
        preview = preview_res.json()
        assert len(preview["videos"]) == 13
        assert len(preview["subtitles"]) == 13
        assert len(preview["kept_others"]) == 9
        assert preview["target_missing"] == []
        assert len(preview["source_missing"]) == 12
        assert preview["watch_history"]["policy"] == "keep_on_old_season"
        assert preview["can_apply"] is True
        # 预览不改名任何文件。
        assert (s02 / "Fictional Club - S02E01.mkv").is_file()
        assert not (show_dir / "S03").exists()

        # 指定目标首集时整体顺延，不从第 1 集重排；目标季放不下或别处已有同一集时不能执行。
        shifted = client.post(
            "/api/plex/import/season-remap/preview",
            json={"unit_id": uid, "target_season": 3, "first_episode": 2},
        ).json()
        assert [v["to_key"] for v in shifted["videos"]] == [f"S03E{n:02d}" for n in range(2, 14)]
        assert not shifted["can_apply"] and "S02E13" in shifted["conflicts"][0]
        sections[0]["episodes"].append(
            _episode("10", 3, 5, _video(tv / "别处" / "Club - S03E05.mkv", "other-copy"))
        )
        client.post("/api/plex/sync")
        assert settled(client)["state"] == "ready"
        held = client.post(
            "/api/plex/import/season-remap/preview", json={"unit_id": uid, "target_season": 3}
        ).json()
        assert not held["can_apply"] and "S03E05" in held["conflicts"][0], held["conflicts"]
        sections[0]["episodes"].pop()
        client.post("/api/plex/sync")
        assert settled(client)["state"] == "ready"

        # 未确认不得执行改名。
        denied = client.post(
            "/api/plex/import/season-remap/apply",
            json={
                "unit_id": uid,
                "target_season": 3,
                "preview_token": preview["preview_token"],
                "confirm": False,
            },
        )
        assert denied.status_code == 422
        assert (s02 / "Fictional Club - S02E01.mkv").is_file()

        # 确认后将 13 集视频与同名字幕改号到 S03，原 S02 的 9 个附加文件保持不动。
        applied = client.post(
            "/api/plex/import/season-remap/apply",
            json={
                "unit_id": uid,
                "target_season": 3,
                "preview_token": preview["preview_token"],
                "confirm": True,
            },
        )
        assert applied.status_code == 200, applied.text
        data = applied.json()
        assert data["kept_others_count"] == 9
        assert data["target_missing"] == []
        assert len(data["source_missing"]) == 12
        for n in range(1, 14):
            assert (show_dir / "S03" / f"Fictional Club - S03E{n:02d}.mkv").is_file()
            sub_after = show_dir / "S03" / f"Fictional Club - S03E{n:02d}.zh.ass"
            assert sub_after.read_text(encoding="utf-8") == subs_content[n]
        for extra_path, raw_bytes in other_files:
            assert extra_path.is_file() and extra_path.read_bytes() == raw_bytes


def test_s00_adoption_and_separate_video_subtitle_pairing_with_undo(tmp_path, monkeypatch):
    """S00 认领 + 视频与字幕分开改名/重新配对，预览双时间轴，冲突保留原件，支持整组撤销且不改字幕正文。"""
    from backend.media import inventory_reorg

    app, client, _ = _app(tmp_path)
    tv = Path(app.state.library.config()["tv_root"])
    s00 = tv / "星穹外传 (2022) {tmdb-900060}" / "S00"
    # 视频 1 实际是后篇（3503s），视频 2 实际是前篇（3024s）；字幕 1（3021s）与字幕 2（3474s）集号正确。
    v1 = _video(s00 / "Star OVA - S00E01.mkv", "ova-part2-video")
    v2 = _video(s00 / "Star OVA - S00E02.mkv", "ova-part1-video")
    s1 = s00 / "Star OVA - S00E01.zh.ass"
    s2 = s00 / "Star OVA - S00E02.zh.ass"
    s1_text = (
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:03:13.00,0:03:16.00,Default,,0,0,0,,前篇标题：逆光之翼\n"
        "Dialogue: 0,0:50:18.00,0:50:21.00,Default,,0,0,0,,前篇尾声\n"
    )
    s2_text = (
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:52.00,0:00:56.00,Default,,0,0,0,,后篇开场对白\n"
        "Dialogue: 0,0:57:50.00,0:57:54.00,Default,,0,0,0,,后篇尾声\n"
    )
    s1.write_text(s1_text, encoding="utf-8")
    s2.write_text(s2_text, encoding="utf-8")
    s1_bytes, s2_bytes = s1.read_bytes(), s2.read_bytes()
    v1_bytes, v2_bytes = v1.read_bytes(), v2.read_bytes()

    sections = [
        {
            "key": "1",
            "type": "show",
            "title": "Anime",
            "locations": [str(tv)],
            "shows": [_show("20", "星穹外传", "900060")],
            "episodes": [_episode("20", 0, 1, v1), _episode("20", 0, 2, v2)],
        }
    ]
    fake_s00_eps = [
        {"key": "S00E01", "season": 0, "episode": 1, "title": "前篇 逆光之翼", "date": "2022-05-01"},
        {"key": "S00E02", "season": 0, "episode": 2, "title": "后篇 星海回响", "date": "2022-11-01"},
        {"key": "S00E03", "season": 0, "episode": 3, "title": "访谈", "date": "2022-12-01"},
    ]
    monkeypatch.setattr(inventory_reorg, "get_episodes", lambda *a, **kw: fake_s00_eps)
    monkeypatch.setattr(
        inventory_reorg,
        "probe",
        lambda p, cfg: {
            "format": {"duration": "3503.0" if Path(p).read_bytes() == v1_bytes else "3024.0"},
            "streams": [],
        },
    )

    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"})
        units = _units(client)
        uid = "1:tmdb:tv:900060:0"
        assert uid in units and units[uid]["season"] == 0 and units[uid]["status"] == "ready"

        # 分别列出视频集号与字幕集号。
        overview = client.get("/api/plex/import/pairing", params={"unit_id": uid}).json()
        assert len(overview["videos"]) == 2 and len(overview["subtitles"]) == 2

        # 预览重新配对：视频对调（v2->E01, v1->E02），字幕保持原集号（s1->E01, s2->E02）。
        payload = {
            "unit_id": uid,
            "mode": "re_pair",
            "video_assignments": {str(v2): "S00E01", str(v1): "S00E02"},
            "subtitle_assignments": {str(s1): "S00E01", str(s2): "S00E02"},
        }
        prev = client.post("/api/plex/import/pairing/preview", json=payload).json()
        assert prev["can_apply"] is True
        assert prev["subtitle_content_untouched"] is True
        by_key = {t["key"]: t for t in prev["timelines"]}
        assert by_key["S00E01"]["video_duration"] == 3024.0
        assert by_key["S00E01"]["subtitle_end_seconds"] == 3021.0
        assert by_key["S00E02"]["video_duration"] == 3503.0
        assert by_key["S00E02"]["subtitle_end_seconds"] == 3474.0

        # 同时验证 rename_only 模式与冲突保护（两个视频指到同一集时保留原件）。
        clash = client.post(
            "/api/plex/import/pairing/preview",
            json={
                "unit_id": uid,
                "mode": "rename_only",
                "video_assignments": {str(v1): "S00E01", str(v2): "S00E01"},
                "subtitle_assignments": {str(s1): "S00E01", str(s2): "S00E02"},
            },
        ).json()
        assert clash["can_apply"] is False and clash["conflicts"]

        # 只给视频换号时同名字幕一起走；硬把字幕留下要另外确认；别的季的集号不能用。
        renamed = {
            "unit_id": uid, "mode": "rename_only",
            "video_assignments": {str(v1): "S00E02", str(v2): "S00E01"},
        }
        follow = client.post("/api/plex/import/pairing/preview", json=renamed).json()
        assert {m["from_key"]: m["to_key"] for m in follow["subtitle_moves"]} == {
            "S00E01": "S00E02", "S00E02": "S00E01",
        }
        assert follow["can_apply"] and not follow["unpaired_subtitles"]
        foreign = client.post(
            "/api/plex/import/pairing/preview",
            json={**renamed, "video_assignments": {str(v1): "S01E26"}},
        ).json()
        assert not foreign["can_apply"] and "S01E26" in foreign["conflicts"][0]
        apart = {
            **renamed, "video_assignments": {str(v1): "S00E03"},
            "subtitle_assignments": {str(s1): "S00E01"},
        }
        left = client.post("/api/plex/import/pairing/preview", json=apart).json()
        assert left["unpaired_subtitles"] == [s1.name]
        refused = client.post(
            "/api/plex/import/pairing/apply",
            json={**apart, "preview_token": left["preview_token"], "confirm": True},
        )
        assert refused.status_code == 409 and s1.name in refused.json()["detail"]
        assert v1.read_bytes() == v1_bytes

        # 确认执行配对：两段视频互换成功，字幕正文一字未改，随后撤销整组变更全部还原。
        applied = client.post(
            "/api/plex/import/pairing/apply",
            json={**payload, "preview_token": prev["preview_token"], "confirm": True},
        )
        assert applied.status_code == 200, applied.text
        batch_id = applied.json()["batch_id"]
        assert v1.read_bytes() == v2_bytes
        assert v2.read_bytes() == v1_bytes
        assert s1.read_bytes() == s1_bytes
        assert s2.read_bytes() == s2_bytes

        undone = client.post("/api/plex/import/pairing/undo", json={"batch_id": batch_id})
        assert undone.status_code == 200, undone.text
        assert v1.read_bytes() == v1_bytes
        assert v2.read_bytes() == v2_bytes
        assert s1.read_bytes() == s1_bytes
        assert s2.read_bytes() == s2_bytes


def _adopted_specials(tmp_path, monkeypatch):
    """已经认领的两集特别篇：两个视频放反了，字幕的集号是对的。S00E03 在片单里，库里没有。"""
    from backend.media import inventory_reorg

    app, client, _ = _app(tmp_path)
    library = app.state.library
    tv = Path(library.config()["tv_root"])
    s00 = tv / "星轨档案 (2023) {tmdb-900001}" / "S00"
    videos = [_video(s00 / f"Orbit - S00E0{n}.mkv", f"special-{n}") for n in (1, 2)]
    subs = [s00 / f"Orbit - S00E0{n}.zh.ass" for n in (1, 2)]
    for n, sub in enumerate(subs, 1):
        sub.write_text(
            "[Script Info]\n\n[Events]\nFormat: Start, End, Style, Text\n"
            f"Dialogue: 0:00:00.10,0:00:00.90,Default,第{n}集标题\n", encoding="utf-8",
        )
    episodes = [
        {"key": f"S00E0{n}", "season": 0, "episode": n, "title": f"特别篇 {n}", "date": "2024-01-01"}
        for n in (1, 2, 3)
    ]
    for module in (inventory_reorg, plex_import):
        monkeypatch.setattr(module, "get_episodes", lambda *a, **kw: episodes)
    sections = [{
        "key": "1", "type": "show", "title": "Anime", "locations": [str(tv)],
        "shows": [_show("1", "星轨档案", "900001")],
        "episodes": [_episode("1", 0, n, video) for n, video in enumerate(videos, 1)],
    }]
    return app, client, videos, subs, sections


def _swap_videos(client, uid, videos, subs):
    body = {
        "unit_id": uid, "mode": "re_pair",
        "video_assignments": {str(videos[0]): "S00E02", str(videos[1]): "S00E01"},
        "subtitle_assignments": {str(subs[0]): "S00E01", str(subs[1]): "S00E02"},
    }
    return body, client.post("/api/plex/import/pairing/preview", json=body).json()


def test_pairing_does_not_claim_a_case_variant_of_another_source(tmp_path, monkeypatch):
    app, client, videos, subs, sections = _adopted_specials(tmp_path, monkeypatch)
    videos[0] = videos[0].rename(videos[0].with_name("ORBIT - S00E01.mkv"))
    sections[0]["episodes"][0] = _episode("1", 0, 1, videos[0])
    foreign = videos[1].with_name("ORBIT - S00E02.mkv")
    foreign.write_bytes(b"private edition")
    before = _tree(foreign.parent)
    with fake_plex(sections) as base:
        _connect(client, base, plex_scan=False)
        body, preview = _swap_videos(client, "1:tmdb:tv:900001:0", videos, subs)
        assert not preview["can_apply"] and any(foreign.name in c for c in preview["conflicts"])
        response = client.post("/api/plex/import/pairing/apply", json={
            **body, "confirm": True, "preview_token": preview["preview_token"],
        })
        assert response.status_code >= 400
    assert _tree(foreign.parent) == before and foreign.read_bytes() == b"private edition"


def test_pairing_preserves_forced_subtitle_tags_and_undo(tmp_path, monkeypatch):
    _, client, videos, subs, sections = _adopted_specials(tmp_path, monkeypatch)
    sub = subs[0].rename(videos[0].with_suffix(".zh.forced.ass"))
    target = videos[1].with_suffix(".zh.forced.ass")
    content = sub.read_bytes()
    with fake_plex(sections) as base:
        _connect(client, base, plex_scan=False)
        body = {"unit_id": "1:tmdb:tv:900001:0", "mode": "re_pair",
                "video_assignments": {}, "subtitle_assignments": {str(sub): "S00E02"}}
        preview = client.post("/api/plex/import/pairing/preview", json=body).json()
        assert preview["can_apply"]
        move = next(m for m in preview["subtitle_moves"] if m["from_path"] == str(sub))
        assert move["to_path"] == str(target)
        result = client.post("/api/plex/import/pairing/apply", json={
            **body, "confirm": True, "preview_token": preview["preview_token"],
        }).json()
        assert target.read_bytes() == content and not sub.exists()
        undone = client.post("/api/plex/import/pairing/undo", json={"batch_id": result["batch_id"]})
        assert undone.status_code == 200
        assert sub.read_bytes() == content and not target.exists()


def _rearrange(library, root, moves):
    return inventory_reorg._execute_two_phase_moves(
        library.folder, root, moves, kind="pairing", unit_id="season", metadata={},
    )


def test_inventory_undo_refuses_an_occupied_original_path(tmp_path):
    app, _, _ = _app(tmp_path)
    library = app.state.library
    root = Path(library.config()["tv_root"])
    one, two = root / "Video1.mkv", root / "Video2.mkv"
    one.write_bytes(b"one")
    two.write_bytes(b"two")
    batch = _rearrange(library, root, [(one, root / "Video3.mkv"), (two, root / "Video4.mkv")])
    one.write_bytes(b"foreign")
    before = _tree(root)
    with pytest.raises(MediaError) as exc:
        inventory_reorg.undo_batch(library, batch["batch_id"])
    assert exc.value.code == "UNDO_CONFLICT"
    # 整组都不动：没被占用的 Video2.mkv 也不能先还原。
    assert _tree(root) == before and one.read_bytes() == b"foreign" and not two.exists()
    one.unlink()
    assert inventory_reorg.undo_batch(library, batch["batch_id"])["restored"] == 2
    assert one.read_bytes() == b"one" and two.read_bytes() == b"two"


def test_inventory_undo_refuses_occupied_case_variant(tmp_path):
    app, _, _ = _app(tmp_path)
    library = app.state.library
    root = Path(library.config()["tv_root"])
    one, two = root / "Video1.mkv", root / "Video2.mkv"
    one.write_bytes(b"one")
    two.write_bytes(b"two")
    dest = root / "VIDEO1.mkv"
    moves = [(one, root / "Video3.mkv"), (two, dest)]
    if dest.exists():
        # 不分大小写的磁盘（macOS 默认）上这两个名字是同一个文件，改名在动手前就要拒绝。
        before = _tree(root)
        with pytest.raises(MediaError) as exc:
            _rearrange(library, root, moves)
        assert exc.value.code == "REORG_CONFLICT"
        assert _tree(root) == before
        assert one.read_bytes() == b"one" and two.read_bytes() == b"two"
        return
    batch = _rearrange(library, root, moves)
    one.write_bytes(b"foreign")
    before = _tree(root)
    with pytest.raises(MediaError) as exc:
        inventory_reorg.undo_batch(library, batch["batch_id"])
    assert exc.value.code == "UNDO_CONFLICT"
    assert _tree(root) == before and one.read_bytes() == b"foreign"


def test_inventory_overlapping_undo_requests_restore_a_swap_once(tmp_path, monkeypatch):
    app, _, _ = _app(tmp_path)
    library = app.state.library
    root = Path(library.config()["tv_root"])
    one, two = root / "One.mkv", root / "Two.mkv"
    one.write_bytes(b"one")
    two.write_bytes(b"two")
    batch = _rearrange(library, root, [(one, two), (two, one)])["batch_id"]
    holding = inventory_reorg._holding

    @contextmanager
    def after_another_request(*args):
        # Both requests have read the original undo record. Another one gets
        # the work lock and completes first.
        monkeypatch.setattr(inventory_reorg, "_holding", holding)
        assert inventory_reorg.undo_batch(library, batch)["restored"] == 2
        with holding(*args):
            yield

    monkeypatch.setattr(inventory_reorg, "_holding", after_another_request)
    with pytest.raises(MediaError) as repeated:
        inventory_reorg.undo_batch(library, batch)
    assert repeated.value.code == "UNDO_ALREADY"
    assert one.read_bytes() == b"one" and two.read_bytes() == b"two"


@pytest.mark.parametrize("cross_disk", [False, True], ids=["same-volume", "cross-volume"])
def test_reorg_never_overwrites_a_late_arrival(tmp_path, monkeypatch, cross_disk):
    app, _, _ = _app(tmp_path)
    library = app.state.library
    root = Path(library.config()["tv_root"])
    old, new = root / "one.mkv", root / "two.mkv"
    old.write_bytes(b"original")
    rename = inventory_reorg.rename_new
    crossed = []

    def race(src, dst, **kw):
        if dst == new:
            if cross_disk and not crossed:
                crossed.append(src)
                raise OSError(errno.EXDEV, "different volume")
            new.write_bytes(b"late arrival")
        return rename(src, dst, **kw)

    monkeypatch.setattr(inventory_reorg, "rename_new", race)
    with pytest.raises(MediaError) as error:
        _rearrange(library, root, [(old, new)])
    assert error.value.code == "REORG_CONFLICT" and bool(crossed) == cross_disk
    assert old.read_bytes() == b"original" and new.read_bytes() == b"late arrival"
    assert not list(root.glob(".hoshi-*mkv"))


def test_reorg_stops_when_no_exclusive_move_is_available(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.media import core

    old = _video(tmp_path / "old.mkv", "original")
    new = tmp_path / "new.mkv"
    before = old.read_bytes()

    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, "hard links unavailable")

    monkeypatch.setattr(core, "_rename_exclusive", lambda *_: errno.ENOSYS)
    monkeypatch.setattr(core, "os", SimpleNamespace(name="posix", link=no_links, strerror=os.strerror))
    with pytest.raises(MediaError) as error:
        inventory_reorg._execute_two_phase_moves(
            tmp_path, tmp_path, [(old, new)], kind="pairing", unit_id="season", metadata={},
        )
    assert error.value.code == "REORG_CONFLICT"
    assert old.read_bytes() == before and not new.exists()
    assert inventory_reorg.recover(tmp_path) == (0, [])


def _interrupted_process(target, *args):
    proc = multiprocessing.get_context("spawn").Process(target=target, args=args)
    proc.start()
    proc.join(timeout=30)
    if proc.is_alive():
        proc.terminate()
        proc.join()
    assert proc.exitcode == 57


def _interrupt_undo(folder, batch):
    from types import SimpleNamespace

    move = inventory_reorg._move_file_safe

    def interrupt(*args):
        move(*args)
        os._exit(57)

    inventory_reorg._move_file_safe = interrupt
    inventory_reorg.undo_batch(SimpleNamespace(folder=folder), batch)


@pytest.mark.slow
@pytest.mark.parametrize("occupied", [False, True], ids=["retry", "occupied"])
def test_restart_recovers_interrupted_inventory_undo(tmp_path, occupied):
    app, _, _ = _app(tmp_path)
    lib = app.state.library
    root = Path(lib.config()["tv_root"])
    one, two = root / "One.mkv", root / "Two.mkv"
    one.write_bytes(b"first")
    two.write_bytes(b"second")
    batch = _rearrange(lib, root, [(one, two), (two, one)])["batch_id"]
    before = _tree(root)
    lib.close()
    _interrupted_process(_interrupt_undo, lib.folder, batch)
    if occupied:
        assert not two.exists()
        two.write_bytes(b"foreign")
    reopened, _, _ = _app(tmp_path)
    if occupied:
        assert two.read_bytes() == b"foreign"
        assert any(p.read_bytes() == b"first" for p in root.glob(".hoshi-*.mkv"))
        reopened.state.library.close()
        two.unlink()
        reopened, _, _ = _app(tmp_path)
    assert _tree(root) == before
    restored = inventory_reorg.undo_batch(reopened.state.library, batch)
    assert restored["restored"] == 2 and one.read_bytes() == b"first"
    reopened.state.library.close()


def _interrupted_cross_volume_move(folder, old, new, step):
    rename = inventory_reorg.rename_new

    def cross(src, dst, **kw):
        if dst == new and src.parent == old.parent:
            raise OSError(errno.EXDEV, "different volume")
        rename(src, dst, **kw)
        if dst == new and step in ("placed", "changed"):
            os._exit(57)

    def copying(src, dst, **kw):
        dst.write(src.read(3))
        dst.flush()
        os._exit(57)

    def stop(*args, **kw):
        os._exit(57)

    inventory_reorg.rename_new = cross
    if step == "copying":
        inventory_reorg.shutil.copyfileobj = copying
    inventory_reorg._complete = stop
    inventory_reorg._execute_two_phase_moves(
        folder, old.parent, [(old, new)], kind="other_extract", unit_id="movie",
        metadata={}, allowed_roots=[old.parent, new.parent],
    )


@pytest.mark.slow
@pytest.mark.parametrize("step", ["copying", "placed", "changed", "committed", "source-edited"])
def test_cross_volume_pairing_recovery_preserves_unknown_files(tmp_path, step):
    app, _, _ = _app(tmp_path)
    lib = app.state.library
    old = Path(lib.config()["tv_root"]) / "Video.mkv"
    new = Path(lib.config()["movie_root"]) / "Film.mkv"
    old.write_bytes(b"original" * (8192 if step == "source-edited" else 1))
    lib.close()
    _interrupted_process(_interrupted_cross_volume_move, lib.folder, old, new, step)
    if step == "changed":
        st = new.stat()
        new.write_bytes(b"personal")
        os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    if step == "source-edited":
        [source] = old.parent.glob(".hoshi-*.mkv")
        st = source.stat()
        with source.open("r+b") as f:
            f.seek(8192)
            f.write(b"edit")
        os.utime(source, ns=(st.st_atime_ns, st.st_mtime_ns))
        reopened, _, _ = _app(tmp_path)
        assert source.read_bytes()[8192:8196] == b"edit" and new.read_bytes() == b"original" * 8192
        reopened.state.library.close()
        return
    reopened, _, _ = _app(tmp_path)
    lib = reopened.state.library
    assert not list(old.parent.glob(".hoshi-*.mkv")) and not list(new.parent.glob(".hoshi-*.mkv"))
    if step == "committed":
        assert new.read_bytes() == b"original" and not old.exists()
        with operations_db(lib.folder) as db:
            batch = db.execute("SELECT id FROM requests WHERE collection='_inventory_reorg'").fetchone()
        assert inventory_reorg.undo_batch(lib, batch["id"])["restored"] == 1
    assert old.read_bytes() == b"original"
    if step == "changed":
        assert new.read_bytes() == b"personal"
    else:
        assert not new.exists()
    lib.close()


@pytest.mark.parametrize("changed", [False, True], ids=["intact", "changed"])
def test_committed_inventory_recovery_checks_targets_before_following_decisions(
    tmp_path, monkeypatch, changed,
):
    app, client, videos, subs, sections = _adopted_specials(tmp_path, monkeypatch)
    library, uid = app.state.library, "1:tmdb:tv:900001:0"
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"}, plex_scan=False)
        assert _adopt(client, [uid])["imported"] == 1
        _drain(library)
        [cid] = [c["id"] for c in client.get("/api/collections").json()["items"]]
        library.decide(cid, "waive", {"key": "S00E01"})
        _drain(library)
        decided = library.collection(cid)["decisions"]
        body, preview = _swap_videos(client, uid, videos, subs)
        assert preview["can_apply"]

        def stop(*args, **kwargs):
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(inventory_reorg, "_complete", stop)
            with pytest.raises(InterruptedError):
                inventory_reorg.apply_pairing(app.state.plex_importer, {
                    **body, "preview_token": preview["preview_token"], "confirm": True,
                })
    if changed:
        st = videos[0].stat()
        videos[0].write_bytes(b"x" * st.st_size)
        os.utime(videos[0], ns=(st.st_atime_ns, st.st_mtime_ns))
    library.recover_startup()
    library.recover_startup()
    if changed:
        assert library.collection(cid)["decisions"] == decided
        with pytest.raises(MediaError):
            inventory_reorg.check_pending(library.folder, cid)
    else:
        assert library.collection(cid)["decisions"] != decided
        inventory_reorg.check_pending(library.folder, cid)
        rows = library.store.all("SELECT * FROM audit WHERE action='inventory_paired'")
        assert len(rows) == 1


def test_adopted_specials_are_paired_again_together_with_their_records_and_can_be_undone(
    tmp_path, monkeypatch
):
    app, client, videos, subs, sections = _adopted_specials(tmp_path, monkeypatch)
    library, uid = app.state.library, "1:tmdb:tv:900001:0"
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"}, plex_scan=False)
        assert _adopt(client, [uid])["imported"] == 1
        _drain(library)
        [cid] = [c["id"] for c in client.get("/api/collections").json()["items"]]
        rows = {r["key"]: r for r in library.collection(cid)["report"]["rows"]}
        # 选过第 1 集的字幕；第 1 集那个视频（内容其实是第 2 集）标过不再补字幕。
        chosen = rows["S00E01"]["candidates"][0]["id"]
        library.decide(cid, "subtitle", {"key": "S00E01", "candidate_id": chosen, "language": "zh-Hant"})
        library.decide(cid, "waive", {"key": "S00E01"})
        _drain(library)
        contents = {p: p.read_bytes() for p in (*videos, *subs)}
        versions = ledger.active_versions(library.folder, cid)
        decided = library.collection(cid)["decisions"]
        assert _units(client)[uid]["status"] == "exists"

        # 只核对这一季，不为它重扫整个清单；预览不改任何东西。
        monkeypatch.setattr(app.state.plex_importer, "scan", lambda *a, **kw: pytest.fail("重扫了整个清单"))
        body, preview = _swap_videos(client, uid, videos, subs)
        assert preview["can_apply"] and preview["collection_id"] == cid and not preview["conflicts"]
        assert {p: p.read_bytes() for p in contents} == contents
        applied = client.post(
            "/api/plex/import/pairing/apply",
            json={**body, "preview_token": preview["preview_token"], "confirm": True},
        )
        assert applied.status_code == 200, applied.text
        assert videos[0].read_bytes() == contents[videos[1]] and videos[1].read_bytes() == contents[videos[0]]
        assert [s.read_bytes() for s in subs] == [contents[s] for s in subs]

        def by_content(found):
            return {contents_of[v["id"]]: (k, v["dest"], v["tier"]) for k, v in found.items()}

        contents_of = {v["id"]: k for k, v in versions.items()}
        swapped = ledger.active_versions(library.folder, cid)
        # 版本跟着视频走，编号不变；登记的路径就是现在的路径，清单里认得出是片库自己的文件。
        assert by_content(swapped) == {
            "S00E01": ("S00E02", str(videos[1]), "bdrip"), "S00E02": ("S00E01", str(videos[0]), "bdrip"),
        }
        with operations_db(library.folder) as db:
            published = {r["target"]: r["dest"] for r in db.execute("SELECT * FROM published")}
            assert published == {"S00E01": str(videos[0]), "S00E02": str(videos[1])}
            assert all(replace.owns_file(db, p) for p in videos)
        decisions = library.collection(cid)["decisions"]
        # 不再补字幕跟着视频到第 2 集；字幕没换集号，选择留在第 1 集，换成现在那个视频的版本。
        assert list(decisions["waivers_v2"].items())[-1] == ("S00E02", [versions["S00E01"]["id"]])
        assert decisions["subtitles_v2"]["S00E01"] == {versions["S00E02"]["id"]: chosen}
        assert decisions["subtitle_languages"] == {chosen: "zh-Hant"}
        _drain(library)
        after = {r["key"]: r for r in library.collection(cid)["report"]["rows"]}
        assert [after[k]["published"] for k in ("S00E01", "S00E02")] == [True, True]
        assert after["S00E01"]["subtitle"]["id"] == chosen and after["S00E02"]["waived"]
        assert not after["S00E01"]["waived"]
        assert videos[0].read_bytes() == contents[videos[1]]

        undone = client.post(
            "/api/plex/import/pairing/undo", json={"batch_id": applied.json()["batch_id"]}
        )
        assert undone.status_code == 200, undone.text
        assert {p: p.read_bytes() for p in contents} == contents
        assert by_content(ledger.active_versions(library.folder, cid)) == by_content(versions)
        restored = library.collection(cid)["decisions"]
        assert restored["subtitles_v2"]["S00E01"] == decided["subtitles_v2"]["S00E01"]
        assert restored["waivers_v2"]["S00E01"] == decided["waivers_v2"]["S00E01"]
        assert not restored["waivers_v2"].get("S00E02")


def test_pairing_adopted_files_stops_before_or_rolls_back_when_records_cannot_follow(
    tmp_path, monkeypatch
):
    from backend.media import pairing_ledger

    app, client, videos, subs, sections = _adopted_specials(tmp_path, monkeypatch)
    library, uid = app.state.library, "1:tmdb:tv:900001:0"
    with fake_plex(sections) as base:
        _connect(client, base, plex_section_tiers={"1": "bd"}, plex_scan=False)
        _adopt(client, [uid])
        _drain(library)
        [cid] = [c["id"] for c in client.get("/api/collections").json()["items"]]

        def state():
            with operations_db(library.folder) as db:
                ledgers = [
                    [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                    for table in ("published", "writes", "episode_versions")
                ]
            return ledgers, library.collection(cid)["decisions"], {
                p: p.read_bytes() for p in (*videos, *subs)
            }

        before = state()
        body, preview = _swap_videos(client, uid, videos, subs)
        token = {"preview_token": preview["preview_token"], "confirm": True}

        # 台账写到一半失败：文件和记录一起回到原样。
        def broken(*_args):
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(pairing_ledger, "_follow", broken)
            with pytest.raises(OSError):
                client.post("/api/plex/import/pairing/apply", json={**body, **token})
        assert state() == before
        assert not [p for p in videos[0].parent.iterdir() if p.name.startswith(".hoshi-")]

        # 登记以后被改动过的文件核实不了，不改名。
        videos[0].write_bytes(videos[0].read_bytes() + b"\x00")
        changed = state()
        body, preview = _swap_videos(client, uid, videos, subs)
        assert not preview["can_apply"] and "改动过" in "".join(preview["conflicts"])
        refused = client.post(
            "/api/plex/import/pairing/apply",
            json={**body, "preview_token": preview["preview_token"], "confirm": True},
        )
        assert refused.status_code == 409 and state() == changed


def _swap_with_third(folder):
    """两集互换，外加第三个文件改名：互换时一个文件的目标正是另一个的原路径。"""
    names = ("Show - S01E01.mkv", "Show - S01E02.mkv", "Show - S01E03.mkv", "Show - S01E04.mkv")
    first, second, third, fourth = (folder / name for name in names)
    return [first, second, third], [(first, second), (second, first), (third, fourth)]


def interrupted_rename(folder, stage):
    """只在子进程里运行：改名挪到指定的一步就直接退出，不做任何收尾。"""
    from backend.media import inventory_reorg

    _, moves = _swap_with_third(Path(folder) / "TV")
    count = {"staged": 0, "placed": 0}
    staged, placed = inventory_reorg.rename_new, inventory_reorg._move_file_safe

    def stage_one(src, dst, **kwargs):
        staged(src, dst, **kwargs)
        count["staged"] += 1
        if stage == ("staged", count["staged"]):
            os._exit(57)

    def place_one(src, dst, *args):
        placed(src, dst, *args)
        count["placed"] += 1
        if stage == ("placed", count["placed"]):
            os._exit(57)

    inventory_reorg.rename_new, inventory_reorg._move_file_safe = stage_one, place_one
    inventory_reorg._execute_two_phase_moves(
        folder, Path(folder) / "TV", moves, kind="pairing", unit_id="u", metadata={}
    )


@pytest.mark.slow
@pytest.mark.parametrize(
    "stage", [("staged", 1), ("staged", 3), ("placed", 1), ("placed", 3)],
    ids=["one-set-aside", "all-set-aside", "one-in-place", "all-in-place-unrecorded"],
)
def test_a_rename_cut_short_by_a_dying_process_is_put_back_at_the_next_start(tmp_path, stage):
    from backend.media import inventory_reorg

    files, moves = _swap_with_third(tmp_path / "TV")
    for number, path in enumerate(files, 1):
        _video(path, f"episode-{number}")
    before = {path: path.read_bytes() for path in files}
    original = _tree(tmp_path / "TV")
    _interrupted_process(interrupted_rename, tmp_path, stage)
    # 进程死在半路：文件散在暂存名和新位置上，没有撤销记录，只有「进行中」这一条。
    assert {p: p.read_bytes() for p in files if p.exists()} != before
    with operations_db(tmp_path) as db:
        assert [r["state"] for r in db.execute("SELECT state FROM requests")] == ["moving"]

    assert inventory_reorg.recover(tmp_path) == (1, [])
    assert _tree(tmp_path / "TV") == original
    assert {p: p.read_bytes() for p in sorted((tmp_path / "TV").iterdir())} == before
    with operations_db(tmp_path) as db:
        assert not db.execute("SELECT 1 FROM requests").fetchall()
    assert inventory_reorg.recover(tmp_path) == (0, [])  # 再启动一次没有可做的。

    # 放回原处以后，同样的改名可以照常再做一遍并撤销。
    result = inventory_reorg._execute_two_phase_moves(
        tmp_path, tmp_path / "TV", moves, kind="pairing", unit_id="u", metadata={}
    )
    assert result["moved"] == 3
    assert {new: new.read_bytes() for _, new in moves} == {
        new: before[old] for old, new in moves
    }


def test_a_rename_that_cannot_be_put_back_keeps_every_file_and_blocks_the_next_one(tmp_path):
    from backend.media import inventory_reorg
    from backend.media.core import MediaError

    files, moves = _swap_with_third(tmp_path / "TV")
    for number, path in enumerate(files, 1):
        _video(path, f"episode-{number}")
    before = {path: path.read_bytes() for path in files}
    label = "reorg-" + "0" * 12
    planned = inventory_reorg._planned(moves, label)
    with operations_db(tmp_path) as db:
        db.execute(
            "INSERT INTO requests VALUES(?,?,'moving',?,0)",
            (inventory_reorg._MOVING, label, json.dumps({"moves": planned})),
        )
    for entry in planned:
        os.rename(entry["from_path"], entry["temp_path"])
    # 中断以后，别的程序在第一集的原路径上放了自己的文件。
    files[0].write_bytes(b"someone else's file")

    restored, left = inventory_reorg.recover(tmp_path)
    assert restored == 0 and len(left) == 1 and files[0].name in left[0]
    assert files[0].read_bytes() == b"someone else's file"
    assert Path(planned[0]["temp_path"]).read_bytes() == before[files[0]]
    assert {p: p.read_bytes() for p in files[1:]} == {p: before[p] for p in files[1:]}
    # 旧日志没有片单编号，由已登记路径识别需要暂缓的片单。
    with operations_db(tmp_path) as db:
        db.execute("INSERT INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
                   ("affected", "S01E01", str(files[0]), str(files[0])))
    with pytest.raises(MediaError) as blocked:
        inventory_reorg.check_pending(tmp_path, "affected")
    assert blocked.value.code == "REORG_CONFLICT"
    inventory_reorg.check_pending(tmp_path, "unrelated")
    with pytest.raises(MediaError) as refused:
        inventory_reorg._execute_two_phase_moves(
            tmp_path, tmp_path / "TV", [(files[2], files[2].with_name("Show - S01E09.mkv"))],
            kind="pairing", unit_id="u", metadata={},
        )
    assert refused.value.code == "REORG_PENDING" and files[2].exists()

    # 用户挪走那个文件以后，下次启动就能放回去。
    files[0].unlink()
    assert inventory_reorg.recover(tmp_path) == (1, [])
    assert {p: p.read_bytes() for p in sorted((tmp_path / "TV").iterdir())} == before


def test_adoption_overview_paginates_caches_searches_when_plex_slow_and_rejects_stale_snapshot(
    tmp_path, monkeypatch
):
    """H47：2600 项认领清单按作品分页、优先返回带更新时间快照、记录四阶段耗时、Plex 慢时可单项检索且旧快照不得授权覆盖。"""
    import json
    import time as time_mod
    from contextlib import closing

    from backend import plex as plex_mod

    app, client, _ = _app(tmp_path)
    tv = Path(app.state.library.config()["tv_root"])
    client.put("/api/settings", json={"plex_url": "http://127.0.0.1:1", "plex_token": "tok"})
    cfg = app.state.library.config()
    server = plex_mod._server_id(cfg)
    cfg_hash = plex_mod.sync._config_hash(cfg)
    # 保存设置会马上去连这个连不上的地址；等它失败完，免得结果写在下面放好的清单后面。
    deadline = time_mod.time() + 20
    while plex_mod.sync._running and time_mod.time() < deadline:
        time_mod.sleep(0.02)

    # 放入 2,600 个条目（仅前几条在磁盘建文件用于提交测试，其余作为大规模分页样本）。
    real_file = _video(tv / "星图样本-0001 (2025)" / "S01" / "Sample - S01E01.mkv", "sample-1")
    works = []
    for idx in range(1, 2601):
        fp = str(real_file) if idx == 1 else str(tv / f"星图样本-{idx:04d} (2025)" / "S01" / f"S{idx:04d}E01.mkv")
        works.append(
            {
                "kind": "tv",
                "section_key": "1",
                "section_title": "Anime",
                "section_locations": [str(tv)],
                "ids": [f"tmdb:{800000 + idx}"],
                "titles": [f"星图样本-{idx:04d}"],
                "year": "2025",
                "seasons": {"1": [1]},
                "episode_ids": {},
                "rating_key": str(idx),
                "season_tiers": {"1": {"1": "bd"}},
                "season_reasons": {"1": {"bd": "filename_bd"}},
                "season_ep_parts": {"1": {"1": [[fp, "bd", "filename_bd"]]}},
            }
        )
    now = time_mod.time()
    with closing(plex_mod._db(app.state.library.folder)) as conn, conn:
        conn.execute(
            """INSERT OR REPLACE INTO library(
                   server,updated,attempted,error,counts,works,sections,schema_version,config_hash
               ) VALUES(?,?,?,'',?,?,?,?,?)""",
            (
                server,
                now,
                now,
                json.dumps({"sections": 1, "works": len(works), "episodes": len(works)}),
                json.dumps(works, ensure_ascii=False),
                json.dumps([{"key": "1", "type": "show", "title": "Anime", "locations": [str(tv)]}]),
                plex_mod.sync.PLEX_SCHEMA_VERSION,
                cfg_hash,
            ),
        )

    # 首次就要全部条目：先给已知的，路径在后台核对，请求里一个文件都不查；核对完再读就是完整结果。
    assess, checked_here = plex_import._assess, []

    def assessed(*args):
        checked_here.append(threading.current_thread().name)
        return assess(*args)

    monkeypatch.setattr(plex_import, "_assess", assessed)
    everything = {"page_size": 0}
    known = client.get("/api/plex/import", params=everything).json()
    assert len(known["units"]) == 2600 and {u["status"] for u in known["units"]} == {"checking"}
    deadline = time_mod.time() + 20
    while app.state.plex_importer._refresh_progress()["state"] == "running" and time_mod.time() < deadline:
        time_mod.sleep(0.05)
    full = client.get("/api/plex/import", params=everything).json()
    assert full["from_cache"] is True
    assert [u["status"] for u in full["units"]].count("ready") == 1
    assert "checking" not in {u["status"] for u in full["units"]}
    assert set(checked_here) == {"plex-import-refresh"}

    # 核对时 Plex 连不上：说明没刷新成，原来的清单照旧，不换成空的。
    def plex_error(message):
        with closing(plex_mod._db(app.state.library.folder)) as conn, conn:
            conn.execute("UPDATE library SET error=?,attempted=? WHERE server=?", (message, time_mod.time(), server))

    plex_error("无法连接 Plex")
    assert client.post("/api/plex/import/refresh").status_code == 202
    app.state.plex_importer._refresh_thread.join(20)
    kept = client.get("/api/plex/import", params=everything).json()
    assert kept["refresh"]["state"] == "error" and kept["snapshot_id"] == full["snapshot_id"]
    assert len(kept["units"]) == 2600
    plex_error("")
    app.state.plex_importer.invalidate_snapshot()

    # 首次打开按作品分页快速返回，带 snapshot_id、更新时间与四阶段耗时。
    first = client.get("/api/plex/import", params={"page": 1, "page_size": 25}).json()
    assert first["pagination"]["total_works"] == 2600
    assert first["pagination"]["has_more"] is True
    assert len(first["units"]) == 25
    assert first["snapshot_id"] and first["snapshot_updated"] > 0
    for field in ("queue_ms", "plex_ms", "path_check_ms", "assemble_ms"):
        assert field in first["timings"]

    # 等待后台全量快照完成后，再次打开优先命中缓存快照。
    deadline = time_mod.time() + 10
    while app.state.plex_importer._refresh_progress()["state"] == "running" and time_mod.time() < deadline:
        time_mod.sleep(0.05)
    second = client.get("/api/plex/import", params={"page": 1, "page_size": 25}).json()
    assert second["from_cache"] is True
    assert second["snapshot_updated"] > 0
    snap_id = second["snapshot_id"]

    # 模拟 Plex 较慢/同步中：单项检索仍走本地快照可用。
    orig_snapshot = plex_mod.snapshot

    def slow_plex(root, config, **kwargs):
        if kwargs.get("cached_only"):
            return orig_snapshot(root, config, **kwargs)
        return {"state": "syncing", "syncing": True, "message": "Plex 响应缓慢"}, []

    monkeypatch.setattr(plex_mod, "snapshot", slow_plex)
    searched = client.get("/api/plex/import", params={"q": "星图样本-0042"}).json()
    assert len(searched["units"]) == 1
    assert searched["units"][0]["title"] == "星图样本-0042"
    monkeypatch.setattr(plex_mod, "snapshot", orig_snapshot)

    # 旧快照不得授权覆盖：过期 snapshot_id 与文件变更均返回 409。
    stale = client.post(
        "/api/plex/import",
        json={"ids": ["1:tmdb:tv:800001:1"], "snapshot_id": "snap-expired-old"},
    )
    assert stale.status_code == 409

    # 文件从磁盘移走后，拿着先前的 snapshot_id 提交也必须被拦截。
    real_file.unlink()
    changed = client.post(
        "/api/plex/import",
        json={"ids": ["1:tmdb:tv:800001:1"], "snapshot_id": snap_id},
    )
    assert changed.status_code == 409


def _seed_plex(app, works, sections, monkeypatch):
    import json
    import time as time_mod
    from contextlib import closing

    from fastapi.testclient import TestClient

    from backend import plex as plex_mod

    monkeypatch.setattr(plex_mod.sync, "_start_locked", lambda *a, **kw: False)
    TestClient(app).put("/api/settings", json={"plex_url": "http://127.0.0.1:1", "plex_token": "tok"})
    cfg = app.state.library.config()
    server = plex_mod._server_id(cfg)
    cfg_hash = plex_mod.sync._config_hash(cfg)
    now = time_mod.time()
    with closing(plex_mod._db(app.state.library.folder)) as conn, conn:
        conn.execute(
            """INSERT OR REPLACE INTO library(
                   server,updated,attempted,error,counts,works,sections,schema_version,config_hash
               ) VALUES(?,?,?,'',?,?,?,?,?)""",
            (
                server,
                now,
                now,
                json.dumps({"sections": len(sections), "works": len(works), "episodes": len(works)}),
                json.dumps(works, ensure_ascii=False),
                json.dumps(sections, ensure_ascii=False),
                plex_mod.sync.PLEX_SCHEMA_VERSION,
                cfg_hash,
            ),
        )


def test_tv_other_standalone_movies_extract_with_same_day_ids_and_undo(tmp_path, monkeypatch):
    """TV S01/Other 中的 3 部前传与同名字幕按不同 TMDB ID 预览、移入电影库，原目录其余文件不变并支持撤销。"""
    from backend.media import other_extract

    app, client, _ = _app(tmp_path)
    cfg = app.state.library.config()
    tv, movies = Path(cfg["tv_root"]), Path(cfg["movie_root"])
    season_dir = tv / "灰色幻影 (2025)" / "S01"
    other_dir = season_dir / "Other"
    other_dir.mkdir(parents=True)
    # 13 集 TV 正篇 + 3 部独立前传电影 + 3 份同名中文字幕 + 2 个其余附加文件。
    ep_files = [
        _video(season_dir / f"Phantom - S01E{n:02d}.mkv", f"ep-{n}") for n in range(1, 14)
    ]
    prequels = [
        ("SORD.mkv", "1437756", "灰色：幻影扳机 01 SORD", "2019-03-15"),
        ("SOUL SPEED.mkv", "601980", "灰色：幻影扳机 02 SOUL SPEED", "2019-03-15"),
        ("Stargazer.mkv", "779019", "灰色：幻影扳机 观星者", "2020-11-27"),
    ]
    src_paths = {}
    for fname, tid, _, _ in prequels:
        v = _video(other_dir / fname, f"movie-{tid}")
        (other_dir / (v.stem + ".zh.ass")).write_text(
            "[Events]\nDialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,前传对白\n", encoding="utf-8"
        )
        src_paths[tid] = v
    keep_extra = _video(other_dir / "NCOP01.mkv", "ncop")
    keep_note = other_dir / "readme.txt"
    keep_note.write_text("keep", encoding="utf-8")

    work_meta = {
        tid: {"provider": "tmdb", "kind": "movie", "source_id": tid, "title": title, "year": int(date[:4]), "date": date}
        for _, tid, title, date in prequels
    }
    monkeypatch.setattr(other_extract, "get_work", lambda c, p, k, sid: work_meta[str(sid)])
    monkeypatch.setattr(other_extract, "_probe_details", lambda path, c: (3600.0, [{"codec": "flac", "channels": 2, "language": "jpn", "title": ""}]))

    plex_works = [
        {
            "kind": "tv",
            "section_key": "1",
            "section_title": "Anime",
            "section_locations": [str(tv)],
            "ids": ["tmdb:250001"],
            "titles": ["灰色幻影"],
            "year": "2025",
            "seasons": {"1": list(range(1, 14))},
            "episode_ids": {},
            "rating_key": "801",
            "season_tiers": {"1": {str(n): "bd" for n in range(1, 14)}},
            "season_reasons": {"1": {"bd": "filename_bd"}},
            "season_ep_parts": {"1": {str(n): [[str(ep_files[n - 1]), "bd", "filename_bd"]] for n in range(1, 14)}},
        }
    ]
    _seed_plex(app, plex_works, [{"key": "1", "type": "show", "title": "Anime", "locations": [str(tv)]}], monkeypatch)

    uid = "1:tmdb:tv:250001:1"
    # 读得慢时先返回进度而不是一直占着连接；取消以后再打开重新扫描。片头片尾按名字就能排除，不去读。
    scans, address = app.state.plex_importer.other_scans, "/api/plex/import/other-videos"
    release, seen = threading.Event(), []

    def slow(path, _):
        seen.append(path.name)
        release.wait(10)
        return 3600.0, [{"codec": "flac", "channels": 2, "language": "jpn", "title": ""}]

    monkeypatch.setattr(other_extract, "_probe_details", slow)
    waiting = scans.read(uid, 0.2)
    assert waiting["state"] == "running" and scans.read(uid, 0)["elapsed"] >= waiting["elapsed"]
    assert scans.read(uid, 0)["total"] == 4 and scans.read(uid, 0)["stage"] == "videos"
    [held] = scans._scans.values()
    assert client.delete(address, params={"unit_id": uid}).json() == {"cancelled": True}
    release.set()
    assert held.finished.wait(5) and held.result is None and held.error.code == "SCAN_CANCELLED"
    seen.clear()
    inspected = client.get(address, params={"unit_id": uid}).json()
    assert len(inspected["candidates"]) == 3
    assert any(ex["name"] == "NCOP01.mkv" for ex in inspected["excluded"])
    assert sorted(seen) == ["SORD.mkv", "SOUL SPEED.mkv", "Stargazer.mkv"]

    items = [
        {
            "source_path": str(src_paths[tid]),
            "target_kind": "movie",
            "provider": "tmdb",
            "source_id": tid,
            "target_key": "movie",
        }
        for _, tid, _, _ in prequels
    ]
    preview = client.post("/api/plex/import/other-videos/preview", json={"unit_id": uid, "items": items}).json()
    assert preview["can_apply"] is True and preview["can_restore"] is True
    assert len(preview["items"]) == 3 and len(preview["moves"]) == 6
    assert {i["source_id"] for i in preview["items"]} == {"1437756", "601980", "779019"}

    applied = client.post(
        "/api/plex/import/other-videos/apply",
        json={"unit_id": uid, "items": items, "preview_token": preview["preview_token"], "confirm": True},
    ).json()
    assert applied["moved_videos"] == 3 and applied["moved_subtitles"] == 3
    # 原目录 13 集和其余附件保持不变，再次扫描不再建议转移，且不创建空片单。
    assert all(p.exists() for p in ep_files) and keep_extra.exists() and keep_note.exists()
    assert len(list(movies.rglob("*.mkv"))) == 3 and len(list(movies.rglob("*.ass"))) == 3
    assert client.get("/api/plex/import/other-videos", params={"unit_id": uid}).json()["candidates"] == []
    assert not client.get("/api/collections").json()["items"]

    # 支持整组撤销还原。
    undone = client.post("/api/plex/import/pairing/undo", json={"batch_id": applied["batch_id"]}).json()
    assert undone["restored"] == 6 and all(p.exists() for p in src_paths.values())


def test_movie_other_extracts_episodes_normalizes_subtitles_and_protects_endings_and_chapters(
    tmp_path, monkeypatch
):
    """电影 Other 目录的独立剧集按集号移入 S01、规范 .chs/.cht 后缀为 .zh/.chi，并保护多语言片尾与章节关联片段。"""
    import hashlib

    from backend.media import matroska, other_extract

    app, client, _ = _app(tmp_path)
    cfg = app.state.library.config()
    tv, movies = Path(cfg["tv_root"]), Path(cfg["movie_root"])
    movie_dir = movies / "Hello World (2019)"
    other_dir = movie_dir / "Other"
    other_dir.mkdir(parents=True)
    main_movie = _video(movie_dir / "Hello World (2019).mkv", "main-movie")

    # 3 集外传 + 2 份 .chs/.cht 字幕（用于验证规范化为 .zh/.chi 且摘要不变）+ 2 个多语言片尾 + 1 个章节关联片段。
    eps = [
        ("Another World 2027.mkv", "S01E01", "Record 2027"),
        ("Another World 2032.mkv", "S01E02", "Record 2032"),
        ("Another World 2036.mkv", "S01E03", "Record 2036"),
    ]
    ep_paths = []
    sub_hashes = {}
    for fname, key, _ in eps:
        v = _video(other_dir / fname, f"sp-{key}")
        ep_paths.append((v, key))
    chs_text = "[Events]\nDialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,简体字幕正文\n"
    cht_text = "[Events]\nDialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,繁體字幕正文\n"
    chs_path = other_dir / "Another World 2027.chs.ass"
    cht_path = other_dir / "Another World 2027.cht.ass"
    chs_path.write_text(chs_text, encoding="utf-8")
    cht_path.write_text(cht_text, encoding="utf-8")
    sub_hashes["zh"] = hashlib.sha256(chs_path.read_bytes()).hexdigest()
    sub_hashes["chi"] = hashlib.sha256(cht_path.read_bytes()).hexdigest()

    jp_ed = _video(other_dir / "Japanese Ending ED.mkv", "jp-ed")
    en_ed = _video(other_dir / "English Ending ED.mkv", "en-ed")
    chapter_clip = _video(other_dir / "Linked_Chapter_Scene.mkv", "chap-clip")

    linked_uid = "aabbccddeeff00112233445566778899"
    monkeypatch.setattr(matroska, "external_segments", lambda p, s: (linked_uid,) if Path(p) == main_movie else ())
    monkeypatch.setattr(matroska, "segment_uid", lambda p, s: linked_uid if Path(p) == chapter_clip else None)
    monkeypatch.setattr(other_extract, "_probe_details", lambda path, c: (600.0, [{"codec": "aac", "channels": 2, "language": "jpn", "title": ""}]))
    monkeypatch.setattr(
        other_extract,
        "get_work",
        lambda c, p, k, sid: {"provider": "tmdb", "kind": "tv", "source_id": "92710", "title": "Another World", "year": 2019},
    )
    monkeypatch.setattr(
        other_extract,
        "get_episodes",
        lambda c, p, k, sid, o: [
            {"key": key, "season": 1, "episode": idx, "title": title, "date": f"2019-09-{12 + idx:02d}"}
            for idx, (_, key, title) in enumerate(eps, 1)
        ],
    )

    plex_works = [
        {
            "kind": "movie",
            "section_key": "2",
            "section_title": "Movies",
            "section_locations": [str(movies)],
            "ids": ["tmdb:592867"],
            "titles": ["Hello World"],
            "year": "2019",
            "movie_parts": [[str(main_movie), "bd", "filename_bd"]],
            "rating_key": "901",
            "tier": "bd",
            "reason": "filename_bd",
        }
    ]
    _seed_plex(app, plex_works, [{"key": "2", "type": "movie", "title": "Movies", "locations": [str(movies)]}], monkeypatch)

    uid = "2:tmdb:movie:592867:movie"
    inspected = client.get("/api/plex/import/other-videos", params={"unit_id": uid}).json()
    assert len(inspected["candidates"]) == 3
    excluded_map = {e["name"]: e["category"] for e in inspected["excluded"]}
    assert excluded_map["Japanese Ending ED.mkv"] == "ending"
    assert excluded_map["English Ending ED.mkv"] == "ending"
    assert excluded_map["Linked_Chapter_Scene.mkv"] == "chapter_linked"
    # .chs / .cht 字幕带有 Plex 未知语言提示。
    first_cand = next(c for c in inspected["candidates"] if c["name"] == "Another World 2027.mkv")
    assert all(s["plex_language_warning"] for s in first_cand["subtitles"])

    # 章节关联片段即使传 allow_excluded=True 也绝不允许移出。
    refused = client.post(
        "/api/plex/import/other-videos/preview",
        json={
            "unit_id": uid,
            "allow_excluded": True,
            "items": [
                {"source_path": str(chapter_clip), "target_kind": "tv", "provider": "tmdb", "source_id": "92710", "target_key": "S01E01"}
            ],
        },
    )
    assert refused.status_code == 422

    # 正常移出 3 集外传到 TV S01，并把 .chs/.cht 规范为 .zh/.chi。
    req_items = [
        {
            "source_path": str(vp),
            "target_kind": "tv",
            "provider": "tmdb",
            "source_id": "92710",
            "target_key": key,
            "normalize_subtitle_lang": True,
        }
        for vp, key in ep_paths
    ]
    prev = client.post("/api/plex/import/other-videos/preview", json={"unit_id": uid, "items": req_items}).json()
    assert prev["can_apply"] is True
    done = client.post(
        "/api/plex/import/other-videos/apply",
        json={"unit_id": uid, "items": req_items, "preview_token": prev["preview_token"], "confirm": True},
    ).json()
    assert done["moved_videos"] == 3 and done["moved_subtitles"] == 2
    dest_subs = {p.name.rsplit(".", 2)[-2]: hashlib.sha256(p.read_bytes()).hexdigest() for p in tv.rglob("*.ass")}
    assert dest_subs == sub_hashes
    assert jp_ed.exists() and en_ed.exists() and chapter_clip.exists() and main_movie.exists()


def test_extra_tv_library_adopts_in_place_without_automatic_upgrades(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    extra = tmp_path / "TV"
    video = _video(extra / "Existing Show" / "Season 1" / "Original.S01E01.mkv", "tv")
    sections[0].update(title="TV", locations=[str(extra)], episodes=[_episode("1", 1, 1, video)])
    with fake_plex(sections) as base:
        _connect(client, base, extra_tv_roots=[str(extra)], upgrade_web="any")
        units = _units(client)
        unit = units["1:tmdb:tv:900001:1"]
        assert (unit["root"], unit["status"]) == (str(extra), "ready")
        before = video.read_bytes()
        assert _adopt(client, [unit["id"]], hold_upgrade=False)["imported"] == 1
        _drain(app.state.library, rounds=4)
        c, = client.get("/api/collections").json()["items"]
        detail = client.get("/api/collections/" + c["id"]).json()
        assert detail["upgrade_watch"]["disabled"]
        assert detail["library_root"] == str(extra)
        assert detail["report"]["rows"][0]["destination"] == str(video)
        assert video.read_bytes() == before
        assert app.state.library.config()["tv_root"] == str(tv)
        assert _units(client)[unit["id"]]["status"] == "exists"
        assert client.put("/api/settings", json={"extra_tv_roots": []}).status_code == 422
        assert app.state.library.config()["extra_tv_roots"] == [str(extra)]


def test_extra_tv_library_rejects_overlap_and_keeps_saved_roots(tmp_path):
    app, client, _ = _app(tmp_path)
    library = app.state.library
    extra = tmp_path / "TV"
    assert client.put("/api/settings", json={"extra_tv_roots": [str(extra)]}).status_code == 200
    conflict = client.put("/api/settings", json={"download_root": str(extra / "downloads")})
    assert conflict.status_code == 422
    assert client.put("/api/settings", json={"extra_tv_roots": [str(extra), str(extra / "nested")]}).status_code == 422
    assert library.config()["extra_tv_roots"] == [str(extra)]
