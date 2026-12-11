"""Build small RAR archives with stored (uncompressed) members for tests.

The tests cannot call WinRAR, so this writes the container format directly, following
RARLAB's technote (https://www.rarlab.com/technote.htm). unrar reads stored members
through the same header, CRC, decryption and callback path as compressed ones.
`rar5` returns one archive's bytes; `rar5_set` and `rar4_set` write volume sets to disk.
"""

import hashlib
import struct
import zlib
from pathlib import Path

from Cryptodome.Cipher import AES

SIGNATURE = b"Rar!\x1a\x07\x01\x00"
VOLUME = 0x0001  # archive flag
SPLIT_AFTER = 0x0010  # header flag: data continues in the next volume
KDF_LG2 = 4  # WinRAR uses 2**15 PBKDF2 rounds; fewer keep the tests fast.


def vint(value):
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _header(kind, fields, *, flags=0, extra=b"", data_size=0):
    body = vint(kind)
    body += vint(flags | (0x01 if extra else 0) | (0x02 if data_size else 0))
    if extra:
        body += vint(len(extra))
    if data_size:
        body += vint(data_size)
    body += fields + extra
    head = vint(len(body)) + body
    return struct.pack("<I", zlib.crc32(head)) + head


def _record(kind, payload):
    content = vint(kind) + payload
    return vint(len(content)) + content


def _keys(password, salt):
    """The AES key and 12-byte password check value, as derived in crypt5.cpp."""
    raw, rounds = password.encode("utf-8"), 1 << KDF_LG2
    key = hashlib.pbkdf2_hmac("sha256", raw, salt, rounds)
    check = bytearray(8)
    for index, byte in enumerate(hashlib.pbkdf2_hmac("sha256", raw, salt, rounds + 32)):
        check[index % 8] ^= byte
    return key, bytes(check) + hashlib.sha256(check).digest()[:4]


def _encrypt(key, iv, data):
    return AES.new(key, AES.MODE_CBC, iv).encrypt(data + bytes(-len(data) % 16))


def member(
    name,
    data=b"",
    *,
    directory=False,
    unix=False,
    link=None,
    password=None,
    split=False,
    size=None,
    crc=None,
):
    """One file header and its data. `size` and `crc` override the true values."""
    raw = name.encode("utf-8")
    if directory:
        attributes = 0o40755 if unix else 0x10
    elif link is not None:
        attributes = 0o120777
    else:
        attributes = 0o100644 if unix else 0x20
    fields = vint(0x0001 if directory else 0x0004)
    fields += vint(len(data) if size is None else size) + vint(attributes)
    if not directory:
        fields += struct.pack("<I", zlib.crc32(data) if crc is None else crc)
    fields += vint(0) + vint(1 if unix or link is not None else 0)
    fields += vint(len(raw)) + raw
    extra = b""
    if link is not None:
        target = link.encode("utf-8")
        extra += _record(5, vint(1) + vint(0) + vint(len(target)) + target)
    if password is not None:
        salt, iv = bytes(range(16)), bytes(range(16, 32))
        key, check = _keys(password, salt)
        extra += _record(
            1, vint(0) + vint(0x0001) + bytes([KDF_LG2]) + salt + iv + check
        )
        data = _encrypt(key, iv, data)
    header = _header(
        2,
        fields,
        flags=SPLIT_AFTER if split else 0,
        extra=extra,
        data_size=len(data),
    )
    return header, data


def rar5(*members, archive_flags=0, password=None):
    """`members` are (name, bytes) pairs, a "name/" folder, or member() results.

    With `password` every header is encrypted too, like WinRAR's "encrypt file names".
    """
    blocks = [(_header(1, vint(archive_flags)), b"")]
    for entry in members:
        if isinstance(entry[0], bytes):
            blocks.append(entry)
        elif entry[0].endswith("/"):
            blocks.append(member(entry[0].rstrip("/"), directory=True))
        else:
            blocks.append(member(*entry))
    blocks.append((_header(5, vint(0)), b""))
    if password is None:
        return SIGNATURE + b"".join(header + data for header, data in blocks)
    salt = bytes(range(32, 48))
    key, check = _keys(password, salt)
    parts = [
        SIGNATURE,
        _header(4, vint(0) + vint(0x0001) + bytes([KDF_LG2]) + salt + check),
    ]
    for index, (header, data) in enumerate(blocks):
        iv = bytes([index + 1]) * 16
        parts.append(iv + _encrypt(key, iv, header) + data)
    return b"".join(parts)


# --- Volume sets ---------------------------------------------------------------------


def _crc(data):
    return zlib.crc32(data) & 0xFFFFFFFF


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


def _names(base, count, style):
    base = Path(base)
    if count == 1:
        return [base.with_name(base.name + ".rar")]
    if style == "old":
        return [base.with_name(base.name + ".rar")] + [
            base.with_name(f"{base.name}.r{n:02d}") for n in range(count - 1)
        ]
    return [base.with_name(f"{base.name}.part{n + 1}.rar") for n in range(count)]


def rar5_set(base, members, *, volume_size=None, corrupt=None):
    """Write `base`.rar, or `base`.partN.rar volumes of about `volume_size` bytes of data.

    `members` maps names to bytes; None is a folder. `corrupt` names a member whose
    first stored byte is flipped, so its CRC fails.
    """
    volumes = _layout(members, volume_size)
    paths = _names(base, len(volumes), "new")
    for number, (path, entries) in enumerate(zip(paths, volumes)):
        flags = VOLUME if len(volumes) > 1 else 0
        main = vint(flags | (0x0002 if number else 0))  # 0x0002: volume number field
        if number:
            main += vint(number)
        out = bytearray(SIGNATURE + _header(1, main))
        for name, data, chunk, before, after in entries:
            folder = data is None
            payload = chunk
            if corrupt == name and payload:
                payload = bytes([payload[0] ^ 0xFF]) + payload[1:]
            full = b"" if folder else data
            # The last part carries the CRC of the whole file, earlier ones their own.
            checksum = _crc(chunk) if after else _crc(full)
            raw = name.encode("utf-8")
            fields = vint(0x0001 if folder else 0x0004) + vint(len(full))
            fields += vint(0x10 if folder else 0x20)
            fields += b"" if folder else struct.pack("<I", checksum)
            fields += vint(0) + vint(0) + vint(len(raw)) + raw
            split = (0x0008 if before else 0) | (SPLIT_AFTER if after else 0)
            out += _header(2, fields, flags=split, data_size=len(payload)) + payload
        # End of archive: 0x0001 means another volume follows.
        out += _header(5, vint(0x0001 if number < len(volumes) - 1 else 0))
        path.write_bytes(bytes(out))
    return paths


def _rar4_name(name):
    """The name field and whether it needs the Unicode flag (0x0200).

    A non-ASCII name is stored as an ASCII stand-in, a zero byte and the UTF-16 name in
    unrar's EncodeFileName form: a high byte, then one flag byte per four characters
    where 0b10 means "two bytes, low then high".
    """
    name = name.replace("/", "\\")
    if name.isascii():
        return name.encode(), False
    encoded = bytearray([0])
    units = name.encode("utf-16-le")
    for start in range(0, len(units), 8):
        group = units[start : start + 8]
        encoded.append(0xAA)
        encoded += group
    return name.encode("ascii", "replace") + b"\0" + bytes(encoded), True


def rar4_set(base, members, *, volume_size=None, encrypted=()):
    """Write `base`.rar with old-style `base`.r00 volumes, as RAR 2.x to 4.x did."""
    volumes = _layout(members, volume_size)
    paths = _names(base, len(volumes), "old")

    def block(kind, flags, fields):
        header = struct.pack("<BHH", kind, flags, 7 + len(fields)) + fields
        return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

    for number, (path, entries) in enumerate(zip(paths, volumes)):
        # 0x0001: volume, 0x0100: first volume.
        main = (0x0001 if len(volumes) > 1 else 0) | (0x0100 if not number else 0)
        out = bytearray(b"Rar!\x1a\x07\x00" + block(0x73, main, b"\0" * 6))
        for name, data, chunk, before, after in entries:
            folder = data is None
            full = b"" if folder else data
            raw, wide = _rar4_name(name)
            flags = 0x8000 | (0x01 if before else 0) | (0x02 if after else 0)
            if wide:
                flags |= 0x0200
            if folder:
                flags |= 0x00E0
            if name in encrypted:
                flags |= 0x0004
            checksum = _crc(chunk) if after else _crc(full)
            fields = (
                struct.pack(
                    "<LLBLLBBHL",
                    len(chunk),
                    len(full),
                    2,  # host OS: Windows
                    checksum,
                    0x5A210000,  # DOS time
                    29,  # version needed to extract
                    0x30,  # method: stored
                    len(raw),
                    0x10 if folder else 0x20,
                )
                + raw
            )
            out += block(0x74, flags, fields) + chunk
        # End of archive: 0x0001 means another volume follows.
        out += block(0x7B, 0x0001 if number < len(volumes) - 1 else 0, b"")
        path.write_bytes(bytes(out))
    return paths
