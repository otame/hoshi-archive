"""Publish a verified episode remux without modifying download files or foreign media."""

import json
import os
from contextlib import contextmanager
from pathlib import Path

from .core import MediaError, confined, same_stamp, stamp, stamp_tokens, token
from .episode_audio import mux_episode
from .publish import (
    _copy_lock,
    _path_key,
    _validate_destination,
    same_content,
    staging_directory,
)
from .staging import claim, consumed
from .subtitles import database


def _conflict():
    raise MediaError("TARGET_CONFLICT", "目标视频与登记的入库文件不符，已保留现有文件")


def _owned(db, cid, dst, src):
    owners = db.execute(
        "SELECT collection,source FROM published WHERE dest=?", (str(dst),)
    ).fetchall()
    if cid is None:
        # Extras can be shared by several orders. Their owner is the source
        # recorded by the extra-name reservation, once publishing has finished.
        return (
            not owners
            and db.execute(
                "SELECT 1 FROM writes WHERE dest=? AND source=? AND phase='done'",
                (_path_key(dst), str(src)),
            ).fetchone()
            is not None
        )
    return bool(owners) and all(
        row["collection"] == cid and row["source"] in {str(src), str(dst)}
        for row in owners
    )


def _owned_original(db, cid, dst, src):
    writer = db.execute(
        "SELECT * FROM writes WHERE dest=?", (_path_key(dst),)
    ).fetchone()
    if not (
        _owned(db, cid, dst, src)
        and writer
        and writer["phase"] == "done"
        and writer["source"] in {str(src), str(dst)}
    ):
        return False
    ident_ok = writer["identity"] in stamp_tokens(dst) or (
        Path(writer["source"]).is_file()
        and writer["identity"] in stamp_tokens(Path(writer["source"]))
    )
    return ident_ok and same_content(src, dst)


def mux_status(db, cid, src, dst, audio):
    """Return the verified summary for a current file, or None for a pending remux."""
    if not dst.exists():
        return None
    if not dst.is_file() or dst.is_symlink():
        _conflict()
    receipt = db.execute(
        "SELECT * FROM episode_mux WHERE dest=? AND output IN (?,?)",
        (_path_key(dst), *stamp_tokens(dst)),
    ).fetchone()
    if receipt:
        if receipt["source"] != str(src) and src != dst:
            _conflict()
        previous = json.loads(receipt["audio"])
        wanted = {a["path"]: a["stamp"] for a in audio}
        if src == dst or (
            receipt["video"] in stamp_tokens(src)
            and all(same_stamp(previous.get(p), s) for p, s in wanted.items())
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


def _adopt_identity(db, dst, src=None):
    """Rewrite receipts that still contain a device number before it changes."""
    if not dst.is_file() or dst.is_symlink():
        return
    current, legacy = stamp_tokens(dst)
    key = _path_key(dst)
    db.execute(
        "UPDATE OR REPLACE episode_mux SET output=? WHERE dest=? AND output=?",
        (current, key, legacy),
    )
    db.execute(
        "UPDATE writes SET identity=? WHERE dest=? AND identity=?",
        (current, key, legacy),
    )
    if src is not None and src != dst and src.is_file() and not src.is_symlink():
        src_current, src_legacy = stamp_tokens(src)
        db.execute(
            "UPDATE episode_mux SET video=? WHERE dest=? AND video=?",
            (src_current, key, src_legacy),
        )


@contextmanager
def stage_lock(staging, name):
    # The OS releases this per-destination lock even after a worker crash. The
    # next attempt can then safely reclaim an interrupted, potentially large MKV.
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


def check_prior(db, cid, src, dst, prior, root):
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


def write_mux(src, audio, part, config):
    """Make the remux in a private file. Returns the summary for its receipt."""
    summary = mux_episode(src, audio, part, config)
    with part.open("rb+") as stream:
        os.fsync(stream.fileno())
    return summary


def _record_receipt(data_dir, op, signature, summary):
    """Persist the identity before installing the new inode. A restart between the
    filesystem operation and SQL commit can recognize it."""
    with database(data_dir) as db:
        db.execute(
            "INSERT OR REPLACE INTO episode_mux VALUES(?,?,?,?,?,?)",
            (
                _path_key(Path(op["destination"])),
                signature,
                str(Path(op["source"])),
                token(op["stamp"]),
                json.dumps({a["path"]: a["stamp"] for a in op["audio"]}),
                json.dumps(summary),
            ),
        )


def _install(db, cid, root, roots, op, part, staged=None):
    """Give the finished remux its place and retire what it replaces, in the caller's
    transaction. `staged` is set when the staging thread made `part`."""
    src, dst = Path(op["source"]), Path(op["destination"])
    _check_inputs(src, op, roots)
    old = check_prior(db, cid, src, dst, op.get("prior_video"), root)
    _validate_destination(dst, root)
    if not mux_status(db, cid, src, dst, op["audio"]):
        if staged is not None:
            claim(db, staged)
        elif not part.is_file():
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
        if cid is not None:
            from .ledger import update_installed_dest

            db.execute(
                "UPDATE published SET dest=? WHERE collection=? AND dest=?",
                (str(dst), cid, str(old)),
            )
            update_installed_dest(db, cid, str(old), str(dst))
    db.execute(
        "DELETE FROM episode_mux WHERE dest=? AND output<>?",
        (_path_key(dst), token(stamp(dst))),
    )
    if staged is not None:
        consumed(db, staged)


def publish_mux(data_dir, config, cid, root, roots, op, staged=None):
    """Publish the remux of one video with its external tracks. `staged` is the file the
    staging thread made for this operation; without it the remux is made here."""
    src, dst = Path(op["source"]), Path(op["destination"])
    audio = op["audio"]
    prior = op.get("prior_video")

    def check(db):
        _validate_destination(dst, root)
        return mux_status(db, cid, src, dst, audio)

    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _adopt_identity(db, dst, src)
        if (
            check(db)
            and not prior
            and db.execute(
                """SELECT 1 FROM writes WHERE dest=? AND identity=? AND phase='done'""",
                (_path_key(dst), token(stamp(dst))),
            ).fetchone()
        ):
            return
        check_prior(db, cid, src, dst, prior, root)
    _check_inputs(src, op, roots)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _validate_destination(dst, root)
    if staged is not None:
        _record_receipt(data_dir, op, staged.identity, staged.detail)
        with _copy_lock(staged.path.parent), database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _install(db, cid, root, roots, op, staged.path, staged)
        staged.path.unlink(missing_ok=True)  # Left over when another writer was first.
        return
    staging = staging_directory(dst, root, config, 0)
    with stage_lock(staging, token(_path_key(dst))) as part:
        with database(data_dir) as db:
            summary = check(db)
        if not summary:
            if not audio:
                raise MediaError("AUDIO_FILE_UNAVAILABLE", "缺少生成此集所需的外挂音频")
            required = op["stamp"][2] + sum(a["stamp"][2] for a in audio)
            staging_directory(dst, root, config, required)
            summary = write_mux(src, [Path(a["path"]) for a in audio], part, config)
            _record_receipt(data_dir, op, token(stamp(part)), summary)
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _install(db, cid, root, roots, op, part)
