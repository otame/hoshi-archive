"""Gather the fonts shipped with releases into one folder, storing each distinct file once."""

import hashlib
import os
import shutil
import tempfile
import threading
import zipfile
from collections import OrderedDict
from contextlib import closing
from pathlib import Path, PurePosixPath

from ..settings_ui import settings_path
from . import rar
from .cleanup import _receipt
from .core import FONT_SUFFIXES, MediaError, clean_segment, confined, digest, stamp, token
from .library_roots import ensure_root
from .publish import source_roots
from .subtitles import (
    _safe_members,
    check_7z_bounds,
    database,
    seven_zip_members,
    stream_zip_bounded,
    zip_members,
)

ARCHIVES = {".zip", ".7z", ".rar"}
LIMIT_FONT = 128 * 1024 * 1024
LIMIT_TOTAL = 4 * 1024 * 1024 * 1024
_TEMPORARY = ".hoshi-font-"


def font_root(config):
    raw = config.get("font_root")
    if not raw:
        raise MediaError("FONT_ROOT", f"请在{settings_path('font_root')}填写字体目录", field="font_root")
    root = Path(raw).resolve()
    candidates = [
        config.get("download_root"),
        *(
            m.get("local")
            for m in config.get("path_mappings", [])
            if isinstance(m, dict)
        ),
    ]
    for other in filter(None, candidates):
        base = Path(other).resolve()
        if root.is_relative_to(base) or base.is_relative_to(root):
            raise MediaError("FONT_ROOT", "字体目录不能与下载目录或映射目录互相包含", field="font_root")
    for field in ("tv_root", "movie_root", "tracking_root"):
        other = config.get(field)
        if other:
            base = Path(other).resolve()
            if root.is_relative_to(base) or base.is_relative_to(root):
                raise MediaError("FONT_ROOT", "字体目录不能与媒体库目录互相包含", field="font_root")
    return root


def _is_font(name):
    return PurePosixPath(name.replace("\\", "/")).suffix.lower() in FONT_SUFFIXES


_IN_MEMORY_LIMIT = 16 * 1024 * 1024


def _verified_digest_ok(path, sha):
    name = str(path)
    marker = (sha, tuple(stamp(path)))
    with _verified_lock:
        cached = _verified.get(name)
        if cached == marker:
            _verified.move_to_end(name)
            return True
    if digest(path) != sha:
        return False
    with _verified_lock:
        _verified[name] = marker
        _verified.move_to_end(name)
        while len(_verified) > 8192:
            _verified.popitem(last=False)
    return True


def _remember_verified_font(path, sha):
    name = str(path)
    marker = (sha, tuple(stamp(path)))
    with _verified_lock:
        _verified[name] = marker
        _verified.move_to_end(name)
        while len(_verified) > 8192:
            _verified.popitem(last=False)


def _known(data_dir, sha, root, *, known_cache=None):
    raw_path = None
    if known_cache is not None:
        raw_path = known_cache.get(sha)
    if raw_path is None:
        with database(data_dir) as db:
            row = db.execute("SELECT path FROM fonts WHERE sha256=?", (sha,)).fetchone()
        if row:
            raw_path = row["path"]
            if known_cache is not None:
                known_cache[sha] = raw_path
    if raw_path:
        path = Path(raw_path)
        if (
            path.is_relative_to(root)
            and not path.is_symlink()
            and path.is_file()
            and _verified_digest_ok(path, sha)
        ):
            return path
        if known_cache is not None:
            known_cache.pop(sha, None)
    return None


def _store(data_dir, root, name, temporary, sha, *, pending=None, known_cache=None):
    """Install one verified temporary file. An existing different file is never replaced."""
    from .layout_migration import _new_name

    existing = _known(data_dir, sha, root, known_cache=known_cache)
    if existing:
        return existing, False
    raw = PurePosixPath(name.replace("\\", "/"))
    stem, suffix = clean_segment(raw.stem), raw.suffix.lower()
    created = False
    for candidate in (root / (stem + suffix), root / f"{stem}-{sha[:8]}{suffix}"):
        if candidate.is_symlink():
            continue
        if candidate.is_file() and _verified_digest_ok(candidate, sha):
            created = False
            break
        if candidate.exists():
            continue
        try:
            _new_name(temporary, candidate)
            created = True
            break
        except FileExistsError:
            continue
    else:
        raise MediaError("FONT_CONFLICT", f"字体目录中已有同名的其他文件：{raw.name}")
    _remember_verified_font(candidate, sha)
    if known_cache is not None:
        known_cache[sha] = str(candidate)
    record = (sha, str(candidate), raw.name)
    if pending is not None:
        pending.append(record)
    else:
        with database(data_dir) as db:
            db.execute("INSERT OR REPLACE INTO fonts VALUES(?,?,?)", record)
    return candidate, created


def _flush_fonts(data_dir, pending):
    if not pending:
        return
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT OR REPLACE INTO fonts VALUES(?,?,?)", pending)
    pending.clear()


def _copy_chunks(chunks, target, budget=None):
    checksum, size = hashlib.sha256(), 0
    for chunk in chunks:
        size += len(chunk)
        if size > LIMIT_FONT:
            raise MediaError("FONT_LIMIT", "单个字体超过大小限制")
        if budget is not None:
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise MediaError("ARCHIVE_LIMIT", "字体压缩包展开大小超过限制")
        checksum.update(chunk)
        target.write(chunk)
    return checksum.hexdigest(), size


def _add_bytes(data_dir, root, name, data, *, budget=None, pending=None, known_cache=None):
    size = len(data)
    if size > LIMIT_FONT:
        raise MediaError("FONT_LIMIT", "单个字体超过大小限制")
    if budget is not None:
        budget[0] -= size
        if budget[0] < 0:
            raise MediaError("ARCHIVE_LIMIT", "字体压缩包展开大小超过限制")
    if not size:
        raise MediaError("FONT_INVALID", f"字体文件为空：{name}")
    sha = hashlib.sha256(data).hexdigest()
    existing = _known(data_dir, sha, root, known_cache=known_cache)
    if existing:
        return sha, existing, False
    handle, temporary = tempfile.mkstemp(dir=root, prefix=_TEMPORARY)
    temporary = Path(temporary)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            temporary.chmod(0o644)
        except OSError:
            pass
        dest, created = _store(
            data_dir, root, name, temporary, sha, pending=pending, known_cache=known_cache
        )
        return sha, dest, created
    finally:
        temporary.unlink(missing_ok=True)


def _add_chunks(data_dir, root, name, chunks, *, budget=None, pending=None, known_cache=None):
    handle, temporary = tempfile.mkstemp(dir=root, prefix=_TEMPORARY)
    temporary = Path(temporary)
    try:
        with os.fdopen(handle, "wb") as out:
            sha, size = _copy_chunks(chunks, out, budget=budget)
            out.flush()
            os.fsync(out.fileno())
        if not size:
            raise MediaError("FONT_INVALID", f"字体文件为空：{name}")
        try:
            temporary.chmod(0o644)
        except OSError:
            pass
        dest, created = _store(
            data_dir, root, name, temporary, sha, pending=pending, known_cache=known_cache
        )
        return sha, dest, created
    finally:
        temporary.unlink(missing_ok=True)


def _add_file(
    data_dir, root, name, path, *, budget=None, in_root=False, pending=None, known_cache=None
):
    size = path.stat().st_size
    if size > LIMIT_FONT:
        raise MediaError("FONT_LIMIT", "单个字体超过大小限制")
    if budget is not None:
        budget[0] -= size
        if budget[0] < 0:
            raise MediaError("ARCHIVE_LIMIT", "字体压缩包展开大小超过限制")
    if not size:
        raise MediaError("FONT_INVALID", f"字体文件为空：{name}")
    sha = digest(path)
    existing = _known(data_dir, sha, root, known_cache=known_cache)
    if existing:
        return sha, existing, False
    if in_root:
        with path.open("rb") as fh:
            os.fsync(fh.fileno())
        try:
            path.chmod(0o644)
        except OSError:
            pass
        dest, created = _store(
            data_dir, root, name, path, sha, pending=pending, known_cache=known_cache
        )
        return sha, dest, created
    handle, temporary = tempfile.mkstemp(dir=root, prefix=_TEMPORARY)
    temporary = Path(temporary)
    try:
        with path.open("rb") as source, os.fdopen(handle, "wb") as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        try:
            temporary.chmod(0o644)
        except OSError:
            pass
        dest, created = _store(
            data_dir, root, name, temporary, sha, pending=pending, known_cache=known_cache
        )
        return sha, dest, created
    finally:
        temporary.unlink(missing_ok=True)


def archive_fonts(path):
    """Names of the font members in a ZIP, 7z or RAR, without extracting anything."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            return [m.filename for m in archive.infolist() if not m.is_dir() and _is_font(m.filename)]
    if path.suffix.lower() == ".rar":
        return [name for name in rar.files(path) if _is_font(name)]
    import py7zr

    with py7zr.SevenZipFile(path) as archive:
        return [f.filename for f in archive.list() if not f.is_directory and _is_font(f.filename)]


def _extract_zip(data_dir, root, archive, members, *, known_cache=None):
    files, added, pending = {}, 0, []
    budget = [LIMIT_TOTAL]
    for name, member in members.items():
        if member.file_size <= _IN_MEMORY_LIMIT:
            buf = bytearray()
            for chunk in stream_zip_bounded(archive, member, LIMIT_FONT, budget=budget):
                buf.extend(chunk)
            sha, dest, created = _add_bytes(
                data_dir, root, name, bytes(buf), pending=pending, known_cache=known_cache
            )
        else:
            sha, dest, created = _add_chunks(
                data_dir,
                root,
                name,
                stream_zip_bounded(archive, member, LIMIT_FONT, budget=budget),
                pending=pending,
                known_cache=known_cache,
            )
        files[sha] = str(dest)
        added += int(created)
    _flush_fonts(data_dir, pending)
    return files, added


def _extract_7z(data_dir, root, archive, chosen, unpacked_total, *, known_cache=None):
    files, added, pending = {}, 0, []
    if not chosen:
        return files, added
    if shutil.disk_usage(root).free < unpacked_total + 64 * 1024**2:
        raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
    budget = [LIMIT_TOTAL]
    with tempfile.TemporaryDirectory(dir=root, prefix=_TEMPORARY) as folder:
        folder = Path(folder).resolve()
        archive.extract(path=str(folder), targets=chosen)
        for name in chosen:
            member = folder / PurePosixPath(name.replace("\\", "/"))
            if (
                member.is_symlink()
                or not member.is_file()
                or not member.resolve().is_relative_to(folder)
            ):
                raise MediaError("ARCHIVE_UNSAFE", "压缩包展开后验证失败")
            sha, dest, created = _add_file(
                data_dir,
                root,
                name,
                member,
                budget=budget,
                in_root=True,
                pending=pending,
                known_cache=known_cache,
            )
            files[sha] = str(dest)
            added += int(created)
    _flush_fonts(data_dir, pending)
    return files, added


def _extract_rar(data_dir, root, path, chosen, *, known_cache=None):
    files, added, pending = {}, 0, []
    found = rar.members(path, chosen, LIMIT_FONT, LIMIT_TOTAL, volumes=True)
    with closing(found):
        for name, data in found:
            sha, dest, created = _add_bytes(
                data_dir, root, name, data, pending=pending, known_cache=known_cache
            )
            files[sha] = str(dest)
            added += int(created)
    _flush_fonts(data_dir, pending)
    return files, added


def _from_archive(data_dir, root, path, *, known_cache=None):
    limits = dict(limit_file=LIMIT_FONT, limit_total=LIMIT_TOTAL, nested=True)
    if path.suffix.lower() == ".rar":
        chosen = _safe_members(rar.listing(path), FONT_SUFFIXES, **limits)
        return _extract_rar(data_dir, root, path, chosen, known_cache=known_cache)
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = zip_members(archive, FONT_SUFFIXES, **limits)
            return _extract_zip(data_dir, root, archive, members, known_cache=known_cache)
    import py7zr

    with py7zr.SevenZipFile(path) as archive:
        unpacked_total = check_7z_bounds(archive, LIMIT_TOTAL)
        chosen = seven_zip_members(archive, FONT_SUFFIXES, **limits)
        return _extract_7z(data_dir, root, archive, chosen, unpacked_total, known_cache=known_cache)


def _receipt_id(path, signature):
    return "fonts-v1:" + token([str(path), signature])


def _verify_files(files, root):
    for sha, name in files.items():
        dest = Path(name)
        if not dest.is_relative_to(root) or not dest.is_file() or dest.is_symlink():
            return None
        if not _verified_digest_ok(dest, sha):
            return None
    return files


def _current(data_dir, cid, path, signature, root):
    """Destinations recorded for this exact source, or None when any of them is missing."""
    state, files = _receipt(data_dir, cid, _receipt_id(path, signature))
    if state != "done" or not isinstance(files, dict):
        return None
    return _verify_files(files, root)


_verified = OrderedDict()
_verified_lock = threading.Lock()


def _check_members(path):
    """收集前先看清单：展开后的大小、路径安全和空字体，不解压任何内容。返回字体个数。"""
    limits = dict(limit_file=LIMIT_FONT, limit_total=LIMIT_TOTAL, nested=True)
    if path.suffix.lower() == ".rar":
        entries = rar.listing(path)
        chosen, sizes = _safe_members(entries, FONT_SUFFIXES, **limits), {e[0]: e[1] for e in entries}
    elif path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = zip_members(archive, FONT_SUFFIXES, **limits)
        chosen, sizes = list(members), {name: m.file_size for name, m in members.items()}
    else:
        import py7zr

        with py7zr.SevenZipFile(path) as archive:
            check_7z_bounds(archive, LIMIT_TOTAL)
            chosen = seven_zip_members(archive, FONT_SUFFIXES, **limits)
            sizes = {m.filename: m.uncompressed for m in archive.files}
    for name in chosen:
        if sizes[name] == 0:
            raise MediaError("FONT_INVALID", f"字体文件为空：{name}")
    return len(chosen)


def _free_space(root):
    """字体目录所在卷的剩余空间；目录还没建好时看它的上级。"""
    while not root.exists() and root != root.parent:
        root = root.parent
    return shutil.disk_usage(root).free


class _FontFolder:
    """字体目录在一次收集里只核对一次；用不了时，每个字体包都按同一个原因保留。"""

    def __init__(self, data_dir, config, roots, register):
        self.data_dir, self.config, self.roots, self.register = data_dir, config, roots, register
        self.root = self.error = None

    def get(self):
        if self.error:
            raise self.error
        if self.root is None:
            try:
                self.root = self._open()
            except MediaError as exc:
                self.error = exc
                raise
        return self.root

    def _open(self):
        root = font_root(self.config)
        for other in filter(None, self.roots):
            base = Path(other).resolve()
            if root.is_relative_to(base) or base.is_relative_to(root):
                raise MediaError("FONT_ROOT", "字体目录不能与下载目录或映射目录互相包含")
        ensure_root(
            self.data_dir, root, demo=self.config.get("mode") == "demo", register=self.register
        )
        return root


def _check_empty_members(chosen, sizes):
    for name in chosen:
        if sizes[name] == 0:
            raise MediaError("FONT_INVALID", f"字体文件为空：{name}")


def _collect_archive(
    data_dir, cid, folder, path, signature, package, packages, *, dry_run, known_cache
):
    """单次打开压缩包完成字体筛查、边界校验与解压收集，无字体时记录空回执避免重复打开。"""
    limits = dict(limit_file=LIMIT_FONT, limit_total=LIMIT_TOTAL, nested=True)
    suffix = path.suffix.lower()

    def _record_empty():
        if not dry_run:
            if stamp(path) != signature:
                raise MediaError("STALE_PLAN", "字体源文件已变化")
            _receipt(data_dir, cid, _receipt_id(path, signature), {}, "done")

    def _prepare(count):
        packages.append(package)
        root = folder.get()
        if not signature[2]:
            raise MediaError("FONT_INVALID", f"字体文件为空：{path.name}")
        if _free_space(root) < signature[2] * 4 + 64 * 1024**2:
            raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
        if dry_run:
            package.update(status="pending", fonts=count, reason="字体尚未收集（仅预览）")
            return None
        return root

    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            if not any(not m.is_dir() and _is_font(m.filename) for m in archive.infolist()):
                _record_empty()
                return None
            members = zip_members(archive, FONT_SUFFIXES, **limits)
            _check_empty_members(members, {name: m.file_size for name, m in members.items()})
            root = _prepare(len(members))
            if root is None:
                return None
            return _extract_zip(data_dir, root, archive, members, known_cache=known_cache)

    if suffix == ".rar":
        entries = rar.listing(path)
        if not any(_is_font(e[0]) for e in entries):
            _record_empty()
            return None
        chosen = _safe_members(entries, FONT_SUFFIXES, **limits)
        _check_empty_members(chosen, {e[0]: e[1] for e in entries})
        root = _prepare(len(chosen))
        if root is None:
            return None
        return _extract_rar(data_dir, root, path, chosen, known_cache=known_cache)

    import py7zr

    with py7zr.SevenZipFile(path) as archive:
        if not any(not f.is_directory and _is_font(f.filename) for f in archive.list()):
            _record_empty()
            return None
        unpacked_total = check_7z_bounds(archive, LIMIT_TOTAL)
        chosen = seven_zip_members(archive, FONT_SUFFIXES, **limits)
        _check_empty_members(chosen, {m.filename: m.uncompressed for m in archive.files})
        root = _prepare(len(chosen))
        if root is None:
            return None
        return _extract_7z(
            data_dir, root, archive, chosen, unpacked_total, known_cache=known_cache
        )


def collect(data_dir, config, collection, assets, *, dry_run=False):
    """Copy every font of these assets. Sources that could not be handled are simply absent.

    ``packages`` says what became of each font file or pack: ``collected``, ``pending`` (a dry
    run found nothing against collecting it) or ``failed`` with the reason. The worker, the
    cleanup preview and the cleanup itself all read it, so they cannot disagree."""
    covered, outputs, loose, packages, added = {}, {}, {}, [], 0
    roots = source_roots(data_dir, config)
    folder = _FontFolder(data_dir, config, roots, register=not dry_run)
    known_cache = {}
    cid = collection["id"]
    for asset in assets:
        relative = asset.get("relative") or Path(asset["path"]).name
        suffix = Path(asset["path"]).suffix.lower()
        if suffix not in FONT_SUFFIXES and suffix not in ARCHIVES:
            continue
        if rar.continues(asset["path"]):
            continue  # its fonts are read through the first volume
        package = {
            "relative": relative,
            "path": str(asset["path"]),
            "transfer_id": asset.get("transfer_id"),
            "status": "failed",
            "reason": "",
            "fonts": 0,
            "duplicates": 0,
        }
        try:
            path = confined(asset["path"], roots)
            signature = stamp(path)
            rid = _receipt_id(path, signature)
            state, recorded = _receipt(data_dir, cid, rid)
            if suffix in ARCHIVES and state == "done" and recorded == {}:
                continue
            files = None
            if state == "done" and isinstance(recorded, dict) and recorded:
                packages.append(package)
                root = folder.get()
                files = _verify_files(recorded, root)
            if files is None:
                if suffix in ARCHIVES:
                    extracted = _collect_archive(
                        data_dir,
                        cid,
                        folder,
                        path,
                        signature,
                        package,
                        packages,
                        dry_run=dry_run,
                        known_cache=known_cache,
                    )
                    if extracted is None:
                        continue
                    files, newly_added = extracted
                else:
                    if package not in packages:
                        packages.append(package)
                    root = folder.get()
                    if not signature[2]:
                        raise MediaError("FONT_INVALID", f"字体文件为空：{path.name}")
                    if _free_space(root) < signature[2] + 64 * 1024**2:
                        raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
                    if dry_run:
                        package.update(status="pending", fonts=1, reason="字体尚未收集（仅预览）")
                        continue
                    sha, dest, created = _add_file(
                        data_dir, root, path.name, path, known_cache=known_cache
                    )
                    files = {sha: str(dest)}
                    newly_added = int(created)
                if stamp(path) != signature:
                    raise MediaError("STALE_PLAN", "字体源文件已变化")
                _receipt(data_dir, cid, rid, files, "done")
                added += newly_added
            covered[str(path)] = signature
            if suffix in FONT_SUFFIXES:
                loose[str(path)] = next(iter(files.values()))
            package.update(
                status="collected",
                fonts=len(files),
                duplicates=sum(name in outputs for name in files.values()),
            )
            for name in files.values():
                outputs[name] = stamp(Path(name))
        except MediaError as exc:
            package["reason"] = exc.message
        except Exception as exc:
            # Corrupt or encrypted archives raise library-specific errors. The source
            # stays uncovered, so it is reported and never removed.
            package["reason"] = f"字体读取失败（{type(exc).__name__}）"
        if package["status"] == "failed" and package not in packages:
            packages.append(package)
    return {
        "covered": covered,
        "outputs": outputs,
        "loose": loose,
        "problems": [f"{p['relative']}：{p['reason']}" for p in packages if p["reason"]],
        "packages": packages,
        "directory": folder.error.message if folder.error else "",
        "added": added,
    }


def report_summary(result):
    """片单报告里的字体一栏：收集了多少，哪些包没收集、为什么。"""
    packages = result["packages"]
    return {
        "files": len(result["outputs"]),
        "problems": result["problems"],
        "packages": [
            {k: p[k] for k in ("relative", "transfer_id", "status", "reason", "fonts", "duplicates")}
            for p in packages
            if p["status"] != "collected"
        ],
        "collected": sum(p["status"] == "collected" for p in packages),
        "duplicates": sum(p["duplicates"] for p in packages),
        "directory": result["directory"],
    }
