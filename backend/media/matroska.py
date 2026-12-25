"""Bounded EBML metadata walk for Matroska files that depend on another segment."""

from functools import lru_cache

from .core import MediaError, stamp

_SEGMENT, _TRACKS, _TRACK_ENTRY, _CLUSTER = 0x18538067, 0x1654AE6B, 0xAE, 0x1F43B675


def _verified(path, signature, result):
    # lru_cache must not store a result under the identity of an earlier file.
    if tuple(stamp(path)) != signature:
        raise MediaError("SOURCE_CHANGED", "读取 MKV 期间源文件已变化")
    return result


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


def external_segments(path, signature):
    """UIDs of every other segment this file refers to."""
    return tuple(dict.fromkeys(uid for uid, _ in _references(path, signature)))


def alternate_segments(path, signature):
    """Those only a chapter edition other than the default one refers to. A player that
    follows the default edition never needs them."""
    found = _references(path, signature)
    needed = {uid for uid, alternate in found if not alternate}
    return tuple(dict.fromkeys(uid for uid, _ in found if uid not in needed))


@lru_cache(maxsize=512)
def _references(path, signature):
    """``((uid, only in a non-default edition), ...)``. The default edition is the first one
    flagged so, or the first of all."""
    linked, editions = [], []
    remaining = 65536

    def scan(stream, end, depth=0):
        nonlocal remaining
        while stream.tell() < end:
            if depth > 12 or not remaining:
                raise MediaError("PROBE_FAILED", "MKV 元数据超过核验上限")
            remaining -= 1
            element = _vint(stream, True)
            length = _vint(stream)
            if element == _CLUSTER and length is None:
                # An unknown-sized cluster ends at its next sibling. Walk its
                # children by length, so trailing Chapters remain visible.
                continue
            limit = end if length is None else stream.tell() + length
            if limit > end:
                raise ValueError
            if element in (0x3CB923, 0x3EB923, 0x6E67) and length == 16:
                uid = stream.read(16)
                if len(uid) == 16:
                    (editions[-1][1] if element == 0x6E67 and editions else linked).append(uid.hex())
            elif element == 0x45DB and editions and 0 < length <= 8:
                editions[-1][0] = int.from_bytes(stream.read(length), "big") != 0
            elif element in (_SEGMENT, 0x1549A966, 0x1043A770, 0x45B9, 0xB6):
                if element == 0x45B9:
                    editions.append([False, []])
                scan(stream, limit, depth + 1)
            stream.seek(limit)

    try:
        # Cluster headers need at most 12 bytes. The default filesystem-sized
        # buffer reads many KiB of video on every seek to the next cluster.
        with open(path, "rb", buffering=128) as stream:
            if stream.read(4) == bytes.fromhex("1a45dfa3"):
                stream.seek(0)
                scan(stream, signature[2])
    except MediaError:
        raise
    except ValueError:
        # ffprobe performs the primary container validity check.
        pass
    default = next((i for i, (flagged, _) in enumerate(editions) if flagged), 0)
    return _verified(path, signature, (
        *((uid, False) for uid in linked),
        *((uid, i != default) for i, (_, uids) in enumerate(editions) for uid in uids),
    ))


@lru_cache(maxsize=512)
def segment_uid(path, signature):
    """读取 MKV 自身的 SegmentUID（Info -> 0x73A4），用于核对是否被正片有序章节引用。"""
    found = None
    remaining = 4096

    def scan(stream, end, depth=0):
        nonlocal found, remaining
        while stream.tell() < end and remaining > 0 and found is None:
            remaining -= 1
            element = _vint(stream, True)
            if element == _CLUSTER:
                return
            length = _vint(stream)
            if length is None and element != _SEGMENT:
                raise ValueError
            limit = end if length is None else stream.tell() + length
            if limit > end:
                raise ValueError
            if element == 0x73A4 and length == 16:
                raw = stream.read(16)
                if len(raw) == 16:
                    found = raw.hex()
                    return
            elif element in (_SEGMENT, 0x1549A966) and depth < 2:
                scan(stream, limit, depth + 1)
            stream.seek(limit)

    try:
        with open(path, "rb", buffering=128) as stream:
            if stream.read(4) == bytes.fromhex("1a45dfa3"):
                stream.seek(0)
                scan(stream, signature[2])
    except ValueError:
        found = None
    return _verified(path, signature, found)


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
            if stream.read(4) == bytes.fromhex("1a45dfa3"):
                stream.seek(0)
                scan(stream, signature[2])
    except ValueError:
        tracks.clear()
    return _verified(path, signature, tuple(tracks))
