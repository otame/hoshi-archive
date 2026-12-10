"""Write small RAR4 and RAR5 archives for tests.

No free tool creates RAR files, so these write the documented container format
directly. Members are stored without compression, which rarfile reads without an
external program. A name in `compressed` is only marked as compressed (its bytes stay
as they are), so the tests can run the decoder path with a stand-in tool.
"""

import struct
import zlib
from pathlib import Path

RAR4_SIGNATURE = b"Rar!\x1a\x07\x00"
RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"


def _crc(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def _vint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _layout(members, volume_size):
    """Spread members over volumes: (name, data, chunk, split_before, split_after)."""
    volumes, room = [[]], volume_size or float("inf")
    for name, data in members.items():
        if data is None:  # a directory entry
            volumes[-1].append((name, None, b"", False, False))
            continue
        offset, first = 0, True
        while True:
            if room <= 0:
                volumes.append([])
                room = volume_size
            size = int(min(room, len(data) - offset))
            chunk = data[offset : offset + size]
            offset += size
            room -= size
            last = offset >= len(data)
            volumes[-1].append((name, data, chunk, not first, not last))
            first = False
            if last:
                break
    return volumes


def _names(path, count, style):
    path = Path(path)
    if count == 1:
        return [path.with_name(path.name + ".rar")]
    if style == "old":
        return [path.with_name(path.name + ".rar")] + [
            path.with_name(f"{path.name}.r{n:02d}") for n in range(count - 1)
        ]
    return [path.with_name(f"{path.name}.part{n + 1}.rar") for n in range(count)]


def rar5(base, members, *, volume_size=None, compressed=(), corrupt=None):
    """Write `base`.rar or `base`.partN.rar. A member value of None is a directory."""
    volumes = _layout(members, volume_size)
    paths = _names(base, len(volumes), "new")
    for number, (path, entries) in enumerate(zip(paths, volumes)):

        def block(kind, flags, fields, data=b""):
            if data or kind == 2:
                flags |= 0x0002
            body = _vint(kind) + _vint(flags)
            if flags & 0x0002:
                body += _vint(len(data))
            body += fields
            header = _vint(len(body)) + body
            return struct.pack("<I", _crc(header)) + header + data

        archive_flags = 0x01 if len(volumes) > 1 else 0
        main = _vint(archive_flags | (0x02 if number else 0))
        if number:
            main += _vint(number)
        out = bytearray(RAR5_SIGNATURE + block(1, 0, main))
        for name, data, chunk, before, after in entries:
            directory = data is None
            payload = chunk
            if corrupt == name and payload:
                payload = bytes([payload[0] ^ 0xFF]) + payload[1:]
            full = b"" if directory else data
            # The last part carries the CRC of the whole file, earlier ones their own.
            checksum = _crc(full) if not after else _crc(chunk)
            compression = 3 << 7 if name in compressed else 0  # method 3: "normal"
            fields = (
                _vint(0x01 if directory else 0x04)
                + _vint(len(full))
                + _vint(0x10 if directory else 0x20)
                + (b"" if directory else struct.pack("<I", checksum))
                + _vint(compression)
                + _vint(0)
                + _vint(len(name.encode()))
                + name.encode()
            )
            flags = (0x08 if before else 0) | (0x10 if after else 0)
            out += block(2, flags, fields, payload)
        out += block(5, 0, _vint(0x01 if number < len(volumes) - 1 else 0))
        path.write_bytes(bytes(out))
    return paths


def rar4(base, members, *, volume_size=None, encrypted=()):
    """Write `base`.rar with old-style `base`.r00 volumes, as RAR 2.x-4.x did."""
    volumes = _layout(members, volume_size)
    paths = _names(base, len(volumes), "old")

    def block(kind, flags, fields, crc_end=None):
        size = 7 + len(fields)
        header = struct.pack("<BHH", kind, flags, size) + fields
        crc = zlib.crc32(header[: crc_end or len(header)]) & 0xFFFF
        return struct.pack("<H", crc) + header

    for number, (path, entries) in enumerate(zip(paths, volumes)):
        main_flags = (0x0001 if len(volumes) > 1 else 0) | (0x0100 if not number else 0)
        out = bytearray(RAR4_SIGNATURE + block(0x73, main_flags, b"\0" * 6))
        for name, data, chunk, before, after in entries:
            directory = data is None
            full = b"" if directory else data
            raw = name.replace("/", "\\").encode()
            flags = 0x8000 | (0x01 if before else 0) | (0x02 if after else 0)
            if directory:
                flags |= 0x00E0
            if name in encrypted:
                flags |= 0x0004
            checksum = _crc(full) if not after else _crc(chunk)
            fields = struct.pack(
                "<LLBLLBBHL",
                len(chunk),
                len(full),
                2,
                checksum,
                0x5A210000,
                29,
                0x30,
                len(raw),
                0x10 if directory else 0x20,
            ) + raw
            out += block(0x74, flags, fields) + chunk
        out += block(0x7B, 0x0001 if number < len(volumes) - 1 else 0, b"")
        path.write_bytes(bytes(out))
    return paths
