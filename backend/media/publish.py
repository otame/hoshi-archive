"""Publish verified sidecars before videos, without overwriting any existing entry."""

import errno
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..db import readonly_library
from ..settings_ui import settings_path
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    Watched,
    confined,
    digest,
    folded_path,
    progressed,
    rename_new,
    same_stamp,
    stamp,
    stamp_tokens,
    token,
)
from .library_roots import ensure_root
from .subtitles import database


def source_roots(data_dir, config):
    if config.get("mode") == "demo":
        return [Path(data_dir) / "downloads"]
    return [
        config.get("download_root"),
        *(
            m.get("local")
            for m in config.get("path_mappings", [])
            if isinstance(m, dict)
        ),
    ]


def library_root(config, collection):
    # A collection keeps the library it was created in (追番目录 or the Plex library),
    # even when a caller only has the global settings at hand.
    field = "movie_root" if collection["work"]["kind"] == "movie" else "tv_root"
    raw = collection.get("library_root") or config.get(field)
    if not raw:
        raise MediaError("LIBRARY_ROOT", f"请在{settings_path(field)}填写对应的媒体库目录", field=field)
    return Path(raw).resolve()


# Keyed by resolved path plus stat identity so filesystems without unique inodes
# (exFAT, FAT32, some SMB/FUSE shares) can never collide across distinct files.
_digests = OrderedDict()
# Clones made by copy_to_staging(): identity of the clone -> identity of its source.
_clones = OrderedDict()
# The `verified` table: destination -> (its identity, source, identity of the source). After
# a restart it spares reading both files in full again while neither has changed.
_verified = {}
_digests_lock = threading.Lock()


def _identity(path):
    st = path.stat()
    return str(Path(path).resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _remember(cache, key, value):
    with _digests_lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > 8192:
            cache.popitem(last=False)


def _digest(path):
    key = _identity(path)
    with _digests_lock:
        if key in _digests:
            _digests.move_to_end(key)
            return _digests[key]
    value = digest(path)
    if _identity(path) == key:
        _remember(_digests, key, value)
    return value


def _follow_rename(before, dst):
    """Keep what was verified under the old name. A rename does not touch the content, so
    the same inode, size and time under the new name need no second read of the file."""
    try:
        after = _identity(dst)
    except OSError:
        return
    if after[1:] != before[1:]:
        return
    for cache in (_digests, _clones):
        with _digests_lock:
            value = cache.get(before)
        if value is not None:
            _remember(cache, after, value)


def load_verified(data_dir):
    with database(data_dir) as db:
        rows = db.execute("SELECT dest,identity,source,source_identity FROM verified").fetchall()
    with _digests_lock:
        _verified.update((dest, tuple(known)) for dest, *known in rows)


def _verified_pair(ours, theirs):
    """What `verified` holds for a file and its copy, given their identities. The device is
    left out: its number can change with every mount."""
    return token([0, *theirs[2:]]), ours[0], token([0, *ours[2:]])


def _known_same(ours, theirs):
    with _digests_lock:
        if _clones.get(theirs) == ours:
            return True
        known = _verified.get(folded_path(theirs[0]))
    return known is not None and known == _verified_pair(ours, theirs)


def _remember_verified(db, src, dst):
    """Store that `dst` was just found to be a copy of `src`. A hard link needs no record."""
    if src.samefile(dst):
        return
    key, pair = _path_key(dst), _verified_pair(_identity(src), _identity(dst))
    with _digests_lock:
        if _verified.get(key) == pair:
            return
        _verified[key] = pair
    db.execute("INSERT OR REPLACE INTO verified VALUES(?,?,?,?)", (key, *pair))


def remember_copy(src, copy):
    """Note a copy that was verified earlier, as its stored identity shows."""
    _remember(_clones, _identity(copy), _identity(src))


def _same_samples(src, dest, size):
    # 同一时间刻度内的等长改写不会改变文件身份。暂存副本首次交付时再核对
    # 开头、中间和结尾，每端最多读取 12 KiB，避免对大文件做第二次全量读取。
    block = 4096
    with src.open("rb", buffering=0) as source, dest.open("rb", buffering=0) as copy:
        if size <= 3 * block:
            data = source.read(size)
            return len(data) == size and data == copy.read(size)
        for offset in (0, (size - block) // 2, size - block):
            source.seek(offset)
            copy.seek(offset)
            data = source.read(block)
            if len(data) != block or data != copy.read(block):
                return False
    return True


def _same_bytes(src, dst):
    """Byte-for-byte comparison that never consults the digest or receipt caches."""
    with src.open("rb") as source, dst.open("rb") as copy:
        while block := source.read(1024 * 1024):
            if block != copy.read(len(block)):
                return False
        return not copy.read(1)


def matches_product(db, source, destination, *, full=False):
    """Recheck a stamped copy without relying on a cached digest after an edit.

    FFmpeg output is deliberately different. In that case bind both the output
    and this particular video or soundtrack to the completed mux receipt.
    """
    src, dst = Path(source), Path(destination)
    try:
        if src.is_symlink() or dst.is_symlink() or not src.is_file() or not dst.is_file():
            return False
        size = src.stat().st_size
        if size == dst.stat().st_size and _same_samples(src, dst, size):
            return not full or src.samefile(dst) or _same_bytes(src, dst)
        mux = db.execute(
            "SELECT source,video,audio FROM episode_mux WHERE dest=? AND output IN (?,?)",
            (_path_key(dst), *stamp_tokens(dst)),
        ).fetchone()
        if not mux:
            return False
        if mux["source"] == str(src):
            return mux["video"] in stamp_tokens(src)
        return same_stamp(json.loads(mux["audio"]).get(str(src)), stamp(src))
    except OSError:
        return False


def same_content(src, dest, *, staged=False):
    try:
        if not dest.is_file() or dest.is_symlink():
            return False
        if src.samefile(dest):
            return True
        ours, theirs = _identity(src), _identity(dest)
        if ours[3] != theirs[3]:
            return False
        if _known_same(ours, theirs):
            return not staged or _same_samples(src, dest, ours[3])
        return _digest(src) == _digest(dest)
    except FileNotFoundError:
        return False


def _path_key(path):
    return folded_path(path.resolve())


_active_dir_cache = threading.local()


@contextmanager
def _with_dir_cache(cache):
    previous = getattr(_active_dir_cache, "cache", None)
    _active_dir_cache.cache = cache
    try:
        yield cache
    finally:
        _active_dir_cache.cache = previous


def _dir_entries(directory):
    dir_cache = getattr(_active_dir_cache, "cache", None)
    if dir_cache is not None:
        try:
            st = os.stat(directory)
            marker = (st.st_dev, st.st_ino, st.st_mtime_ns)
        except OSError:
            marker = None
        cached = dir_cache.get(directory)
        if marker is not None and cached is not None and cached[0] == marker:
            return cached[1], cached[2]
    else:
        marker = None
    by_folded = defaultdict(list)
    symlinks = []
    with os.scandir(directory) as siblings:
        for existing in siblings:
            by_folded[folded_path(existing.name)].append(existing.name)
            if existing.is_symlink():
                symlinks.append(existing.name)
    if dir_cache is not None and marker is not None:
        dir_cache[directory] = (marker, by_folded, symlinks)
    return by_folded, symlinks


def _invalidate_dir_cache(path, root):
    dir_cache = getattr(_active_dir_cache, "cache", None)
    if not dir_cache:
        return
    cur = path
    while True:
        dir_cache.pop(cur, None)
        if cur == root or cur == cur.parent:
            break
        cur = cur.parent


def _validate_destination(dst, root):
    confined(dst, [root])
    relative = dst.relative_to(root)
    directory = root
    for part in relative.parts:
        path = directory / part
        if directory.is_dir():
            # Compare names first. Resolving every sibling of a large library for each
            # file would mean thousands of lookups on a network share.
            wanted = folded_path(part)
            by_folded, symlinks = _dir_entries(directory)
            if any(name != part for name in by_folded.get(wanted, ())):
                raise MediaError(
                    "TARGET_CONFLICT",
                    "目标路径与已有文件发生大小写或字符规范化冲突",
                )
            for name in symlinks:
                if name != part and _path_key(directory / name) == _path_key(path):
                    raise MediaError(
                        "TARGET_CONFLICT",
                        "目标路径与已有文件发生大小写或字符规范化冲突",
                    )
        if path.is_symlink():
            raise MediaError("PATH_ESCAPE", "目标路径包含符号链接")
        directory = path


def staging_directory(dst, root, config, required):
    configured = config.get("staging_root")
    staging = Path(configured).resolve() if configured else root / ".anime-bd-staging"
    if configured and staging.is_relative_to(root):
        raise MediaError("STAGING_INVALID", "自定义暂存目录应位于媒体库扫描范围之外")
    if not configured:
        _validate_destination(staging, root)
    existed = staging.exists()
    staging.mkdir(parents=True, exist_ok=True)
    if not existed:
        _invalidate_dir_cache(staging.parent, root)
    # The season folder may not exist yet when its files are prepared in advance.
    parent = dst.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if staging.stat().st_dev != parent.stat().st_dev:
        raise MediaError("STAGING_INVALID", "请将暂存目录设在与目标库相同的文件系统上")
    if shutil.disk_usage(staging).free < required:
        raise MediaError("NO_SPACE", "目标卷空间不足")
    return staging


_local_copy_locks = {}
_local_copy_guard = threading.Lock()


def _local_lock(staging):
    key = _path_key(staging)
    with _local_copy_guard:
        lock = _local_copy_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _local_copy_locks[key] = lock
        return lock


@contextmanager
def _copy_lock(staging, timeout=120):
    """Serialize copies into one library, across threads and processes."""
    lock = staging / "copy.lock"
    if lock.is_symlink():
        raise MediaError("PATH_ESCAPE", "暂存路径含有符号链接")
    mem_lock = _local_lock(staging)
    if not mem_lock.acquire(timeout=timeout):
        raise MediaError("COPY_BUSY", "目标库复制锁等待超时，请稍后重试")
    try:
        with lock.open("a+b") as stream:
            deadline = time.monotonic() + timeout
            os_locked = False
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os_locked = True
                    break
                except OSError as exc:
                    if exc.errno in (
                        getattr(errno, "ENOLCK", -1),
                        errno.EOPNOTSUPP,
                        errno.EINVAL,
                        errno.ENOSYS,
                    ):
                        # Filesystems without advisory file locks (e.g. lockless NFSv3/SMB)
                        # still stay serialized within this process via `mem_lock`.
                        break
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise MediaError("COPY_BUSY", "目标库复制锁等待超时，请稍后重试") from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                if os_locked and os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        mem_lock.release()


def _rename_new(tmp, dst):
    """Rename without ever replacing a file that another writer published."""
    before = _identity(tmp)
    rename_new(tmp, dst)
    _follow_rename(before, dst)


def _check_target(src, dst, root, expected):
    if stamp(src) != expected:
        raise MediaError("STALE_PLAN", "源文件已变化，请重新预览")
    _validate_destination(dst, root)
    if dst.exists() and not same_content(src, dst):
        raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")


def _record_write(db, src, dst, expected):
    if stamp(src) != expected or not same_content(src, dst):
        raise MediaError("STALE_PLAN", "文件已改变，请重新预览")
    # Record the published destination's own stamp so layout migration stays
    # verifiable even after cross-volume copy sources have been retired.
    db.execute(
        "UPDATE writes SET phase='done', source=?, identity=? WHERE dest=?",
        (str(src), token(stamp(dst)), _path_key(dst)),
    )
    _remember_verified(db, src, dst)


def _link(src, dst, mode):
    """Publish by hard link. False means that this location needs a copy instead."""
    try:
        os.link(src, dst)
        return True
    except OSError as err:
        if err.errno not in (
            errno.EXDEV,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EPERM,
            errno.EACCES,
        ):
            raise
        if mode == "hardlink":
            raise MediaError(
                "HARDLINK_UNAVAILABLE", "该位置不支持硬链接，已保留做种源文件"
            ) from err
        return False


def _clone(source, out):
    """Share the blocks of `source` (btrfs, XFS) instead of copying them. The file system
    does this in one step, also between subvolumes, and later writes to either file stay
    separate. False means that the caller has to copy."""
    try:
        import fcntl

        fcntl.ioctl(out.fileno(), fcntl.FICLONE, source.fileno())
        return True
    except (ImportError, AttributeError, OSError):
        # Another volume, a file system without clones, or mismatched checksum settings.
        # A real read or write error will show up again in the copy.
        out.seek(0)
        out.truncate()
        return False


_COPY_RANGE_CHUNK = 8 * 1024 * 1024
_COPY_BUF_SIZE = 4 * 1024 * 1024


def _copy_file_range_all(source, out, total_size):
    """Zero-copy kernel transfer where supported; returns bytes copied or None to fall back."""
    copy_range = getattr(os, "copy_file_range", None)
    if copy_range is None:
        return None
    src_fd, dst_fd = source.fileno(), out.fileno()
    copied = 0
    while True:
        try:
            n = copy_range(src_fd, dst_fd, _COPY_RANGE_CHUNK)
        except OSError as exc:
            if copied == 0 and exc.errno in (
                errno.EXDEV,
                errno.ENOSYS,
                errno.EINVAL,
                errno.EOPNOTSUPP,
                getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
                errno.EPERM,
            ):
                source.seek(0)
                out.seek(0)
                out.truncate()
                return None
            raise
        if n == 0:
            break
        copied += n
        progressed(n)
        if total_size and copied > total_size:
            break
    return copied


def copy_to_staging(src: Path, tmp: Path) -> None:
    """Exclusively create and flush the temporary copy with O(1) write-side verification."""
    before = _identity(src)
    expected_size = before[3]
    reader = None
    verified_write = False
    with tmp.open("xb") as out, src.open("rb") as source:
        cloned = _clone(source, out)
        if cloned:
            verified_write = True
        else:
            # A clone takes no space, so a nearly full volume only matters from here on.
            if shutil.disk_usage(tmp.parent).free < expected_size:
                raise MediaError("NO_SPACE", "目标卷空间不足")
            copied = _copy_file_range_all(source, out, expected_size)
            if copied is not None:
                verified_write = copied == expected_size
            else:
                reader = Watched(source)
                shutil.copyfileobj(reader, out, _COPY_BUF_SIZE)
                verified_write = out.tell() == expected_size
        out.flush()
        os.fsync(out.fileno())
    after_src = _identity(src)
    after_tmp = _identity(tmp)
    # O(1) 校验：源文件复制期间未变、写入位置与落盘字节数一致且已完成 fsync，直接登记副本关系，
    # 避免对数 GB 文件做二次全量回读。若源文件中途变化或写入异常，留给 same_content 拦截。
    if verified_write and after_src == before and after_tmp[3] == expected_size:
        _remember(_clones, after_tmp, before)
        if reader is not None:
            _remember(_digests, before, reader.sha.hexdigest())
    elif reader is not None and after_src == before:
        _remember(_digests, before, reader.sha.hexdigest())


def _publish_copy(data_dir, config, root, src, dst, expected):
    staging = staging_directory(dst, root, config, 0)
    with _copy_lock(staging):
        _check_target(src, dst, root, expected)
        # A stable private part file allows reclamation and retry after interruption.
        tmp = staging / (token(str(dst)) + ".part")
        if tmp.is_symlink():
            raise MediaError("PATH_ESCAPE", "暂存路径含有符号链接")
        try:
            if not dst.exists():
                # Reading and verifying can take minutes. No database transaction is
                # open here, so subtitle uploads and other writes are not blocked.
                if not same_content(src, tmp):
                    tmp.unlink(missing_ok=True)
                    copy_to_staging(src, tmp)
                if not same_content(src, tmp, staged=True):
                    raise MediaError("COPY_VERIFY", "复制后校验失败")
            with database(data_dir) as db:
                # Keep the final check and the rename serialized between collections.
                db.execute("BEGIN IMMEDIATE")
                _invalidate_dir_cache(dst.parent, root)
                _check_target(src, dst, root, expected)
                if not dst.exists():
                    _rename_new(tmp, dst)
                    _invalidate_dir_cache(dst.parent, root)
                _record_write(db, src, dst, expected)
        except FileExistsError:
            raise MediaError(
                "TARGET_CONFLICT", "另一个任务写入了不同的目标文件"
            ) from None
        finally:
            tmp.unlink(missing_ok=True)


def _write(data_dir, config, root, src, dst, expected, mode):
    _check_target(src, dst, root, expected)
    with database(data_dir) as db:
        db.execute(
            "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
            (_path_key(dst), str(src), token(expected)),
        )
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        # Hashes were cached by the check above, so this transaction stays short.
        _check_target(src, dst, root, expected)
        if not dst.exists():
            parent_existed = dst.parent.exists()
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not parent_existed:
                _invalidate_dir_cache(dst.parent, root)
            _validate_destination(dst, root)
            try:
                published = mode != "copy" and _link(src, dst, mode)
            except FileExistsError:
                _invalidate_dir_cache(dst.parent, root)
                _check_target(src, dst, root, expected)
                published = True
            else:
                if published:
                    _invalidate_dir_cache(dst.parent, root)
        else:
            published = True
        if published:
            _record_write(db, src, dst, expected)
            return
    _publish_copy(data_dir, config, root, src, dst, expected)


def _install_staged(data_dir, root, staged, src, dst, expected):
    """Give a file prepared by the staging thread its place in the library. Only the rename
    and the ledger are left to do, so this holds the locks for a moment."""
    from .staging import claim, consumed

    with database(data_dir) as db:
        db.execute(
            "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
            (_path_key(dst), str(src), token(expected)),
        )
    try:
        with _copy_lock(staged.path.parent), database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _check_target(src, dst, root, expected)
            if not dst.exists():
                claim(db, staged)
                parent_existed = dst.parent.exists()
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not parent_existed:
                    _invalidate_dir_cache(dst.parent, root)
                _validate_destination(dst, root)
                _rename_new(staged.path, dst)
                _invalidate_dir_cache(dst.parent, root)
            _record_write(db, src, dst, expected)
            consumed(db, staged)
    except FileExistsError:
        raise MediaError("TARGET_CONFLICT", "另一个任务写入了不同的目标文件") from None
    staged.path.unlink(missing_ok=True)  # Left over when the same file was there already.


def owns_file(db, dst: Path) -> bool:
    """Check the file against this transaction's record of a completed write."""
    if not dst.is_file() or dst.is_symlink():
        return False
    row = db.execute(
        "SELECT source, identity, phase FROM writes WHERE dest=?",
        (_path_key(dst),),
    ).fetchone()
    if not row or row["phase"] != "done":
        return False
    if row["identity"] in stamp_tokens(dst):
        return True
    old_src = Path(row["source"])
    try:
        return (
            old_src.is_file()
            and row["identity"] in stamp_tokens(old_src)
            and same_content(old_src, dst)
        )
    except OSError:
        return False


def subtitle_owned(data_dir, dst):
    """Whether `dst` is a subtitle previously written by Hoshi Archive and still unmodified."""
    if not dst.is_file() or dst.is_symlink():
        return False
    with database(data_dir) as db:
        return owns_file(db, dst)


def _may_replace(db, dst, approved):
    """A subtitle written here and still unmodified, or the very file the user gave up."""
    return owns_file(db, dst) or bool(approved) and approved == token(stamp(dst))


def _replace_owned_subtitle(data_dir, config, root, src, dst, expected, mode, approved=None):
    """Atomically replace a subtitle previously written by Hoshi Archive, or the one the
    user chose to replace (`approved` is its identity)."""
    if stamp(src) != expected:
        raise MediaError("STALE_PLAN", "源文件已变化，请重新预览")
    _validate_destination(dst, root)
    if same_content(src, dst):
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _record_write(db, src, dst, expected)
        return
    with database(data_dir) as db:
        if not _may_replace(db, dst, approved):
            raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
    staging = staging_directory(dst, root, config, 0)
    with _copy_lock(staging):
        tmp = staging / (token(str(dst)) + ".sub.part")
        if tmp.is_symlink():
            raise MediaError("PATH_ESCAPE", "暂存路径含有符号链接")
        try:
            tmp.unlink(missing_ok=True)
            linked = mode != "copy" and _link(src, tmp, mode)
            if not linked:
                copy_to_staging(src, tmp)
            if not same_content(src, tmp, staged=True):
                raise MediaError("COPY_VERIFY", "复制后校验失败")
            with database(data_dir) as db:
                db.execute("BEGIN IMMEDIATE")
                if stamp(src) != expected:
                    raise MediaError("STALE_PLAN", "源文件已变化，请重新预览")
                _validate_destination(dst, root)
                if not _may_replace(db, dst, approved):
                    raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
                os.replace(tmp, dst)
                _invalidate_dir_cache(dst.parent, root)
                db.execute(
                    "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
                    (_path_key(dst), str(src), token(expected)),
                )
                _record_write(db, src, dst, expected)
        finally:
            tmp.unlink(missing_ok=True)


def plan_version(plan):
    parts = [
        plan["collection_id"],
        plan["settings_stamp"],
        plan["decision_stamp"],
        [
            [
                f["key"],
                f["source"],
                f["destination"],
                f["stamp"],
                f["kind"],
                f.get("audio"),
                f.get("prior_video"),
                bool(f.get("replace_owned")),
                *([f["supersedes"]] if f.get("supersedes") else []),
                *(
                    [
                        [
                            r["version"],
                            r["files"],
                            r.get("sharing"),
                            *([r["identities"]] if r.get("identities") else []),
                        ]
                        for r in f["replaces"]
                    ]
                    if f.get("replaces")
                    else []
                ),
            ]
            for f in plan["files"]
        ],
    ]
    if plan.get("extra_cleanup"):
        parts.append(plan["extra_cleanup"])
    if plan.get("outside_extras"):
        parts.append(plan["outside_extras"])
    if plan.get("swaps"):
        parts.append(
            [
                [
                    s["key"],
                    s.get("from_version"),
                    s.get("to_version"),
                    s["source"],
                    s["destination"],
                    s["stamp"],
                    s.get("new_revision"),
                ]
                for s in plan["swaps"]
            ]
        )
    return token(parts)


def settings_stamp(config, collection):
    return token(
        [
            library_root(config, collection),
            config.get("publish_mode", "auto"),
            config.get("staging_root"),
            collection["order"],
            collection["work"],
            collection["targets"],
            collection.get("policy", {}),
        ]
    )


def _claim_extra(data_dir, operation):
    # Two releases can finish together. Reserve the video stem before either
    # release writes sidecars, including when their video bytes happen to match.
    dst, src = Path(operation["destination"]), operation["source"]
    keys = [_path_key(dst.with_suffix(ext)) for ext in VIDEO_SUFFIXES]
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        owners = db.execute(
            f"SELECT source FROM writes WHERE dest IN ({','.join('?' for _ in keys)})",
            keys,
        )
        if any(owner != src for (owner,) in owners):
            raise MediaError("TARGET_CONFLICT", "其他片单已使用此特典名，请重新整理")
        db.execute(
            "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
            (_path_key(dst), src, token(operation["stamp"])),
        )


def _claim_is_stale(data_dir, db, root, identity, ordering):
    """Whether every order behind this claim was deleted and left no file in the library."""
    with readonly_library(data_dir, timeout=30, row_factory=None) as core_db:
        if core_db is None:
            return False
        rows = core_db.execute(
            "SELECT id,work,ordering,state,library_root FROM collections"
        ).fetchall()
    target_root = Path(root).resolve()
    owners = 0
    for cid, work, order, state, lib_root in rows:
        if Path(lib_root).resolve() != target_root:
            continue
        work = json.loads(work)
        if (
            identity not in _work_identities(work)
            or work["provider"] + ":" + order != ordering
        ):
            continue
        owners += 1
        if state != "deleted" or any(
            Path(r["dest"]).exists()
            for r in db.execute("SELECT dest FROM published WHERE collection=?", (cid,))
        ):
            return False
    return owners > 0


def _work_identities(work):
    identities = {work["provider"] + ":" + str(work["source_id"])}
    ids = work.get("external_ids") or {}
    for key in ("tmdb", "imdb", "tvdb"):
        value = ids.get(key) or ids.get(key + "_id")
        if value:
            identities.add(key + ":" + str(value))
    return identities


def order_allowed(data_dir, root, collection, *, claim=False):
    work = collection["work"]
    if work["kind"] != "tv":
        return
    own_seasons = {t.get("season") for t in collection.get("targets") or []}
    specials_only = own_seasons == {0} and collection["order"] == "aired"
    identities = _work_identities(work)
    ordering = work["provider"] + ":" + collection["order"]
    with database(data_dir) as db:
        if claim:
            db.execute("BEGIN IMMEDIATE")
        for identity in sorted(identities):
            existing = db.execute(
                "SELECT ordering FROM orders WHERE library=? AND identity=?",
                (_path_key(root), identity),
            ).fetchone()
            if existing and existing[0] != ordering:
                # 剧集组不含特别篇时，S00（aired）可与同库剧集组共存且不改写整剧集序。
                if specials_only and str(existing[0]).startswith(work["provider"] + ":group:"):
                    continue
                if _claim_is_stale(data_dir, db, root, identity, existing[0]):
                    if claim:
                        db.execute(
                            "DELETE FROM orders WHERE library=? AND identity=?",
                            (_path_key(root), identity),
                        )
                    continue
                raise MediaError(
                    "ORDER_CONFLICT",
                    "该剧在此 Plex 库已使用另一集序，请使用独立媒体库或核对映射",
                )
        if claim and not specials_only:
            db.executemany(
                "INSERT OR IGNORE INTO orders VALUES(?,?,?)",
                [(_path_key(root), i, ordering) for i in identities],
            )


@dataclass(frozen=True)
class _PublishRun:
    """What every step of one apply_plan call works with."""

    data_dir: object
    config: dict
    collection: dict
    root: Path
    roots: list
    mode: str
    now: object  # The clock reading when publishing started, or None without a clock.
    clock: object
    # Prepares files that take a long write (see backend/media/staging.py). Without it they
    # are written here.
    stager: object = None
    dir_cache: dict = field(default_factory=dict)
    link_cache: dict = field(default_factory=dict)


def _ensure_plan_current(config, collection, plan):
    if (
        str(collection["id"]) != plan["collection_id"]
        or settings_stamp(config, collection) != plan["settings_stamp"]
        or plan_version(plan) != plan.get("plan_version")
    ):
        raise MediaError("STALE_PLAN", "计划与当前收藏或设置不一致，请重新预览")


def _ensure_roots_apart(root, roots):
    for source in filter(None, roots):
        source = Path(source).resolve()
        if root.is_relative_to(source) or source.is_relative_to(root):
            raise MediaError("ROOT_OVERLAP", "媒体库与下载目录不得互相包含")


def _write_issue(key, exc, action):
    """The issue for an OSError; `action` is the start of its message."""
    code = "NO_SPACE" if exc.errno == errno.ENOSPC else "WRITE_FAILED"
    return {"key": key, "code": code, "message": f"{action} ({exc.errno})"}


class _ExtrasSweep:
    """Old extras go after the episodes they belong to and before the new extras.

    The sweep runs once. Replacements finished before it add their releases."""

    def __init__(self, data_dir, collection, plan, now):
        self.data_dir = data_dir
        self.collection = collection
        self.plan = plan
        self.now = now
        self.done = False
        self.releases = {tuple(r) for r in plan.get("extra_cleanup") or ()}

    def run(self):
        """Delete the old extras unless done already. Returns the entry for
        result["replaced"], or None when nothing was removed."""
        if self.done:
            return None
        self.done = True
        from .replace import cleanup_extras, cleanup_outside_extras

        removed = []
        if self.releases:
            removed += cleanup_extras(
                self.data_dir,
                self.collection,
                sorted(self.releases, key=str),
                tier="bdrip",
                now=self.now,
            )
        if self.plan.get("outside_extras"):
            removed += cleanup_outside_extras(
                self.data_dir, self.collection, self.plan["outside_extras"], now=self.now
            )
        if not removed:
            return None
        return {
            "key": "extras",
            "removed": removed,
            "from": [],
            "collections": sorted({r[0] for r in self.releases}),
        }


def _begin_replacement(run, key, ops, video, covered):
    """Move the old version's files off the new paths. Returns the replacement job, or None."""
    from .replace import begin_episode

    # Split replacements may be interrupted between episodes. Only the last
    # successful write may retire their shared predecessor and its subtitles.
    replaces = [r for r in video["replaces"] if set(r.get("sharing", ())) <= covered]
    if not replaces:
        return None

    # Never touch the old version unless the new file is still what was planned.
    # A BD already in place is its own library file.
    new_src = (
        Path(video["source"])
        if video["source"] == video["destination"]
        else confined(video["source"], run.roots)
    )
    if not new_src.is_file() or stamp(new_src) != video["stamp"]:
        raise MediaError("STALE_PLAN", "源文件已更新或不存在，请重新预览")
    # Old files on the new paths move aside now; the rest go after publishing.
    return begin_episode(
        run.data_dir,
        run.config,
        run.collection,
        key,
        replaces,
        ops=ops,
        tier=video.get("tier"),
        version_id=video.get("version_id"),
        now=run.now,
    )


def _source_origins(run, key, f, dst):
    """Folders the source of `f` may be in. The library itself counts only for the
    episode file recorded as published, or for a subtitle beside it."""
    origins = (
        run.roots
        if f["kind"] in {"video", "part"}
        else [*run.roots, Path(run.data_dir) / "media/subtitles"]
    )
    if Path(f["source"]).resolve() == dst.resolve():
        with database(run.data_dir) as db:
            record = db.execute(
                "SELECT dest FROM published WHERE collection=? AND target=?",
                (str(run.collection["id"]), key),
            ).fetchone()
        if record and (
            Path(record["dest"]) == dst
            or f["kind"] == "subtitle"
            and dst.parent == Path(record["dest"]).parent
        ):
            origins = [*origins, run.root]
    return origins


def _check_audio(roots, audio):
    for track in audio:
        side = confined(track["path"], roots)
        if not side.is_file() or stamp(side) != track["stamp"]:
            raise MediaError("STALE_PLAN", "外挂音频已变化，请重新预览")


def _check_group(run, key, ops, mux_owner, clearing=()):
    """Refuse a changed source or a conflict in the video before publishing its subtitles.
    `clearing` holds the old files that will move away first."""
    from .mux_publish import check_prior, mux_status

    for f in ops:
        dst = Path(f["destination"])
        _validate_destination(dst, run.root)
        src = confined(f["source"], _source_origins(run, key, f, dst))
        if not src.is_file() or stamp(src) != f["stamp"]:
            raise MediaError("STALE_PLAN", "源文件已更新或不存在，请重新预览")
        if "audio" in f:
            _check_audio(run.roots, f["audio"])
        if dst.exists() and _path_key(dst) in clearing:
            continue
        if "audio" in f:
            with database(run.data_dir) as db:
                mux_status(db, mux_owner, src, dst, f["audio"])
                check_prior(db, mux_owner, src, dst, f.get("prior_video"), run.root)
        elif dst.exists() and not same_content(src, dst):
            with database(run.data_dir) as db:
                replaceable = (
                    f["kind"] == "subtitle"
                    and f.get("replace_owned")
                    and dst.is_file()
                    and not dst.is_symlink()
                    and _may_replace(db, dst, f.get("replace_identity"))
                )
            if not replaceable:
                raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")


def _adopt_current_identity(data_dir, dst):
    """Adopt legacy device-numbered write identities on retired files."""
    current, legacy = stamp_tokens(dst)
    with database(data_dir) as db:
        db.execute(
            "UPDATE writes SET identity=? WHERE dest=? AND identity=?",
            (current, _path_key(dst), legacy),
        )


def _can_link(run, src, dst):
    """Whether the library takes a hard link of `src`. A mount boundary inside one file
    system only shows when it is tried, which leaves no trace outside the staging folder."""
    try:
        staging = staging_directory(dst, run.root, run.config, 0)
    except MediaError:
        return True  # Reported by the write itself, if it needs that folder at all.
    cache_key = (str(src.parent), str(staging))
    cached = run.link_cache.get(cache_key)
    if cached is not None:
        return cached
    probe = staging / f"link-{uuid.uuid4().hex}.part"
    try:
        supported = _link(src, probe, run.mode)
        run.link_cache[cache_key] = supported
        return supported
    finally:
        probe.unlink(missing_ok=True)


def _mode(run, f):
    """The plan asks for a copy of its own where a link would work too, for a download
    whose sources go after publication."""
    return "copy" if f.get("mode") == "copy" else run.mode


def _needs_staging(run, f, clearing, mux_owner):
    """Whether publishing `f` takes a long write. `clearing` holds the old files that move
    away first. Anything wrong with the file is left for `_check_group` to report."""
    src, dst = Path(f["source"]), Path(f["destination"])
    if f["kind"] not in {"video", "part", "extra"} or src == dst:
        return False
    if not src.is_file() or stamp(src) != f["stamp"]:
        return False
    if "audio" in f:
        return bool(f["audio"]) and _needs_remux(run, f, clearing, mux_owner)
    if dst.exists() and (_path_key(dst) not in clearing or same_content(src, dst)):
        return False
    mode = _mode(run, f)
    return mode == "copy" or mode != "hardlink" and not _can_link(run, src, dst)


def _needs_remux(run, f, clearing, mux_owner):
    from .mux_publish import mux_status

    src, dst = Path(f["source"]), Path(f["destination"])
    try:
        with database(run.data_dir) as db:
            return mux_status(db, mux_owner, src, dst, f["audio"]) is None
    except MediaError:
        # Not a file of this episode, which is a conflict unless it moves away first.
        return _path_key(dst) in clearing


def _stage_group(run, key, ops, mux_owner):
    """The prepared files of this group by destination, or None while one is still being
    written. Raises the error of a file that could not be prepared."""
    clearing = {
        _path_key(Path(p)) for f in ops for r in f.get("replaces") or () for p in r["files"]
    }
    needed = [f for f in ops if _needs_staging(run, f, clearing, mux_owner)]
    if needed:
        # A conflict would only show up after minutes of copying otherwise.
        _check_group(run, key, ops, mux_owner, clearing)
    files = {
        f["destination"]: run.stager.file(key, f, run.root, "mux" if "audio" in f else "copy")
        for f in needed
    }
    return None if None in files.values() else files


def _publish_files(run, ops, mux_owner, staged):
    """Write each file of the group, subtitles first and the video or extra last."""
    from .mux_publish import publish_mux

    for f in sorted(ops, key=lambda f: f["kind"] in {"video", "extra"}):
        src = Path(f["source"])
        dst = Path(f["destination"])
        if "audio" in f:
            publish_mux(
                run.data_dir, run.config, mux_owner, run.root, run.roots, f,
                staged.get(f["destination"]),
            )
            _invalidate_dir_cache(dst.parent, run.root)
        elif f["destination"] in staged:
            _install_staged(
                run.data_dir, run.root, staged[f["destination"]], src, dst, f["stamp"]
            )
        elif src != dst:
            if f["kind"] == "subtitle" and f.get("replace_owned") and dst.exists():
                _replace_owned_subtitle(
                    run.data_dir, run.config, run.root, src, dst, f["stamp"], _mode(run, f),
                    f.get("replace_identity"),
                )
            else:
                _write(run.data_dir, run.config, run.root, src, dst, f["stamp"], _mode(run, f))
            if f["kind"] == "subtitle":
                _drop_unlabelled(run, src, dst)
                old = f.get("supersedes")
                if old and same_content(src, dst):
                    drop_superseded(run.data_dir, run.root, dst, old)
        elif dst.is_file() and not dst.is_symlink():
            _adopt_current_identity(run.data_dir, dst)


def _unlabelled_sibling(dst):
    name = re.sub(r"\.(?:zh|chi|zho)((?:\.forced|\.sdh)?\.[^.]+)$", r".und\1", dst.name)
    old = dst.with_name(name)
    return old if old != dst else None


def _drop_unlabelled(run, src, dst):
    """The same subtitle published earlier as `.und` goes once its language is known.
    Only our own unmodified copy with the same content counts."""
    old = _unlabelled_sibling(dst)
    if old is None or not old.is_file() or old.is_symlink() or not same_content(src, old):
        return
    with database(run.data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        if owns_file(db, old):
            old.unlink()
            _invalidate_dir_cache(old.parent, run.root)
            db.execute("DELETE FROM writes WHERE dest=?", (_path_key(old),))


def drop_superseded(data_dir, root, dst, old):
    """Remove our older subtitles of this language now that ``dst`` is in place. A file
    that changed since it was listed is left alone. Returns the removed paths."""
    removed = []
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        for item in old:
            path = Path(item["path"])
            confined(path, [root])
            if path == dst or not owns_file(db, path) or token(stamp(path)) != item["identity"]:
                continue
            path.unlink()
            db.execute("DELETE FROM writes WHERE dest=?", (_path_key(path),))
            removed.append(path)
    return removed


def _record_installed_video(run, key, video, ops):
    """Record the published episode file and its installed version in one transaction."""
    from .ledger import record_installed_version

    sidecars = [
        f["destination"] for f in ops if f["kind"] in {"subtitle", "part"}
    ] + video.get("parts", [])
    cid = str(run.collection["id"])
    with database(run.data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR REPLACE INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
            (cid, key, video["source"], video["destination"]),
        )
        record_installed_version(
            db,
            cid,
            key,
            source=video["source"],
            dest=video["destination"],
            tier=video.get("tier", "unknown"),
            revision=video.get("revision", 1),
            release_group=video.get("release_group", ""),
            transfer_id=video.get("transfer_id", ""),
            source_stamp=token(video["stamp"]),
            sidecars=sidecars,
            version_id=video.get("version_id"),
            now=run.clock.now() if run.clock is not None else None,
        )
        # Installed again here, so no longer counted as replaced.
        db.execute(
            "DELETE FROM replaced WHERE collection=? AND item=?", (cid, key)
        )


def _finish_replacement(run, key, job, extras, result):
    """New file in place: update the ledger and delete the old files.
    Otherwise put the moved old files back."""
    from .replace import finish_job, season_of

    try:
        outcome, removed = finish_job(run.data_dir, job["id"], run.now)
    except MediaError as exc:
        result["issues"].append(exc.issue(key=key))
        return
    except OSError as exc:
        outcome, removed = "failed", []
        result["issues"].append(
            {
                "key": key,
                "code": "WRITE_FAILED",
                "message": f"替换旧版本时无法处理旧文件 ({exc.errno})",
            }
        )
    if outcome in {"deleting", "done"}:
        groups = job["plan"]["groups"]
        extras.releases.update(
            (g["collection"], g["transfer_id"], season_of(g["target"]))
            for g in groups
            if g.get("collection") and g.get("transfer_id") and not g.get("chosen")
        )
        result["replaced"].append(
            {
                "key": key,
                "chosen": all(g.get("chosen") for g in groups),
                "removed": removed,
                "from": sorted({g["tier"] for g in groups}),
                "tier": str(job["plan"].get("tier") or ""),
                "collections": sorted(
                    {g["collection"] for g in groups if g["collection"]}
                ),
            }
        )


def _waits_for_others(key, ops, result):
    """Whether a group has to wait for one that is still being prepared: new extras come
    after the episodes and the old extras, and an old file shared by several episodes can
    only make room once the others are published."""
    waiting = {k for k in result["staging"] if not str(k).startswith("extra:")}
    if str(key).startswith("extra:"):
        return bool(waiting)
    return any(
        waiting.intersection(r.get("sharing", ()))
        and any(Path(f["destination"]).exists() for f in ops if f["destination"] in r["files"])
        for f in ops
        for r in f.get("replaces") or ()
    )


def _fast_existing(run, key, ops, video):
    """当本组所有文件均已按计划入库且台账回执完全一致时，以一次只读查询跳过冗余写事务。"""
    if not ops or any(
        f.get("mode") != "existing"
        or "audio" in f
        or f.get("replaces")
        or f.get("replace_owned")
        or f.get("supersedes")
        or f.get("prior_video")
        for f in ops
    ):
        return False
    checks = []
    for f in ops:
        dst = Path(f["destination"])
        if not dst.is_file() or dst.is_symlink():
            return False
        try:
            _validate_destination(dst, run.root)
            src = confined(f["source"], _source_origins(run, key, f, dst))
        except MediaError:
            return False
        if not src.is_file() or stamp(src) != f["stamp"]:
            return False
        if src != dst:
            if not same_content(src, dst):
                return False
            if f["kind"] == "subtitle":
                old = _unlabelled_sibling(dst)
                if old is not None and old.is_file():
                    return False
        current_tok, legacy_tok = stamp_tokens(dst)
        checks.append((f, src, dst, _path_key(dst), current_tok, legacy_tok))

    cid = str(run.collection["id"])
    with database(run.data_dir) as db:
        for f, src, dst, dst_key, current_tok, legacy_tok in checks:
            if f["kind"] == "extra":
                sibling_keys = [_path_key(dst.with_suffix(ext)) for ext in VIDEO_SUFFIXES]
                owners = db.execute(
                    f"SELECT source FROM writes WHERE dest IN ({','.join('?' for _ in sibling_keys)})",
                    sibling_keys,
                ).fetchall()
                if any(owner != f["source"] for (owner,) in owners):
                    return False
            row = db.execute(
                "SELECT phase, source, identity FROM writes WHERE dest=?",
                (dst_key,),
            ).fetchone()
            if src != dst:
                if (
                    not row
                    or row["phase"] != "done"
                    or row["source"] != str(src)
                    or row["identity"] != current_tok
                ):
                    return False
                if not src.samefile(dst):
                    pair = _verified_pair(_identity(src), _identity(dst))
                    with _digests_lock:
                        if _verified.get(dst_key) != pair:
                            return False
            elif row and row["identity"] == legacy_tok:
                return False

        if video is not None and video["source"] != video["destination"]:
            pub = db.execute(
                "SELECT source, dest FROM published WHERE collection=? AND target=?",
                (cid, key),
            ).fetchone()
            if not pub or pub["source"] != video["source"] or pub["dest"] != video["destination"]:
                return False
            existing = db.execute(
                """SELECT id, tier, revision, release_group, transfer_id,
                          source, source_stamp, dest, sidecars
                   FROM episode_versions
                   WHERE collection=? AND target=? AND state='installed'""",
                (cid, key),
            ).fetchone()
            if not existing:
                return False
            vid = video.get("version_id")
            if vid and existing["id"] != str(vid):
                return False
            tier = video.get("tier", "unknown")
            effective_tier = tier if tier and tier != "unknown" else (existing["tier"] or "unknown")
            effective_rev = int(video.get("revision", 1) or existing["revision"] or 1)
            effective_group = video.get("release_group", "") or existing["release_group"] or ""
            effective_transfer = video.get("transfer_id", "") or existing["transfer_id"] or ""
            effective_stamp = token(video["stamp"]) or existing["source_stamp"] or ""
            sidecars = [
                f["destination"] for f in ops if f["kind"] in {"subtitle", "part"}
            ] + video.get("parts", [])
            sidecars_json = json.dumps(sidecars, ensure_ascii=False, separators=(",", ":"))
            if (
                existing["tier"] != effective_tier
                or existing["revision"] != effective_rev
                or existing["release_group"] != effective_group
                or existing["transfer_id"] != effective_transfer
                or existing["source"] != str(video["source"])
                or existing["source_stamp"] != effective_stamp
                or existing["dest"] != str(video["destination"])
                or existing["sidecars"] != sidecars_json
            ):
                return False
            if db.execute(
                "SELECT 1 FROM replaced WHERE collection=? AND item=?",
                (cid, key),
            ).fetchone():
                return False
    return True


def _apply_group(run, key, ops, extras, result, video_keys):
    """Publish the files of one episode or extra. Failures become issues for `key`."""
    job, staged = None, {}
    video = next((f for f in ops if f["kind"] == "video"), None)
    mux_owner = str(run.collection["id"]) if video else None
    try:
        if run.stager is not None and _waits_for_others(key, ops, result):
            result["staging"].append(key)
            return
        if str(key).startswith("extra:"):
            if entry := extras.run():
                result["replaced"].append(entry)
                run.dir_cache.clear()
        if _fast_existing(run, key, ops, video):
            (result["ancillary"] if video is None else result["published"]).append(key)
            return
        if run.stager is not None:
            # The whole group waits, so the old version keeps its place until the new
            # file only has to be renamed.
            staged = _stage_group(run, key, ops, mux_owner)
            if staged is None or _waits_for_others(key, ops, result):
                result["staging"].append(key)
                return
        if video and video.get("replaces"):
            # One merged video can cover several keys at once, including when
            # it needs to move the old file off the very same destination.
            incoming = video_keys[video["source"], video["destination"]]
            job = _begin_replacement(run, key, ops, video, incoming.union(result["published"]))
            if job is not None:
                run.dir_cache.clear()
        _check_group(run, key, ops, mux_owner)
        if extra := next((f for f in ops if f["kind"] == "extra"), None):
            _claim_extra(run.data_dir, extra)
        # A file already at its destination is left as it is; only a missing one or
        # an owned subtitle with other content is written below.
        writes = any(
            f.get("replace_owned") or not Path(f["destination"]).exists() for f in ops
        )
        _publish_files(run, ops, mux_owner, staged)
        if writes:
            result["written"].append(key)
        else:
            result["recorded"].append(key)
        if video is None:
            result["ancillary"].append(key)
            return
        if video["source"] != video["destination"]:
            _record_installed_video(run, key, video, ops)
        result["published"].append(key)
    except MediaError as exc:
        result["issues"].append(exc.issue(key=key))
    except OSError as exc:
        result["issues"].append(_write_issue(key, exc, "无法写入媒体库"))
    finally:
        if job is not None:
            _finish_replacement(run, key, job, extras, result)
            run.dir_cache.clear()


def _apply_swaps(run, swaps, proceed, result):
    """Run the planned same-group v2 replacements. Failures become issues for their key."""
    from .supersede import execute_v2_swap, prepare_v2_swap

    for swap_op in swaps:
        if proceed is not None and not proceed():
            break
        key, prepared = swap_op["key"], None
        try:
            if run.stager is not None:
                prepared = prepare_v2_swap(
                    run.data_dir, run.config, run.collection, swap_op, run.stager
                )
                if prepared is None:
                    result["staging"].append(key)
                    continue
            execute_v2_swap(
                run.data_dir, run.config, run.collection, swap_op,
                clock=run.clock, prepared=prepared,
            )
            result["swapped"].append(key)
        except MediaError as exc:
            result["issues"].append(exc.issue(key=key))
        except OSError as exc:
            result["issues"].append(_write_issue(key, exc, "无法替换媒体库文件"))


def apply_plan(data_dir, config, collection, plan, proceed=None, *, clock=None, stager=None):
    """Publish each group of files. `proceed` is asked before every group, so that pausing
    or deleting an order takes effect between files instead of after the whole season.
    With a `stager`, files that take a long write are prepared elsewhere. Until they are
    ready, their groups are left alone and listed in `staging`."""
    root = library_root(config, collection)
    _ensure_plan_current(config, collection, plan)
    roots = source_roots(data_dir, config)
    _ensure_roots_apart(root, roots)
    # Every pass applies the whole plan again, so `published` and `ancillary` also list
    # items whose files were already in place. `written` lists only the keys that put a
    # new file into the library this time.
    result = {
        "published": [],
        "ancillary": [],
        "written": [],
        "recorded": [],
        "swapped": [],
        "replaced": [],
        "staging": [],
        "issues": [],
    }
    swaps = list(plan.get("swaps") or [])
    if (
        not plan["files"]
        and not swaps
        and not plan.get("extra_cleanup")
        and not plan.get("outside_extras")
    ):
        return result
    ensure_root(data_dir, root, demo=config.get("mode") == "demo")
    order_allowed(data_dir, root, collection, claim=True)
    run = _PublishRun(
        data_dir=data_dir,
        config=config,
        collection=collection,
        root=root,
        roots=roots,
        mode=config.get("publish_mode", "auto"),
        now=clock.now() if clock is not None else None,
        clock=clock,
        stager=stager,
    )
    extras = _ExtrasSweep(data_dir, collection, plan, run.now)

    from .replace import recover_jobs

    # A replacement this collection left half done is finished or undone first.
    try:
        recover_jobs(data_dir, collection["id"], run.now)
    except MediaError as exc:
        result["issues"].append(exc.issue())
        return result
    groups, video_keys = defaultdict(list), defaultdict(set)
    for f in plan["files"]:
        groups[f["key"]].append(f)
        if f["kind"] == "video":
            video_keys[f["source"], f["destination"]].add(f["key"])
    with _with_dir_cache(run.dir_cache):
        for key, ops in groups.items():
            if proceed is not None and not proceed():
                break
            _apply_group(run, key, ops, extras, result, video_keys)
        if not result["staging"] and (proceed is None or proceed()):
            try:
                if entry := extras.run():
                    result["replaced"].append(entry)
            except OSError as exc:
                result["issues"].append(
                    {"code": "WRITE_FAILED", "message": f"无法清理旧版特典 ({exc.errno})"}
                )
        if swaps:
            _apply_swaps(run, swaps, proceed, result)
    return result
