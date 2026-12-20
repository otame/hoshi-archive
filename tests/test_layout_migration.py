import errno
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend.media import layout_migration as layout
from backend.media.core import MediaError, stamp, token
from backend.media.publish import _path_key
from backend.media.subtitles import database

pytestmark = pytest.mark.integration


@pytest.fixture
def saved(tmp_path):
    root = tmp_path / "TV"
    src = tmp_path / "downloads"
    src.mkdir()
    cfg = {"tv_root": str(root), "download_root": str(src), "mode": "live"}
    show = root / "Dr. Show (2024) {tmdb-42}"
    collection = {
        "id": "c",
        "work": {
            "kind": "tv",
            "title": "Dr. Show",
            "year": 2024,
            "provider": "tmdb",
            "source_id": "42",
        },
        "targets": [
            {"season": 1, "episode": 1, "key": "S01E01"},
            {"season": 2, "episode": 1, "key": "S02E01"},
        ],
    }

    def register(rel, key=None, *, copied=False):
        dst = show / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        source = src / str(len(list(src.iterdir())))
        source.write_text(rel, encoding="utf-8")
        if copied:
            shutil.copyfile(source, dst)
        else:
            os.link(source, dst)
        with database(tmp_path) as db:
            db.execute(
                "INSERT INTO writes VALUES(?,?,?,'done')",
                (_path_key(dst), str(source), token(stamp(source))),
            )
            if key:
                db.execute(
                    "INSERT INTO published VALUES('c',?,?,?)",
                    (key, str(source), str(dst)),
                )
        return source, dst

    return (tmp_path, cfg, collection), show, register


def test_move_and_restore_only_owned_paths_across_seasons(saved):
    args, show, register = saved
    source, first = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    _, merged = register(
        "Season 02/Dr. Show (2024) - S02E01-E02.mkv", "S02E01", copied=True
    )
    with database(args[0]) as db:
        db.execute(
            "INSERT INTO published SELECT collection,'S02E02',source,dest FROM published WHERE target='S02E01'"
        )
    _, sub = register("Season 01/Subtitles/Dr. Show (2024) - S01E01.123abcd.zh.ass")
    _, op1 = register("Season 01/Other/NCOP.mkv")
    _, op2 = register("Season 02/Other/NCOP.mkv")
    _, sc = register("Season 02/Other/NCOP.zh.srt")
    unknown = first.parent / "Dr. Show (2024) - S01E01.user.srt"
    unknown.write_text("mine")
    source.unlink()  # Retired torrent. The original hardlink inode verifies the legacy file.
    preview = layout.migrate_layout(*args)
    assert preview["count"] == 6 and all(
        Path(f["old"]).exists() and not Path(f["new"]).exists()
        for f in preview["files"]
    )
    assert layout.migrate_layout(*args, apply=True) == preview
    dest = {Path(f["old"]): Path(f["new"]) for f in preview["files"]}
    assert dest[first] == show / "S01/S01E01 - Dr. Show (2024).mkv"
    assert dest[merged] == show / "S02/S02E01-E02 - Dr. Show (2024).mkv"
    assert dest[sub] == show / "S01/Subtitles/S01E01 - Dr. Show (2024).123abcd.zh.ass"
    assert dest[op1] == show / "S01/Other/NCOP.mkv"
    assert dest[op2] == show / "S02/Other/NCOP.mkv"
    assert dest[sc] == dest[op2].with_suffix(".zh.srt")
    assert all(not old.exists() and new.is_file() for old, new in dest.items())
    assert unknown.exists() and not merged.parent.exists()
    with database(args[0]) as db:
        assert {r[0] for r in db.execute("SELECT dest FROM published")} == {
            str(dest[first]),
            str(dest[merged]),
        }
        assert {r[0] for r in db.execute("SELECT dest FROM writes")} == {
            _path_key(p) for p in dest.values()
        }
    assert layout.migrate_layout(*args, apply=True)["count"] == 0
    assert layout.rollback_layout(*args, apply=True)["count"] == 6
    assert all(old.is_file() and not new.exists() for old, new in dest.items())
    assert layout.rollback_layout(*args, apply=True)["count"] == 0


def test_conflicts_prevent_all_layout_changes(saved):
    args, show, register = saved
    _, old = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    _, sub = register("Season 01/Dr. Show (2024) - S01E01.zh.srt")
    collision = show / "S01/S01E01 - Dr. Show (2024).zh.srt"
    collision.parent.mkdir()
    collision.write_text("user-owned")
    with pytest.raises(MediaError, match="目标已有其他内容"):
        layout.migrate_layout(*args, apply=True)
    assert old.is_file() and sub.is_file() and collision.read_text() == "user-owned"
    assert not collision.with_suffix("").with_suffix(".mkv").exists()
    collision.unlink()
    old.unlink()
    old.write_text("replaced")
    with pytest.raises(MediaError, match="无法用记录"):
        layout.migrate_layout(*args, apply=True)
    assert sub.is_file() and old.read_text() == "replaced"


def test_volume_without_hardlinks_uses_no_replace_rename(saved, monkeypatch):
    args, show, register = saved
    _, old = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    original = stamp(old)

    def no_hardlinks(*_):
        raise OSError(errno.EOPNOTSUPP, "unsupported")

    monkeypatch.setattr(os, "link", no_hardlinks)
    layout.migrate_layout(*args, apply=True)
    assert not old.exists()
    assert stamp(show / "S01/S01E01 - Dr. Show (2024).mkv") == original
    layout.rollback_layout(*args, apply=True)
    assert stamp(old) == original


def test_same_stem_different_extension_keeps_the_season_subtitles_together(saved):
    args, _, register = saved
    _, op1 = register("Season 01/Other/NCOP.mkv")
    _, op2 = register("Season 02/Other/NCOP.mp4")
    _, sub1 = register("Season 01/Other/NCOP.zh.srt")
    _, sub2 = register("Season 02/Other/NCOP.zh.srt")
    moved = {
        Path(r["old"]): Path(r["new"])
        for r in layout.migrate_layout(*args, apply=True)["files"]
    }
    assert moved[op1].stem == moved[op2].stem
    assert moved[op1].parent.parent.name == "S01"
    assert moved[op2].parent.parent.name == "S02"
    assert moved[sub1] == moved[op1].with_suffix(".zh.srt")
    assert moved[sub2] == moved[op2].with_suffix(".zh.srt")


def test_overlapping_orders_only_move_episodes_and_extras_owned_by_this_one(saved):
    args, _, register = saved
    _, old1 = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    _, old2 = register("Season 01/Dr. Show (2024) - S01E02.mkv", "S01E02")
    _, sub1 = register("Season 01/Dr. Show (2024) - S01E01.zh.srt")
    _, sub2 = register("Season 01/Dr. Show (2024) - S01E02.zh.srt")
    _, op1 = register("Season 01/Other/NCOP.mkv")
    _, op2 = register("Season 01/Other/NCOP2.mkv")
    _, op1sub = register("Season 01/Other/NCOP.zh.srt")
    with database(args[0]) as db:
        db.execute("UPDATE published SET collection='paused' WHERE target='S01E02'")
        db.execute(
            "INSERT INTO published SELECT 'shared',target,source,dest FROM published WHERE target='S01E01'"
        )
    args[2]["report"] = {"extras": [{"destination": str(op1), "published": True}]}
    assert {
        Path(r["old"]) for r in layout.migrate_layout(*args, apply=True)["files"]
    } == {old1, sub1, op1, op1sub}
    assert all(p.is_file() for p in (old2, sub2, op2))
    with database(args[0]) as db:
        assert (
            len(
                {
                    row[0]
                    for row in db.execute(
                        "SELECT dest FROM published WHERE target='S01E01'"
                    )
                }
            )
            == 1
        )


def prior_receipt(data, show, old, new, *, owner="c", done=True):
    with database(data) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS layout_moves(old TEXT PRIMARY KEY,new TEXT UNIQUE,collection TEXT,"
            "show_root TEXT,signature TEXT,done INTEGER)"
        )
        db.execute(
            "INSERT INTO layout_moves VALUES(?,?,?,?,?,?)",
            (
                str(old),
                str(new),
                owner,
                _path_key(show),
                json.dumps(stamp(new if done else old)),
                done,
            ),
        )


def test_completed_previous_release_only_moves_its_season_extras_and_rolls_back(saved):
    args, show, register = saved
    source, ep = register("S01/S01E01 - Dr. Show (2024).mkv", "S01E01")
    _, ep_sub = register("S01/S01E01 - Dr. Show (2024).zh.srt")
    extra_src, extra = register("Other/NCOP.mkv", copied=True)
    _, sub = register("Other/NCOP.zh.srt")
    _, foreign = register("Other/Foreign.mkv")
    prior_receipt(args[0], show, show / "Season 01/Dr. Show (2024) - S01E01.mkv", ep)
    prior_receipt(args[0], show, show / "Season 01/Other/NCOP.mkv", extra)
    prior_receipt(args[0], show, show / "Season 01/Other/NCOP.zh.srt", sub)
    prior_receipt(
        args[0], show, show / "Season 01/Other/Foreign.mkv", foreign, owner="paused"
    )
    untouched = {p: stamp(p) for p in (ep, ep_sub, foreign, source)}
    extra_src.unlink()  # Retired copy: the older library-inode receipt still verifies it.
    user = extra.parent / "User.mkv"
    user.write_bytes(b"owned by user")
    preview = layout.migrate_layout(*args)
    assert {Path(m["old"]) for m in preview["files"]} == {extra, sub}
    assert layout.migrate_layout(*args, apply=True) == preview
    assert (show / "S01/Other/NCOP.zh.srt").is_file()
    assert layout.migrate_layout(*args, apply=True)["count"] == 0
    assert layout.rollback_layout(*args, apply=True)["count"] == 2
    assert not (show / "S01/Other").exists() and extra.exists() and sub.exists()
    assert layout.rollback_layout(*args, apply=True)["count"] == 0
    assert all(stamp(p) == expected for p, expected in untouched.items())
    assert user.read_bytes() == b"owned by user"
    with database(args[0]) as db:
        assert (
            db.execute("SELECT count(*) FROM layout_moves WHERE done=1").fetchone()[0]
            == 4
        )


def test_root_extras_without_prior_journal_need_season_evidence(saved):
    args, show, register = saved
    _, op = register("Other/Opening.mkv")
    _, sc = register("Other/Opening.zh.srt")
    _, menu = register("Other/Menu.mkv")
    _, menu_sc = register("Other/Menu.zh.srt")
    _, shared = register("Other/Global.mkv")
    args[2]["report"] = {
        "extras": [
            {
                "destination": str(op),
                "relative": "Release/Season 02/NCOP.mkv",
                "published": True,
            },
            {
                "destination": str(menu),
                "relative": "Season 01/NCMenu.mkv",
                "published": True,
                "extra_season": None,
            },
            {
                "destination": str(shared),
                "relative": "S01-S02/Extras/Bonus.mkv",
                "published": True,
            },
        ]
    }
    assert {
        Path(m["old"]) for m in layout.migrate_layout(*args, apply=True)["files"]
    } == {op, sc}
    assert (show / "S02/Other/Opening.zh.srt").is_file()
    assert all(p.is_file() for p in (menu, menu_sc, shared))
    assert layout.migrate_layout(*args)["count"] == 0


def test_reports_from_different_orders_cannot_claim_a_shared_unlabelled_extra(saved):
    args, show, register = saved
    data, cfg, collection = args
    _, shared = register("Other/NCOP.mkv")
    _, sub = register("Other/NCOP.zh.srt")
    _, first = register("Other/OP1.mkv")
    _, second = register("Other/OP2.mkv")
    collection["targets"] = [{"season": 1, "episode": 1, "key": "S01E01"}]

    def entry(path):
        return {"destination": str(path), "relative": path.name, "published": True}

    collection["report"] = {"extras": [entry(shared), entry(first)]}
    with closing(sqlite3.connect(data / "library.sqlite3")) as db, db:
        db.execute("CREATE TABLE collections(id,library_root,work,targets,report)")
        db.execute(
            "INSERT INTO collections VALUES(?,?,?,?,?)",
            (
                "paused",
                cfg["tv_root"],
                json.dumps(collection["work"]),
                json.dumps([{"season": 2, "episode": 1, "key": "S02E01"}]),
                json.dumps({"extras": [entry(shared), entry(second)]}),
            ),
        )
    assert layout.migrate_layout(*args, apply=True)["files"] == [
        {"old": str(first), "new": str(show / "S01/Other/OP1.mkv")}
    ]
    assert all(p.is_file() for p in (shared, sub, second))


def test_show_to_season_user_conflicting_subtitle_prevents_every_write(saved):
    args, show, register = saved
    args[2]["targets"] = args[2]["targets"][:1]
    _, ep = register("Other/NCOP.mkv")
    _, sc = register("Other/NCOP.zh.srt")
    conflict = show / "S01/Other/NCOP.zh.srt"
    conflict.parent.mkdir(parents=True)
    conflict.write_bytes(b"user subtitle")
    with pytest.raises(MediaError, match="目标已有其他内容"):
        layout.migrate_layout(*args, apply=True)
    assert ep.is_file() and sc.is_file()
    assert (
        not (conflict.parent / ep.name).exists()
        and conflict.read_bytes() == b"user subtitle"
    )


def test_resume_older_interruption_before_planning_this_upgrade(saved):
    args, show, register = saved
    _, old = register("Season 01/Other/NCOP.mkv")
    mid = show / "Other/NCOP.mkv"
    prior_receipt(args[0], show, old, mid, done=False)
    mid.parent.mkdir()
    os.link(
        old, mid
    )  # nas8 stopped between linking the new name and retiring the old one.
    pending = layout.migrate_layout(*args)
    assert pending["resumed_previous"] and pending["count"] == 1
    assert layout.migrate_layout(*args, apply=True) == pending
    assert mid.is_file() and not old.exists()
    assert layout.rollback_layout(*args)["count"] == 0
    rest = layout.migrate_layout(*args, apply=True)
    assert rest["files"] == [{"old": str(mid), "new": str(show / "S01/Other/NCOP.mkv")}]
    assert layout.rollback_layout(*args, apply=True)["count"] == 1
    assert mid.is_file() and not old.exists()


@pytest.mark.parametrize("roll_back", [False, True])
def test_interrupted_layout_is_recoverable_without_sources(
    saved, monkeypatch, roll_back
):
    args, _, register = saved
    src, old = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    src.unlink()
    _, sub = register("Season 01/Dr. Show (2024) - S01E01.zh.srt")
    preview = layout.migrate_layout(*args)
    with monkeypatch.context() as patch:
        unlink = Path.unlink

        def fail_second_file(path, *args, **kwargs):
            if path == sub:
                raise OSError(errno.EACCES, "testing", str(path))
            return unlink(path, *args, **kwargs)

        patch.setattr(Path, "unlink", fail_second_file)
        with pytest.raises(MediaError, match="可重试"):
            layout.migrate_layout(*args, apply=True)
    assert all(Path(f["new"]).is_file() for f in preview["files"])
    if roll_back:
        layout.rollback_layout(*args, apply=True)
        assert old.exists() and sub.exists()
        assert not any(Path(f["new"]).exists() for f in preview["files"])
    else:
        assert layout.migrate_layout(*args, apply=True) == preview
        assert not old.exists() and not sub.exists()
