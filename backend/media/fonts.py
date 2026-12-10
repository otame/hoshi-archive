"""Gather the fonts shipped with releases into one folder, storing each distinct file once."""

import hashlib
import os
import shutil
import tempfile
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path, PurePosixPath

from . import rar
from .cleanup import _receipt
from .core import FONT_SUFFIXES, MediaError, clean_segment, confined, digest, stamp, token
from .library_roots import ensure_root
from .publish import source_roots
from .subtitles import (
    _safe_members,
    check_7z_bounds,
    database,
    decoded_name,
    stream_zip_bounded,
)

ARCHIVES = {".zip", ".7z", ".rar"}
LIMIT_FONT = 128 * 1024 * 1024
LIMIT_TOTAL = 4 * 1024 * 1024 * 1024
_TEMPORARY = ".hoshi-font-"


def font_root(config):
    raw = config.get("font_root")
    if not raw:
        raise MediaError("FONT_ROOT", "请在“设置 → 目录与入库”填写字体目录")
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
            raise MediaError("FONT_ROOT", "字体目录不能与下载目录或映射目录互相包含")
    for field in ("tv_root", "movie_root", "tracking_root"):
        other = config.get(field)
        if other:
            base = Path(other).resolve()
            if root.is_relative_to(base) or base.is_relative_to(root):
                raise MediaError("FONT_ROOT", "字体目录不能与媒体库目录互相包含")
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


def _copy_chunks(chunks, target, limit=LIMIT_FONT, budget=None):
    checksum, size = hashlib.sha256(), 0
    for chunk in chunks:
        size += len(chunk)
        if size > limit:
            raise MediaError("FONT_LIMIT", "单个字体超过大小限制")
        if budget is not None:
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise MediaError("ARCHIVE_LIMIT", "字体压缩包展开大小超过限制")
        checksum.update(chunk)
        target.write(chunk)
    return checksum.hexdigest(), size


def _copy(source, target, limit=LIMIT_FONT, budget=None):
    def _iter():
        while chunk := source.read(1024 * 1024):
            yield chunk

    return _copy_chunks(_iter(), target, limit=limit, budget=budget)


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


class _Unclosed:
    """Lend an already open stream to `_add`, which closes what it opens."""

    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self.stream

    def __exit__(self, *exc):
        return False


def _add(data_dir, root, name, open_source, *, budget=None):
    with open_source() as source:
        def _iter():
            while chunk := source.read(1024 * 1024):
                yield chunk

        return _add_chunks(data_dir, root, name, _iter(), budget=budget)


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
    if path.suffix.lower() == ".rar":
        with rar.opened(path) as archive:
            entries, infos = rar.listing(archive)
            chosen = _safe_members(
                entries,
                FONT_SUFFIXES,
                limit_file=LIMIT_FONT,
                limit_total=LIMIT_TOTAL,
                nested=True,
            )
            for name in chosen:
                sha, dest, created = rar.extract(
                    archive,
                    infos[name],
                    lambda stream, n=name: _add(
                        data_dir, root, n, lambda: _Unclosed(stream), budget=budget
                    ),
                    budget,
                )
                files[sha] = str(dest)
                added += int(created)
        return files, added
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = {}
            raw_seen = set()
            for member in archive.infolist():
                if member.filename in raw_seen:
                    raise MediaError("ARCHIVE_UNSAFE", "压缩包中有重复文件名")
                raw_seen.add(member.filename)
                decoded = decoded_name(member)
                if decoded in members:
                    raise MediaError("ARCHIVE_UNSAFE", "压缩包中有重复文件名")
                members[decoded] = member
            chosen = _safe_members(
                [
                    (name, m.file_size, m.is_dir(), (m.external_attr >> 16) & 0o170000 == 0o120000)
                    for name, m in members.items()
                ],
                FONT_SUFFIXES,
                limit_file=LIMIT_FONT,
                limit_total=LIMIT_TOTAL,
                nested=True,
            )
            for name in chosen:
                sha, dest, created = _add_chunks(
                    data_dir,
                    root,
                    name,
                    stream_zip_bounded(archive, members[name], LIMIT_FONT, budget=budget),
                )
                files[sha] = str(dest)
                added += int(created)
        return files, added
    import py7zr

    with py7zr.SevenZipFile(path) as archive:
        unpacked_total = check_7z_bounds(archive, LIMIT_TOTAL)
        chosen = _safe_members(
            [
                (m.filename, m.uncompressed or 0, m.is_directory, m.is_symlink or m.is_junction or m.is_socket)
                for m in archive.files
            ],
            FONT_SUFFIXES,
            limit_file=LIMIT_FONT,
            limit_total=LIMIT_TOTAL,
            nested=True,
        )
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
                sha, dest, created = _add(
                    data_dir,
                    root,
                    name,
                    lambda p=member: p.open("rb"),
                    budget=budget,
                )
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


def collect(data_dir, config, collection, assets, *, dry_run=False):
    """Copy every font of these assets. Sources that could not be handled are simply absent."""
    covered, outputs, problems, added = {}, {}, [], 0
    roots = source_roots(data_dir, config)
    root = None
    for asset in assets:
        relative = asset.get("relative") or Path(asset["path"]).name
        suffix = Path(asset["path"]).suffix.lower()
        if suffix not in FONT_SUFFIXES and suffix not in ARCHIVES:
            continue
        if rar.continues(asset["path"]):
            continue  # its fonts are read through the first volume
        try:
            path = confined(asset["path"], roots)
            signature = stamp(path)
            if suffix in ARCHIVES and not archive_fonts(path):
                continue
            if root is None:
                candidate_root = font_root(config)
                for other in filter(None, roots):
                    base = Path(other).resolve()
                    if candidate_root.is_relative_to(base) or base.is_relative_to(
                        candidate_root
                    ):
                        raise MediaError(
                            "FONT_ROOT", "字体目录不能与下载目录或映射目录互相包含"
                        )
                ensure_root(
                    data_dir,
                    candidate_root,
                    demo=config.get("mode") == "demo",
                    register=not dry_run,
                )
                root = candidate_root
            files = _current(data_dir, collection["id"], path, signature, root)
            if files is None:
                if dry_run:
                    problems.append(f"{relative}：字体尚未收集（仅预览）")
                    continue
                free = shutil.disk_usage(root).free
                if free < signature[2] * (4 if suffix in ARCHIVES else 1) + 64 * 1024**2:
                    raise MediaError("NO_SPACE", "字体目录所在卷空间不足")
                if suffix in ARCHIVES:
                    files, newly_added = _from_archive(data_dir, root, path)
                else:
                    sha, dest, created = _add(
                        data_dir, root, path.name, lambda p=path: p.open("rb")
                    )
                    files = {sha: str(dest)}
                    newly_added = int(created)
                if stamp(path) != signature:
                    raise MediaError("STALE_PLAN", "字体源文件已变化")
                _receipt(data_dir, collection["id"], _receipt_id(path, signature), files, "done")
                added += newly_added
            covered[str(path)] = signature
            for name in files.values():
                outputs[name] = stamp(Path(name))
        except MediaError as exc:
            problems.append(f"{relative}：{exc.message}")
        except Exception as exc:
            # Corrupt or encrypted archives raise library-specific errors. The source
            # stays uncovered, so it is reported and never removed.
            problems.append(f"{relative}：字体读取失败（{type(exc).__name__}）")
    return {"covered": covered, "outputs": outputs, "problems": problems, "added": added}
