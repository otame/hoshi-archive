"""入库预览开头的汇总：新增、替换、保留、冲突各几集，会移除哪些旧文件。

异名替换的旧片不在 ``conflicts`` 和 ``swaps`` 里，只记在逐个文件的 ``replaces`` 上。这里统一
归总，另外列出换掉的旧片路径、音轨和字幕的变化，以及旧版特典里新发行包没有的那几个。
只供查看，不参与计划版本。
"""

import re
from pathlib import Path

from ..bd_structure import fold_title
from .core import MediaError, preprobe, probe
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


def video_fps(stream):
    """视频轨帧率（如 23.976、24.0），读不出有效数值时返回 None。"""
    for field in ("avg_frame_rate", "r_frame_rate"):
        raw = str(stream.get(field) or "").strip()
        if not raw:
            continue
        try:
            if "/" in raw:
                num_s, den_s = raw.split("/", 1)
                num, den = float(num_s), float(den_s)
                value = num / den if den > 0 else 0.0
            else:
                value = float(raw)
        except ValueError:
            continue
        if 0 < value <= 240:
            return round(value, 3)
    return None


def channel_label(stream):
    """把声道布局整理成常见的 5.1 / 2.0 / 7.1 / 1.0。"""
    layout = str(stream.get("channel_layout") or "").strip().lower()
    layout = re.sub(r"\([^)]*\)", "", layout).strip()
    if layout in {"mono", "1.0"}:
        return "1.0"
    if layout in {"stereo", "2.0"}:
        return "2.0"
    if re.fullmatch(r"\d+\.\d+", layout):
        return layout
    channels = stream.get("channels")
    if isinstance(channels, int) and channels > 0:
        return {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}.get(channels, f"{channels} 声道")
    return None


def describe_tracks(streams, path=None):
    """音轨写成「jpn FLAC 5.1（标题）」，内封字幕写标题，没有标题写语言；同时带上帧率、声道和字幕语言。"""
    from .workflow import _embedded, _with_track_languages

    inspected = _with_track_languages(streams, path) if path else streams
    found = {
        "audio": [],
        "audio_channels": [],
        "subtitles": [],
        "subtitle_languages": [],
        "fps": None,
    }
    for s in inspected:
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        language, codec = tags.get("language") or "und", str(s.get("codec_name") or "").upper()
        if s.get("codec_type") == "video" and found["fps"] is None:
            found["fps"] = video_fps(s)
        elif s.get("codec_type") == "audio":
            ch = channel_label(s)
            if ch and ch not in found["audio_channels"]:
                found["audio_channels"].append(ch)
            channels = f" {ch}" if ch else ""
            title = f"（{tags['title']}）" if tags.get("title") else ""
            found["audio"].append(f"{language} {codec}{channels}{title}")
        elif s.get("codec_type") == "subtitle":
            found["subtitles"].append(tags.get("title") or language)
    found["subtitle_languages"] = list(
        dict.fromkeys(
            str(o.get("language") or "und")
            for o in _embedded(inspected)
            if o.get("purpose") != "partial"
        )
    )
    return found


def _tracks(path, config):
    try:
        return describe_tracks(probe(Path(path), config)["streams"], path)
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


def _new_extras(plan):
    """下载里的附加视频：保留的放在哪里、带哪些字幕，忽略的有哪几个。"""
    videos = {(v.get("transfer_id"), v["relative"]): v for v in plan.get("videos") or ()}
    keys = {f["destination"]: f["key"] for f in plan["files"] if f["kind"] == "extra"}
    subtitles = {}
    for f in plan["files"]:
        if f["kind"] == "extra_subtitle":
            subtitles.setdefault(f["key"], []).append(Path(f["destination"]).name)
    found = [
        {
            "relative": x["relative"],
            "asset_id": (videos.get((x.get("transfer_id"), x["relative"])) or {}).get("asset_id"),
            "kind": (videos.get((x.get("transfer_id"), x["relative"])) or {}).get("bonus") or "other",
            "kept": True,
            "destination": x.get("destination"),
            "subtitles": subtitles.get(keys.get(x.get("destination")), []),
        }
        for x in plan.get("extras") or ()
        if x.get("type") == "extra" and not x.get("replaced")
    ]
    found += [
        {
            "relative": v["relative"],
            "asset_id": v["asset_id"],
            "kind": v["bonus"],
            "kept": False,
            "destination": None,
            "subtitles": [],
        }
        for v in plan.get("videos") or ()
        if v.get("bonus") and v["mapping"] == "manual" and not v["keys"] and not v.get("extra")
    ]
    return sorted(found, key=lambda x: x["relative"])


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
    preprobe(
        [
            p
            for f in videos.values()
            if f.get("replaces")
            for p in (f.get("source"), *(r.get("dest") for r in f["replaces"]))
            if p
        ],
        config,
    )
    replacements = [
        _replacement(key, f, companions.get(key, ()), config)
        for key, f in videos.items()
        if f.get("replaces")
    ]
    doomed = {p for f in videos.values() for r in f.get("replaces") or () for p in r["files"]}
    doomed |= {p for e in plan.get("outside_extras") or () for p in e["files"]}
    doomed |= {o["path"] for f in plan["files"] for o in f.get("supersedes") or ()}
    extras = [f for f in plan["files"] if f["kind"] == "extra"]
    sidecars = [{"key": r["key"], **s} for r in rows for s in r.get("sidecars") or ()]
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
        "extras": _new_extras(plan),
        "held_subtitles": plan.get("held_subtitles") or [],
        "sidecars": sidecars,
        "audio_unmarked": [
            r["key"] for r in rows if r.get("audio_unmarked") and r["key"] in videos
        ],
        "sidecars_skipped": bool(plan.get("sidecars_skipped")),
    }
