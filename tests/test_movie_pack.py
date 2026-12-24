"""一个下载里有两部电影和各自的花絮：每张电影片单只收自己的正片和花絮。"""

import json
import re
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from media_fixtures import WORK, _file, _run, _targets, media_library  # noqa: F401

from backend import film_share, media, plex_import
from backend.media import pack_review, retirement
from backend.media.core import classify, film_matches
from backend.media.movie_pack import sort_files
from backend.release_titles import film_query
from backend.transfers.store import db as transfer_db

ROOT = "[AI-Raw&ANK-Raws][GIRLS BAND CRY][Movie]/"
HEAD = "[AI-Raws&ANK-Raws] 劇場版総集編 ガールズバンドクライ "
FIRST = HEAD + "#1 【前編】青春狂走曲"
SECOND = HEAD + "#2 【後編】なぁ、未来。"
RELEASE = "[AI-Raws&ANK-Raws] Girls Band Cry Movie Compilation [BDRip]"
REELS = [
    "「もう何もいらない未来」NCOP映像",
    "「命をくれよ」ノンクレジットED映像",
    "予告映像 Ver.1",
    "マナー講座 第1週目 仁菜&桃香",
    "特報",
]
ALIAS = "Girls Band Cry The Movie Part 1"
PART1 = {
    "provider": "tmdb", "kind": "movie", "source_id": "1431083", "year": 2025,
    "title": "少女乐队的呐喊总集篇：青春狂走曲",
    "original_title": "劇場版総集編 ガールズバンドクライ 【前編】 青春狂走曲",
    "aliases": [ALIAS],
}
PART2 = {
    "provider": "tmdb", "kind": "movie", "source_id": "1431089", "year": 2025,
    "title": "少女乐队的呐喊总集篇：嘿，未来",
    "original_title": "劇場版総集編 ガールズバンドクライ 【後編】 なぁ、未来。",
    "english_title": "GIRLS BAND CRY The Movie: Hey, Our Future",
    "aliases": [
        "Girls Band Cry Compilation Movie: Na, Mirai.", "剧场版 少女乐团呐喊吧【后篇】－嗨，未来－",
        "剧场版总集篇 少女乐队的呐喊 呐、未来。", "Girls Band Cry The Movie Part 2",
    ],
}
TARGETS = [{"key": "movie", "title": "movie"}]


def pack(lib):
    def add(name, size):
        data = name.encode()[:20].ljust(size, b".")
        return _file(lib, ROOT + name + ".mkv", data, "tr", "bdrip", RELEASE)

    assets = []
    for film in (FIRST, SECOND):
        assets.append(add(film + " (BD HEVC 1920x1080 FLAC 日本語字幕)[B31D6303]", 4000))
        # 避开小文件自动归为花絮的兜底，要求仅凭日文标签认出特典。
        assets += [add(f"{film} {reel} (BD HEVC)[5D8C79D5]", 2000) for reel in REELS]
    return assets


def bonus_cd(lib):
    asset = _file(lib, ROOT + HEAD + "特典CD (flac).zip", b"", "tr", "bdrip", RELEASE)
    with zipfile.ZipFile(asset["path"], "w") as archive:
        for film in ("【前編】青春狂走曲(初回限定版)", "【後編】なぁ、未来。"):
            for name in ("01 song.flac", f"{film}Blu-ray封入特典CD.cue", "rip.log"):
                archive.writestr(f"{film}Blu-ray封入特典CD/{name}", b"x")
    asset["size"] = Path(asset["path"]).stat().st_size
    return asset


def order(lib, work):
    return lib.create(work, "aired", TARGETS, {"preview": False})


def link(lib, *cids):
    with transfer_db(lib.folder, "demo") as db:
        db.execute("INSERT INTO transfers(id,title,status) VALUES('tr',?,'ready')", (RELEASE,))
        for cid in cids:
            db.execute("INSERT INTO links(collection,transfer_id,role) VALUES(?,'tr','pack')", (cid,))


def cycle(lib, c, assets):
    """`_run`，但像后台那样带上共用下载的其他片单。"""
    original = lib.collection
    try:
        lib.collection = lambda cid: lib._with_subscription_meta(original(cid))
        return _run(lib, c, assets)
    finally:
        del lib.collection


def test_a_film_is_told_from_the_other_half_by_subtitle_and_chapter():
    for work, own, other in ((PART1, FIRST, SECOND), (PART2, SECOND, FIRST)):
        assert film_matches(work, own + ".mkv")
        unmarked = {"kind": "movie", "title": re.sub("【.*?】", "", work["original_title"])}
        assert film_matches(unmarked, own + ".mkv") and not film_matches(unmarked, other + ".mkv")
        assert not film_matches(work, other + ".mkv")
    # 别名只有系列名时两部都沾边，文件名写明的前后篇说了算。
    named = {**PART2, "original_title": "劇場版 ガールズバンドクライ 後編", "aliases": ["ガールズバンドクライ"]}
    assert film_matches(named, SECOND + ".mkv") and not film_matches(named, FIRST + ".mkv")
    # 片名去掉「劇場版」后只剩系列名：同一个包里的 TV 集数不是这部电影。
    plain = {"kind": "movie", "title": "劇場版 星の記録"}
    assert film_matches(plain, "[Orbit] 星の記録 Movie [BD].mkv")
    assert not film_matches(plain, "[Orbit] 星の記録 - 01 [BD].mkv")
    assert film_query(FIRST + " (BD HEVC)[B31D6303]") == "ガールズバンドクライ 青春狂走曲"


@pytest.mark.integration
def test_small_unnamed_clips_are_reels_but_episodes_are_left_to_the_user(lib):
    c = order(lib, PART2)
    film = _file(lib, SECOND + ".mkv", b"f" * 4000, "tr", "bdrip", RELEASE)
    clip = _file(lib, "朗読劇 その夜.mkv", b"clip", "tr", "bdrip", RELEASE)
    episode = _file(lib, "Girls Band Cry - 01.mkv", b"ep01", "tr", "bdrip", RELEASE)
    found = sort_files(c, [film, clip, episode], {})
    assert found.roles == {"tr:" + clip["relative"]: "extra"} and len(found.assets) == 3
    # 正片还没认出来时什么都不猜。
    assert sort_files(c, [clip, episode], {}) == ([clip, episode], {})


def test_a_reel_follows_a_film_only_by_a_whole_word():
    def asset(relative, size):
        return {"path": relative, "relative": relative, "size": size, "transfer_id": "tr"}

    c = {"work": {"kind": "movie", "title": "Zeta Story"}, "targets": TARGETS}
    films = [asset("Zeta Story.mkv", 4000), asset("Alpha.mkv", 4000)]
    shared, theirs = asset("Audio Commentary.mkv", 10), asset("Alpha PV.mkv", 10)
    # 两个大文件都超过按大小识别花絮的上限，必须按日文标签认出并留给 Alpha。
    greeting = asset("Alpha 本編 舞台挨拶 (BD HEVC 1920x1080 FLAC)[5D8C79D5].mkv", 2000)
    trailer = asset("Alpha PV映像2 (BD HEVC 1920x1080 FLAC)[5D8C79D5].mkv", 2000)
    assert classify(greeting["relative"]) == "extra"
    assert classify(trailer["relative"]) == "extra"
    kept = sort_files(c, [*films, shared, theirs, greeting, trailer], {}).assets
    assert shared in kept and theirs not in kept
    assert greeting not in kept and trailer not in kept


@pytest.mark.integration
def test_two_collections_share_the_pack_and_cover_every_file(lib, monkeypatch):
    second = order(lib, PART2)
    link(lib, second["id"])
    assets = [*pack(lib), bonus_cd(lib)]
    cycle(lib, second, assets)
    offered = film_share.options(lib, second["id"])["items"]
    assert [f["query"] for f in offered] == ["ガールズバンドクライ 青春狂走曲"]
    assert offered[0]["collections"] == []
    body = {"asset_id": offered[0]["asset_id"], "work_ref": PART1}
    wanted = {
        "work": PART1, "order": "aired", "targets": TARGETS, "policy": {"preview": False},
    }
    monkeypatch.setattr(film_share, "resolve", lambda *a, **k: wanted)
    # Plex 里早就有前篇的 WEB 版，文件夹名是别的工具起的。
    old = Path(second["library_root"]) / "剧场版 青春狂走曲" / f"[Nameless Fansub] {ALIAS} Seishun Kyousoukyoku [Web-DL].mkv"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"web")

    reel = old.parent / "Other" / "旧版预告.mkv"
    reel.parent.mkdir()
    reel.write_bytes(b"old reel")
    monkeypatch.setattr(
        plex_import, "work_files",
        lambda library, c: [str(old)] if c["work"]["source_id"] == "1431083" else [],
    )
    for wrong, status in (
        ({**body, "asset_id": "tr:gone.mkv"}, 409),
        ({**body, "work_ref": PART2}, 422),
        ({**body, "work_ref": {**PART1, "kind": "tv"}}, 422),
    ):
        with pytest.raises(HTTPException) as refused:
            film_share.share(lib, second["id"], wrong)
        assert refused.value.status_code == status
    first = lib.collection(film_share.share(lib, second["id"], body)["id"])
    assert first["work"]["source_id"] == "1431083" and old.is_file()

    covered = set()
    for c, film in ((first, FIRST), (second, SECOND)):
        plan, _, after, report = cycle(lib, c, assets)
        assert plan["rows"][0]["relative"].startswith(ROOT + film)
        assert not report["issues"] and report["complete"] is True
        proof = retirement._proof(lib.folder, lib.collection(c["id"]), after, assets, "tr")
        covered |= set(proof["covered"])
    # BD 放进旧 WEB 版所在的文件夹，旧正片和特典清掉；不另开文件夹，Plex 里还是同一部。
    assert [p.name for p in old.parent.glob("*.mkv")] == [PART1["title"].replace("：", "：") + ".mkv"]
    assert not old.exists() and not reel.exists()
    assert len(list(reel.parent.iterdir())) == len(REELS)
    homes = [p for p in old.parent.parent.iterdir() if p.is_dir() and not p.name.startswith(".")]
    assert len(homes) == 2 and old.parent in homes  # 前篇、后篇各一个
    # 两张片单合起来核对过每一个文件，下载源才清理得掉。
    assert covered == {a["path"] for a in assets}
    # 片库里已经有那部电影时，直接列出来让人选。
    with lib.store.tx() as run:
        run("UPDATE collections SET decisions='{}' WHERE id=?", (first["id"],))
    with transfer_db(lib.folder, "demo") as db:
        db.execute("DELETE FROM links WHERE collection=?", (first["id"],))
    cycle(lib, second, assets)
    assert [f["id"] for f in film_share.options(lib, second["id"])["items"][0]["collections"]] == [
        first["id"]
    ]


def _manual_movie(lib, monkeypatch):
    cid = order(lib, PART2)["id"]
    lib.set_web_subtitles(cid, "hardsub_zh_hans")
    video = _file(lib, "Unlabelled.mkv", b"movie", "tr", "web", "Unlabelled")
    monkeypatch.setattr("backend.transfers.service.load_assets", lambda *a: {"assets": [video]})
    assert lib._work_once()
    report = lib.collection(cid)["report"]
    assert [issue["code"] for issue in report["issues"]] == ["MAPPING_REQUIRED"]
    asset = report["videos"][0]["asset_id"]
    # 提交下载时已经定过这个文件就是正片：下载完成后照用，不再要求核对一遍。
    picked = {"selected": {"keys": ["movie"], "offset": 0, "files": {"Unlabelled.mkv": "movie"}}}
    unsaid = _file(lib, "Making.mkv", b"x", "tr", "web", "Unlabelled")
    c = lib.collection(cid)
    plan = media.build_plan(lib.folder, lib._config_for(c), c, [{**video, **picked}, {**unsaid, **picked}], c["decisions"])
    assert plan["rows"][0]["source"] == video["path"] and plan["files"][0]["key"] == "movie"
    lib.decide(cid, "resequence", {"mappings": {asset: ["movie"]}})
    return cid, asset


@pytest.mark.integration
def test_manual_movie_match_is_visible_before_publication(lib, monkeypatch):
    cid, _ = _manual_movie(lib, monkeypatch)

    # 在真正写文件前读片单，模拟大文件还在复制时页面的轮询。
    before = []
    publish = media.apply_plan

    def observe(*args, **kwargs):
        before.append(lib.collection(cid)["report"])
        return publish(*args, **kwargs)

    monkeypatch.setattr(media, "apply_plan", observe)
    assert lib._work_once()
    matched = before[0]
    assert matched["videos"][0]["keys"] == ["movie"]
    assert matched["rows"][0]["mapping"] == "manual" and not matched["issues"]
    assert matched["progress"]["downloaded"] == 1
    assert matched["progress"]["published"] == 0 and not matched["complete"]
    final = lib.collection(cid)["report"]
    assert final["progress"]["published"] == 1 and final["complete"]
    assert Path(final["rows"][0]["destination"]).read_bytes() == b"movie"


@pytest.mark.integration
def test_the_only_unmatched_film_is_described_and_confirmed_by_hand(lib, monkeypatch):
    """目录写的是副标题、文件名写的是 Movie 2：说明是哪个文件、多长，由人确认，不猜。"""
    film = order(lib, {"provider": "tmdb", "kind": "movie", "source_id": "910002", "year": 2026,
                       "title": "北极光 渡海之歌", "original_title": "オーロラ 渡海の歌"})
    show = lib.create(WORK, "aired", _targets("S01E01", "S01E02"), {"preview": False})
    name = "[Orbit] Hoshi Archive - Song of Crossing [BDRip]/Hoshi Archive Movie 2 [1080p].mkv"
    feature = _file(lib, name, b"feature", "tr", "bdrip", name.split("/")[0])
    reel = _file(lib, name.replace("Movie 2", "Movie 2 PV"), b"pv", "tr", "bdrip", name.split("/")[0])
    monkeypatch.setattr("backend.media.workflow.probe", lambda path, *a, **k: {
        "streams": [{"codec_type": "video"}],
        "format": {"duration": "6240.0" if Path(path).read_bytes() == b"feature" else "90.0"},
    })

    _, result, _, report = _run(lib, film, [feature, reel])
    assert not result["published"] and [i["code"] for i in report["issues"]] == ["MAPPING_REQUIRED"]
    videos = {v["relative"]: v for v in report["videos"]}
    waiting = videos[feature["relative"]]
    assert (waiting["keys"], waiting["duration_seconds"], waiting.get("segment")) == ([], 6240.0, None)
    assert videos[reel["relative"]]["mapping"] == "extra"
    # 确认以前读过的字幕预览还不知道片长。
    subtitle = {"id": "sub", "label": "movie.chs.ass", "language": "zh-Hans", "purpose": "full",
                "end": 6000.0, "sha256": "x", "members": []}
    draft = pack_review.make_draft(lib, lib.collection(film["id"]), "movie.zip",
                                   {"items": [subtitle], "issues": []})
    assert [r["duration"] for r in draft["rows"]] == [None]

    lib.decide(film["id"], "resequence", {"mappings": {waiting["asset_id"]: ["movie"]}})
    _, result, _, report = _run(lib, film, [feature, reel])
    assert result["published"][:1] == ["movie"] and not report["issues"]
    assert float(report["rows"][0]["duration_seconds"]) == 6240.0
    [row] = pack_review.current(lib, film["id"])["rows"]
    assert float(row["duration"]) == 6240.0
    # 文件名里的 2 不会动到同系列剧集的第 2 集。
    assert lib.collection(show["id"])["decisions"] == {}

    # CD1、CD2 是同一部电影拆开的，不能当成一部确认。
    parts = [_file(lib, f"Film/Hoshi Archive Movie CD{n}.mkv", b"part%d" % n, "pt", "bdrip", "Film")
             for n in (1, 2)]
    other = order(lib, {"provider": "tmdb", "kind": "movie", "source_id": "910003", "year": 2026,
                        "title": "北极光 极夜"})
    *_, report = _run(lib, other, parts)
    assert [v["segment"] for v in report["videos"]] == [True, True]


@pytest.mark.integration
def test_an_unmatched_file_can_go_to_the_film_it_really_is(lib, monkeypatch):
    c = order(lib, PART2)
    link(lib, c["id"])
    file = _file(lib, FIRST + ".mkv", b"film", "tr", "bdrip", RELEASE)
    cycle(lib, c, [file])
    [offered] = film_share.options(lib, c["id"])["items"]
    wanted = {"work": PART1, "order": "aired", "targets": TARGETS, "policy": {"preview": False}}
    monkeypatch.setattr(film_share, "resolve", lambda *a, **k: wanted)
    other = film_share.share(lib, c["id"], {"asset_id": offered["asset_id"], "work_ref": PART1})
    assert lib.collection(other["id"])["decisions"]["mappings"] == {offered["asset_id"]: ["movie"]}
    # 原来的片单还缺自己的正片，但不再追问这个文件。
    *_, report = cycle(lib, c, [file])
    assert not report["issues"] and not report["complete"]
    assert film_share.options(lib, c["id"])["items"] == []


@pytest.mark.integration
def test_a_movie_ignored_during_planning_is_not_published(lib, monkeypatch):
    cid, asset = _manual_movie(lib, monkeypatch)
    compute = lib.compute

    def changed(c):
        result = compute(c)
        lib.decide(cid, "resequence", {"mappings": {asset: []}})
        return result

    with monkeypatch.context() as patch:
        patch.setattr(lib, "compute", changed)
        assert lib._work_once()
    assert not lib.collection(cid)["report"]["videos"][0]["keys"]
    assert lib._work_once()  # 新决定不用等旧租约过期
    report = lib.collection(cid)["report"]
    assert report["videos"][0]["mapping"] == "manual" and not report["videos"][0]["keys"]
    assert not list(Path(lib.config()["movie_root"]).rglob("*.mkv"))


@pytest.mark.integration
def test_files_can_be_filed_as_bonus_material_and_taken_back(lib):
    c = order(lib, PART2)
    assets = pack(lib)
    plan, result, _, report = _run(lib, c, assets)
    assert result["published"] == ["movie"]
    home = Path(plan["rows"][0]["destination"]).parent
    assert plan["rows"][0]["relative"].startswith(ROOT + SECOND)
    reels = [p.name for p in (home / "Other").iterdir()]
    assert len(reels) == len(REELS) and all("#2" in name for name in reels)
    # 前篇留着等人决定，片单不算完成，下载源文件也就不会被清理。
    assert [i["code"] for i in report["issues"]] == ["OTHER_FILM"]
    assert report["complete"] is False
    waiting, = [v for v in report["videos"] if v["mapping"] == "film"]
    assert waiting["relative"].startswith(ROOT + FIRST)
    film = waiting["asset_id"]
    send = {"mappings": {film: []}, "extras": [film]}
    with pytest.raises(HTTPException) as refused:
        lib.decide(c["id"], "resequence", {"mappings": {film: ["movie"]}, "extras": [film]})
    assert refused.value.status_code == 422
    lib.decide(c["id"], "resequence", send)
    plan, _, _, report = _run(lib, c, assets)
    entry = next(v for v in plan["videos"] if v["asset_id"] == film)
    assert (entry["keys"], entry["mapping"], entry["extra"]) == ([], "manual", True)
    assert not report["issues"] and any(x["relative"].startswith(ROOT + FIRST) for x in plan["extras"])
    # 改成忽略以后就不再是花絮；恢复自动识别则回到等人决定。
    lib.decide(c["id"], "resequence", {"mappings": {film: []}})
    assert lib.collection(c["id"])["decisions"]["extra_assets"] == []
    lib.decide(c["id"], "resequence", send)
    lib.decide(c["id"], "resequence", {"files": [film]})
    decisions = lib.collection(c["id"])["decisions"]
    assert json.dumps([decisions["mappings"], decisions["extra_assets"]]) == "[{}, []]"


@pytest.mark.integration
def test_four_films_sharing_one_candidate_keep_single_download_task(lib):
    from backend.transfers import service as transfer_service

    chapters = [
        ("910001", "北极光剧场版 第一章 启程", "Aurora Skies Movie 1 Departure"),
        ("910002", "北极光剧场版 第二章 渡海", "Aurora Skies Movie 2 Crossing"),
        ("910003", "北极光剧场版 第三章 极夜", "Aurora Skies Movie 3 Polar Night"),
        ("910004", "北极光剧场版 第四章 归航", "Aurora Skies Movie 4 Return"),
    ]
    collections = [
        order(
            lib,
            {
                "provider": "tmdb",
                "kind": "movie",
                "source_id": sid,
                "year": 2026,
                "title": title,
                "english_title": en,
            },
        )
        for sid, title, en in chapters
    ]
    shared_hash = "4" * 40
    shared_magnet = (
        f"magnet:?xt=urn:btih:{shared_hash}&dn=Aurora.Skies.Movies.1-4.BDRip.1080p"
    )
    cfg = lib.config()
    submitted_ids = [
        transfer_service.submit(
            lib.folder,
            cfg,
            c,
            {"magnet": shared_magnet, "title": "[Orbit] Aurora Skies Movies 1-4 [BDRip]"},
        )["id"]
        for c in collections
    ]
    # 四部电影共用同一候选，只创建并保留一个下载任务。
    assert len(set(submitted_ids)) == 1
    tid = submitted_ids[0]
    # 再次通过 share 关联也不产生重复任务或重复关联。
    for other in collections[1:]:
        transfer_service.share(lib.folder, "demo", collections[0]["id"], tid, other["id"])

    with transfer_db(lib.folder, "demo") as db:
        transfer_rows = db.execute("SELECT id FROM transfers").fetchall()
        link_rows = db.execute("SELECT collection, transfer_id FROM links").fetchall()
    assert [r["id"] for r in transfer_rows] == [tid]
    assert len(link_rows) == 4
    assert {r["collection"] for r in link_rows} == {c["id"] for c in collections}
    assert set(transfer_service.sharing(lib.folder, "demo", collections[0]["id"])[tid]) == {
        c["id"] for c in collections[1:]
    }

    # 四张片单共用这一个任务，各取自己的正片、互不误收。
    assets = [
        _file(
            lib,
            f"[Orbit] Aurora Skies Movies/{en} [BDRip 1080p].mkv",
            en.encode().ljust(4000, b"."),
            tid,
            "bdrip",
            "[Orbit] Aurora Skies Movies 1-4 [BDRip]",
        )
        for _, _, en in chapters
    ]
    for c, (_, _, en) in zip(collections, chapters):
        plan, _, _, report = cycle(lib, c, assets)
        assert plan["rows"][0]["relative"].endswith(f"{en} [BDRip 1080p].mkv")
        assert not report["issues"] and report["complete"] is True


@pytest.mark.integration
def test_nine_file_movie_pack_separates_bonus_reels_and_keeps_one_feature_target(lib):
    # H53：9 文件发行包（正片/舞台问候/观影礼仪各 3 编码），礼仪与舞台问候归入 Other 且不占正片目标。
    c = order(
        lib,
        {
            "provider": "tmdb",
            "kind": "movie",
            "source_id": "910053",
            "year": 2026,
            "title": "月光圆舞曲",
            "english_title": "Moon Waltz",
        },
    )
    release = "[Orbit] Moon Waltz [BDRip 1080p]"
    files = [
        ("Moon Waltz [1080p HEVC].mkv", 8000),
        ("Moon Waltz [1080p AVC].mkv", 9000),
        ("Moon Waltz [1080p AV1].mkv", 7000),
        ("Moon Waltz 舞台问候 [1080p HEVC].mkv", 2000),
        ("Moon Waltz 舞台问候 [1080p AVC].mkv", 2200),
        ("Moon Waltz 舞台问候 [1080p AV1].mkv", 1800),
        ("Moon Waltz 观影礼仪短片 [1080p HEVC].mkv", 600),
        ("Moon Waltz 观影礼仪短片 [1080p AVC].mkv", 700),
        ("Moon Waltz 观影礼仪短片 [1080p AV1].mkv", 500),
    ]
    assets = [
        _file(lib, f"MoonWaltz/{name}", b"v".ljust(size, b"."), "tr9", "bdrip", release)
        for name, size in files
    ]
    plan, _, _, report = cycle(lib, c, assets)
    bonus_videos = [v for v in report["videos"] if v.get("bonus")]
    assert len(bonus_videos) == 6
    assert {v["bonus"] for v in bonus_videos} == {"manner", "greeting"}
    # 正片只占唯一目标 movie，3 种编码互为备选并产生单一冲突供用户挑选。
    conflicts = [i for i in report["issues"] if i["code"] == "MAPPING_CONFLICT"]
    assert len(conflicts) == 1 and conflicts[0]["key"] == "movie"
    assert len(conflicts[0]["assets"]) == 3
    # 选中 HEVC 编码、忽略其余 2 种编码并排除其中 1 个礼仪短片后，正片正常入库，保留的 5 个短片进 Other。
    lib.decide(
        c["id"],
        "resequence",
        {
            "mappings": {
                "tr9:MoonWaltz/Moon Waltz [1080p HEVC].mkv": ["movie"],
                "tr9:MoonWaltz/Moon Waltz [1080p AVC].mkv": [],
                "tr9:MoonWaltz/Moon Waltz [1080p AV1].mkv": [],
                "tr9:MoonWaltz/Moon Waltz 观影礼仪短片 [1080p AV1].mkv": [],
            }
        },
    )
    plan, result, _, report = _run(lib, c, assets)
    assert result["published"] == ["movie"]
    assert len(plan["rows"]) == 1 and plan["rows"][0]["relative"].endswith("HEVC].mkv")
    other_dir = Path(plan["rows"][0]["destination"]).parent / "Other"
    kept_bonus = sorted(p.name for p in other_dir.iterdir())
    assert len(kept_bonus) == 5 and all("观影礼仪短片 [1080p AV1]" not in n for n in kept_bonus)
