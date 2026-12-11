"""Read RAR subtitle and font packs through RARLAB's unrar library (the unrar2-cffi wheel).

unrar2-cffi's own RarFile reads every member without a size bound, stops quietly on a
damaged archive and only takes ASCII passwords. These helpers call the same library
functions directly: a listing pass that never unpacks, then one pass that streams only
the chosen members into memory and stops unrar as soon as a limit is exceeded. A
password reaches unrar through its callback, which covers encrypted file names too.

An uploaded or downloaded pack is a single file, so volumes are refused there. A pack
that came with a download is read from disk through its first volume (`volumes=True`):
unrar then opens the later volumes beside it, and only regular files in the same
folder are accepted.
"""

import re
from pathlib import Path

from .core import (
    PASSWORD_CODES,
    WRONG_OR_DAMAGED,
    MediaError,
    password_needed,
    password_wrong,
)

# Values from unrar's dll.hpp that unrar2-cffi does not export.
OM_LIST = 0  # RAR_OM_LIST: each member once, from the volume where it starts
END_ARCHIVE = 10
BAD_DATA = 12
SPLIT_BEFORE = 0x01  # RHDF_SPLITBEFORE
SPLIT = SPLIT_BEFORE | 0x02  # | RHDF_SPLITAFTER
ENCRYPTED = 0x04  # RHDF_ENCRYPTED
DIRECTORY = 0x20  # RHDF_DIRECTORY
VOLUME = 0x0001  # ROADF_VOLUME
FIRST_VOLUME = 0x0100  # ROADF_FIRSTVOLUME
VOLUME_OPENED = 1  # RAR_VOL_NOTIFY; RAR_VOL_ASK (0) means it was not found
UNIX = 3  # HOST_UNIX
S_IFMT, S_IFLNK = 0o170000, 0o120000

# "Show.part2.rar" and the old-style "Show.r00", "Show.s01" continue a set that only
# its first volume ("Show.part1.rar" or "Show.rar") can be read from.
_NEW_VOLUME = re.compile(r"\.part(\d{1,4})\.rar$", re.IGNORECASE)
_OLD_VOLUME = re.compile(r"\.[rs]\d{2}$", re.IGNORECASE)
_SINGLE = "不支持分卷压缩包，请合并分卷后再上传"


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


def _library():
    # Importing unrarlib registers the C callback trampoline used below.
    from unrar.cffi import unrarlib  # noqa: F401
    from unrar.cffi._unrarlib import ffi, lib

    return ffi, lib


class _Archive:
    """An open archive whose callback answers one password prompt and feeds `sink`.

    `opened` lists the volumes unrar has read so far, the first one included.
    """

    def __init__(self, path, mode, password="", sink=None, volumes=False):
        self.ffi, self.lib = ffi, lib = _library()
        self.password, self.sink, self.answered = password, sink, False
        self.volumes, self.opened = volumes, [Path(path)]
        self.missing = self.refused = None  # names of a later volume
        self.handle = ffi.NULL
        self._callback = ffi.new_handle(self._message)
        self._name = ffi.new("wchar_t[]", str(path))
        self._data = ffi.new(
            "struct RAROpenArchiveDataEx *",
            {
                "ArcNameW": self._name,
                "OpenMode": mode,
                "Callback": ffi.cast("UNRARCALLBACK", lib.PyUNRARCALLBACKStub),
                "UserData": int(ffi.cast("intptr_t", self._callback)),
            },
        )
        self.handle = lib.RAROpenArchiveEx(self._data)
        if self.handle == ffi.NULL:
            self.check(self._data.OpenResult)
            raise ValueError(
                f"unrar could not open the archive ({self._data.OpenResult})"
            )
        if self._data.Flags & VOLUME and not volumes:
            self.close()
            raise MediaError("ARCHIVE_UNSAFE", _SINGLE)
        if self._data.Flags & VOLUME and not self._data.Flags & FIRST_VOLUME:
            self.close()
            raise MediaError(
                "ARCHIVE_VOLUME", "这是 RAR 分卷的后续卷，需要从第一卷读取"
            )

    def _message(self, message, p1, p2):
        # unrar reads 0 as "go on", so nothing here may raise.
        ffi, lib = self.ffi, self.lib
        if message == lib.UCM_PROCESSDATA and self.sink:
            return self.sink(ffi.buffer(ffi.cast("char *", p1), p2))
        if message == lib.UCM_NEEDPASSWORDW and self.password and not self.answered:
            # Answer once: unrar keeps the password, so a second ask means it is wrong.
            self.answered = True
            text = ffi.new("wchar_t[]", self.password)
            if ffi.sizeof(text) > p2 * ffi.sizeof("wchar_t"):
                return -1
            ffi.memmove(ffi.cast("wchar_t *", p1), text, ffi.sizeof(text))
            return 1
        if message == lib.UCM_CHANGEVOLUMEW and self.volumes:
            return self._next_volume(ffi.string(ffi.cast("wchar_t *", p1)), p2)
        if message == lib.UCM_CHANGEVOLUME and self.volumes and p2 == VOLUME_OPENED:
            # The same volume by its ANSI name, sent only after the wide one passed.
            return 1
        return -1  # Refuse other prompts: huge dictionaries, volumes of a single file.

    def _next_volume(self, name, found):
        try:
            path = Path(name)
            if found != VOLUME_OPENED:
                self.missing = path.name
            elif (
                path.parent == self.opened[0].parent
                and not path.is_symlink()
                and path.is_file()
            ):
                self.opened.append(path)
                return 1
            else:
                self.refused = path.name
        except Exception:  # noqa: BLE001 - unrar would read an escaped error as "go on"
            self.refused = str(name)
        return -1

    def check(self, result, name=""):
        lib = self.lib
        if result == lib.C_ERAR_SUCCESS:
            return
        if result == lib.C_ERAR_MISSING_PASSWORD:
            raise password_wrong() if self.password else password_needed()
        if result == lib.C_ERAR_BAD_PASSWORD:
            raise password_wrong()
        # A refused or missing volume stops unrar, whatever error it reports then.
        if self.refused:
            raise MediaError(
                "ARCHIVE_UNSAFE",
                f"RAR 分卷 {self.refused} 是链接或不在同一文件夹，已拒绝读取",
            )
        if self.missing:
            raise MediaError("ARCHIVE_VOLUME", f"RAR 分卷不全，缺少 {self.missing}")
        raise ValueError(f"unrar failed on {name!r} ({result})")

    def close(self):
        if self.handle != self.ffi.NULL:
            self.lib.RARCloseArchive(self.handle)
            self.handle = self.ffi.NULL

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def headers(self):
        while True:
            header = self.ffi.new("struct RARHeaderDataEx *")
            result = self.lib.RARReadHeaderEx(self.handle, header)
            if result == END_ARCHIVE:
                return
            self.check(result)
            yield header

    def process(self, operation):
        return self.lib.RARProcessFileW(
            self.handle, operation, self.ffi.NULL, self.ffi.NULL
        )


def _name(ffi, header):
    return ffi.string(header.FileNameW).replace("\\", "/")


def _listed(path, password, volumes):
    """Walk every header, so a volume set is read to its last volume.

    Return the entries and the volumes read.
    """
    ffi, lib = _library()
    # A single file is listed with the parts of members split across volumes, so one
    # that is cut off is refused. A set lists each member once, where it starts.
    mode = OM_LIST if volumes else lib.C_RAR_OM_LIST_INCSPLIT
    with _Archive(path, mode, password, volumes=volumes) as archive:
        listed = []
        for header in archive.headers():
            if header.Flags & ENCRYPTED and not password:
                raise password_needed()
            if header.Flags & SPLIT and not volumes:
                raise MediaError("ARCHIVE_UNSAFE", _SINGLE)
            link = bool(header.RedirType) or (
                header.HostOS == UNIX and header.FileAttr & S_IFMT == S_IFLNK
            )
            listed.append(
                (
                    _name(ffi, header),
                    header.UnpSize + (header.UnpSizeHigh << 32),
                    bool(header.Flags & DIRECTORY),
                    link,
                )
            )
            # In list mode this only seeks to the next header, in a later volume if needed.
            archive.check(archive.process(lib.C_RAR_SKIP))
        return listed, archive.opened


def entries(path, password="", volumes=False):
    """List members as (name, size, directory, link) without unpacking anything."""
    return _listed(path, password, volumes)[0]


def _on_disk(path):
    """List a pack that came with a download. Nobody can be asked for its password."""
    try:
        return _listed(path, None, True)
    except MediaError as exc:
        if exc.code in PASSWORD_CODES:
            raise MediaError("ARCHIVE_UNSAFE", "不支持加密压缩包") from exc
        raise


def listing(path):
    """`entries` of a pack on disk, read through its first volume."""
    return _on_disk(path)[0]


def files(path):
    """Member file names of a pack on disk, without unpacking anything."""
    return tuple(name for name, _size, folder, _link in listing(path) if not folder)


def volume_set(path):
    """Every volume of the set that starts at `path`, in order; just `path` for one file."""
    return _on_disk(path)[1]


def members(path, names, limit_file, limit_total, password="", volumes=False):
    """Yield (name, bytes) for the listed members, one at a time, in archive order."""
    ffi, lib = _library()
    wanted, found = set(names), set()
    state = {"current": None, "size": 0, "total": 0, "over": None}

    def sink(chunk):
        state["total"] += len(chunk)
        if state["total"] > limit_total:
            state["over"] = "压缩包展开大小超过限制"
            return -1
        if state["current"] is not None:
            state["size"] += len(chunk)
            if state["size"] > limit_file:
                state["over"] = "压缩包内单个文件超过大小限制"
                return -1
            state["current"].append(bytes(chunk))
        return 1

    with _Archive(path, lib.C_RAR_OM_EXTRACT, password, sink, volumes) as archive:
        for header in archive.headers():
            name = _name(ffi, header)
            # A part that continues a member skipped in the previous volume is skipped too.
            chosen = (
                name in wanted
                and name not in found
                and not header.Flags & (DIRECTORY | SPLIT_BEFORE)
            )
            if chosen:
                state["current"], state["size"] = [], 0
            result = archive.process(lib.C_RAR_TEST if chosen else lib.C_RAR_SKIP)
            chunks, state["current"] = state["current"], None
            if state["over"]:
                raise MediaError("ARCHIVE_LIMIT", state["over"])
            if result == BAD_DATA and password and header.Flags & ENCRYPTED:
                # RAR4 stores no password check, so a wrong password fails the CRC.
                raise password_wrong(WRONG_OR_DAMAGED)
            archive.check(result, name)
            if chosen:
                found.add(name)
                yield name, b"".join(chunks)
    missing = wanted - found
    if missing:
        raise ValueError(f"unrar did not return {sorted(missing)!r}")


def read(path, names, limit_file, limit_total, password="", volumes=False):
    """Return [(name, bytes)] for the listed members, in the order given."""
    found = dict(members(path, names, limit_file, limit_total, password, volumes))
    return [(name, found[name]) for name in names]
