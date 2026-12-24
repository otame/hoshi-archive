"""从 Plex 认领已有作品：建片单、把现有文件登记进台账，磁盘上的文件一个都不动。"""

import io
import time
import unicodedata
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from backend import plex_import
from backend.media import ledger, replace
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
        # 特别篇（S00）不认领；一季、一部电影各是一个单位。
        assert set(units) == {"1:tmdb:tv:900001:1", "2:tmdb:movie:900002:movie"}
        season = units["1:tmdb:tv:900001:1"]
        assert (season["status"], season["count"], season["tier"]) == ("ready", 12, "bd")
        assert season["root"] == str(tv)
        assert units["2:tmdb:movie:900002:movie"]["status"] == "ready"

        before = _tree(tv, movies)
        job = _adopt(client, list(units))
        assert (job["imported"], job["episodes"], job["skipped"]) == (2, 13, [])
        _drain(library, rounds=8)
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

        # 再看清单：已经在片库里，不能重复认领。
        again = _units(client)
        assert {u["status"] for u in again.values()} == {"exists"}
        rejected = _adopt(client, list(again))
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


def test_a_season_or_movie_with_a_second_copy_beside_it_is_not_adopted(tmp_path):
    app, client, _, tv, movies, sections = _library(tmp_path)
    library = app.state.library
    # Plex 不知道的另一份第 3 集：登记成 BD 之后它会被当成旧版本清掉，所以整季不认领。
    stray = _video(tv / SHOW / "S01" / "Another Release - S01E03.mkv", "stray")
    another = _video(movies / "星轨档案 剧场版 (2025)" / "[Another][星轨档案 剧场版][WEB-DL].mkv", "another")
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
        _connect(client, base, plex_section_tiers={"1": "bd", "2": "bd"})
        units = _units(client)
        split = units["2:tmdb:movie:900003:movie"]
        assert split["status"] == "blocked" and "分段电影" in split["reason"]
        before = _tree(tv, movies)
        job = _adopt(client, ["1:tmdb:tv:900001:1", "2:tmdb:movie:900002:movie"])
        assert job["imported"] == 0
        reasons = {s["id"]: s["reason"] for s in job["skipped"]}
        assert "Another Release - S01E03.mkv" in reasons["1:tmdb:tv:900001:1"]
        assert "文件夹里还有这部电影的别的文件：" + another.name in reasons["2:tmdb:movie:900002:movie"]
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
        assert (job["imported"], job["episodes"]) == (2, 10)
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
        assert {v["release_group"] for v in versions.values()} == {"LoliHouse"}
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
def test_adopted_bd_joins_the_wash_only_when_allowed_and_keeps_the_subtitles(tmp_path, monkeypatch):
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
        watch = client.get(f"/api/collections/{cid}").json()["upgrade_watch"]
        assert watch["rule"] == "group" and watch["accept"] == ["VCB-Studio"]
        season = tv / SHOW / "S01"
        old = {p.name: p.read_bytes() for p in season.glob("*.mkv")}
        others = _tree(season)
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
