"""自动补全整季字幕包：标题筛选、VCB 和喵萌的匹配下载、后台排期，以及认领作品恢复补字幕。"""

import io
import json
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from backend import subtitle_autofill as autofill
from backend.app import create_app
from backend.clock import ManualClock
from backend.media import ledger, network, pack_sources
from backend.media.subtitles import database, pool
from backend.media.workflow import _collect_candidates, _select
from tests.test_season_subtitles import episode, packed, series

FORUM_POST = "https://bbs.acgrip.com/thread-12814-1-1.html"


def _rows(c, tier="bdrip"):
    return [
        {"key": t["key"], "source": f"/media/{t['key']}.mkv", "tier": tier, "version_id": "v1"}
        for t in c["targets"]
    ]


def _forum(posts, attachments=None):
    """论坛：搜索返回 ``posts`` 里的帖子，帖子页列出 ``attachments``。"""
    searches, downloads = [], []

    def get(url, *args):
        if "forum-37" in url:
            return b"<a class='xst' href='thread-92-1-1.html'>Other work</a>"
        if "search.php" in url:
            searches.append(parse_qs(urlsplit(url).query)["srchtxt"][0])
            return "".join(
                f"<h3 class='xs3'><a href='forum.php?mod=viewthread&amp;tid={tid}'>{title}</a></h3>"
                for tid, title in posts
            ).encode()
        if url.startswith("https://bbs.acgrip.com/thread-"):
            tid = url.split("-")[1]
            title = dict(posts)[tid]
            links = "".join(
                f"<a href='attachment.php?id={i}'>{name}</a>"
                for i, name in enumerate(attachments or [], 1)
            )
            return f"<h1 id='thread_subject'>{title}</h1>{links}".encode()
        if url == pack_sources.GROUP_ASSETS:
            return b"<html></html>"
        downloads.append(url)
        return packed()

    return get, searches, downloads


def _group(names, files):
    """喵萌的公开字幕包目录：``names`` 里的包，下载时返回 ``files[包名]``。"""
    downloads = []

    def get(url, *args):
        if "forum-37" in url or "search.php" in url:
            return b"<html></html>"
        if url == pack_sources.GROUP_ASSETS:
            prefix = urlsplit(pack_sources.GROUP_PREFIX).path
            return "".join(f"<a href='{prefix}{n}'>{n}</a>" for n in names).encode()
        name = url.rsplit("/", 1)[-1]
        downloads.append(name)
        return files[name]

    return get, downloads


def _chosen(folder, c, key, duration=1440):
    options = _collect_candidates(
        key,
        Path(folder) / (key + ".mkv"),
        {},
        {"streams": [], "format": {"duration": duration}},
        pool(folder, c),
        [folder],
        {},
        c,
    )
    return _select(options, key, {}, {})


# ---- 标题筛选 ----


def _work(title, season=1, **work):
    return {
        "id": "title-test",
        "order": "aired",
        "work": {"kind": "tv", "title": title, **work},
        "targets": [
            {"key": f"S{season:02d}E{i:02d}", "season": season, "episode": i} for i in range(1, 13)
        ],
    }


@pytest.mark.parametrize(
    ("title", "work", "ok"),
    [
        ("勇者之屑 / 勇者之渣 / 勇者のクズ / Yuusha no Kuzu 简繁日字幕", _work("勇者之渣"), True),
        ("钢之炼金术师 匹配VCB版简体字幕", _work("钢之炼金术师"), True),
        ("【双语】哥布林杀手第一季/ゴブリンスレイヤー/Goblin Slayer", _work("哥布林杀手"), True),
        # 第二季的片单：没写季号、或者写的是第一季的帖子都不要。
        ("【双语】哥布林杀手第一季/ゴブリンスレイヤー/Goblin Slayer", _work("哥布林杀手", 2), False),
        ("Re：从零开始的异世界生活 第四季 / Re:Zero 4th Season", _work("Re：从零开始的异世界生活", 4), True),
        ("Re：从零开始的异世界生活 第四季 / Re:Zero 4th Season", _work("Re：从零开始的异世界生活", 1), False),
        # 跨季的包、剧场版、名字多出一截的续作。
        ("黑白来看守所 / Nanbaka / ナンバカ S01-S02 简体特效字幕", _work("黑白来看守所"), False),
        ("劇場版 僕の心のヤバイやつ / 我心里危险的东西 剧场版 iTunes 繁中字幕", _work("我心里危险的东西"), False),
        ("【匹配1小时24版】哥布林杀手：哥布林的王冠 (2020)", _work("哥布林杀手"), False),
        ("[MyVideo改] 克雷瓦提斯Ⅱ-魔兽之王与虚伪的勇者传承-", _work("克雷瓦提斯"), False),
    ],
)
def test_forum_titles_must_name_this_work_and_this_season(title, work, ok):
    assert (autofill.title_reason(title, work, forum=True) is None) is ok


@pytest.mark.parametrize(
    ("name", "work", "ok"),
    [
        ("Komi-san_S2_BD_JPCH.7z", _work("古见同学", 2, aliases=["Komi-san"]), True),
        ("Komi-san_S2_BD_JPCH.7z", _work("古见同学", 1, aliases=["Komi-san"]), False),
        ("Komi-san_S1_BD_JPCH.7z", _work("古见同学", 1, aliases=["Komi-san"]), True),
        ("Frieren_BDRip_JPCH.7z", _work("葬送的芙莉莲", aliases=["Frieren"]), True),
        ("Summertime_BD_JPCH_a3c05d6.7z", _work("夏日重现", aliases=["Summertime"]), True),
        ("Owarimonogatari-S2_BD_zho.7z", _work("终物语", 2, romanized_titles=["Owarimonogatari"]), True),
        # 续作、名字多出一截、特典、评论音轨、图形字幕、只有日文。
        ("Wistoria2_Web_JPCH.7z", _work("杖与剑的魔剑谭", aliases=["Wistoria"]), False),
        ("Zoku_Owarimonogatari_BD_zho.7z", _work("终物语", romanized_titles=["Owarimonogatari"]), False),
        ("Hataraku_Saibou_Black_bd_zho.7z", _work("工作细胞", romanized_titles=["Hataraku Saibou"]), False),
        ("Owarimonogatari-S2_Comm_BD_zho.7z", _work("终物语", 2, romanized_titles=["Owarimonogatari"]), False),
        ("Owarimonogatari-S2_BD_zho_sup.7z", _work("终物语", 2, romanized_titles=["Owarimonogatari"]), False),
        ("Ao-buta_Movie_BD_JPCH.7z", _work("青春猪头少年", aliases=["Ao-buta"]), False),
        ("Kanokari_jpn_NFLX.7z", _work("租借女友", aliases=["Kanokari"]), False),
    ],
)
def test_group_package_names_must_name_this_work_and_this_season(name, work, ok):
    parsed = autofill.group_name(name)
    reason = parsed if isinstance(parsed, str) else autofill.title_reason(parsed["title"], work)
    assert (reason is None) is ok


# ---- VCB 字幕论坛 ----


def test_the_only_matching_forum_post_fills_the_season_once(tmp_path, monkeypatch):
    c = {**series(), "policy": {}}
    get, searches, downloads = _forum(
        [("12814", "魔王 2099 / Maou 2099")], ["全季繁體.zip", "魔王2099 SC.zip", "Fonts.7z"]
    )
    monkeypatch.setattr(network, "_read", get)

    run = autofill.fill(tmp_path, c, _rows(c))
    assert run.matched == {t["key"] for t in c["targets"]} and run.remaining == set()
    assert run.packs == ["VCB 字幕论坛「魔王2099 SC.zip」"] and len(run.new_tries) == 1
    # 简体的附件排在前面，一个就对上了整季，繁体的不再下载。
    assert downloads == ["https://bbs.acgrip.com/attachment.php?id=2"]
    for t in c["targets"]:
        assert _chosen(tmp_path, c, t["key"])["key"] == t["key"]
        # 时间轴比视频长的字幕照样不会被选用。
        assert _chosen(tmp_path, c, t["key"], duration=12) is None

    # 试过的包下次不再试，改试下一个附件；论坛的搜索结果用缓存，字体包不下载。
    again = autofill.fill(tmp_path, c, _rows(c), tried=run.new_tries)
    assert again.packs == ["VCB 字幕论坛「全季繁體.zip」"]
    tried = [*run.new_tries, *again.new_tries]
    last = autofill.fill(tmp_path, c, _rows(c), tried=tried)
    assert last.matched == set() and last.new_tries == []
    assert downloads == [
        "https://bbs.acgrip.com/attachment.php?id=2",
        "https://bbs.acgrip.com/attachment.php?id=1",
    ]
    assert len(searches) == 1


def test_several_matching_posts_are_left_for_the_user(tmp_path, monkeypatch):
    c = {**series(), "policy": {}}
    get, _, downloads = _forum(
        [("12814", "魔王 2099 / Maou 2099"), ("12815", "魔王2099 简体字幕 / Maou 2099")],
        ["魔王2099 SC.zip"],
    )
    monkeypatch.setattr(network, "_read", get)
    run = autofill.fill(tmp_path, c, _rows(c))
    assert run.matched == set() and downloads == []
    assert run.notes == ["VCB 字幕论坛有 2 个对得上的字幕帖，请在「字幕」页选一个"]


def test_a_forum_post_for_another_season_or_source_is_not_used(tmp_path, monkeypatch):
    c = {**series(), "policy": {}}
    get, _, downloads = _forum(
        [("12814", "魔王 2099 第二季 / Maou 2099 Season 2")], ["魔王2099 SC.zip"]
    )
    monkeypatch.setattr(network, "_read", get)
    assert autofill.fill(tmp_path, c, _rows(c)).matched == set() and downloads == []

    other = {**series(), "id": "web-rows", "policy": {}}
    get, _, downloads = _forum([("12814", "魔王 2099 / Maou 2099")], ["魔王2099 BDRip SC.zip"])
    monkeypatch.setattr(network, "_read", get)
    # 追番收的 WEB：标明 BD 的字幕包时间轴多半不一样，不用。
    assert autofill.fill(tmp_path, other, _rows(other, "web")).matched == set()
    assert downloads == []


# ---- 喵萌奶茶屋 ----


def _nekomoe_pack():
    return packed(
        files=[
            (f"[Nekomoe kissaten][Maou 2099][{i:02d}][1080p][JPSC].srt", episode(i))
            for i in range(1, 13)
        ]
    )


@pytest.mark.parametrize(("tier", "expected"), [("bdrip", "BD"), ("web", "Web")])
def test_a_group_package_named_for_this_season_and_source_is_used(
    tmp_path, monkeypatch, tier, expected
):
    c = {**series(2), "id": "group-" + tier, "policy": {}}
    names = [
        "Maou-2099_S1_BD_JPSC.zip",
        "Maou-2099_S2_BD_JPSC.zip",
        "Maou-2099_S2_Web_JPCH.zip",
        "Maou-2099_Movie_BD_JPCH.zip",
    ]
    get, downloads = _group(names, {n: _nekomoe_pack() for n in names})
    monkeypatch.setattr(network, "_read", get)

    run = autofill.fill(tmp_path, c, _rows(c, tier))
    assert run.matched == {t["key"] for t in c["targets"]}
    assert downloads == [f"Maou-2099_S2_{expected}_{'JPSC' if expected == 'BD' else 'JPCH'}.zip"]
    assert {i["source"] for i in pool(tmp_path, c) if i.get("season_matched")} == {"nekomoe"}
    assert _chosen(tmp_path, c, "S02E05")["key"] == "S02E05"


# ---- 后台排期 ----


def _app(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock)
    return app, TestClient(app), clock


def _missing(library, keys=("S01E01", "S01E02"), version="v1"):
    work = {"provider": "tmdb", "kind": "tv", "source_id": "900001", "title": "星轨档案"}
    targets = [{"key": f"S01E{i:02d}", "season": 1, "episode": i} for i in range(1, 13)]
    c = library.create(work, "aired", targets, {"season_pack": True})
    _report(library, c["id"], keys, version)
    return c["id"]


def _report(library, cid, keys, version="v1"):
    rows = [
        {
            "key": f"S01E{i:02d}",
            "source": f"/media/S01E{i:02d}.mkv",
            "tier": "bdrip",
            "version_id": version,
            "subtitle_satisfied": f"S01E{i:02d}" not in keys,
            "waived": False,
        }
        for i in range(1, 13)
    ]
    with library.store.tx() as run:
        run(
            "UPDATE collections SET report=?,next_run=?,lease=NULL WHERE id=?",
            (json.dumps({"rows": rows}), library.now() + 3600, cid),
        )


def _fake_fill(calls, matched=()):
    def fill(folder, c, rows, tried=()):
        calls.append(({r["key"] for r in rows}, list(tried)))
        run = autofill._Run(c, rows, tried)
        if matched:
            run.matched = set(matched)
            run.packs = ["VCB 字幕论坛「星轨档案 SC.zip」"]
        run.new_tries = ["pack-1"]
        return run

    return fill


def test_the_scanner_checks_a_collection_then_waits_until_something_changes(tmp_path):
    app, client, clock = _app(tmp_path)
    library, filler = app.state.library, app.state.subtitle_autofill
    cid = _missing(library)
    calls = []
    filler.fill = _fake_fill(calls, matched={"S01E01", "S01E02"})

    # 演示模式不连外网：什么都不查。
    assert filler.run_once() is None and calls == []
    detail = client.get(f"/api/collections/{cid}").json()["subtitle_autofill"]
    assert detail["state"] == "unsupported" and "演示模式" in detail["text"]
    filler.in_demo = True
    detail = client.get(f"/api/collections/{cid}").json()["subtitle_autofill"]
    assert detail["state"] == "queued" and "排队中" in detail["text"]

    saved = filler.run_once()
    assert saved["state"] == "found" and calls == [({"S01E01", "S01E02"}, [])]
    assert saved["message"] == "从VCB 字幕论坛「星轨档案 SC.zip」对上 2 集，正在选用"
    # 交给入库流程选用：片单马上重新整理，日志里留一条。
    row = library.store.one("SELECT next_run FROM collections WHERE id=?", (cid,))
    assert row["next_run"] == 0
    log = client.get("/api/activity").json()["items"]
    assert any(e["label"] == "自动补全整季字幕" for e in log)

    # 没变化：三天内不再查。
    _report(library, cid, ("S01E01", "S01E02"))
    assert filler.run_once() is None and len(calls) == 1
    # 换了版本（新下载、洗版）就提前再查，带上试过的包。
    _report(library, cid, ("S01E01", "S01E02"), version="v2")
    assert filler.run_once()["state"] == "found"
    assert calls[-1] == ({"S01E01", "S01E02"}, ["pack-1"])
    # 三天后照常再查一次。
    filler.fill = _fake_fill(calls)
    _report(library, cid, ("S01E01", "S01E02"), version="v2")
    clock.advance(autofill.CHECK_INTERVAL + 1)
    nothing = filler.run_once()
    assert nothing["state"] == "none" and "暂时没有" in nothing["message"]
    detail = client.get(f"/api/collections/{cid}").json()["subtitle_autofill"]
    assert detail["text"] == nothing["message"] and detail["enabled"] is True

    # 「立即查找」：马上再排一次。
    queued = client.post(f"/api/collections/{cid}/subtitle-packs/auto")
    assert queued.status_code == 200 and queued.json()["state"] == "queued"
    assert filler.run_once()["state"] == "none" and len(calls) == 4


def test_the_scanner_skips_what_it_cannot_or_need_not_fill(tmp_path):
    app, client, _ = _app(tmp_path)
    library, filler = app.state.library, app.state.subtitle_autofill
    filler.in_demo = True
    calls = []
    filler.fill = _fake_fill(calls)
    full = _missing(library, keys=())
    detail = client.get(f"/api/collections/{full}").json()["subtitle_autofill"]
    assert detail["text"] == ""

    cid = _missing(library)
    assert client.put("/api/settings", json={"subtitle_pack_autofill": False}).status_code == 200
    assert filler.run_once() is None and calls == []
    detail = client.get(f"/api/collections/{cid}").json()["subtitle_autofill"]
    assert detail["enabled"] is False and detail["text"] == "自动补全整季字幕包没有开启"

    assert client.put("/api/settings", json={"subtitle_pack_autofill": True}).status_code == 200
    client.post(f"/api/collections/{cid}/pause")
    assert filler.run_once() is None and calls == []


# ---- 认领作品恢复补字幕 ----


def test_waivers_written_at_adoption_are_lifted_once(tmp_path):
    app, client, _ = _app(tmp_path)
    library = app.state.library
    cid = _missing(library)
    with database(library.folder) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/a.mkv", dest="/a.mkv", version_id="adopted-1"
        )
        ledger.record_installed_version(
            db, cid, "S01E02", source="/b.mkv", dest="/b.mkv", transfer_id="t1",
            version_id="washed-2",
        )
    decisions = {"waivers_v2": {"S01E01": ["adopted-1"], "S01E02": ["washed-2"]}}
    with library.store.tx() as run:
        run("UPDATE collections SET decisions=? WHERE id=?", (json.dumps(decisions), cid))
        library.log(run, cid, "adopted", "从 Plex 认领 12 集，文件保持原样")

    assert autofill.lift_adoption_waivers(library) == 1
    # 认领登记的那一版不再标「不再补字幕」；洗版换上之后用户自己标的不动。
    assert library.collection(cid)["decisions"]["waivers_v2"] == {"S01E02": ["washed-2"]}
    assert any(
        e["label"] == "认领作品恢复补字幕" for e in client.get("/api/activity").json()["items"]
    )
    # 只做一次。
    decisions = {"waivers_v2": {"S01E01": ["adopted-1"]}}
    with library.store.tx() as run:
        run("UPDATE collections SET decisions=? WHERE id=?", (json.dumps(decisions), cid))
    assert autofill.lift_adoption_waivers(library) == 0
    assert library.collection(cid)["decisions"]["waivers_v2"] == {"S01E01": ["adopted-1"]}


def test_group_package_preview_still_works_with_season_matching(tmp_path, monkeypatch):
    """手动预览喵萌的包：现在也按这一季对集，结果和以前一样能直接确认。"""
    c = {**series(2), "id": "preview-group", "policy": {}, "decisions": {}, "report": {}}
    name = "Maou-2099_S2_BD_JPSC.zip"
    get, _ = _group([name], {name: _nekomoe_pack()})
    monkeypatch.setattr(network, "_read", get)
    from backend.media import pack_review

    staged = pack_review.staged_collection(c, ["nekomoe", name])
    address = pack_sources.GROUP_PREFIX + name
    label, result = pack_sources.get_package(tmp_path, staged, "nekomoe", "", address)
    assert label == name and len(result["items"]) == 12
    assert {i["key"] for i in result["items"]} == {t["key"] for t in c["targets"]}
    # 预览不进这张片单的候选。
    assert pool(tmp_path, c) == []


def test_archive_name_with_underscores_carries_its_season(tmp_path):
    from backend.media.subtitles import import_subtitles

    c = {**series(2), "id": "underscore", "policy": {}}
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for i in range(1, 13):
            z.writestr(f"[Maou 2099][{i:02d}][JPSC].srt", episode(i))
    result = import_subtitles(
        tmp_path, c, "Maou-2099_S2_BD_JPSC.zip", raw.getvalue(), "nekomoe", {"attribution": "喵萌奶茶屋"}
    )
    assert sum(bool(i.get("season_matched")) for i in result["items"]) == 12
