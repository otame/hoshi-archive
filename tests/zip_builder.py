"""Write ZIP packs with legacy ZipCrypto (PKWARE) encryption, which pyzipper only reads.

Follows APPNOTE.TXT section 6.1: the password seeds three keys, and a 12-byte header
whose last byte is the CRC's high byte precedes the encrypted data.
"""

import bz2
import struct
import zlib

DEFLATED, BZIP2 = 8, 12


def _update(keys, byte):
    # zlib.crc32 inverts its input and output; undo both to get the bare CRC step.
    keys[0] = zlib.crc32(bytes([byte]), keys[0] ^ 0xFFFFFFFF) ^ 0xFFFFFFFF
    keys[1] = (keys[1] + (keys[0] & 0xFF)) & 0xFFFFFFFF
    keys[1] = (keys[1] * 134775813 + 1) & 0xFFFFFFFF
    keys[2] = zlib.crc32(bytes([keys[1] >> 24]), keys[2] ^ 0xFFFFFFFF) ^ 0xFFFFFFFF


def _encrypt(password, plain):
    keys = [0x12345678, 0x23456789, 0x34567890]
    for byte in password:
        _update(keys, byte)
    out = bytearray()
    for byte in plain:
        k = keys[2] | 2
        out.append(byte ^ ((k * (k ^ 1)) >> 8) & 0xFF)
        _update(keys, byte)
    return bytes(out)


def _compress(data, method):
    if method == BZIP2:
        return bz2.compress(data)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(data) + packer.flush()


def zipcrypto(members, password, method=DEFLATED):
    """`members` are (name, bytes) pairs; `password` is bytes in whatever encoding."""
    local, central = bytearray(), bytearray()
    for name, data in members:
        raw, crc = name.encode("utf-8"), zlib.crc32(data)
        head = bytes(11) + bytes([crc >> 24])
        payload = _encrypt(password, head + _compress(data, method))
        # Version 20, flags encrypted + UTF-8 name, method, 1980-01-01, sizes.
        fields = struct.pack(
            "<HHHHHIII", 20, 0x0801, method, 0, 0x21, crc, len(payload), len(data)
        )
        offset = len(local)
        local += b"PK\x03\x04" + fields + struct.pack("<HH", len(raw), 0) + raw
        local += payload
        central += b"PK\x01\x02" + struct.pack("<H", 20) + fields
        central += struct.pack("<HHHHHII", len(raw), 0, 0, 0, 0, 0, offset) + raw
    count = len(members)
    end = struct.pack(
        "<4s4H2IH", b"PK\x05\x06", 0, 0, count, count, len(central), len(local), 0
    )
    return bytes(local + central + end)
