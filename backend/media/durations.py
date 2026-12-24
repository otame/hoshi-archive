"""一个视频在不同地方写着多长：Plex、容器和各条轨道。

只读容器头和轨道表，不解码。几处互相矛盾时说明各写了什么、哪一处像是写错了；时长对不上
只说明有一处记录不可信，不能据此认定内容缺失，也不会因此删除或重新下载任何文件。
"""

import re
from pathlib import Path
from statistics import median

from .container_check import _MP4_SUFFIXES, _number

#: 差这么多以内算一致：片尾黑场、音轨长一点点都很常见。
TOLERANCE = 5.0
_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
#: 轨道表再长也不会超过这么大，超过的不读。
_TABLE_LIMIT = 16 * 1024 * 1024
_KINDS = {b"vide": "video", b"soun": "audio"}


def _agree(left, right):
    return abs(left - right) <= max(TOLERANCE, 0.02 * max(left, right))


def _boxes(stream, end):
    """逐个给出 [当前位置, end) 里的 (类型, 内容开始, 内容结束)。"""
    while stream.tell() + 8 <= end:
        start = stream.tell()
        head = stream.read(8)
        length, kind, skip = _number(head[:4]), head[4:8], 8
        if length == 1:
            length, skip = _number(stream.read(8)), 16
        elif length == 0:
            length = end - start
        if length < skip or start + length > end:
            return
        yield kind, start + skip, start + length
        stream.seek(start + length)


def _header_duration(data):
    """mvhd / mdhd：(时长秒数, 时间单位)。"""
    wide = data[0] == 1
    at = 20 if wide else 12
    scale = _number(data[at:at + 4])
    length = data[at + 4:at + (12 if wide else 8)]
    if not scale or not length or length == b"\xff" * len(length):
        return None, scale
    return _number(length) / scale, scale


def _samples(data, scale):
    """stts：样本数和它们加起来的秒数。"""
    count = ticks = 0
    entries = min(_number(data[4:8]), (len(data) - 8) // 8)
    for i in range(entries):
        n = _number(data[8 + 8 * i:12 + 8 * i])
        count += n
        ticks += n * _number(data[12 + 8 * i:16 + 8 * i])
    return count, ticks / scale if scale else None


def _read_mp4(path):
    """容器写的时长，和每条音视频轨的样本数、样本时长。"""
    container, tracks = None, []

    def walk(stream, end, track):
        nonlocal container
        for kind, start, stop in _boxes(stream, end):
            if kind == b"trak":
                track = {}
                walk(stream, stop, track)
                if track.get("kind"):
                    tracks.append(track)
            elif kind in _BOXES:
                walk(stream, stop, track)
            elif kind in {b"mvhd", b"mdhd", b"hdlr", b"stts"} and stop - start <= _TABLE_LIMIT:
                data = stream.read(stop - start)
                if kind == b"mvhd":
                    container = _header_duration(data)[0]
                elif track is None:
                    continue
                elif kind == b"mdhd":
                    track["seconds"], track["scale"] = _header_duration(data)
                elif kind == b"hdlr":
                    track["kind"] = _KINDS.get(data[8:12])
                else:
                    track["samples"], seconds = _samples(data, track.get("scale"))
                    track["seconds"] = seconds or track.get("seconds")

    with open(path, "rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(0)
        walk(stream, size, None)
    return container, tracks


def _tagged(stream):
    """MKV 混流时写在轨道标签里的时长和帧数。"""
    tags = {str(k).upper().split("-")[0]: v for k, v in (stream.get("tags") or {}).items()}
    found = re.fullmatch(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)", str(tags.get("DURATION") or ""))
    if not found:
        return None
    frames = str(tags.get("NUMBER_OF_FRAMES") or "")
    return {
        "kind": stream.get("codec_type"),
        "seconds": int(found[1]) * 3600 + int(found[2]) * 60 + float(found[3]),
        "samples": int(frames) if frames.isdecimal() else None,
    }


def sources(path, probed, plex=None):
    """``[{source, seconds, samples, path}]``：Plex、容器、视频轨和音轨各写多长。"""
    path = Path(path)
    container, tracks = None, []
    if path.suffix.lower() in _MP4_SUFFIXES:
        try:
            container, tracks = _read_mp4(path)
        except (OSError, IndexError):
            container, tracks = None, []
    else:
        tracks = [t for t in map(_tagged, probed.get("streams") or ()) if t]
    if container is None:
        try:
            container = float((probed.get("format") or {}).get("duration") or 0) or None
        except (TypeError, ValueError):
            container = None
    found = []
    if plex:
        found.append({"source": "plex", "seconds": plex["seconds"], "path": plex["path"]})
    if container:
        found.append({"source": "container", "seconds": container, "path": str(path)})
    for kind in ("video", "audio"):
        track = next((t for t in tracks if t["kind"] == kind and t.get("seconds")), None)
        if track:
            found.append(
                {
                    "source": kind,
                    "seconds": track["seconds"],
                    "samples": track.get("samples"),
                    "path": str(path),
                }
            )
    return [{"samples": None, **s, "seconds": round(s["seconds"], 3)} for s in found]


def _text(seconds):
    if seconds < 60:
        return f"{seconds:.2f} 秒".replace(".00", "")
    total = round(seconds)
    hours, minutes = divmod(total // 60, 60)
    return f"{hours}:{minutes:02d}:{total % 60:02d}" if hours else f"{minutes}:{total % 60:02d}"


def believable(found):
    """最可信的时长：视频轨按样本算出来的优先，其次是容器。"""
    by_source = {s["source"]: s for s in found}
    for name in ("video", "container", "plex"):
        if name in by_source:
            return by_source[name]["seconds"]
    return None


def judge(found, *, runtime=None, siblings=()):
    """``(结论, 说明, 建议)``。结论：ok 一致，conflict 互相矛盾，check 一致但短得可疑，
    short / long 一致、只是和同季不同。"""
    by_source = {s["source"]: s for s in found}
    length = believable(found)
    if length is None:
        return None
    video, container, plex = (by_source.get(k) for k in ("video", "container", "plex"))
    audio = by_source.get("audio")
    if video and container and not _agree(video["seconds"], container["seconds"]):
        samples = f"（{video['samples']:,} 个样本）" if video.get("samples") else ""
        said = f"容器写 {_text(container['seconds'])}，视频轨有 {_text(video['seconds'])}{samples}"
        if video["seconds"] > container["seconds"]:
            return (
                "conflict",
                f"时长记录互相矛盾：{said}。像是容器的时长写错了，不能据此认定内容缺失。",
                "先播放到后半段，或只对这一集抽样解码。能正常播放就不用换源，重新封装即可改正时长；"
                "播不下去再考虑换一份。",
            )
        return (
            "conflict",
            f"时长记录互相矛盾：{said}。画面可能比声音短，也可能只是记录有误。",
            "只对这一集抽样解码，看片尾有没有画面，再决定要不要换一份。",
        )
    if video and audio and not _agree(video["seconds"], audio["seconds"]):
        return (
            "conflict",
            f"视频轨 {_text(video['seconds'])}，音轨 {_text(audio['seconds'])}，长短不一。",
            "播放片尾核对声音和画面，再决定要不要换一份。",
        )
    if plex and not _agree(plex["seconds"], length):
        return (
            "conflict",
            f"文件里是 {_text(length)}，Plex 记的是 {_text(plex['seconds'])}，"
            "像是 Plex 还留着旧的分析结果。",
            "在 Plex 里对这一集重新分析，不用换源。",
        )
    said = f"各处时长一致，{_text(length)}"
    usual = median(siblings) if len(siblings) >= 2 else None
    expected = runtime * 60 if runtime else None
    alike = usual and 0.5 * usual <= length <= 1.5 * usual
    if expected and length < 0.5 * expected and not alike:
        return (
            "check",
            f"{said}，但资料里的片长约 {_text(expected)}。可能放错了文件，也可能本来就是短片。",
            "先播放核对内容，确认不是这一集再换源。",
        )
    if usual and not alike:
        kind = "short" if length < usual else "long"
        why = "可能本来就是短片" if kind == "short" else "可能是加长集"
        return kind, f"{said}，和同季其他集（约 {_text(usual)}）不同，{why}。", ""
    return "ok", said + "。", ""


def describe(found, *, runtime=None, siblings=()):
    verdict = judge(found, runtime=runtime, siblings=siblings)
    if verdict is None:
        return None
    return dict(zip(("verdict", "conclusion", "advice"), verdict), sources=found)
