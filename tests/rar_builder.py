"""Build small RAR5 archives with stored (uncompressed) members for tests.

The tests cannot call WinRAR, so this writes the container format directly, following
RARLAB's technote (https://www.rarlab.com/technote.htm). unrar reads stored members
through the same header, CRC, decryption and callback path as compressed ones.
"""

import hashlib
import struct
import zlib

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
