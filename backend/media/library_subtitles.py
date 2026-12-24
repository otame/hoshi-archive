"""成品旁边已经有的外挂字幕：是哪一集的内容、是不是片库写的、换字幕时该收走哪几份。

只读文件，不改动任何东西。换版时收走旧件由 ``publish.py`` 在新字幕写入并核对之后做。
"""

import re
import unicodedata
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from .core import MediaError, stamp, token
from .publish import _path_key, owns_file
from .replace import is_sidecar_name
from .subtitles import (
    TEXT,
    _converter,
    _decode_subtitle_bytes,
    edition,
    inspect_text,
    language,
    parse_cues,
    purpose,
)

#: 至少有这么多句能用来比对的对白，才判断内容属于哪一集。
MIN_LINES = 3


def beside(video):
    """视频旁边、``Subs`` 和 ``Subtitles`` 里属于它的字幕文件。"""
    video = Path(video)
    found = []
    for folder in (video.parent, video.parent / "Subs", video.parent / "Subtitles"):
        try:
            if folder.is_symlink():
                continue
            found += [
                p for p in folder.iterdir()
                if is_sidecar_name(video.stem, p.name) and p.is_file() and not p.is_symlink()
            ]
        except OSError:
            continue
    return sorted(found)


def spoken_language(path):
    """按文件名和对白读出的语言；图形字幕只看文件名。读不出来时为 None。"""
    path = Path(path)
    if path.suffix.lower() not in TEXT:
        return language(path.name)
    try:
        return inspect_text(path.name, path.read_bytes())["language"]
    except (MediaError, OSError):
        return None


def _extra_edition(name):
    """只含招牌、歌词的字幕和给听障观众的版本，不是对白字幕的旧版。"""
    return purpose(name) == "partial" or bool(re.search(r"\.(?:sdh|cc)\.", name, re.I))


def same_language(found, name, wanted):
    """``name`` 是不是 ``wanted`` 这种语言的旧版。片库把选中的中文字幕都写成 ``.zh``，对白太少、
    分不出简繁的那一份就是上一次选中的，也算。"""
    return found == wanted or (
        found == "zh" and wanted.startswith("zh") and bool(re.search(r"\.zh\.[^.]+$", name, re.I))
    )


def written_edition(db, path, names=()):
    """片库写的这份字幕对应哪种配音、哪个地区的版本。成品名只有语言，版本要看它当初的来源。"""
    row = db.execute("SELECT source FROM writes WHERE dest=?", (_path_key(Path(path)),)).fetchone()
    if not row:
        return edition(Path(path).name, names)
    label = db.execute(
        "SELECT json_extract(item,'$.label') FROM subtitles WHERE json_extract(item,'$.path')=? LIMIT 1",
        (row["source"],),
    ).fetchone()
    return edition(label[0] if label and label[0] else Path(row["source"]).name, names)


def other_edition(one, two):
    """两份字幕写明了不同的配音或地区，语言相同也不是同一份的新旧版。"""
    return any(
        one.get(k) and two.get(k) and one[k] != two[k] for k in ("dub", "region")
    )


def superseded(db, video, lang, keep=(), version=None, names=()):
    """换上 ``lang`` 的新字幕以后多余的旧件：片库写入、没被改动过、语言相同的对白字幕。
    用户自己的文件、别的语言、别的配音或地区版本（``version`` 是新字幕的）、``keep`` 里的
    位置都不算。"""
    keep = {_path_key(Path(p)) for p in keep}
    return [
        {"path": str(path), "identity": token(stamp(path))}
        for path in beside(video)
        if _path_key(path) not in keep
        and not _extra_edition(path.name)
        and owns_file(db, path)
        and same_language(spoken_language(path), path.name, lang)
        and not other_edition(written_edition(db, path, names), version or {})
    ]


def _normal(line):
    line = re.sub(r"\{[^}]*\}|<[^>]+>|\\[Nnh]", "", line)
    line = unicodedata.normalize("NFKC", line)
    line = "".join(c for c in line if c.isalnum())
    return _converter("t2s").convert(line)


@lru_cache(maxsize=1024)
def _spoken(path, signature):
    path = Path(path)
    if path.suffix.lower() not in TEXT:
        return frozenset()
    try:
        text = _decode_subtitle_bytes(path.name, path.read_bytes())
    except (MediaError, OSError):
        return frozenset()
    lines = (_normal(c.text) for c in parse_cues(path.suffix.lower(), text))
    return frozenset(line for line in lines if len(line) >= 4)


def spoken_lines(path):
    """这份字幕里的对白，去掉样式、标点和简繁差别；时间轴不影响结果。"""
    try:
        return _spoken(str(path), tuple(stamp(path)))
    except OSError:
        return frozenset()


def by_episode(items):
    """字幕包里每一集的对白：``{集: [对白集合]}``。集号取自包内文件名。"""
    found = defaultdict(list)
    for item in items:
        if item.get("hint") and item.get("path") and not item.get("unavailable"):
            if len(lines := spoken_lines(item["path"])) >= MIN_LINES:
                found[item["hint"]].append(lines)
    return found


def content_episode(path, episodes):
    """这份字幕的对白属于 ``episodes`` 里的哪一集。只有唯一一集对得上才返回，否则 None。
    片头片尾歌词每集相同，所以要多数对白一致，并且明显高过第二接近的一集。"""
    lines = spoken_lines(path)
    if len(lines) < MIN_LINES:
        return None
    scores = sorted(
        (
            (max(len(lines & other) / min(len(lines), len(other)) for other in versions), key)
            for key, versions in episodes.items()
        ),
        reverse=True,
    )
    if not scores or scores[0][0] < 0.6 or len(scores) > 1 and scores[1][0] > scores[0][0] / 2:
        return None
    return scores[0][1]
