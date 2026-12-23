"""入库预览开头的汇总：新增、替换、保留、冲突各几集，会移除哪些旧文件。

异名替换的旧片不在 ``conflicts`` 和 ``swaps`` 里，只记在逐个文件的 ``replaces`` 上。这里统一
归总，另外列出换掉的旧片路径、音轨和字幕的变化，以及旧版特典里新发行包没有的那几个。
只供查看，不参与计划版本。
"""

import re
from pathlib import Path

from ..bd_structure import fold_title
from .core import MediaError, probe
from .release_assets import SIDECARS

# 特典名里说明内容和编号的那一段：NCOP1、Menu 03、Digest 2……
_MARK = re.compile(
    r"(?<![a-z])(NC(?:OP|ED)|OP|ED|menu|digest|recap|trailer|teaser|preview|PV|CM|SPs?|interview|"
    r"talk|event|making|gallery|logo|映像特典|特典)(?:[ ._-]*(?:ep|vol)?[ ._-]*(\d+))?(?![a-z])",
    re.IGNORECASE,
)
_BRACKETS = re.compile(r"[\[(【（][^\])】）]*[\])】）]")


def _marks(name):
    """两个发行包里的同一个特典，编号和类别相同；认不出类别时比整个文件名。"""
    stem = Path(name).stem
    found = {(m[1].casefold(), int(m[2] or 1)) for m in _MARK.finditer(stem)}
    return found or {fold_title(_BRACKETS.sub(" ", stem)) or fold_title(stem)}


def describe_tracks(streams):
    """音轨写成「jpn FLAC 2 声道（标题）」，内封字幕写标题，没有标题写语言。"""
    found = {"audio": [], "subtitles": []}
    for s in streams:
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        language, codec = tags.get("language") or "und", str(s.get("codec_name") or "").upper()
        if s.get("codec_type") == "audio":
            channels = f" {s['channels']} 声道" if s.get("channels") else ""
            title = f"（{tags['title']}）" if tags.get("title") else ""
            found["audio"].append(f"{language} {codec}{channels}{title}")
        elif s.get("codec_type") == "subtitle":
            found["subtitles"].append(tags.get("title") or language)
    return found


def _tracks(path, config):
    try:
        return describe_tracks(probe(Path(path), config)["streams"])
    except (MediaError, OSError):
        return None


def _size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _sidecars(paths):
    return sorted(Path(p).name for p in paths if Path(p).suffix.lower() in SIDECARS)


def _replacement(key, video, companions, config):
    old_videos = list(dict.fromkeys(r["dest"] for r in video["replaces"] if r.get("dest")))
    removed = {p for r in video["replaces"] for p in r["files"]}
    return {
        "key": key,
        "destination": video["destination"],
        "old": [{"path": p, "size": _size(p), "tracks": _tracks(p, config)} for p in old_videos],
        "tracks": _tracks(video["source"], config),
        "old_subtitles": _sidecars(removed),
        "new_subtitles": _sidecars(f["destination"] for f in companions),
    }


def _old_extras(plan):
    """旧库里的特典，逐个标明会不会移除、新发行包里有没有对应的一个。"""
    fresh = {}
    for f in plan["files"]:
        if f["kind"] == "extra":
            info = next((x for x in plan["extras"] if x.get("destination") == f["destination"]), {})
            name = info.get("relative") or f["source"]
            fresh.setdefault(info.get("extra_season"), set()).update(_marks(Path(name).name))
    found = []
    for entry in plan.get("outside_extras") or ():
        found += [(entry["season"], path, False) for path in entry["files"]]
    found += [(season, path, True) for season, path in plan.get("kept_extras") or ()]
    return [
        {
            "path": path,
            "name": Path(path).name,
            "size": _size(path),
            "unique": not _marks(path) & fresh.get(season, set()),
            "kept": kept,
        }
        for season, path, kept in sorted(found, key=lambda x: x[1])
        if Path(path).suffix.lower() not in SIDECARS
    ]


_SEASON_KEY = re.compile(r"^S(\d+)E\d+$")


def _season_counts(rows, arc_mappings):
    """Per-season video/subtitle/paused counts for TV entry plans."""
    paused_keys = {
        r["key"]
        for r in rows
        if r.get("status") in {"mapping_conflict", "subtitle_title_conflict"}
    }
    for arc in arc_mappings:
        paused_keys.update(arc.get("paused_keys") or ())
    grouped = {}
    for row in rows:
        m = _SEASON_KEY.match(str(row.get("key") or ""))
        if not m:
            continue
        season = int(m.group(1))
        bucket = grouped.setdefault(
            season, {"season": season, "total": 0, "videos": 0, "subtitles": 0, "paused": 0}
        )
        bucket["total"] += 1
        if row.get("status") in {"ready", "published"}:
            bucket["videos"] += 1
            if row.get("subtitle_satisfied"):
                bucket["subtitles"] += 1
        if row["key"] in paused_keys:
            bucket["paused"] += 1
    return [
        grouped[s]
        for s in sorted(grouped, key=lambda n: (n == 0, n))
    ], len(paused_keys)


def summarize(plan, config):
    videos, companions = {}, {}
    for f in plan["files"]:
        if f["kind"] == "video":
            videos[f["key"]] = f
        elif f["kind"] == "subtitle":
            companions.setdefault(f["key"], []).append(f)
    swapped = {s["key"] for s in plan.get("swaps") or ()}
    replaced = {k for k, f in videos.items() if f.get("replaces")} | swapped
    rows = plan["rows"]
    conflicts = {r["key"] for r in rows if r.get("conflict") or r.get("subtitle_conflicts")}
    arc_mappings = list(plan.get("arc_mappings") or ())
    seasons, paused = _season_counts(rows, arc_mappings)
    replacements = [
        _replacement(key, f, companions.get(key, ()), config)
        for key, f in videos.items()
        if f.get("replaces")
    ]
    doomed = {p for f in videos.values() for r in f.get("replaces") or () for p in r["files"]}
    doomed |= {p for e in plan.get("outside_extras") or () for p in e["files"]}
    extras = [f for f in plan["files"] if f["kind"] == "extra"]
    return {
        "added": sum(
            f.get("mode") != "existing" for k, f in videos.items() if k not in replaced
        ),
        "replaced": len(replaced),
        "kept": sum(bool(r["published"]) and r["key"] not in replaced | conflicts for r in rows),
        "conflicts": len(conflicts),
        "paused": paused,
        "extras_added": sum(f.get("mode") != "existing" for f in extras),
        "removed_files": len(doomed),
        "removed_bytes": sum(map(_size, doomed)),
        "removed_subtitles": sum(Path(p).suffix.lower() in SIDECARS for p in doomed),
        "seasons": seasons,
        "arc_mappings": arc_mappings,
        "replacements": replacements,
        "old_extras": _old_extras(plan),
    }
