"""Read RAR packs, multi-volume sets included, under the same rules as ZIP and 7z.

The listing is parsed in Python before anything is read, so the path, link and size
checks never depend on an external program. Members stored without compression are
read directly. Compressed members are decoded by an installed RAR tool (unrar, 7-Zip,
bsdtar or unar); every member is checked against the CRC in its header, so a tool that
cannot decode this kind of RAR is passed over for the next one instead of trusted.
Nothing is written next to the archive: the data is streamed to the caller.
"""

import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import rarfile

from .core import MediaError

# "Show.part2.rar" and the old-style "Show.r00", "Show.s01" continue a set that only
# its first volume ("Show.part1.rar" or "Show.rar") can be read from.
_NEW_VOLUME = re.compile(r"\.part(\d{1,4})\.rar$", re.I)
_OLD_VOLUME = re.compile(r"\.[rs]\d{2}$", re.I)


class _Bsdtar(rarfile.ToolSetup):
    """rarfile's bsdtar line puts "--" after "-f", where it is read as the archive name.

    bsdtar also reads a member name as a pattern: "[01]" would be a character class.
    """

    def open_cmdline(self, pwd, rarfn, filefn=None):
        cmdline = [rarfile.BSDTAR_TOOL, "-x", "--to-stdout", "-f", rarfn]
        if filefn:
            cmdline += ["--", re.sub(r"([\\\[\]*?])", r"\\\1", filefn)]
        return cmdline


# Preferred decoders first. Debian's 7-Zip build has no RAR codec, bsdtar cannot read
# a file that spans volumes, and old unar builds predate RAR5: the CRC check sorts it out.
_TOOLS = (
    rarfile.ToolSetup(rarfile.UNRAR_CONFIG),
    rarfile.ToolSetup(rarfile.SEVENZIP2_CONFIG),
    rarfile.ToolSetup(rarfile.SEVENZIP_CONFIG),
    _Bsdtar(rarfile.BSDTAR_CONFIG),
    rarfile.ToolSetup(rarfile.UNAR_CONFIG),
)
_found, _looked = [], None
_setup = threading.Lock()
_switch = threading.Lock()


def is_volume(name):
    """Any file of a RAR set: a single archive, a first volume or a later one."""
    name = str(name)
    return name.casefold().endswith(".rar") or bool(_OLD_VOLUME.search(name))


def continues(name):
    """A later volume. It is read, imported and cleaned up with its first volume."""
    name = str(name)
    if _OLD_VOLUME.search(name):
        return True
    part = _NEW_VOLUME.search(name)
    return bool(part) and int(part[1]) > 1


def decoders():
    """The installed tools that answer, best first.

    Found tools are kept for the process; when there are none, look again a minute
    later, so a decoder installed while the service runs is picked up.
    """
    global _found, _looked
    with _setup:
        if _looked is None or not _found and time.monotonic() - _looked > 60:
            _found = [setup for setup in _TOOLS if setup.check()]
            _looked = time.monotonic()
        return list(_found)


def available():
    return bool(decoders())


@contextmanager
def opened(source):
    """A RarFile for a path (later volumes are found beside it) or a file object."""
    try:
        archive = rarfile.RarFile(source, errors="strict")
    except rarfile.NeedFirstVolume as exc:
        raise MediaError("ARCHIVE_VOLUME", "这是 RAR 分卷的后续卷，需要从第一卷读取") from exc
    except (rarfile.Error, OSError, EOFError) as exc:
        raise MediaError("SUBTITLE_INVALID", "RAR 压缩包无效或分卷不全") from exc
    try:
        if archive.needs_password():
            raise MediaError("ARCHIVE_UNSAFE", "不支持加密压缩包")
        yield archive
    finally:
        archive.close()


def listing(archive):
    """Entries in the form `_safe_members` checks, and each entry's header by name."""
    entries, infos = [], {}
    for info in archive.infolist():
        if info.needs_password():
            raise MediaError("ARCHIVE_UNSAFE", "不支持加密压缩包")
        # File copies, hard links and symbolic links all point at another path.
        link = info.is_symlink() or getattr(info, "file_redir", None) is not None
        entries.append((info.filename, info.file_size, info.is_dir(), link))
        infos[info.filename] = info
    return entries, infos


def volumes(path):
    """Every volume file of the set that starts at `path`, as the archive names them."""
    with opened(path) as archive:
        return [Path(v) for v in archive.volumelist()]


def files(path):
    """Member file names, without reading any data."""
    with opened(path) as archive:
        entries, _ = listing(archive)
        return tuple(name for name, _size, directory, _link in entries if not directory)


def read_bounded(stream, limit, budget=None, chunk_size=65536):
    """Read to the end (which runs the CRC check) within the per-file and total limits."""
    chunks, size = [], 0
    while chunk := stream.read(chunk_size):
        size += len(chunk)
        if size > limit:
            raise MediaError("ARCHIVE_LIMIT", "压缩包内单个文件超过大小限制")
        if budget is not None:
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
        chunks.append(chunk)
    return b"".join(chunks)


def _plain(info):
    return (
        info.compress_type == rarfile.RAR_M0
        and not info.needs_password()
        and getattr(info, "file_redir", None) is None
    )


def _open(archive, info, setup):
    if setup is None:
        return archive.open(info)
    # rarfile reads its tool from a module global when the stream is opened.
    with _switch:
        previous = rarfile.CURRENT_SETUP
        rarfile.CURRENT_SETUP = setup
        try:
            return archive.open(info)
        finally:
            rarfile.CURRENT_SETUP = previous


def extract(archive, info, consume, budget=None):
    """Return `consume(stream)` for one member; `consume` must read the stream to its end.

    A failing tool's partial output is discarded: `budget` is restored before the
    next tool is tried. Size limits raised by `consume` are final.
    """
    if _plain(info):
        try:
            with _open(archive, info, None) as stream:
                return consume(stream)
        except (rarfile.Error, OSError) as exc:
            raise MediaError("SUBTITLE_INVALID", "RAR 压缩包已损坏") from exc
    tools = decoders()
    if not tools:
        raise MediaError(
            "RAR_TOOL", "解压 RAR 需要 unrar、7-Zip、bsdtar 或 unar，当前系统未安装"
        )
    remaining = budget[0] if budget is not None else None
    failure = None
    for setup in tools:
        try:
            with _open(archive, info, setup) as stream:
                return consume(stream)
        except (rarfile.Error, OSError) as exc:
            failure = exc
            if budget is not None:
                budget[0] = remaining
    raise MediaError(
        "RAR_TOOL", "已安装的 RAR 解压组件无法解开这个压缩包，请手动解压"
    ) from failure
