"""python -m backend.backup：运行中的一致快照、完整性检查、manifest 与拒绝写入的情形。"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup, db, plex
from backend.app import create_app
from backend.catalog import artwork
from backend.catalog.common import db_at
from backend.media.subtitles import database as operations_db
from backend.media.subtitles import import_subtitles
from backend.transfers.store import db as transfer_db

ROOT = Path(__file__).resolve().parents[1]
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
SRT = "1\n00:00:00,100 --> 00:00:01,600\n测试对白。\n".encode()


def _tables(path):
    with closing(db.connect(path, readonly=True, row_factory=None)) as conn:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def _make_state(state):
    """像真实安装一样建出 demo 和 live 两个模式文件夹，并在每个库里写些数据。"""
    versions = set()
    for mode in ("demo", "live"):
        app = create_app(state, mode, start_worker=False)
        versions.add(app.version)
        library = app.state.library
        folder = library.folder
        try:
            with library.store.tx() as run:
                run(
                    "INSERT INTO audit(time, action, detail) VALUES (?,?,?)",
                    ("2026-12-10T00:00:00+00:00", "backup-test", mode),
                )
        finally:
            library.store.engine.dispose()
        with db_at(folder) as conn:
            conn.execute(
                "INSERT INTO artwork_overrides VALUES (?,?,?,?,?,?,?,?)",
                (mode, "tmdb", "tv", "1", "custom", "/a.png", "", 0.0),
            )
        with closing(plex._db(folder)) as conn, conn:
            conn.execute("INSERT INTO meta VALUES ('k', ?)", (mode,))
        with transfer_db(folder, mode) as conn:
            conn.execute("INSERT INTO transfers(id, title) VALUES ('t1', '任务')")
        with operations_db(folder) as conn:
            conn.execute("INSERT INTO subtitles VALUES ('c1', 's1', '{}')")
    demo = state / "demo"
    artwork.save_upload(demo, PNG)
    (demo / "artwork" / "half.png.part").write_bytes(b"partial")
    imported = import_subtitles(demo, {"id": "c1"}, "ep01.chs.srt", SRT)["items"]
    assert len(imported) == 1
    # import_subtitles 写字幕池时用的临时文件（崩溃后会留下）。
    with tempfile.NamedTemporaryFile(dir=demo / "media" / "subtitles", delete=False) as f:
        f.write(SRT[:10])
    (demo / "tracking-demo-state.json").write_text("{}", encoding="utf-8")
    (demo / "media" / "scratch").mkdir()
    return versions.pop()


@pytest.fixture
def state(tmp_path):
    folder = tmp_path / "state"
    _make_state(folder)
    return folder


@pytest.mark.integration
def test_backup_copies_every_database_consistently_while_the_app_writes(tmp_path, capsys):
    state = tmp_path / "state"
    version = _make_state(state)
    (state / "live" / "u2-session.json").write_text('{"cookie":"example=temporary"}', encoding="utf-8")
    library = state / "demo" / "library.sqlite3"
    # 应用正在运行：已提交的内容还在 WAL 里没合并，另一个连接正开着写事务。
    with closing(sqlite3.connect(library)) as committed, closing(
        sqlite3.connect(library, timeout=0)
    ) as writer:
        committed.execute("PRAGMA wal_autocheckpoint=0")
        committed.execute(
            "INSERT INTO audit(time, action, detail) VALUES ('t', 'in-wal', '')"
        )
        committed.commit()
        assert (state / "demo" / "library.sqlite3-wal").stat().st_size > 0
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO audit(time, action, detail) VALUES ('t', 'uncommitted', '')")
        dest = tmp_path / "backups" / "2026-12-10"
        before = datetime.now(UTC).replace(microsecond=0)
        backup.main([str(dest), "--state", str(state)])
        writer.rollback()

    out = capsys.readouterr().out
    assert "备份完成" in out and "完整性检查通过" in out
    assert not (dest / "live" / "u2-session.json").exists()

    expected_dbs = [
        "demo/library.sqlite3",
        "demo/catalog.sqlite3",
        "demo/plex.sqlite3",
        "demo/transfer-demo.sqlite3",
        "demo/media/operations.sqlite3",
        "live/library.sqlite3",
        "live/catalog.sqlite3",
        "live/plex.sqlite3",
        "live/transfer.sqlite3",
        "live/media/operations.sqlite3",
    ]
    # 每个副本都是单独一个文件，没有留下 -wal/-shm。
    assert not [p.name for p in dest.rglob("*") if p.name.endswith(("-wal", "-shm"))]
    for rel in expected_dbs:
        copy = dest / rel
        with closing(sqlite3.connect(copy)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            # 副本保留原来的 WAL 模式，恢复后和原来一样运行。
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert _tables(copy) == _tables(state / rel), rel

    with closing(sqlite3.connect(dest / "demo" / "library.sqlite3")) as conn:
        actions = {r[0] for r in conn.execute("SELECT action FROM audit")}
    assert {"backup-test", "in-wal"} <= actions
    assert "uncommitted" not in actions

    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["app_version"] == version == backup.APP_VERSION
    assert manifest["modes"] == ["demo", "live"]
    assert manifest["state_dir"] == str(state.resolve())
    created = datetime.fromisoformat(manifest["created_at"])
    assert created.utcoffset() == timedelta(0)
    assert before <= created <= datetime.now(UTC) + timedelta(seconds=1)

    written = sorted(
        p.relative_to(dest).as_posix()
        for p in dest.rglob("*")
        if p.is_file()
        and p.name != "manifest.json"
        and not p.name.endswith(("-wal", "-shm"))  # 上面只读打开副本时留下的
    )
    files = {f["path"]: f for f in manifest["files"]}
    assert sorted(files) == written
    for rel, entry in files.items():
        data = (dest / rel).read_bytes()
        assert entry["size"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
        assert entry["source"] == str((state / rel).resolve())
    sqlite_entries = [rel for rel, f in files.items() if f["type"] == "sqlite"]
    assert sqlite_entries == expected_dbs
    assert all(files[rel]["integrity"] == "ok" for rel in sqlite_entries)
    assert set(files["demo/library.sqlite3"]["schema"]) == {"alembic"}
    with closing(sqlite3.connect(state / "demo" / "plex.sqlite3")) as conn:
        plex_version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert files["demo/plex.sqlite3"]["schema"] == {"user_version": plex_version}

    others = sorted(rel for rel, f in files.items() if f["type"] == "file")
    upload = next((state / "demo" / "artwork").glob("*.png"))
    pool = state / "demo" / "media" / "subtitles"
    subtitle = pool / (hashlib.sha256(SRT).hexdigest() + ".srt")
    temporary = next(p for p in pool.iterdir() if p.name.startswith("tmp"))
    assert others == [
        f"demo/artwork/{upload.name}",
        f"demo/media/subtitles/{subtitle.name}",
        "demo/tracking-demo-state.json",
    ]
    assert (dest / "demo" / "artwork" / upload.name).read_bytes() == PNG
    assert (dest / "demo" / "media" / "subtitles" / subtitle.name).read_bytes() == SRT
    # 媒体库和下载目录、写到一半的临时文件都不备份，manifest 里列出跳过的条目。
    assert not (dest / "demo" / "artwork" / "half.png.part").exists()
    assert not (dest / "demo" / "media" / "subtitles" / temporary.name).exists()
    assert {"artwork/half.png.part", f"media/subtitles/{temporary.name}"} <= set(
        manifest["skipped"]["demo"]
    )
    assert not (dest / "demo" / "TV Shows").exists()
    assert set(manifest["skipped"]["demo"]) >= {"Movies", "TV Shows", "downloads", "media/scratch"}
    assert not any(name.endswith(("-wal", "-shm")) for name in manifest["skipped"]["demo"])


@pytest.mark.integration
def test_backup_skips_a_file_deleted_between_listing_and_copying(
    state, tmp_path, monkeypatch, capsys
):
    pool = state / "demo" / "media" / "subtitles"
    gone = pool / (hashlib.sha256(SRT).hexdigest() + ".srt")
    real = backup._extra_files

    def racing(folder):
        items = list(real(folder))
        if gone in items:
            gone.unlink()  # 应用在列出之后、复制之前删掉了它
        return items

    monkeypatch.setattr(backup, "_extra_files", racing)
    dest = tmp_path / "out"
    backup.main([str(dest), "--state", str(state)])

    out = capsys.readouterr().out
    assert f"已跳过 demo/media/subtitles/{gone.name}：复制前已被删除" in out
    assert "备份完成" in out
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    paths = {f["path"] for f in manifest["files"]}
    assert f"demo/media/subtitles/{gone.name}" not in paths
    assert not (dest / "demo" / "media" / "subtitles" / gone.name).exists()
    assert f"media/subtitles/{gone.name}" in manifest["skipped"]["demo"]
    # 其他文件和数据库照常备份。
    assert "demo/tracking-demo-state.json" in paths
    assert len([f for f in manifest["files"] if f["type"] == "sqlite"]) == 10


@pytest.mark.integration
def test_restoring_a_backup_gives_the_same_library(state, tmp_path):
    dest = tmp_path / "backup"
    dest.mkdir()
    with TestClient(create_app(state, "demo", start_worker=False)) as client:
        stamp = client.put("/api/discovery/3303/favorite", json={"favorite": True}).json()["favorited_at"]
        assert stamp
        manifest = backup.backup(state, dest, log=lambda _: None)
    assert (dest / "manifest.json").is_file()
    assert len([f for f in manifest["files"] if f["type"] == "sqlite"]) == 10
    restored = tmp_path / "restored"
    shutil.copytree(dest / "demo", restored / "demo")
    with TestClient(create_app(restored, "demo", start_worker=False)) as client:
        items = client.get("/api/discovery?year=2023&favorite=yes").json()["items"]
        assert [(c["subject_id"], c["favorited_at"]) for c in items] == [(3303, stamp)]
        rows = client.app.state.library.store.all("SELECT action FROM audit WHERE action='backup-test'")
        assert [r["action"] for r in rows] == ["backup-test"]
    with closing(plex._db(restored / "demo")) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='k'").fetchone()[0] == "demo"


@pytest.mark.integration
def test_backup_refuses_a_folder_that_is_not_empty(state, tmp_path):
    dest = tmp_path / "used"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine")
    with pytest.raises(SystemExit) as exc:
        backup.main([str(dest), "--state", str(state)])
    assert exc.value.code == f"目标文件夹不是空的：{dest}"
    assert [p.name for p in dest.iterdir()] == ["keep.txt"]

    target = tmp_path / "a-file"
    target.write_text("x")
    with pytest.raises(SystemExit) as exc:
        backup.main([str(target), "--state", str(state)])
    assert exc.value.code == f"目标不是文件夹：{target}"


@pytest.mark.integration
def test_backup_refuses_to_write_inside_a_mode_folder(state):
    for dest in (state / "demo" / "backups", state / "live"):
        with pytest.raises(SystemExit) as exc:
            backup.main([str(dest), "--state", str(state)])
        assert exc.value.code == f"备份不能放在数据文件夹里：{dest}"
    assert not (state / "demo" / "backups").exists()


@pytest.mark.integration
def test_backup_refuses_when_there_is_no_database(tmp_path):
    (tmp_path / "state" / "demo").mkdir(parents=True)
    with pytest.raises(SystemExit) as exc:
        backup.main([str(tmp_path / "out"), "--state", str(tmp_path / "state")])
    assert exc.value.code == f"没有找到数据库：{tmp_path / 'state'}"
    assert not (tmp_path / "out").exists()


@pytest.mark.integration
@pytest.mark.parametrize("existing", [False, True])
def test_failed_backup_removes_what_it_wrote(state, tmp_path, monkeypatch, existing):
    dest = tmp_path / "out"
    if existing:
        dest.mkdir()
    real = backup.copy_database
    calls = []

    def flaky(source, target):
        calls.append(source)
        if len(calls) == 3:
            raise sqlite3.OperationalError("disk I/O error")
        return real(source, target)

    monkeypatch.setattr(backup, "copy_database", flaky)
    with pytest.raises(SystemExit) as exc:
        backup.main([str(dest), "--state", str(state)])
    assert exc.value.code == "备份失败：disk I/O error"
    if existing:
        assert list(dest.iterdir()) == []
    else:
        assert not dest.exists()


@pytest.mark.integration
def test_failed_backup_preserves_concurrent_writes_to_the_destination(state, tmp_path, monkeypatch):
    dest = tmp_path / "out"
    dest.mkdir()
    unrelated = dest / "family.txt"

    def fail(source, target):
        unrelated.write_text("keep")
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "copy_database", fail)
    with pytest.raises(sqlite3.OperationalError):
        backup.backup(state, dest)
    assert unrelated.read_text() == "keep"
    assert list(dest.iterdir()) == [unrelated]


@pytest.mark.integration
def test_failed_integrity_check_exits_with_code_3(state, tmp_path, monkeypatch, capsys):
    real = backup.copy_database

    def corrupt(source, target):
        integrity, version = real(source, target)
        if source.name == "catalog.sqlite3" and source.parent.name == "live":
            return "*** in database main ***\nPage 3: btree page has bad type", version
        return integrity, version

    monkeypatch.setattr(backup, "copy_database", corrupt)
    dest = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        backup.main([str(dest), "--state", str(state)])
    assert exc.value.code == 3
    err = capsys.readouterr().err
    assert "live/catalog.sqlite3" in err and "没有通过完整性检查" in err
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    entry = next(f for f in manifest["files"] if f["path"] == "live/catalog.sqlite3")
    assert entry["integrity"].startswith("*** in database main ***")


@pytest.mark.integration
def test_module_entry_point_reads_animebd_state(state, tmp_path):
    dest = tmp_path / "cli"
    env = {**os.environ, "ANIMEBD_STATE": str(state)}
    done = subprocess.run(
        [sys.executable, "-m", "backend.backup", str(dest)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert f"备份完成：{dest}" in done.stdout
    assert (dest / "manifest.json").is_file()
    again = subprocess.run(
        [sys.executable, "-m", "backend.backup", str(dest)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert again.returncode == 1
    assert "目标文件夹不是空的" in again.stderr


class _Identity:
    """记录 drop_root 的系统调用，不真的切换身份。"""

    def __init__(self, monkeypatch, euid):
        self.calls = []
        # Windows 上 os 没有这些 Unix 接口，测试也应完整模拟身份切换。
        monkeypatch.setattr(backup.os, "geteuid", lambda: euid, raising=False)
        monkeypatch.setattr(backup.os, "setgroups", lambda g: self.calls.append(("groups", g)), raising=False)
        monkeypatch.setattr(backup.os, "setgid", lambda g: self.calls.append(("gid", g)), raising=False)
        monkeypatch.setattr(backup.os, "setuid", lambda u: self.calls.append(("uid", u)), raising=False)


def _owners(table):
    """让 os.lstat 对 table 里的路径报告指定的 (uid, gid)，其余照常。"""
    real = os.lstat

    def fake(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        uid, gid = table.get(Path(path), (result.st_uid, result.st_gid))
        fields = list(result)
        fields[4], fields[5] = uid, gid
        return os.stat_result(fields)

    return fake


def _state(tmp_path, *modes):
    for mode in modes:
        (tmp_path / mode).mkdir()
    return tmp_path


def test_drop_root_switches_to_the_account_that_owns_the_mode_folders(tmp_path, monkeypatch):
    state = _state(tmp_path, "demo", "live")
    identity = _Identity(monkeypatch, euid=0)
    # 状态文件夹本身归 root（例如 root 建的符号链接、对应用的组可写的文件夹）也照样切换。
    monkeypatch.setattr(backup.os, "lstat", _owners({
        state: (0, 0), state / "demo": (1026, 100), state / "live": (1026, 100),
    }))
    assert backup.drop_root(state) == (1026, 100)
    # 先清附加组、再换组、最后换用户：换了用户之后就没有权限再换组了。
    assert identity.calls == [("groups", []), ("gid", 100), ("uid", 1026)]


def test_drop_root_stays_root_when_the_app_itself_runs_as_root(tmp_path, monkeypatch):
    # PUID=0 时入口脚本不改所有者：状态文件夹可能归宿主机用户，里面的数据归 root。
    state = _state(tmp_path, "demo")
    identity = _Identity(monkeypatch, euid=0)
    monkeypatch.setattr(backup.os, "lstat", _owners({state: (1026, 100), state / "demo": (0, 0)}))
    assert backup.drop_root(state) is None
    assert identity.calls == []


def test_drop_root_does_nothing_when_not_root_or_nothing_to_back_up(tmp_path, monkeypatch):
    identity = _Identity(monkeypatch, euid=1000)
    assert backup.drop_root(_state(tmp_path, "demo")) is None
    identity = _Identity(monkeypatch, euid=0)
    assert backup.drop_root(tmp_path / "missing") is None
    assert identity.calls == []


def test_main_refuses_inconsistent_owners_without_switching_identity_or_writing(tmp_path, monkeypatch):
    state = _state(tmp_path, "demo", "live")
    identity = _Identity(monkeypatch, euid=0)
    monkeypatch.setattr(backup.os, "lstat", _owners({
        state / "demo": (1026, 100), state / "live": (0, 0),
    }))
    dest = tmp_path / "dest"
    with pytest.raises(SystemExit, match="所有者不一致"):
        backup.main([str(dest), "--state", str(state)])
    assert not dest.exists()
    assert identity.calls == []


def test_main_drops_root_before_backing_up(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(backup, "drop_root", lambda state: order.append(("drop", state)) or None)

    def fake_backup(state, dest):
        order.append(("backup", state))
        raise backup.BackupError("停在这里")

    monkeypatch.setattr(backup, "backup", fake_backup)
    with pytest.raises(SystemExit):
        backup.main([str(tmp_path / "dest"), "--state", str(tmp_path)])
    assert order == [("drop", str(tmp_path)), ("backup", str(tmp_path))]


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "Permission denied", "/backups/x"),
        sqlite3.OperationalError("attempt to write a readonly database"),
    ],
)
def test_main_explains_access_errors_after_switching(tmp_path, monkeypatch, error):
    monkeypatch.setattr(backup, "drop_root", lambda state: (1026, 100))

    def denied(state, dest):
        raise error

    monkeypatch.setattr(backup, "backup", denied)
    with pytest.raises(SystemExit) as exit_info:
        backup.main([str(tmp_path / "dest"), "--state", str(tmp_path)])
    message = str(exit_info.value.code)
    assert "1026:100" in message and "读取状态文件夹、写入目标文件夹" in message
