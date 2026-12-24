"""目标冲突：新下载的文件要放的位置上已经有别的文件时，由用户选留哪一个。"""

from pathlib import Path

import pytest
from fastapi import HTTPException
from media_fixtures import (  # noqa: F401
    ASS,
    WORK,
    _file,
    _run,
    _targets,
    media_library,
)

from backend.media import conflicts, publish, workflow
from backend.media.core import MediaError
from backend.media.subtitles import database as operations_db
from backend.schemas import responses as rs

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def readable(monkeypatch):
    streams = [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
        {"codec_type": "subtitle", "index": 1, "tags": {"language": "zh-Hans"}},
    ]
    monkeypatch.setattr(conflicts, "probe", lambda path, cfg: {"streams": streams})


def _web(lib, key, transfer="tr_new", data=None):
    name = f"[New] Hoshi Archive - {key} [WEB-DL 1080p]"
    return _file(lib, name + ".mkv", data or f"new-{key}".encode(), transfer, "web", name)


def _order(lib, *keys, pack="new", work=WORK):
    return lib.create(work, "aired", _targets(*keys), {"preview": False, "pack": pack})


def _occupied(lib, *keys):
    """一张片单和它的下载，目标位置上都先有了别的工具放的文件。"""
    c = _order(lib, *keys)
    assets = [_web(lib, k) for k in keys]
    cfg = lib._config_for(c)
    rows = workflow.build_plan(lib.folder, cfg, c, assets)["rows"]
    dests = [Path(r["destination"]) for r in rows]
    for dest in dests:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"old " + dest.name.encode())
    return c, assets, dests


def _items(lib, c, key=None):
    c = lib.collection(c["id"])
    items = conflicts.compare(lib.folder, lib._config_for(c), c, key)
    rs.ConflictList.model_validate({"items": items})
    return items


def _choose(lib, c, action, items):
    names = ("source_identity", "existing_identity")
    return lib.decide(c["id"], action, {"conflicts": [{n: i[n] for n in names} for i in items]})


def _log(lib, c):
    return [
        r["detail"]
        for r in lib.store.all(
            "SELECT detail FROM audit WHERE collection_id=? AND action='version_chosen' ORDER BY rowid",
            (c["id"],),
        )
    ]


def test_chosen_download_replaces_only_the_file_in_its_way(lib):
    c, assets, dests = _occupied(lib, "S01E01", "S01E02")
    season = dests[0].parent
    subtitle = dests[0].with_suffix(".zh-Hans.ass")
    subtitle.write_text(ASS, encoding="utf-8")
    extra = season / "Other" / "NCOP1.mkv"
    extra.parent.mkdir()
    extra.write_bytes(b"old extra")
    plan, result, _, _ = _run(lib, c, assets)
    assert [r["status"] for r in plan["rows"]] == ["target_conflict"] * 2
    assert not result["published"]

    items = _items(lib, c)
    assert [i["keys"] for i in items] == [["S01E01"], ["S01E02"]]
    assert items[0]["removes"] == sorted([str(dests[0]), str(subtitle)])
    [shown] = _items(lib, c, "S01E01")
    assert shown["incoming"]["subtitles"] == ["zh-Hans"] and shown["incoming"]["height"] == 1080
    assert shown["existing"]["sidecars"] == ["zh-Hans"] and shown["incoming"]["sidecars"] == []
    assert shown["existing"]["size"] == dests[0].stat().st_size
    assert shown["existing"]["managed"] is False

    # 只选了第一集：第二集还停在冲突，旧特典也不跟着删。
    _choose(lib, c, "replace_existing", items[:1])
    _, result, after, _ = _run(lib, c, assets)
    assert result["published"] == ["S01E01"] and not result["issues"]
    assert dests[0].read_bytes() == b"new-S01E01" and not subtitle.exists()
    assert dests[1].read_bytes().startswith(b"old") and extra.read_bytes() == b"old extra"
    assert [r["status"] for r in after["rows"]] == ["published", "target_conflict"]
    assert _log(lib, c) == [
        "S01E01 选择换成新下载的版本，等待入库",
        "S01E01 换成了新下载的版本，删除 2 个旧文件",
    ]
    _choose(lib, c, "replace_existing", _items(lib, c))
    _, _, after, report = _run(lib, c, assets)
    assert [r["status"] for r in after["rows"]] == ["published"] * 2 and report["complete"]
    assert extra.exists()


def test_failed_write_puts_the_old_file_back(lib, monkeypatch):
    c, assets, [dest] = _occupied(lib, "S01E01")
    _run(lib, c, assets)
    old = dest.read_bytes()
    _choose(lib, c, "replace_existing", _items(lib, c))

    def full(*args):
        assert not dest.exists()  # 旧文件已经移开。
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(publish, "_publish_files", full)
        _, result, _, _ = _run(lib, c, assets)
    assert [i["key"] for i in result["issues"]] == ["S01E01"]
    assert dest.read_bytes() == old


def test_kept_file_is_registered_and_the_download_stops_competing(lib):
    c, assets, [dest] = _occupied(lib, "S01E01")
    _run(lib, c, assets)
    old = dest.read_bytes()
    _choose(lib, c, "keep_existing", _items(lib, c))
    for _ in range(2):
        plan, result, after, report = _run(lib, c, assets)
        assert not result["issues"] and not result["written"] and not result["replaced"]
        row = after["rows"][0]
        assert row["status"] == "published" and row["source"] == str(dest)
        assert "conflict" not in row and report["complete"]
    assert dest.read_bytes() == old and Path(assets[0]["path"]).is_file()
    assert _items(lib, c) == []


def test_choice_lapses_when_either_file_changes(lib):
    c, assets, dests = _occupied(lib, "S01E01", "S01E02")
    _run(lib, c, assets)
    items = _items(lib, c)
    dests[1].write_bytes(b"changed before the choice")
    # 一处变了，整批都不记。
    for action in ("replace_existing", "keep_existing"):
        with pytest.raises(HTTPException) as refused:
            _choose(lib, c, action, items)
        assert refused.value.status_code == 409
    assert not _log(lib, c)

    _choose(lib, c, "replace_existing", items[:1])
    dests[0].write_bytes(b"changed after the choice")
    _, result, after, _ = _run(lib, c, assets)
    assert not result["replaced"] and after["rows"][0]["status"] == "target_conflict"
    assert dests[0].read_bytes() == b"changed after the choice"


@pytest.mark.parametrize("forgotten", [False, True], ids=["tracked", "forgotten"])
def test_replacing_a_file_this_app_wrote_for_another_order(lib, forgotten):
    owner = _order(lib, "S01E01", pack="old")
    name = "[Old] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    old = [
        _file(lib, name + ".mkv", b"old", "tr_old", "web", name),
        _file(lib, "SPs/NCOP1.mkv", b"old extra", "tr_old", "web", name),
    ]
    old_plan, _, _, _ = _run(lib, owner, old)
    dest = Path(old_plan["rows"][0]["destination"])
    extra = dest.parent / "Other" / "NCOP1.mkv"
    assert dest.read_bytes() == b"old" and extra.is_file()
    if forgotten:  # 只剩写入回执，没有哪张片单还登记着它。
        with lib.store.tx() as run:
            run("UPDATE collections SET state='deleted' WHERE id=?", (owner["id"],))
        with operations_db(lib.folder) as db:
            db.execute("DELETE FROM episode_versions")
            db.execute("DELETE FROM published")

    c = _order(lib, "S01E01")
    assets = [_web(lib, "S01E01")]
    _run(lib, c, assets)
    [item] = _items(lib, c)
    assert item["existing"]["managed"] is not forgotten
    _choose(lib, c, "replace_existing", [item])
    _, result, after, _ = _run(lib, c, assets)
    assert result["published"] == ["S01E01"] and after["rows"][0]["status"] == "published"
    _run(lib, c, assets)
    assert dest.read_bytes() == b"new-S01E01" and extra.read_bytes() == b"old extra"
    if not forgotten:
        # 旧片单不再争这一集，片源照实记成 WEB。
        _, again, web_after, _ = _run(lib, owner, old)
        row = web_after["rows"][0]
        assert row["status"] == "replaced" and row["tier"] == "web" and not again["written"]
        assert dest.read_bytes() == b"new-S01E01"


def test_files_that_cannot_be_chosen_say_why(lib, monkeypatch):
    owner = _order(lib, "S01E01", pack="old")
    name = "[Old] Hoshi Archive - S01E01 [WEB-DL 1080p]"
    plan, _, _, _ = _run(lib, owner, [_file(lib, name + ".mkv", b"old", "tr_old", "web", name)])
    dest = Path(plan["rows"][0]["destination"])
    c = _order(lib, "S01E01")
    assets = [_web(lib, "S01E01")]
    _run(lib, c, assets)

    # 旧文件还装着新下载没有的一集。
    with operations_db(lib.folder) as db:
        db.execute(
            """INSERT INTO episode_versions(id, collection, target, dest, state)
               VALUES('v2', ?, 'S01E02', ?, 'installed')""",
            (owner["id"], str(dest)),
        )
    [item] = _items(lib, c)
    assert "还包含 S01E02" in item["replace_blocked"] and item["keep_blocked"] is None

    # 归另一部作品的片单管。
    with operations_db(lib.folder) as db:
        db.execute("DELETE FROM episode_versions WHERE id='v2'")
    with lib.store.tx() as run:
        run("UPDATE collections SET ordering='dvd' WHERE id=?", (owner["id"],))
    [item] = _items(lib, c)
    assert "《Hoshi Archive》管理" in item["replace_blocked"] and item["keep_blocked"]

    # 入库后被人改过：不能替换，可以保留。
    with lib.store.tx() as run:
        run("UPDATE collections SET ordering='aired' WHERE id=?", (owner["id"],))
    dest.unlink()
    dest.write_bytes(b"edited by hand")
    _run(lib, c, assets)
    [item] = _items(lib, c)
    assert "被改动过" in item["replace_blocked"] and item["keep_blocked"] is None
    with pytest.raises(HTTPException, match="被改动过"):
        _choose(lib, c, "replace_existing", [item])
    assert dest.read_bytes() == b"edited by hand"

    # 现有文件已经坏了：保留它，这一集就两头落空。
    def broken(path, cfg):
        raise MediaError("PROBE_FAILED", "ffprobe 未能读取媒体轨道")

    monkeypatch.setattr(conflicts, "probe", broken)
    with pytest.raises(HTTPException, match="已经损坏"):
        _choose(lib, c, "keep_existing", [item])


def test_replacement_comparison_surfaces_fps_channels_and_subtitles(lib, monkeypatch):
    from backend.media import plan_summary

    c, assets, [dest] = _occupied(lib, "S01E01")
    old_sub = dest.with_suffix(".ja.ass")
    old_sub.write_text(ASS, encoding="utf-8")
    incoming_path = Path(assets[0]["path"])

    old_streams = [
        {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
            "avg_frame_rate": "24/1",
        },
        {
            "codec_type": "audio",
            "codec_name": "aac",
            "channels": 2,
            "channel_layout": "stereo",
            "tags": {"language": "jpn"},
        },
        {"codec_type": "subtitle", "index": 2, "tags": {"language": "jpn"}},
    ]
    new_streams = [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 1920,
            "height": 1080,
            "avg_frame_rate": "24000/1001",
        },
        {
            "codec_type": "audio",
            "codec_name": "flac",
            "channels": 6,
            "channel_layout": "5.1(side)",
            "tags": {"language": "jpn"},
        },
        {"codec_type": "subtitle", "index": 2, "tags": {"language": "zh-Hans"}},
        {"codec_type": "subtitle", "index": 3, "tags": {"language": "jpn"}},
    ]

    def fake_probe(path, cfg):
        streams = new_streams if Path(path) == incoming_path else old_streams
        return {"streams": streams}

    monkeypatch.setattr(conflicts, "probe", fake_probe)
    monkeypatch.setattr(plan_summary, "probe", fake_probe)

    _run(lib, c, assets)
    [shown] = _items(lib, c, "S01E01")
    assert shown["existing"]["fps"] == 24.0
    assert shown["incoming"]["fps"] == 23.976
    assert shown["existing"]["audio_channels"] == ["2.0"]
    assert shown["incoming"]["audio_channels"] == ["5.1"]
    assert "5.1" in shown["incoming"]["audio"][0]
    assert shown["existing"]["subtitles"] == ["ja"]
    assert shown["incoming"]["subtitles"] == ["zh-Hans", "ja"]
    assert shown["existing"]["sidecars"] == ["ja"]

    # 入库预览汇总同样携带旧版与新版的帧率、声道和字幕语言。
    summary = plan_summary.summarize(
        {
            "rows": [{"key": "S01E01", "published": False}],
            "files": [
                {
                    "kind": "video",
                    "key": "S01E01",
                    "source": str(incoming_path),
                    "destination": str(dest),
                    "replaces": [{"dest": str(dest), "files": [str(dest), str(old_sub)]}],
                }
            ],
            "extras": [],
        },
        lib._config_for(c),
    )
    rs.PlanSummary.model_validate(summary)
    rep = summary["replacements"][0]
    assert rep["old"][0]["tracks"]["fps"] == 24.0
    assert rep["old"][0]["tracks"]["audio_channels"] == ["2.0"]
    assert rep["old"][0]["tracks"]["subtitle_languages"] == ["ja"]
    assert rep["tracks"]["fps"] == 23.976
    assert rep["tracks"]["audio_channels"] == ["5.1"]
    assert rep["tracks"]["subtitle_languages"] == ["zh-Hans", "ja"]


def test_old_files_left_in_place_are_listed_and_replaced_one_by_one(lib):
    """外部整理的 MP4 整季：新文件没有识别为 BD，不会自动换掉，预览里要列出来由人选。"""
    c = _order(lib, "S01E01", "S01E02")
    assets = [_web(lib, k) for k in ("S01E01", "S01E02")]
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, assets)
    season = Path(plan["rows"][0]["destination"]).parent
    season.mkdir(parents=True)
    old = [season / f"[Old] Hoshi Archive - {k}.mp4" for k in ("S01E01", "S01E02")]
    for path in old:
        path.write_bytes(b"old " + path.name.encode())
    subtitles = [p.with_suffix(".zh-Hans.ass") for p in old]
    for path in subtitles:
        path.write_text(ASS, encoding="utf-8")
    extra = season / "Other" / "NCOP1.mkv"
    extra.parent.mkdir()
    extra.write_bytes(b"old extra")

    def listed():
        preview = lib.preview(c["id"])
        items = preview["summary"]["library_files"]
        rs.PlanSummary.model_validate(preview["summary"])
        return {i["key"]: i for i in items}

    def choose(item, replace=True):
        names = ("path", "identity", "source_identity")
        pick = {**{n: item[n] for n in names}, "replace": replace}
        return lib.decide(c["id"], "replace_files", {"replacements": [pick]})

    lib.compute = _computed(lib, c, assets)
    with pytest.raises(HTTPException) as refused:
        choose({"path": str(old[0]), "identity": "x", "source_identity": "y"})
    assert refused.value.status_code == 409  # 还没有预览可选。
    before = listed()
    assert [before[k]["path"] for k in sorted(before)] == [str(p) for p in old]
    assert all(not i["replaced"] and i["selectable"] and "BD" in i["reason"] for i in before.values())
    assert before["S01E01"]["subtitles"] == [subtitles[0].name]

    # 选过以后文件又变了：整批不动，重新预览再选。
    old[0].write_bytes(b"changed after the preview")
    with pytest.raises(HTTPException) as refused:
        choose(before["S01E01"])
    assert refused.value.status_code == 409
    choose(listed()["S01E01"])
    after = listed()
    assert (after["S01E01"]["replaced"], after["S01E02"]["replaced"]) == (True, False)
    assert old[0].exists()  # 只是预览，还没有写入。

    _, result, _, _ = _run(lib, c, assets)
    assert sorted(result["published"]) == ["S01E01", "S01E02"] and not result["issues"]
    assert not old[0].exists() and not subtitles[0].exists()
    assert old[1].exists() and subtitles[1].exists() and extra.read_bytes() == b"old extra"


def _computed(lib, c, assets):
    """预览用的整理结果，下载清单换成测试给的文件。"""

    def compute(collection):
        cfg = lib._config_for(collection)
        plan = workflow.build_plan(
            lib.folder, cfg, collection, assets, collection["decisions"]
        )
        return cfg, {"transfers": [], "assets": assets}, plan, []

    return compute
