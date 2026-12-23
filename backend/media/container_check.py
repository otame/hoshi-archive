"""不解码就能看出的容器问题：片头、索引、文件尾，以及没有写进数据的空白段。

只在有限的几十个位置各读几 KB，大小不论。文件头和大小都正常、中段数据却坏了的文件，
只有刚好坏在读到的位置才看得出来，所以这里没发现问题不等于文件完好。
"""

import io
import os
from pathlib import Path

from .matroska import _CLUSTER, _SEGMENT, _vint

_EBML, _SEEK_HEAD, _CUES = 0x1A45DFA3, 0x114D9B74, 0x1C53BB6B
_SEEK, _SEEK_ID, _SEEK_POSITION = 0x4DBB, 0x53AB, 0x53AC
_CUE_POINT, _CUE_TRACK, _CUE_CLUSTER = 0xBB, 0xB7, 0xF1
#: Segment 的直接下级，一个数据块后面只会接着其中一种。
_TOP = {
    _CLUSTER, _CUES, _SEEK_HEAD, 0x1549A966, 0x1654AE6B, 0x1043A770, 0x1941A469, 0x1254C367,
    0xEC, 0xBF,
}
_MATROSKA_SUFFIXES = {".mkv", ".webm", ".mka", ".mks"}
_MP4_SUFFIXES = {".mp4", ".m4v", ".mov"}
_MP4_START = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot"}
#: 核对几处索引，抽看几处数据。
SAMPLES = 32
#: 连续这么长全是零才算空白。压缩过的音视频里不会出现，补齐用的小段空白不算。
BLANK = 64 * 1024
_CUES_LIMIT = 16 * 1024 * 1024


def _found(code, message):
    return {"kind": "container", "code": code, "message": message}


def _size_text(size):
    return f"{size / 1048576:.1f} MiB" if size >= 104858 else f"{size} 字节"


def _spread(items, count=SAMPLES):
    """均匀地取几个，总是包括第一个和最后一个。"""
    if len(items) <= count:
        return items
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _children(stream, end):
    """逐个给出 [当前位置, end) 里的元素：(ID, 数据开始, 数据结束)，长度未知时结束为 None。"""
    while stream.tell() < end:
        element, length = _vint(stream, True), _vint(stream)
        start = stream.tell()
        yield element, start, None if length is None else start + length
        if length is None:
            return
        stream.seek(start + length)


def _number(data):
    return int.from_bytes(data, "big")


def _parsed(data):
    """一段已经读进内存的数据里的元素：[(ID, 内容)]。"""
    stream, found = io.BytesIO(data), []
    for element, start, end in _children(stream, len(data)):
        if end is None or end > len(data):
            raise ValueError
        found.append((element, data[start:end]))
    return found


def _seek_targets(data):
    """SeekHead 里写明的位置：[(元素 ID, 相对 Segment 的位置)]。"""
    entries = [dict(_parsed(entry)) for element, entry in _parsed(data) if element == _SEEK]
    return [
        (_number(e[_SEEK_ID]), _number(e[_SEEK_POSITION]))
        for e in entries if _SEEK_ID in e and _SEEK_POSITION in e
    ]


def _cue_targets(data):
    """索引指向的数据块位置，从前往后，不重复。"""
    return sorted({
        _number(value)
        for element, point in _parsed(data) if element == _CUE_POINT
        for name, track in _parsed(point) if name == _CUE_TRACK
        for field, value in _parsed(track) if field == _CUE_CLUSTER
    })


def _element_at(stream, position):
    """这个位置上的元素 ID 和它的结束位置；不是合法的元素时为 (None, None)。"""
    stream.seek(position)
    try:
        element, length = _vint(stream, True), _vint(stream)
    except ValueError:
        return None, None
    return element, None if length is None else stream.tell() + length


def _read_element(stream, position, wanted):
    element, end = _element_at(stream, position)
    start = stream.tell()
    if element != wanted or end is None or end - start > _CUES_LIMIT:
        raise ValueError
    data = stream.read(end - start)
    if len(data) != end - start:
        raise ValueError
    return data


def _segment(stream, size):
    """Segment 数据的开始和写明的结束位置。片头读不出来时抛出 ValueError。"""
    for element, start, end in _children(stream, min(size, 1048576)):
        if element == _SEGMENT:
            return start, end
        if end is None or end > size:
            break
    raise ValueError


def _layout(stream, base, end):
    """第一个数据块之前的内容：SeekHead 列出的位置，以及直接放在前面的索引的位置。"""
    targets, cues = [], None
    stream.seek(base)
    while stream.tell() < end:
        position = stream.tell()
        element, stop = _element_at(stream, position)
        if element == _CLUSTER:
            break
        if element not in _TOP or stop is None or stop > end:
            raise ValueError
        if element == _SEEK_HEAD:
            targets += _seek_targets(_read_element(stream, position, element))
        elif element == _CUES:
            cues = position
        stream.seek(stop)
    return targets, cues


def _check_index(stream, base, end, cues):
    """索引指向的位置应当是数据块，数据块后面应当接得上下一个元素。"""
    points = _spread(_cue_targets(_read_element(stream, cues, _CUES)))
    misplaced = broken = 0
    for point in points:
        element, stop = _element_at(stream, base + point)
        if element != _CLUSTER:
            misplaced += 1
        elif stop is not None and stop != end and _element_at(stream, stop)[0] not in _TOP:
            broken += 1
    found = []
    if misplaced:
        found.append(_found(
            "INDEX_MISPLACED", f"抽查 {len(points)} 处索引，{misplaced} 处指向的位置不是数据块"
        ))
    if broken:
        found.append(_found(
            "CLUSTER_BROKEN", f"抽查 {len(points)} 个数据块，{broken} 个后面接不上，中段数据可能损坏"
        ))
    return found, len(points)


def _matroska(stream, size):
    looked = ["容器头"]
    try:
        base, end = _segment(stream, size)
    except ValueError:
        return [_found("HEADER_DAMAGED", "片头（EBML 头）损坏，读不出容器结构")], looked
    found = []
    looked.append("文件尾")
    if end is not None and end > size:
        found.append(_found("TRUNCATED", f"文件比容器里写明的少 {_size_text(end - size)}，后面的内容缺失"))
    end = min(end or size, size)
    try:
        targets, cues = _layout(stream, base, end)
    except ValueError:
        return [*found, _found("HEADER_DAMAGED", "片头里的目录信息损坏")], looked
    wrong = sum(_element_at(stream, base + p)[0] != element for element, p in targets)
    if wrong and not found:
        found.append(_found("HEADER_MISPLACED", f"片头写明的 {len(targets)} 个位置里有 {wrong} 个对不上"))
    if cues is None:
        cues = next((base + p for element, p in targets if element == _CUES), None)
    try:
        if cues is None:
            raise ValueError
        issues, count = _check_index(stream, base, end, cues)
    except ValueError:
        issues, count = [_found("INDEX_MISSING", "没有可用的索引，拖动进度可能很慢或跳不准")], 0
    if count:
        looked.append(f"索引 {count} 处")
    return found + issues, looked


def _mp4(stream, size):
    """MP4 / MOV：顶层各段首尾相接，正好排到文件结尾。"""
    looked, kinds, position = ["容器头", "文件尾"], set(), 0
    if size < 8:
        return [_found("HEADER_DAMAGED", "片头损坏，读不出容器结构")], looked
    for _ in range(4096):
        if position >= size:
            break
        stream.seek(position)
        head = stream.read(16)
        if len(head) < 8:
            where = "HEADER_DAMAGED", "片头损坏，读不出容器结构"
            return [_found(*(("TRUNCATED", "文件尾不完整，后面的内容缺失") if kinds else where))], looked
        length, kind = _number(head[:4]), head[4:8]
        if length == 1:
            if len(head) < 16:
                where = "HEADER_DAMAGED", "片头损坏，读不出容器结构"
                return [_found(*(("TRUNCATED", "文件尾不完整，后面的内容缺失") if kinds else where))], looked
            length = _number(head[8:16])
        elif length == 0:
            length = size - position
        if length < 8 or (not kinds and kind not in _MP4_START):
            where = "HEADER_DAMAGED", "片头损坏，读不出容器结构"
            return [_found(*(("CLUSTER_BROKEN", "容器各段接不上，中段数据可能损坏") if kinds else where))], looked
        kinds.add(kind)
        position += length
    if position > size:
        return [
            _found("TRUNCATED", f"文件比容器里写明的少 {_size_text(position - size)}，后面的内容缺失")
        ], looked
    if position == size and b"moov" not in kinds:
        return [_found("INDEX_MISSING", "没有可用的索引（moov），文件无法播放")], looked
    return [], looked


def _holes(path, size):
    """文件系统记录的、从没写入过数据的空洞。网络挂载等不支持时一个也报不出来。"""
    if not hasattr(os, "SEEK_HOLE"):
        return []
    found, position = [], 0
    with open(path, "rb", buffering=0) as stream:
        for _ in range(1000):
            try:
                hole = stream.seek(position, os.SEEK_HOLE)
                if hole >= size:
                    break
                try:
                    position = stream.seek(hole, os.SEEK_DATA)
                except OSError:
                    position = size  # 空洞一直到文件结尾。
            except OSError:
                break
            if position - hole >= BLANK:
                found.append(hole)
    return found


def _blank(path, stream, size):
    """中段没有写进数据的地方。预先占好大小、没下完的文件就是这样：大小和完好的一样。"""
    found = _holes(path, size)
    for i in range(SAMPLES):
        position = int(size * (i + 0.5) / SAMPLES)
        stream.seek(position)
        if not any(stream.read(4096)):
            stream.seek(position)
            data = stream.read(BLANK)
            if len(data) == BLANK and not any(data):
                found.append(position)
    if not found:
        return []
    places = "、".join(dict.fromkeys(f"{100 * p / size:.0f}%" for p in _spread(sorted(found), 3)))
    return [_found("DATA_BLANK", f"文件 {places} 处是没有写入数据的空白，多半没有下载完整")]


def check(path):
    """返回 (发现的问题, 看了哪些地方)。读不到文件时抛出 OSError。"""
    path = Path(path)
    size = path.stat().st_size
    with open(path, "rb", buffering=4096) as stream:
        head = stream.read(12)
        stream.seek(0)
        if head[:4] == _EBML.to_bytes(4, "big") or path.suffix.lower() in _MATROSKA_SUFFIXES:
            found, looked = _matroska(stream, size)
        elif head[4:8] == b"ftyp" or path.suffix.lower() in _MP4_SUFFIXES:
            found, looked = _mp4(stream, size)
        else:
            found, looked = [], []
        if size >= 2 * BLANK:
            found += _blank(path, stream, size)
            looked.append(f"数据 {SAMPLES} 处")
    return found, looked
