"""Bounded EBML metadata walk for Matroska files that depend on another segment."""

from functools import lru_cache


def _vint(stream, element_id=False):
    first = stream.read(1)
    if not first or not first[0]:
        raise ValueError
    n = 9 - first[0].bit_length()
    if n > (4 if element_id else 8):
        raise ValueError
    tail = stream.read(n - 1)
    if len(tail) != n - 1:
        raise ValueError
    value = int.from_bytes(first + tail, "big")
    if element_id:
        return value
    value ^= 1 << (7 * n)
    return None if value == (1 << (7 * n)) - 1 else value


@lru_cache(maxsize=512)
def external_segments(path, signature):
    dependencies = []
    remaining = 65536

    def scan(stream, end, depth=0):
        nonlocal remaining
        if depth > 12:
            return
        while stream.tell() < end and remaining > 0:
            remaining -= 1
            element = _vint(stream, True)
            length = _vint(stream)
            limit = end if length is None else stream.tell() + length
            if limit > end:
                raise ValueError
            if element in (0x3CB923, 0x3EB923, 0x6E67) and length == 16:
                uid = stream.read(16)
                if len(uid) == 16:
                    dependencies.append(uid.hex())
            elif element in (0x18538067, 0x1549A966, 0x1043A770, 0x45B9, 0xB6):
                scan(stream, limit, depth + 1)
            stream.seek(limit)

    try:
        with open(path, "rb") as stream:
            if stream.read(4) != bytes.fromhex("1a45dfa3"):
                return ()
            stream.seek(0)
            scan(stream, signature[2])
    except (ValueError, OSError):
        # ffprobe performs the primary container validity check.
        pass
    return tuple(dict.fromkeys(dependencies))
