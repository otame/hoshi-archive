"""Publish a verified episode remux without modifying download files or foreign media."""

import json
import os
from contextlib import contextmanager
from pathlib import Path

from .core import MediaError, confined, stamp, token
from .episode_audio import mux_episode
from .publish import _path_key, _validate_destination, same_content, staging_directory
from .subtitles import database


def _conflict():
    raise MediaError("TARGET_CONFLICT", "目标视频与登记的入库文件不符，已保留现有文件")


def _owned(db, cid, dst, src):
    owners = db.execute(
        "SELECT collection,source FROM published WHERE dest=?", (str(dst),)
    ).fetchall()
    return bool(owners) and all(
        row["collection"] == cid and row["source"] in {str(src), str(dst)}
        for row in owners
    )


def _owned_original(db, cid, dst, src):
    writer = db.execute(
        "SELECT * FROM writes WHERE dest=?", (_path_key(dst),)
    ).fetchone()
    return (
        _owned(db, cid, dst, src)
        and writer
        and writer["phase"] == "done"
        and writer["source"] in {str(src), str(dst)}
        and writer["identity"] == token(stamp(Path(writer["source"])))
        and same_content(src, dst)
    )


def mux_status(db, cid, src, dst, audio):
    """Return the verified summary for a current file, or None for a pending remux."""
    if not dst.exists():
        return None
    if not dst.is_file() or dst.is_symlink():
        _conflict()
    receipt = db.execute(
        "SELECT * FROM episode_mux WHERE dest=? AND output=?",
        (_path_key(dst), token(stamp(dst))),
    ).fetchone()
    if receipt:
        if receipt["source"] != str(src) and src != dst:
            _conflict()
        previous = json.loads(receipt["audio"])
        wanted = {a["path"]: a["stamp"] for a in audio}
        if src == dst or (
            receipt["video"] == token(stamp(src))
            and all(previous.get(p) == s for p, s in wanted.items())
        ):
            return json.loads(receipt["summary"])
        if not wanted or not _owned(db, cid, dst, src):
            _conflict()
        if previous.keys() - wanted.keys():
            raise MediaError(
                "AUDIO_FILE_UNAVAILABLE",
                "重新合并前需要原先已合入的外挂音轨，已保留媒体库成品",
            )
    elif not audio or not _owned_original(db, cid, dst, src):
        _conflict()
    return None


@contextmanager
def _stage_lock(staging, dst):
    # The OS releases this per-destination lock even after a worker crash. The
    # next attempt can then safely reclaim an interrupted, potentially large MKV.
    name = token(_path_key(dst))
    lock = staging / (name + ".mux.lock")
    if lock.is_symlink():
        _conflict()
    with lock.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MediaError("MUX_IN_PROGRESS", "另一个任务正在合并此集音轨") from exc
        part = staging / (name + ".mux.part")
        if part.is_symlink():
            _conflict()
        part.unlink(missing_ok=True)
        try:
            yield part
        finally:
            part.unlink(missing_ok=True)


def _check_inputs(src, op, roots):
    for path, expected in [
        (src, op["stamp"]),
        *((a["path"], a["stamp"]) for a in op["audio"]),
    ]:
        path = Path(path)
        if (
            path != confined(path, roots)
            or not path.is_file()
            or stamp(path) != expected
        ):
            raise MediaError("STALE_PLAN", "视频或外挂音频已变化，请重新预览")


def _check_prior(db, cid, src, dst, prior, root):
    if not prior:
        return None
    path = Path(prior["path"])
    _validate_destination(path, root)
    if path.with_suffix(".mkv") != dst or path == dst:
        _conflict()
    if not path.exists():
        return path if _owned(db, cid, path, src) else None
    if stamp(path) != prior["stamp"] or not _owned_original(db, cid, path, src):
        _conflict()
    return path


def publish_mux(data_dir, config, cid, root, roots, op):
    src, dst = Path(op["source"]), Path(op["destination"])
    audio = op["audio"]
    prior = op.get("prior_video")

    def check(db):
        _validate_destination(dst, root)
        return mux_status(db, cid, src, dst, audio)

    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        if (
            check(db)
            and not prior
            and db.execute(
                """SELECT 1 FROM writes WHERE dest=? AND identity=? AND phase='done'""",
                (_path_key(dst), token(stamp(dst))),
            ).fetchone()
        ):
            return
        _check_prior(db, cid, src, dst, prior, root)
    _check_inputs(src, op, roots)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _validate_destination(dst, root)
    staging = staging_directory(dst, root, config, 0)
    with _stage_lock(staging, dst) as part:
        with database(data_dir) as db:
            summary = check(db)
        if not summary:
            if not audio:
                raise MediaError("AUDIO_FILE_UNAVAILABLE", "缺少生成此集所需的外挂音频")
            required = op["stamp"][2] + sum(a["stamp"][2] for a in audio)
            staging_directory(dst, root, config, required)
            summary = mux_episode(src, [Path(a["path"]) for a in audio], part, config)
            with part.open("rb+") as stream:
                os.fsync(stream.fileno())
            signature = token(stamp(part))
            # Persist the identity before installing the new inode. A restart
            # between the filesystem operation and SQL commit can recognize it.
            with database(data_dir) as db:
                db.execute(
                    "INSERT OR REPLACE INTO episode_mux VALUES(?,?,?,?,?,?)",
                    (
                        _path_key(dst),
                        signature,
                        str(src),
                        token(op["stamp"]),
                        json.dumps({a["path"]: a["stamp"] for a in audio}),
                        json.dumps(summary),
                    ),
                )
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _check_inputs(src, op, roots)
            old = _check_prior(db, cid, src, dst, prior, root)
            if not check(db):
                if not part.is_file():
                    _conflict()
                if dst.exists():
                    os.replace(part, dst)
                else:
                    from .layout_migration import _new_name

                    _new_name(part, dst)
                # The no-replace fallback can leave two links to the same file.
                # Retire the private link before committing a completed receipt.
                part.unlink(missing_ok=True)
            db.execute(
                "INSERT OR REPLACE INTO writes VALUES(?,?,?,'done')",
                (_path_key(dst), str(src), token(stamp(dst))),
            )
            if old:
                old.unlink(missing_ok=True)
                db.execute("DELETE FROM writes WHERE dest=?", (_path_key(old),))
                db.execute(
                    "UPDATE published SET dest=? WHERE collection=? AND dest=?",
                    (str(dst), cid, str(old)),
                )
            db.execute(
                "DELETE FROM episode_mux WHERE dest=? AND output<>?",
                (_path_key(dst), token(stamp(dst))),
            )
