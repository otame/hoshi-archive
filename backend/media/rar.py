"""Read RAR subtitle packs through RARLAB's unrar library (the unrar2-cffi wheel).

unrar2-cffi's own RarFile reads every member without a size bound, stops quietly on a
damaged archive and only takes ASCII passwords. These helpers call the same library
functions directly: a listing pass that never unpacks, then one pass that streams only
the chosen members into memory and stops unrar as soon as a limit is exceeded. A
password reaches unrar through its callback, which covers encrypted file names too.
"""

from .core import WRONG_OR_DAMAGED, MediaError, password_needed, password_wrong

# Values from unrar's dll.hpp that unrar2-cffi does not export.
END_ARCHIVE = 10
BAD_DATA = 12
SPLIT = 0x01 | 0x02  # RHDF_SPLITBEFORE | RHDF_SPLITAFTER
ENCRYPTED = 0x04  # RHDF_ENCRYPTED
DIRECTORY = 0x20  # RHDF_DIRECTORY
VOLUME = 0x0001  # ROADF_VOLUME
UNIX = 3  # HOST_UNIX
S_IFMT, S_IFLNK = 0o170000, 0o120000


def _library():
    # Importing unrarlib registers the C callback trampoline used below.
    from unrar.cffi import unrarlib  # noqa: F401
    from unrar.cffi._unrarlib import ffi, lib

    return ffi, lib


class _Archive:
    """An open archive whose callback answers one password prompt and feeds `sink`."""

    def __init__(self, path, mode, password="", sink=None):
        self.ffi, self.lib = ffi, lib = _library()
        self.password, self.sink, self.answered = password, sink, False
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
        if self._data.Flags & VOLUME:
            self.close()
            raise MediaError("ARCHIVE_UNSAFE", "不支持分卷压缩包，请合并分卷后再上传")

    def _message(self, message, p1, p2):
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
        return -1  # Refuse other prompts: volume changes and huge dictionaries.

    def check(self, result, name=""):
        lib = self.lib
        if result == lib.C_ERAR_SUCCESS:
            return
        if result == lib.C_ERAR_MISSING_PASSWORD:
            raise password_wrong() if self.password else password_needed()
        if result == lib.C_ERAR_BAD_PASSWORD:
            raise password_wrong()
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


def entries(path, password=""):
    """List members as (name, size, directory, link) without unpacking anything."""
    ffi, lib = _library()
    # Unlike RAR_OM_LIST, this mode also reports members split across volumes.
    with _Archive(path, lib.C_RAR_OM_LIST_INCSPLIT, password) as archive:
        listed = []
        for header in archive.headers():
            if header.Flags & ENCRYPTED and not password:
                raise password_needed()
            if header.Flags & SPLIT:
                raise MediaError(
                    "ARCHIVE_UNSAFE", "不支持分卷压缩包，请合并分卷后再上传"
                )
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
            # In list mode this only seeks to the next header.
            archive.check(archive.process(lib.C_RAR_SKIP))
        return listed


def read(path, names, limit_file, limit_total, password=""):
    """Return [(name, bytes)] for the listed members, in the order given."""
    ffi, lib = _library()
    wanted, found = set(names), {}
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

    with _Archive(path, lib.C_RAR_OM_EXTRACT, password, sink) as archive:
        for header in archive.headers():
            name = _name(ffi, header)
            chosen = name in wanted and not header.Flags & DIRECTORY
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
                found[name] = b"".join(chunks)
    missing = wanted - found.keys()
    if missing:
        raise ValueError(f"unrar did not return {sorted(missing)!r}")
    return [(name, found[name]) for name in names]
