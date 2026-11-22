"""Publish verified sidecars before videos, without overwriting any existing entry."""

import errno
import os
import shutil
from functools import lru_cache
from pathlib import Path

from .core import VIDEO_SUFFIXES, MediaError, confined, digest, stamp, token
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
    field = "movie_root" if collection["work"]["kind"] == "movie" else "tv_root"
    raw = config.get(field)
    if not raw:
        raise MediaError("LIBRARY_ROOT", "请设置对应的媒体库目录")
    return Path(raw).resolve()


@lru_cache(maxsize=256)
def _digest(path, identity):
    return digest(path)


def same_content(src, dest):
    try:
        if not dest.is_file() or dest.is_symlink():
            return False
        if src.samefile(dest):
            return True
        origin, target = tuple(stamp(src)), tuple(stamp(dest))
        return origin[2] == target[2] and _digest(str(src), origin) == _digest(
            str(dest), target
        )
    except FileNotFoundError:
        return False


def _path_key(path):
    import unicodedata

    return unicodedata.normalize("NFC", str(path.resolve())).casefold()


def _validate_destination(dst, root):
    confined(dst, [root])
    relative = dst.relative_to(root)
    directory = root
    for part in relative.parts:
        path = directory / part
        if directory.is_dir():
            for existing in directory.iterdir():
                if existing.name != part and _path_key(existing) == _path_key(path):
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
    staging.mkdir(parents=True, exist_ok=True)
    if staging.stat().st_dev != dst.parent.stat().st_dev:
        raise MediaError("STAGING_INVALID", "请将暂存目录设在与目标库相同的文件系统上")
    if shutil.disk_usage(staging).free < required:
        raise MediaError("NO_SPACE", "目标卷空间不足")
    return staging


def _stage_copy(src, dst, root, config):
    staging = staging_directory(dst, root, config, src.stat().st_size)
    # A stable private part file allows reclamation and retry after interruption.
    tmp = staging / (token(str(dst)) + ".part")
    if tmp.is_symlink():
        raise MediaError("PATH_ESCAPE", "暂存路径含有符号链接")
    try:
        if not same_content(src, tmp):
            if tmp.exists():
                tmp.unlink()
            with tmp.open("xb") as out, src.open("rb") as source:
                shutil.copyfileobj(source, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
        if not same_content(src, tmp):
            raise MediaError("COPY_VERIFY", "复制后校验失败")
        if os.name == "nt":
            os.rename(tmp, dst)  # fails if another writer already published dst
        else:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            rename = getattr(libc, "renameat2", None)
            if (
                rename
                and rename(-100, os.fsencode(tmp), -100, os.fsencode(dst), 1) == 0
            ):
                return
            err = ctypes.get_errno()
            if rename and err not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(err, os.strerror(err), str(dst))
            os.link(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _write(data_dir, config, root, src, dst, expected, mode):
    with database(data_dir) as db:
        db.execute(
            "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
            (_path_key(dst), str(src), token(expected)),
        )
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        if stamp(src) != expected:
            raise MediaError("STALE_PLAN", "源文件已变化，请重新预览")
        _validate_destination(dst, root)
        if dst.exists() and not same_content(src, dst):
            raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
        # Keep the final check and the write serialized even between collections.
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            _validate_destination(dst, root)
            try:
                if mode == "copy":
                    _stage_copy(src, dst, root, config)
                else:
                    try:
                        os.link(src, dst)
                    except OSError as err:
                        if err.errno == errno.EEXIST:
                            raise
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
                                "HARDLINK_UNAVAILABLE",
                                "该位置不支持硬链接，已保留做种源文件",
                            ) from err
                        _stage_copy(src, dst, root, config)
            except FileExistsError:
                if not same_content(src, dst):
                    raise MediaError(
                        "TARGET_CONFLICT", "另一个任务写入了不同的目标文件"
                    )
        if stamp(src) != expected or not same_content(src, dst):
            raise MediaError("STALE_PLAN", "文件已改变，请重新预览")
        db.execute(
            "UPDATE writes SET phase='done', source=?, identity=? WHERE dest=?",
            (str(src), token(expected), _path_key(dst)),
        )


def plan_version(plan):
    return token(
        [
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
                ]
                for f in plan["files"]
            ],
        ]
    )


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
            raise MediaError("TARGET_CONFLICT", "其他下载单已使用此特典名，请重新整理")
        db.execute(
            "INSERT OR IGNORE INTO writes VALUES(?,?,?,'prepared')",
            (_path_key(dst), src, token(operation["stamp"])),
        )


def order_allowed(data_dir, root, collection, *, claim=False):
    work = collection["work"]
    if work["kind"] != "tv":
        return
    identities = {work["provider"] + ":" + str(work["source_id"])}
    ids = work.get("external_ids") or {}
    for key in ("tmdb", "imdb", "tvdb"):
        value = ids.get(key) or ids.get(key + "_id")
        if value:
            identities.add(key + ":" + str(value))
    ordering = work["provider"] + ":" + collection["order"]
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        for identity in sorted(identities):
            existing = db.execute(
                "SELECT ordering FROM orders WHERE library=? AND identity=?",
                (_path_key(root), identity),
            ).fetchone()
            if existing and existing[0] != ordering:
                raise MediaError(
                    "ORDER_CONFLICT",
                    "该剧在此 Plex 库已使用另一集序，请使用独立媒体库或核对映射",
                )
        if claim:
            db.executemany(
                "INSERT OR IGNORE INTO orders VALUES(?,?,?)",
                [(_path_key(root), i, ordering) for i in identities],
            )


def apply_plan(data_dir, config, collection, plan):
    from .mux_publish import mux_status, publish_mux

    root = library_root(config, collection)
    if (
        str(collection["id"]) != plan["collection_id"]
        or settings_stamp(config, collection) != plan["settings_stamp"]
        or plan_version(plan) != plan.get("plan_version")
    ):
        raise MediaError("STALE_PLAN", "计划与当前收藏或设置不一致，请重新预览")
    roots = source_roots(data_dir, config)
    for source in filter(None, roots):
        source = Path(source).resolve()
        if root.is_relative_to(source) or source.is_relative_to(root):
            raise MediaError("ROOT_OVERLAP", "媒体库与下载目录不得互相包含")
    result = {"published": [], "ancillary": [], "issues": []}
    if not plan["files"]:
        return result
    order_allowed(data_dir, root, collection, claim=True)
    mode = config.get("publish_mode", "auto")
    for key in dict.fromkeys(f["key"] for f in plan["files"]):
        ops = [f for f in plan["files"] if f["key"] == key]
        try:
            # Refuse a conflict in the video before publishing its subtitles.
            for f in ops:
                dst = Path(f["destination"])
                _validate_destination(dst, root)
                origins = (
                    roots
                    if f["kind"] == "video"
                    else [*roots, Path(data_dir) / "media/subtitles"]
                )
                if Path(f["source"]).resolve() == dst.resolve():
                    with database(data_dir) as db:
                        record = db.execute(
                            "SELECT dest FROM published WHERE collection=? AND target=?",
                            (str(collection["id"]), key),
                        ).fetchone()
                    if record and (
                        Path(record["dest"]) == dst
                        or f["kind"] == "subtitle"
                        and dst.parent == Path(record["dest"]).parent
                    ):
                        origins = [*origins, root]
                src = confined(f["source"], origins)
                if not src.is_file() or stamp(src) != f["stamp"]:
                    raise MediaError("STALE_PLAN", "源文件已更新或不存在，请重新预览")
                if "audio" in f:
                    for audio in f["audio"]:
                        side = confined(audio["path"], roots)
                        if not side.is_file() or stamp(side) != audio["stamp"]:
                            raise MediaError("STALE_PLAN", "外挂音频已变化，请重新预览")
                    with database(data_dir) as db:
                        mux_status(db, str(collection["id"]), src, dst, f["audio"])
                elif dst.exists() and not same_content(src, dst):
                    raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
            if extra := next((f for f in ops if f["kind"] == "extra"), None):
                _claim_extra(data_dir, extra)
            for f in sorted(ops, key=lambda f: f["kind"] in {"video", "extra"}):
                src = Path(f["source"])
                dst = Path(f["destination"])
                if "audio" in f:
                    publish_mux(data_dir, config, str(collection["id"]), root, roots, f)
                elif src != dst:
                    _write(data_dir, config, root, src, dst, f["stamp"], mode)
            video = next((f for f in ops if f["kind"] == "video"), None)
            if video is None:
                result["ancillary"].append(key)
                continue
            if video["source"] != video["destination"]:
                with database(data_dir) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO published VALUES(?,?,?,?)",
                        (
                            str(collection["id"]),
                            key,
                            video["source"],
                            video["destination"],
                        ),
                    )
            result["published"].append(key)
        except MediaError as exc:
            result["issues"].append(exc.issue(key=key))
        except OSError as exc:
            code = "NO_SPACE" if exc.errno == errno.ENOSPC else "WRITE_FAILED"
            result["issues"].append(
                {"key": key, "code": code, "message": f"无法写入媒体库 ({exc.errno})"}
            )
    return result
