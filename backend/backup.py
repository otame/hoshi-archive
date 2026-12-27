"""备份所有 SQLite 数据库和恢复所需的文件。应用运行时也可以执行。

    python -m backend.backup <目标文件夹> [--state <状态文件夹>]

状态文件夹默认取 ANIMEBD_STATE，没有设置时为 .state（容器里是 /state）。应用的数据在其中的
live 文件夹（见 backend/app.py 的 create_app），备份到 <目标文件夹>/live/ 下，保持原来的
相对路径，最后写入 manifest.json。下文把它叫作模式文件夹：离线测试环境的数据在同级的 demo
文件夹里，存在时一并备份；更早版本留下的 showcase 文件夹不备份。

数据库用 SQLite 的在线备份 API 复制：以只读方式打开原库，一次性复制所有页面，得到的是
某一时刻已提交内容的一致快照，WAL 中尚未合并的内容也包括在内，应用不用停。每个副本随后
执行 PRAGMA integrity_check。每个库各自一致；多个库之间不是同一时刻的快照，要得到完全
同步的一组文件，请在没有整理任务进行时备份，或先停止应用。

除数据库外还会复制：

* artwork/：网页上传的 Logo 和横幅图，catalog.sqlite3 里的封面设置引用它们。
* media/subtitles/：字幕池文件，media/operations.sqlite3 里的字幕记录引用它们。
* tracking-demo-state.json：离线测试环境模拟 RSS 更新的进度。

不备份：

* 百度网盘连接 baidu-connection/openlist.json 和 115 连接 openlist.json。恢复后在「设置 → 下载与字幕 → 115 云下载 · OpenList」中重新配置。
* U2 直连会话 u2-session.json。恢复后在「设置 → 下载与字幕 → U2 分享园」中重新登录。
* 媒体库和下载目录。媒体在 ANIMEBD_MEDIA_DIR（容器里是 /data），请另行备份；离线测试
  环境状态文件夹里的 Movies、TV Shows、downloads 是程序生成的样例文件。
* TLS 证书。它们不在模式文件夹里（宿主机上的 ./tls 或只读挂载的 /state/tls），
  内网 CA 的私钥请另行妥善保存。
* 可以重建的缓存：登录页壁纸由目录数据现算；目录元数据缓存在 catalog.sqlite3 里，
  随库一起备份。
* 写到一半的临时文件和数据库的 -wal/-shm 文件（已提交的内容已在副本里）。artwork/ 和
  media/subtitles/ 都是按内容哈希命名的文件池，写入时先写临时文件（tmp*、*.part）再改名，
  所以这两个文件夹只复制符合文件池命名规则的文件。
* 列出之后、复制之前被应用删掉的文件：照常完成备份，在 manifest 的 skipped 里列出。

以只读方式备份 WAL 库时，SQLite 可能在原库旁留下空的 -wal/-shm 文件，下次应用写库后会
自动清理。以 root 运行（例如 docker compose exec）而应用以普通账户运行时，先切换到应用的
运行账户再读写（见 drop_root）：root 照着那个账户能改动的路径建目录、复制文件，可能被符号
链接引到别处。所以目标文件夹要让这个账户能写入，新建的文件也归它所有。

目标文件夹必须不存在或为空，也不能放在模式文件夹里。

不提供恢复命令，手动恢复：先停止应用；把状态文件夹里要恢复的模式文件夹整个移开（或删除），
再把备份中同名的模式文件夹复制过去（manifest.json 不用复制）；然后启动应用，旧版本的备份会
自动升级结构（不要恢复较新版本做的备份，见 manifest 的 app_version）。不要把备份直接复制进
原来的模式文件夹覆盖：那里残留的 *-wal/*-shm 文件（应用被强制结束后常见）会被 SQLite 当作
新内容合并进恢复的库，把它损坏。

退出码：0 备份完成；1 无法备份（找不到数据库、目标不可用或读写出错，已写出的内容会删除）；
2 参数错误；3 文件已全部写出，但有数据库副本没有通过完整性检查。
"""

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, db
from .selfupdate.layout import active_version, discard_entry, json_text

# 与 backend/app.py 中 FastAPI(version=...) 一致（测试会核对）。
APP_VERSION = __version__
MANIFEST = "manifest.json"
MODES = ("demo", "live")
# 除数据库外恢复所需的文件和文件夹（相对模式文件夹）。文件夹对应文件池的命名规则，只复制
# 符合规则的文件；写入时用的临时文件（tmp*、*.part）不符合，不会复制。
EXTRA_FILES = {
    # backend/catalog/artwork.py 的 save_upload（_UPLOAD_NAME）
    "artwork": re.compile(r"[a-f0-9]{32}\.(?:png|jpg|webp)"),
    # backend/media/subtitles.py 的 import_subtitles：sha256 + 小写扩展名
    "media/subtitles": re.compile(r"[a-f0-9]{64}\.[a-z0-9]+"),
    "baidu": re.compile(r"baidu-[a-f0-9]{24}\.json"),
    "tracking-demo-state.json": None,
}
TIMEOUT = 30


class BackupError(Exception):
    """无法开始备份；消息直接给用户看。"""


def mode_folders(state):
    return [Path(state) / mode for mode in MODES if (Path(state) / mode).is_dir()]


def databases(folder):
    """模式文件夹里的数据库：已知的在前，其他 *.sqlite3（例如以后新增的库）按名称排在后面。"""
    folder = Path(folder)
    known = [folder / name for name in db.STATE_DATABASES]
    found = [p for p in known if p.is_file()]
    others = set()
    for parent in (folder, folder / "media"):
        if parent.is_dir():
            others.update(
                p for p in parent.glob("*.sqlite3") if p.is_file() and p not in known
            )
    return found + sorted(others)


def _extra_files(folder):
    for name, pattern in EXTRA_FILES.items():
        path = folder / name
        if path.is_symlink():
            continue
        if pattern is None:
            if path.is_file():
                yield path
        elif path.is_dir():
            for item in sorted(path.iterdir()):
                if pattern.fullmatch(item.name) and item.is_file() and not item.is_symlink():
                    yield item


def _skipped(folder, copied):
    """没有备份的条目（相对模式文件夹），写进 manifest 方便核对。

    只展开含有已备份文件的文件夹（文件池里没复制的临时文件也会列出）；数据库的 -wal/-shm
    和没有可备份文件的文件池不列出。
    """
    covered, ignored = set(), {Path(name) for name in EXTRA_FILES}
    for path in copied:
        rel = path.relative_to(folder)
        covered.update([rel, *rel.parents])
        ignored.update(rel.with_name(rel.name + s) for s in ("-wal", "-shm", "-journal"))
    skipped = []

    def visit(parent):
        for entry in sorted((folder / parent).iterdir()):
            rel = entry.relative_to(folder)
            if rel in covered:
                if entry.is_dir() and not entry.is_symlink():
                    visit(rel)
            elif rel not in ignored:
                skipped.append(rel.as_posix())

    visit(Path("."))
    return skipped


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _schema_version(conn):
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
    ).fetchone():
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return {"alembic": row[0] if row else None}
    return {"user_version": conn.execute("PRAGMA user_version").fetchone()[0]}


def copy_database(source, target):
    """在线备份一个库，再检查副本；返回 (完整性检查结果, 结构版本)。"""
    src = db.connect(source, readonly=True, timeout=TIMEOUT, row_factory=None)
    try:
        dst = db.connect(target, timeout=TIMEOUT, row_factory=None)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    # 副本以读写方式打开检查：关闭时 SQLite 会删掉它的 -wal/-shm，主文件不变。
    check = db.connect(target, timeout=TIMEOUT, row_factory=None)
    try:
        rows = [str(row[0]) for row in check.execute("PRAGMA integrity_check")]
        version = _schema_version(check)
    finally:
        check.close()
    return ("ok" if rows == ["ok"] else "; ".join(rows[:20])), version


def _check_target(state, dest):
    target = dest.resolve()
    for mode in MODES:
        if target.is_relative_to((state / mode).resolve()):
            raise BackupError(f"备份不能放在数据文件夹里：{dest}")
    if dest.exists() and not dest.is_dir():
        raise BackupError(f"目标不是文件夹：{dest}")
    if dest.is_dir() and any(dest.iterdir()):
        raise BackupError(f"目标文件夹不是空的：{dest}")


def _publish(staging, dest, manifest):
    if any(item != staging for item in dest.iterdir()):
        raise BackupError(f"目标文件夹不是空的：{dest}")
    with ExitStack() as rollback:
        for folder in staging.iterdir():
            target = dest / folder.name
            files = [(item.relative_to(staging), item.lstat()) for item in folder.rglob("*")]
            before = folder.lstat()
            folder.rename(target)
            rollback.callback(discard_entry, target, before)
            for path, identity in sorted(files):
                rollback.callback(discard_entry, dest / path, identity)
        path = dest / MANIFEST
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            try:
                handle.write(json_text(manifest))
                handle.flush()
            finally:
                rollback.callback(discard_entry, path, os.fstat(handle.fileno()))
        rollback.pop_all()


def drop_root(state):
    """以 root 运行时切换到应用的运行账户，返回切换到的 (uid, gid)；没有切换时返回 None。

    应用的运行账户由模式文件夹（live，以及测试环境的 demo）的所有者判断：应用自己建这些文件夹，
    容器以非 root 运行时入口脚本还会把整个状态卷交给 PUID:PGID。只看状态文件夹本身不可靠：
    它可能是用户在宿主机上建的、root 建的符号链接，或者 root 所有但对应用的组可写。

    * 模式文件夹归同一个非 root 账户：切换过去。这个账户能改动模式文件夹里的路径，root
      照着路径读写时可能被换成指向别处的符号链接；切换之后备份只能做应用自己能做的事，
      新建的文件也自然归它所有。
    * 全归 root：应用本来就以 root 运行，没有更低权限的账户需要防，照旧以 root 备份。
    * 所有者不一致：无法判断以谁的身份备份才安全，抛出 BackupError，什么都不写。
    """
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    owners = {}
    for mode in MODES:
        try:
            owners[mode] = os.lstat(Path(state) / mode)
        except OSError:
            continue  # 没有这种模式的数据；一个都没有时 backup() 会报「没有找到数据库」。
    uids = {st.st_uid for st in owners.values()}
    if not uids or uids == {0}:
        return None
    if len(uids) > 1:
        listed = "，".join(f"{mode} 归 {st.st_uid}:{st.st_gid}" for mode, st in owners.items())
        raise BackupError(
            f"状态文件夹里各模式文件夹的所有者不一致（{listed}），无法判断以哪个账户备份。"
            "重启容器会把状态卷交给 PUID:PGID；不用容器时请手动统一所有者后再备份"
        )
    # 组取第一个模式文件夹的；所有者相同时，组不同也不影响这个账户读写。
    first = next(iter(owners.values()))
    uid, gid = first.st_uid, first.st_gid
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    return uid, gid


def _human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def backup(state, dest, *, log=print):
    """把状态文件夹 state 备份到 dest，返回写入的 manifest。

    找不到数据库或目标不可用时抛出 BackupError，什么都不写；复制途中出错时删掉已写出的
    内容再抛出原来的异常。完整性检查没通过不算出错，结果记在 manifest 里。
    """
    state = Path(state)
    dest = Path(dest)
    plan = [(folder, databases(folder)) for folder in mode_folders(state)]
    if not any(found for _, found in plan):
        raise BackupError(f"没有找到数据库：{state}")
    _check_target(state, dest)
    dest = dest.absolute()
    created = not dest.exists()
    dest.mkdir(mode=0o700, parents=True, exist_ok=not created)
    try:
        # 在目标下暂存，兼容只能写入该挂载点、不能写其父目录的备份账户。
        with tempfile.TemporaryDirectory(dir=dest, prefix=".hoshi-backup-") as folder:
            staging = Path(folder)
            manifest = _snapshot(state, plan, staging, log)
            _publish(staging, dest, manifest)
            return manifest
    except BaseException:
        if created:
            with suppress(OSError):
                dest.rmdir()
        raise


def _snapshot(state, plan, dest, log):
    entries, skipped = [], {}
    for folder, found in plan:
        for source in found:
            rel = source.relative_to(state)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            integrity, version = copy_database(source, target)
            size = target.stat().st_size
            entries.append(
                {
                    "path": rel.as_posix(),
                    "source": str(source.resolve()),
                    "type": "sqlite",
                    "size": size,
                    "sha256": _sha256(target),
                    "integrity": integrity,
                    "schema": version,
                }
            )
            log(
                f"已备份 {rel.as_posix()}（{_human(size)}，"
                + ("完整性检查通过）" if integrity == "ok" else "完整性检查未通过）")
            )
        copied, vanished = [], []
        for source in list(_extra_files(folder)):
            rel = source.relative_to(state)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(source, target)
            except FileNotFoundError:
                if source.exists():
                    raise
                # 列出之后被应用删掉了（例如清理文件池），不再需要备份。
                target.unlink(missing_ok=True)
                vanished.append(source.relative_to(folder).as_posix())
                log(f"已跳过 {rel.as_posix()}：复制前已被删除")
                continue
            copied.append(source)
            entries.append(
                {
                    "path": rel.as_posix(),
                    "source": str(source.resolve()),
                    "type": "file",
                    "size": target.stat().st_size,
                    "sha256": _sha256(target),
                }
            )
        if copied:
            log(f"已复制 {folder.name} 中的 {len(copied)} 个其他文件")
        skipped[folder.name] = list(
            dict.fromkeys([*_skipped(folder, [*found, *copied]), *vanished])
        )
    return {
        "format": 1,
        # 应用内更新过时，数据由槽位里的版本使用，不一定是执行这条命令的版本。
        "app_version": active_version(state, APP_VERSION),
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "state_dir": str(state.resolve()),
        "modes": [folder.name for folder, _ in plan],
        "files": entries,
        "skipped": skipped,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="python -m backend.backup",
        description="备份所有 SQLite 数据库和恢复所需的文件，应用运行时也可以执行。",
    )
    ap.add_argument("dest", help="备份写到这个文件夹，必须不存在或为空")
    ap.add_argument(
        "--state",
        default=os.environ.get("ANIMEBD_STATE") or ".state",
        help="状态文件夹，默认取 ANIMEBD_STATE，没有设置时为 .state",
    )
    args = ap.parse_args(argv)
    try:
        switched = drop_root(args.state)
    except BackupError as exc:
        sys.exit(str(exc))
    except OSError as exc:
        sys.exit(f"无法从 root 切换到应用的运行账户：{exc}")
    hint = ""
    if switched:
        uid, gid = switched
        hint = f"（已从 root 切换到应用的运行账户 {uid}:{gid}，它需要能读取状态文件夹、写入目标文件夹）"
    try:
        manifest = backup(args.state, args.dest)
    except BackupError as exc:
        sys.exit(str(exc))
    except (OSError, sqlite3.Error) as exc:
        sys.exit(f"备份失败：{exc}{hint}")
    files = manifest["files"]
    bad = [f["path"] for f in files if f["type"] == "sqlite" and f["integrity"] != "ok"]
    count = sum(f["type"] == "sqlite" for f in files)
    total = _human(sum(f["size"] for f in files))
    if bad:
        print(
            f"备份已写入 {args.dest}，但这些数据库没有通过完整性检查：{'、'.join(bad)}。"
            "请检查原数据库，不要只依赖这份备份。",
            file=sys.stderr,
        )
        sys.exit(3)
    print(
        f"备份完成：{args.dest}（{count} 个数据库，{len(files) - count} 个其他文件，共 {total}）"
    )


if __name__ == "__main__":
    main()
