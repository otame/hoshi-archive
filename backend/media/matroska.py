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


_SEGMENT, _TRACKS, _TRACK_ENTRY, _CLUSTER = 0x18538067, 0x1654AE6B, 0xAE, 0x1F43B675
_TRACK_TYPE, _LANGUAGE, _LANGUAGE_BCP47 = 0x83, 0x22B59C, 0x22B59D
_SUBTITLE_TRACK = 0x11


@lru_cache(maxsize=512)
def subtitle_languages(path, signature):
    """(Language, LanguageBCP47) of each subtitle track, in track order.

    mkvmerge puts the script in LanguageBCP47 ("zh-Hans", "zh-Hant") and keeps only
    "chi" in the old Language field. ffprobe (FFmpeg 5 to 7) reports just the old
    field, so two untitled simplified and traditional tracks both read as Chinese.
    Only the header up to the first cluster is read.
    """
    tracks = []
    remaining = 4096

    def text(stream, length):
        if length > 64:
            return ""
        return stream.read(length).split(b"\0", 1)[0].decode("ascii", "replace")

    def entry(stream, end):
        nonlocal remaining
        kind, legacy, bcp47 = None, "eng", ""  # Language defaults to English.
        while stream.tell() < end and remaining > 0:
            remaining -= 1
            element = _vint(stream, True)
            length = _vint(stream)
            if length is None or stream.tell() + length > end:
                raise ValueError
            limit = stream.tell() + length
            if element == _TRACK_TYPE and 0 < length <= 8:
                kind = int.from_bytes(stream.read(length), "big")
            elif element == _LANGUAGE:
                legacy = text(stream, length)
            elif element == _LANGUAGE_BCP47:
                bcp47 = text(stream, length)
            stream.seek(limit)
        if kind == _SUBTITLE_TRACK:
            tracks.append((legacy, bcp47))

    def scan(stream, end, depth=0):
        nonlocal remaining
        while stream.tell() < end and remaining > 0:
            remaining -= 1
            element = _vint(stream, True)
            if element == _CLUSTER:
                return True
            length = _vint(stream)
            if length is None and element != _SEGMENT:
                raise ValueError
            limit = end if length is None else stream.tell() + length
            if limit > end:
                raise ValueError
            if element == _TRACK_ENTRY and depth == 2:
                entry(stream, limit)
            elif element == _TRACKS and depth == 1:
                scan(stream, limit, 2)
                return True
            elif element == _SEGMENT and depth == 0:
                return scan(stream, limit, 1)
            stream.seek(limit)
        return False

    try:
        with open(path, "rb") as stream:
            if stream.read(4) != bytes.fromhex("1a45dfa3"):
                return ()
            stream.seek(0)
            scan(stream, signature[2])
    except (ValueError, OSError):
        return ()
    return tuple(tracks)
