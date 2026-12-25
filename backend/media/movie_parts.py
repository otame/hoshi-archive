"""分段的电影和单集（``- pt1``、``- pt2``）：Plex 里是一部电影或一集，磁盘上是按顺序播放的
几个文件。

单集的分段由用户在核对文件时说明，第一段登记为这一集的成品，其余几段记在同一个版本下面，
一起入库、一起替换、一起清理下载源。
第一段登记为正片，其余几段记在片单的 ``movie_parts`` 里，顺序以 Plex 为准。每段各配各的
字幕、各比各的时长；候选数量和段数对不上时只列出来，不拼接，也不改动任何视频。
"""

import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from fastapi import HTTPException

from ..schemas.errors import inactive
from .core import VIDEO_SUFFIXES, MediaError, probe, stamp, token, whole_parts
from .library_subtitles import beside, spoken_language
from .subtitles import (
    TEXT,
    _decode_subtitle_bytes,
    clock,
    coverage,
    coverage_text,
    inspect_text,
    parse_cues,
    purpose,
    unshown_text,
)

STACKED = re.compile(r"[ ._-](?:pt|part|cd|dis[ck])[ ._-]?(\d{1,2})$", re.IGNORECASE)
_NAMED = re.compile(r" - pt\d{1,2}$")
_CHINESE = {"zh-Hans", "zh-Hant", "zh"}


def stored(decisions, dest):
    """登记过的各段，按播放顺序；这部电影已经换成别的文件时为空。"""
    names = (decisions or {}).get("movie_parts") or []
    dest = Path(dest)
    if len(names) < 2 or names[0] != dest.name:
        return []
    return [dest.with_name(name) for name in names]


def grouped(paths):
    """同一文件夹里只差分段编号、从 1 开始连着的几个视频；不是分段电影时为空。"""
    found = {}
    for path in map(Path, paths):
        if number := STACKED.search(path.stem):
            stem = path.stem[:number.start()].casefold()
            found.setdefault((path.parent, stem), {}).setdefault(int(number[1]), []).append(path)
    for parts in found.values():
        if len(parts) > 1 and sorted(parts) == list(range(1, len(parts) + 1)):
            if all(len(same) == 1 for same in parts.values()):
                return [parts[n][0] for n in sorted(parts)]
    return []


def tails(paths):
    """几个完整的分段版本里，除第一段以外的文件。它们不是同一集的另一个版本。"""
    paths, found = list(map(Path, paths)), []
    while parts := grouped([p for p in paths if p not in found]):
        found += parts
    return {p for p in found if int(STACKED.search(p.stem)[1]) > 1}


def on_disk(installed, dest):
    """已入库单集的各段。登记过的段即使找不到了也列出来，免得把半集当成整集。"""
    dest = Path(dest)
    number = STACKED.search(dest.stem)
    if not number or int(number[1]) != 1:
        return []
    head = dest.stem[: number.start()].casefold()
    found = {}
    recorded = [Path(p) for p in (installed or {}).get("sidecars") or ()]
    beside_it = [p for p in dest.parent.iterdir() if p.is_file()] if dest.parent.is_dir() else []
    for path in [*recorded, *beside_it]:
        match = STACKED.search(path.stem)
        if (
            match and path.suffix.lower() in VIDEO_SUFFIXES and path.parent == dest.parent
            and path.stem[: match.start()].casefold() == head
        ):
            found.setdefault(int(match[1]), path)
    found[1] = dest
    return [found[n] for n in sorted(found)] if len(found) > 1 else []


def named(dest, number, suffix=None):
    """第几段的文件名；``number`` 为空时是整集的文件名。"""
    dest = Path(dest)
    stem = _NAMED.sub("", dest.stem)
    return dest.with_name(stem + (f" - pt{number}" if number else "") + (suffix or dest.suffix).lower())


def fold(found):
    """把说明过分段的文件并成一个来源：``segments`` 是第 2 段起的各段，``broken`` 是段数不全。"""
    result = {}
    for key, options in found.items():
        packs, kept = defaultdict(list), []
        for option in options:
            if option.get("part"):
                packs[(option["asset"] or {}).get("transfer_id")].append(option)
            else:
                kept.append(option)
        for items in packs.values():
            items.sort(key=lambda o: o["part"])
            whole = whole_parts(o["part"] for o in items)
            kept.append({**items[0], "segments": items[1:], **({} if whole else {"broken": True})})
        result[key] = kept
    return result


def plan_segments(ctx, row, ep):
    """规划一集的第 2 段起：每段各自核对目标位置、音轨和字幕，返回要写的文件。"""
    from . import workflow

    covered = row["subtitle_satisfied"] and not row.get("subtitle")
    files, states = [], [_segment_state(ep.dest, row, covered)]
    alone = replace(ctx, loaded=[])  # 单独上传或找来的字幕是给整集的，不自动配给某一段。
    for number, item in enumerate(ep.item["segments"], 2):
        audio = workflow._external_audio(row, ctx.audio_index.get(item["path"], []))
        signature = stamp(item["path"])
        dest = named(ep.dest, number, ".mkv" if audio else item["path"].suffix)
        part = replace(
            ep, item=item, path=item["path"], signature=signature, dest=dest,
            installed=None, previous=None, v2_swap=False, group_swap=False,
            version_id=f"{ep.version_id}#pt{number}".removeprefix("legacy:"),
        )
        own = {
            **workflow._new_row(ctx, ep.key, {}, None),
            "tier": row["tier"], "version_id": part.version_id,
            "source_identity": token([item["asset_id"], str(item["path"]), signature]),
        }
        media = None
        try:
            if audio:
                workflow._check_mux_destination(ctx, own, part, audio, None)
            elif dest.exists():
                _, media = workflow._check_existing_destination(ctx, own, part)
        except MediaError as exc:
            if exc.code != "TARGET_CONFLICT":
                raise
            raise MediaError(
                "PART_CONFLICT",
                f"第 {number} 段要写到的位置已有内容不同的文件 {dest.name}，请先移走它再入库",
            ) from exc
        media = media or probe(part.path, ctx.config)
        workflow._reject_external_segments(own, part)
        subs = workflow._plan_subtitles(alone, own, part, media)
        if stamp(part.path) != signature:
            raise MediaError("SOURCE_CHANGED", "核验期间源文件已变化")
        files += workflow._plan_companions(alone, own, part, subs)
        files.append(
            {
                "key": ep.key, "kind": "part", "source": str(part.path), "destination": str(dest),
                "stamp": signature, "version_id": ep.version_id,
                "transfer_id": str((item["asset"] or {}).get("transfer_id") or ""),
                **(
                    {"audio": audio, "mode": "existing" if own["published"] else "mux"}
                    if audio else {}
                ),
            }
        )
        states.append(_segment_state(dest, own, covered))
        row["published"] = row["published"] and own["published"]
        row["subtitle_satisfied"] = row["subtitle_satisfied"] and (
            covered or own["subtitle_satisfied"]
        )
        row["subtitle_published"] = row["subtitle_published"] and row["published"] and (
            covered or own["subtitle_published"]
        )
    row["parts"] = states
    return files


def _segment_state(dest, row, covered):
    return {
        "name": Path(dest).name,
        "duration": float(row.get("duration_seconds") or 0) or None,
        "satisfied": bool(covered or row["subtitle_satisfied"]),
        "relative": row.get("relative"),
        "subtitle": (row.get("subtitle") or {}).get("label"),
    }


def _text_range(name, raw):
    ext = Path(name).suffix.lower()
    cues = parse_cues(ext, _decode_subtitle_bytes(name, raw))
    return min(c.start for c in cues), max(c.end for c in cues)


def subtitle_range(name, raw):
    """一份字幕的语言和起止时间；读不出来时返回原因。"""
    try:
        info = inspect_text(name, raw)
        start, end = _text_range(name, raw)
    except (MediaError, ValueError) as exc:
        reason = exc.message if isinstance(exc, MediaError) else "字幕读不出对白"
        return {"language": "und", "start": None, "end": None, "invalid": reason}, None
    return {"language": info["language"], "start": start, "end": end, "invalid": ""}, info


def fit(info, found, duration):
    """这份字幕放到这一段上合不合适：``(ok / warn / conflict, 说明)``。"""
    if found["invalid"]:
        return "conflict", found["invalid"]
    state, notes = "ok", [unshown_text(info)]
    if not duration:
        notes.insert(0, "读不出这一段的片长，没有核对时长")
    elif past := coverage(info, duration):
        state = "conflict" if past["state"] == "body" else "ok"
        notes.insert(0, coverage_text(past, duration))
    elif found["end"] < 0.7 * duration:
        notes.insert(0, f"字幕到 {clock(found['end'])} 就结束了，这一段有 {clock(duration)}")
    text = "；".join(filter(None, notes))
    return "warn" if state == "ok" and text else state, text


def describe(path, config):
    """一段视频的时长和它已有的字幕。"""
    from .workflow import _embedded, _with_track_languages

    path = Path(path)
    duration, embedded = None, []
    try:
        media = probe(path, config)
        duration = float((media.get("format") or {}).get("duration") or 0) or None
        embedded = [
            o for o in _embedded(_with_track_languages(media["streams"], path))
            if o["purpose"] != "partial"
        ]
    except (MediaError, OSError, TypeError, ValueError):
        pass
    subtitles = [
        {"name": "内封 " + o["label"], "language": o["language"], "start": None, "end": None,
         "state": "ok", "text": ""}
        for o in embedded
    ]
    for side in beside(path):
        if side.suffix.lower() in TEXT:
            try:
                found, info = subtitle_range(side.name, side.read_bytes())
            except OSError:
                continue
            state, text = fit(info, found, duration)
        else:
            found, state, text = {"language": spoken_language(side), "start": None, "end": None}, "ok", ""
        subtitles.append(
            {
                "name": side.name, "language": found["language"] or "und",
                "start": found["start"], "end": found["end"], "state": state, "text": text,
            }
        )
    return {
        "path": str(path),
        "name": path.name,
        "duration": duration,
        "subtitles": subtitles,
        "satisfied": any(
            s["language"] in _CHINESE and s["state"] != "conflict" and purpose(s["name"]) != "partial"
            for s in subtitles
        ),
    }


def companions(parts):
    """除第一段以外的视频，和各段旁边的字幕。换成新版本时它们和第一段一起处理。"""
    return [str(p) for p in parts[1:]] + [str(s) for p in parts for s in beside(p)]


def _numbers(name):
    return [int(n) for n in re.findall(r"(?<!\d)\d{1,2}(?!\d)", Path(name).stem)]


def suggestions(segments, items):
    """字幕包里的候选各配哪一段：``(各段建议的候选, 对不上时的说明)``。

    只有数量和段数一致、编号正好是第 1 到第 N 段时才建议；用户确认之前什么都不写。"""
    scripts = {}
    for item in items:
        if item["language"] in _CHINESE:
            scripts.setdefault(item["language"], []).append(item)
    if not segments or not scripts:
        return {}, ""
    wanted = list(range(1, len(segments) + 1))
    counts = []
    for script in ("zh-Hans", "zh", "zh-Hant"):
        found = scripts.get(script)
        if not found:
            continue
        counts.append(len(found))
        if len(found) != len(segments):
            continue
        # 每个文件名里都有编号，取唯一能排出 1…N 的那一位。
        columns = list(zip(*[_numbers(i["label"]) for i in found], strict=False))
        order = [column for column in columns if sorted(column) == wanted]
        if order:
            by_number = dict(zip(order[-1], found))
            return {s["path"]: by_number[n]["id"] for n, s in enumerate(segments, 1)}, ""
        return {}, "字幕文件名里没有能对上各段的编号，请逐段选择。"
    return {}, (
        f"这部电影有 {len(segments)} 段，字幕包里有 {'、'.join(map(str, counts))} 份中文字幕，"
        "数量不一致。下面只列出各自的时长，不会自动拼接或覆盖。"
    )


def overview(videos, dest, decisions, draft_items, config):
    """分段电影各段的情况、可用的候选和建议；不是分段电影时为 None。"""
    parts = stored(decisions, dest) if dest else []
    parts = [p for p in parts if p.is_file()] if parts else grouped(videos)
    if len(parts) < 2:
        return None
    segments = [describe(p, config) for p in parts]
    options = []
    for item in draft_items:
        path = Path(str(item.get("path") or ""))
        if item.get("purpose") == "partial" or path.suffix.lower() not in TEXT or not path.is_file():
            continue
        found, info = subtitle_range(path.name, path.read_bytes())
        options.append(
            {
                "id": item["id"],
                "label": item["label"],
                "language": item.get("language") or found["language"],
                "start": found["start"],
                "end": found["end"],
                "preview": item.get("preview") or [],
                "fits": {
                    s["path"]: dict(zip(("state", "text"), fit(info, found, s["duration"])))
                    for s in segments
                },
            }
        )
    picked, note = suggestions(segments, options)
    for segment in segments:
        segment["suggested"] = picked.get(segment["path"])
    return {"segments": segments, "options": options, "note": note}


def apply(library, cid, choices, *, replace=False):
    """给选定的几段各写一份字幕。全部核对通过才开始写，中途失败时恢复原样。"""
    from .subtitle_only import (
        _load_subtitle_source,
        _suffix,
        _write_sidecar,
        inspect_subtitle_only,
        request_scan,
    )

    if (
        not isinstance(choices, dict) or not choices
        or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in choices.items())
    ):
        raise HTTPException(422, "请先为各段选择字幕")
    if len(set(choices.values())) != len(choices):
        raise HTTPException(422, "同一份字幕不能配给两段")
    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise inactive()
        view = inspect_subtitle_only(library, cid)
        found = view["movie_parts"]
        segments = {s["path"]: s for s in (found or {}).get("segments") or ()}
        if not segments or not set(choices) <= set(segments):
            raise HTTPException(409, "电影的分段已变化，请刷新后重新核对")
        root = Path(view["root"])
        planned, problems = [], []
        for path, segment in segments.items():
            if path not in choices:
                continue
            raw, name, meta = _load_subtitle_source(library, cid, c, draft_item_id=choices[path])
            option = next((o for o in found["options"] if o["id"] == choices[path]), None)
            if option is None or option["fits"][path]["state"] == "conflict":
                text = option["fits"][path]["text"] if option else "这份字幕不能用"
                problems.append(f"{segment['name']}：{text}")
                continue
            if not str(meta["language"]).startswith("zh"):
                problems.append(f"{segment['name']}：不是中文字幕")
                continue
            video = Path(path)
            dest = video.with_name(video.stem + _suffix(name, meta["language"]))
            before = dest.read_bytes() if dest.is_file() else None
            if before is not None and before != raw and not replace:
                problems.append(f"{segment['name']}：已有另一份字幕 {dest.name}，勾选覆盖后才会替换")
                continue
            planned.append((dest, raw, before))
        if problems:
            raise HTTPException(
                422, {"code": "SEGMENT_CONFLICT", "message": "没有写入。" + "；".join(problems)}
            )
        done = []
        try:
            for dest, raw, before in planned:
                _write_sidecar(library.folder, root, dest, raw, replace=replace)
                done.append((dest, before))
        except (OSError, HTTPException):
            for dest, before in reversed(done):
                if before is None:
                    dest.unlink(missing_ok=True)
                else:
                    _write_sidecar(library.folder, root, dest, before, replace=True)
            raise
        now = library.utcnow()
        names = "、".join(dest.name for dest, _, _ in planned)
        with library.store.tx() as run:
            library.log(run, cid, "subtitle_only", f"已为分段电影写入 {names}（未改动视频）", now=now)
            run(
                "UPDATE collections SET media_revision=media_revision+1,next_run=0,updated=? WHERE id=?",
                (now, cid),
            )
        library.changed.set()
    request_scan(library, root, planned[0][0])
    return {"written": [str(dest) for dest, _, _ in planned]}

