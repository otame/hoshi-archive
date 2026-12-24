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


def _known(data_dir, sha, root):
    with database(data_dir) as db:
        row = db.execute("SELECT path FROM fonts WHERE sha256=?", (sha,)).fetchone()
    if row:
        path = Path(row["path"])
        if (
            path.is_relative_to(root)
            and not path.is_symlink()
            and path.is_file()
            and digest(path) == sha
        ):
            return path
    return None


def _store(data_dir, root, name, temporary, sha):
    """Install one verified temporary file. An existing different file is never replaced."""
    from .layout_migration import _new_name

    existing = _known(data_dir, sha, root)
    if existing:
        return existing, False
    raw = PurePosixPath(name.replace("\\", "/"))
    stem, suffix = clean_segment(raw.stem), raw.suffix.lower()
    created = False
    for candidate in (root / (stem + suffix), root / f"{stem}-{sha[:8]}{suffix}"):
        if candidate.is_symlink():
            continue
        if candidate.is_file() and digest(candidate) == sha:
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
    with database(data_dir) as db:
        db.execute(
            "INSERT OR REPLACE INTO fonts VALUES(?,?,?)", (sha, str(candidate), raw.name)
        )
    return candidate, created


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


def _add_chunks(data_dir, root, name, chunks, *, budget=None):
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
        dest, created = _store(data_dir, root, name, temporary, sha)
        return sha, dest, created
    finally:
        temporary.unlink(missing_ok=True)


def _add_file(data_dir, root, name, path, *, budget=None):
    with path.open("rb") as source:
        chunks = iter(lambda: source.read(1024 * 1024), b"")
        return _add_chunks(data_dir, root, name, chunks, budget=budget)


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


def _from_archive(data_dir, root, path):
    files, added = {}, 0
    budget = [LIMIT_TOTAL]
    limits = dict(limit_file=LIMIT_FONT, limit_total=LIMIT_TOTAL, nested=True)
    if path.suffix.lower() == ".rar":
        # Later volumes are read from beside the first one.
        chosen = _safe_members(rar.listing(path), FONT_SUFFIXES, **limits)
        # One font at a time is held in memory, at most LIMIT_FONT.
        found = rar.members(path, chosen, LIMIT_FONT, LIMIT_TOTAL, volumes=True)
        with closing(found):
            for name, data in found:
                sha, dest, created = _add_chunks(data_dir, root, name, [data])
                files[sha] = str(dest)
                added += int(created)
        return files, added
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = zip_members(archive, FONT_SUFFIXES, **limits)
            for name, member in members.items():
                sha, dest, created = _add_chunks(
                    data_dir,
                    root,
                    name,
                    stream_zip_bounded(archive, member, LIMIT_FONT, budget=budget),
                )
                files[sha] = str(dest)
                added += int(created)
        return files, added
    import py7zr

    with py7zr.SevenZipFile(path) as archive:
        unpacked_total = check_7z_bounds(archive, LIMIT_TOTAL)
        chosen = seven_zip_members(archive, FONT_SUFFIXES, **limits)
        if not chosen:
            return files, added
        if shutil.disk_usage(root).free < unpacked_total + 64 * 1024**2:
            raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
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
                if member.stat().st_size > LIMIT_FONT:
                    raise MediaError("FONT_LIMIT", "单个字体超过大小限制")
                sha, dest, created = _add_file(data_dir, root, name, member, budget=budget)
                files[sha] = str(dest)
                added += int(created)
    return files, added


def _receipt_id(path, signature):
    return "fonts-v1:" + token([str(path), signature])


def _current(data_dir, cid, path, signature, root):
    """Destinations recorded for this exact source, or None when any of them is missing."""
    state, files = _receipt(data_dir, cid, _receipt_id(path, signature))
    if state != "done" or not isinstance(files, dict):
        return None
    for sha, name in files.items():
        dest = Path(name)
        if not dest.is_relative_to(root) or not dest.is_file() or dest.is_symlink():
            return None
        # The size and time are part of the recorded identity; hash only on a change.
        marker = (sha, tuple(stamp(dest)))
        with _verified_lock:
            cached = _verified.get(name)
            if cached == marker:
                _verified.move_to_end(name)
                continue
        if digest(dest) != sha:
            return None
        with _verified_lock:
            _verified[name] = marker
            _verified.move_to_end(name)
            while len(_verified) > 8192:
                _verified.popitem(last=False)
    return files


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


def collect(data_dir, config, collection, assets, *, dry_run=False):
    """Copy every font of these assets. Sources that could not be handled are simply absent.

    ``packages`` says what became of each font file or pack: ``collected``, ``pending`` (a dry
    run found nothing against collecting it) or ``failed`` with the reason. The worker, the
    cleanup preview and the cleanup itself all read it, so they cannot disagree."""
    covered, outputs, packages, added = {}, {}, [], 0
    roots = source_roots(data_dir, config)
    folder = _FontFolder(data_dir, config, roots, register=not dry_run)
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
            if suffix in ARCHIVES and not archive_fonts(path):
                continue
            packages.append(package)
            root = folder.get()
            files = _current(data_dir, collection["id"], path, signature, root)
            if files is None:
                count = _check_members(path) if suffix in ARCHIVES else 1
                if not signature[2]:
                    raise MediaError("FONT_INVALID", f"字体文件为空：{path.name}")
                if _free_space(root) < signature[2] * (4 if suffix in ARCHIVES else 1) + 64 * 1024**2:
                    raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
                if dry_run:
                    package.update(status="pending", fonts=count, reason="字体尚未收集（仅预览）")
                    continue
                if suffix in ARCHIVES:
                    files, newly_added = _from_archive(data_dir, root, path)
                else:
                    sha, dest, created = _add_file(data_dir, root, path.name, path)
                    files = {sha: str(dest)}
                    newly_added = int(created)
                if stamp(path) != signature:
                    raise MediaError("STALE_PLAN", "字体源文件已变化")
                _receipt(data_dir, collection["id"], _receipt_id(path, signature), files, "done")
                added += newly_added
            covered[str(path)] = signature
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
