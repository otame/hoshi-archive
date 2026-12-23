"""一卷多集：按本卷自己的章节和片长，推算它可能包含第几集到第几集，供人核对。

这里只给候选，用户确认后才写成映射（见 ``media_review.py``）。两条规则：

- 集数只来自本卷的章节。没有章节、章节对不上的卷只写明原因，不拿别的卷的集数来推；
- 从第几集开始，看排在它前面的每一卷：各自都有集数（章节算出来的，或用户已经指定过的）
  才能接着往下数。中间有一卷不清楚，后面的卷就只知道集数，起始集由用户选。
"""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath
from statistics import median

from ..bd_structure import NUMERAL, fold_title, number, seasons_in

# 比这还短的章节只是片头标志或黑场，不参与推算。
MIN_CHAPTER = 1.0

_VOLUME = re.compile(
    rf"(?<![a-z])(?:vol(?:ume)?|dis[ck]|cd|bd|dvd)[ ._-]*0*(\d{{1,2}})(?![^\W_])"
    rf"|第\s*({NUMERAL})\s*[卷巻枚盘盤碟]|[卷巻]\s*0*(\d{{1,2}})(?!\d)",
    re.IGNORECASE,
)
# 「Chapter 01」只是章节的顺序号，说明不了是哪一集。
_EPISODE_TITLE = re.compile(
    r"第\s*0*(\d{1,3})\s*[話话集回]|(?<![a-z])ep(?:isode)?[ ._-]*0*(\d{1,3})(?!\d)|#\s*0*(\d{1,3})(?!\d)",
    re.IGNORECASE,
)


def seconds(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def clock(value):
    """``3:05``、``1:12:40``：给人看的时长。"""
    total = round(value)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def runtime_of(target):
    """这一集在元数据里的片长（秒），没有时为 0。"""
    return seconds(target.get("runtime")) * 60


def chapters_of(media):
    """``ffprobe -show_chapters`` 读出的章节：``[{start, end, title}]``，按先后排列。"""
    found = []
    for raw in media.get("chapters") or ():
        start, end = seconds(raw.get("start_time")), seconds(raw.get("end_time"))
        if end - start < MIN_CHAPTER:
            continue
        tags = {str(k).lower(): str(v) for k, v in (raw.get("tags") or {}).items()}
        found.append({"start": start, "end": end, "title": tags.get("title", "").strip()})
    return sorted(found, key=lambda c: c["start"])


def chapter_previews(media):
    """给页面预览用的章节列表，带格式化时间戳。"""
    return [
        {
            "start": c["start"],
            "end": c["end"],
            "clock": clock(c["start"]),
            "title": c["title"],
        }
        for c in chapters_of(media)
    ]


@dataclass(frozen=True)
class Split:
    """本卷的章节能分成几集。``starts`` 是每一集的开头，``sure`` 为假时依据不够充分。"""

    count: int
    starts: tuple
    basis: str
    # 章节标题直接写明的第一集：集号，或 (季, 集)。
    first: int | tuple | None = None
    sure: bool = True


def _length(chapter):
    return chapter["end"] - chapter["start"]


def _consecutive(numbers):
    return len(numbers) >= 2 and list(numbers) == list(range(numbers[0], numbers[0] + len(numbers)))


def _by_title(chapters, targets):
    """章节标题写着集号，或者就是集的标题。"""
    numbered = []
    for chapter in chapters:
        if found := _EPISODE_TITLE.search(unicodedata.normalize("NFKC", chapter["title"])):
            numbered.append((chapter["start"], int(next(g for g in found.groups() if g))))
    if _consecutive([n for _, n in numbered]):
        return Split(
            len(numbered), tuple(s for s, _ in numbered), "章节标题写着集号", numbered[0][1]
        )
    names = {}
    for target in targets:
        name = fold_title(target.get("title") or "")
        if len(name) >= 2 and not _EPISODE_TITLE.search(str(target.get("title"))):
            names.setdefault(name, []).append((target["season"], target["episode"]))
    named = [
        (chapter["start"], names[name][0])
        for chapter in chapters
        if len(names.get(name := fold_title(chapter["title"]), ())) == 1
    ]
    if len({season for _, (season, _) in named}) == 1 and _consecutive(
        [episode for _, (_, episode) in named]
    ):
        return Split(
            len(named), tuple(s for s, _ in named), "章节标题与各集标题一致", named[0][1]
        )
    return None


def _evenly_cut(chapters):
    """压制工具每隔固定时间切一刀的章节，和内容无关。"""
    lengths = [_length(c) for c in chapters[:-1]]
    return len(lengths) >= 2 and max(lengths) - min(lengths) < 0.05


def _by_length(chapters, duration, expected):
    """一集一章：去掉短小的附加章节后，各章长度相近。"""
    usual = expected or median(_length(c) for c in chapters)
    episodes = [c for c in chapters if _length(c) >= usual * 0.5]
    if len(episodes) < 2:
        return None
    middle = median(_length(c) for c in episodes)
    if any(abs(_length(c) - middle) > max(45, middle * 0.25) for c in episodes):
        return None
    rest = duration - sum(_length(c) for c in episodes)
    if expected:
        if abs(middle - expected) > max(60, expected * 0.25) or rest > duration * 0.2:
            return None
    # 不知道一集多长时，单集里的 A、B 两部分也像两集，宁可不给。
    elif len(episodes) < 3 or rest > duration * 0.1 or _evenly_cut(chapters):
        return None
    return Split(
        len(episodes),
        tuple(c["start"] for c in episodes),
        f"每章约 {clock(middle)}，一章一集",
        sure=bool(expected),
    )


def _cuts(starts, end, count):
    """把 ``0..end`` 分成 ``count`` 集：每一集的开头都要落在章节的开头上。"""
    each, cuts = end / count, [0.0]
    slack = max(5, each * 0.03)
    for _ in range(count - 1):
        wanted = cuts[-1] + each
        nearest = min(starts, key=lambda s: abs(s - wanted))
        if abs(nearest - wanted) > slack:
            return None
        cuts.append(nearest)
    return tuple(cuts) if abs(end - cuts[-1] - each) <= slack else None


def _by_boundary(chapters, duration, expected):
    """一集好几章（片头、A、B、片尾）：每隔一集的长度都正好有一个章节开头。"""
    if not expected or len(chapters) < 3:
        return None
    starts = [c["start"] for c in chapters]
    fits = {}
    # 片尾可能另有广告或制作信息，也试试在最后两章之前收尾。
    for end in (duration, *(s for s in starts[-2:] if s)):
        for count in range(2, int(duration / expected) + 2):
            if abs(end / count - expected) <= max(60, expected * 0.12) and count not in fits:
                if cuts := _cuts(starts, end, count):
                    fits[count] = cuts
    if len(fits) != 1:
        return None
    [(count, cuts)] = fits.items()
    return Split(count, cuts, f"约每 {clock(duration / count)} 有一处章节开头")


def split(media, targets):
    """``(Split, "")``，或 ``(None, 不能按章节分集的原因)``。只看这一个文件。"""
    chapters = chapters_of(media)
    duration = seconds((media.get("format") or {}).get("duration"))
    if len(chapters) < 2 or not duration:
        return None, "没有可用的章节"
    known = [r for r in map(runtime_of, targets) if r]
    expected = median(known) if known else 0
    found = [
        s
        for s in (
            _by_title(chapters, targets),
            _by_length(chapters, duration, expected),
            _by_boundary(chapters, duration, expected),
        )
        if s
    ]
    if not found:
        return None, "章节的长度和单集片长对不上"
    if len({s.count for s in found}) > 1:
        return None, "章节标题和章节长度给出的集数不同"
    return found[0], ""


def volume_number(relative):
    """文件名（或所在目录）里的卷号，没有时为 None。"""
    path = PurePosixPath(unicodedata.normalize("NFKC", str(relative)).replace("\\", "/"))
    for part in (path.stem, *reversed(path.parts[:-1])):
        found = {next(g for g in m if g) for m in _VOLUME.findall(part)}
        if found:
            return number(found.pop()) if len(found) == 1 else None
    return None


def season_of_volume(relative, seasons):
    """这一卷属于哪一季：从文件名往外看目录，都没写明时，片单只有一季才算数。"""
    path = PurePosixPath(unicodedata.normalize("NFKC", str(relative)).replace("\\", "/"))
    for part in (path.stem, *reversed(path.parts[:-1])):
        if hints := seasons_in(part):
            return next(iter(hints)) if len(hints) == 1 else None
    return next(iter(seasons)) if len(seasons) == 1 else None


def _start(volume, line, cursor):
    """这一卷的第一集在 ``line`` 里的位置，以及不能确定时的原因。"""
    first = volume["split"].first
    named = None
    if isinstance(first, tuple):
        named = next((i for i, t in enumerate(line) if (t["season"], t["episode"]) == first), None)
    elif first and first > 1 and len({t["season"] for t in line}) == 1:
        # 每卷都从第 1 集数起的标题只说明有几集，不说明是哪几集。
        named = next((i for i, t in enumerate(line) if t["episode"] == first), None)
    if named is not None and cursor is not None and named != cursor:
        return None, "章节标题里的集号和前面各卷的集数接不上"
    if named is not None:
        return named, ""
    if cursor is None:
        return None, "前面有的卷还不清楚是哪几集，起始集需要手动选"
    return cursor, ""


def place(volumes, available):
    """给同一个下载里的各卷定出是哪几集，就地写上 ``keys``、``status`` 和 ``reason``。

    ``volumes``：``[{"number", "season", "split", "reason", "fixed"}]``，``fixed`` 是用户已经
    指定的集。``status``：``ready`` 有完整的候选，``position`` 只知道有几集，``pending`` 待核。
    """
    regular = sorted(
        (t for t in available if t.get("season")), key=lambda t: (t["season"], t["episode"])
    )
    groups = {}
    for volume in volumes:
        volume.update(keys=[], status="pending")
        groups.setdefault(volume["season"], []).append(volume)
    for season, group in groups.items():
        # 几季合在一起、又没写明是哪一季时，卷号是连着数的：按季的先后一路排下去。
        line = [t for t in regular if season is None or t["season"] == season]
        _place_group(group, line)
    return volumes


def _place_group(group, line):
    index = {t["key"]: i for i, t in enumerate(line)}
    numbers = [v["number"] for v in group]
    # 只有一个文件、又正好装得下整季时，不需要卷号。
    if len(group) == 1 and group[0]["split"] and group[0]["split"].count == len(line):
        group[0]["number"] = 1
    cursor, expected = 0, 1
    for volume in sorted(group, key=lambda v: (v["number"] is None, v["number"] or 0)):
        if volume["number"] is None or numbers.count(volume["number"]) > 1:
            cursor = None
        elif volume["number"] != expected:
            cursor = None  # 前面缺了一卷。
        expected = (volume["number"] or 0) + 1
        if volume["fixed"]:
            volume.update(status="fixed", keys=list(volume["fixed"]))
            positions = [index.get(k) for k in volume["fixed"]]
            if any(p is None for p in positions):
                cursor = None
            else:
                ordered = sorted(positions)
                cursor = (
                    ordered[-1] + 1
                    if ordered == list(range(ordered[0], ordered[0] + len(ordered)))
                    else None
                )
            continue
        if not volume["split"]:
            cursor = None
            continue
        volume["status"] = "position"
        start, volume["reason"] = _start(volume, line, cursor)
        if start is None:
            cursor = None
            continue
        run = line[start : start + volume["split"].count]
        cursor = start + volume["split"].count
        if len(run) < volume["split"].count:
            volume["reason"] = "从推算的起始集往后没有这么多集"
        elif len({t["season"] for t in run}) > 1 or not _consecutive([t["episode"] for t in run]):
            volume["reason"] = "推算的范围跨了两季，一个文件只能对应同一季里连续的集"
        else:
            volume.update(status="ready", keys=[t["key"] for t in run])
