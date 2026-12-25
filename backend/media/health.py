"""两级媒体健康检查：默认轻量（容器、元数据与字幕时间轴），异常或指定时再抽样解码。

默认只读容器结构、ffprobe 元数据和同目录字幕时间轴，不对整库做视频解码。
只有容器发现异常，或用户明确指定单个/若干文件时，才对片头、中段、片尾三段做短窗口
ffmpeg 抽样解码。结果始终明确区分「容器异常」「解码/帧错误」「字幕时间轴」三类，
并且从不把抽样解码标成「全片解码通过」。
"""

import re
import subprocess
from pathlib import Path

from . import container_check, durations
from .core import MediaError, confined, media_executable, persistent_probe_cache, preprobe, probe
from .library_subtitles import (
    MIN_LINES,
    beside,
    content_episode,
    spoken_language,
    spoken_lines,
)
from .plan_summary import describe_tracks
from .publish import library_root, source_roots
from .source_files import nearby_subtitles
from .subtitles import LIMIT_FILE, TEXT, cautions, coverage, coverage_text, inspect_text

VALID_LEVELS = ("light", "sampled")
SAMPLE_WINDOW = 3.0
_SEGMENT_LABELS = {"head": "片头", "middle": "中段", "tail": "片尾"}
_FRAME_RE = re.compile(r"^frame=(\d+)\s*$", re.MULTILINE)


def _issue(kind, code, message, *, segment=None, detail=None):
    return {
        "kind": kind,
        "code": code,
        "message": message,
        "segment": segment,
        "detail": detail,
    }


def _clock(seconds):
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _sample_segments(duration):
    """返回片头、中段、片尾三个短窗口：[(segment, start, duration)]。"""
    if not duration or duration <= 0:
        return [("head", 0.0, SAMPLE_WINDOW)]
    win = SAMPLE_WINDOW if duration >= 3 * SAMPLE_WINDOW else max(0.25, round(duration / 3, 3))
    mid = max(0.0, round(duration * 0.5 - win / 2, 3))
    tail = max(0.0, round(duration - win, 3))
    return [
        ("head", 0.0, round(min(win, duration), 3)),
        ("middle", mid, round(min(win, max(0.25, duration - mid)), 3)),
        ("tail", tail, round(min(win, max(0.25, duration - tail)), 3)),
    ]


def _run_ffmpeg_window(exe, path, start, duration):
    """用 ffmpeg 快速定位并解码一段短窗口，只返回 (returncode, frames, stderr_line)。"""
    command = [
        exe,
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-err_detect",
        "+explode",
        "-protocol_whitelist",
        "file",
        "-ss",
        f"{start:.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        str(Path(path).resolve()),
        "-map",
        "0:v:0",
        "-progress",
        "pipe:1",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        timeout=60,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    matches = _FRAME_RE.findall(result.stdout or "")
    frames = int(matches[-1]) if matches else 0
    lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    err = lines[0][:240] if lines else None
    return result.returncode, frames, err


def _sample_decode(path, duration, config):
    """对片头、中段、片尾执行抽样解码，返回 (windows, decode_issues)。"""
    try:
        exe = media_executable("ffmpeg", config)
    except MediaError:
        return [], [
            _issue(
                "decode",
                "DECODE_UNAVAILABLE",
                "未找到 ffmpeg，无法执行抽样解码（请配置 FFMPEG_PATH）",
            )
        ]

    windows, issues = [], []
    for segment, start, win in _sample_segments(duration):
        label = _SEGMENT_LABELS[segment]
        try:
            code, frames, err = _run_ffmpeg_window(exe, path, start, win)
        except (OSError, subprocess.SubprocessError):
            windows.append(
                {
                    "segment": segment,
                    "start": start,
                    "duration": win,
                    "ok": False,
                    "frames": None,
                    "error": "抽样解码超时或执行失败",
                }
            )
            issues.append(
                _issue(
                    "decode",
                    "DECODE_ERROR",
                    f"{label}（{_clock(start)}）抽样解码超时或执行失败",
                    segment=segment,
                )
            )
            continue

        if code != 0 or err:
            reason = err or f"ffmpeg 返回码 {code}"
            windows.append(
                {
                    "segment": segment,
                    "start": start,
                    "duration": win,
                    "ok": False,
                    "frames": frames,
                    "error": reason,
                }
            )
            issues.append(
                _issue(
                    "decode",
                    "DECODE_ERROR",
                    f"{label}（{_clock(start)}）抽样解码报错：{reason}",
                    segment=segment,
                )
            )
        elif frames <= 0:
            reason = "未解出有效视频帧，可能缺帧或画面中断"
            windows.append(
                {
                    "segment": segment,
                    "start": start,
                    "duration": win,
                    "ok": False,
                    "frames": 0,
                    "error": reason,
                }
            )
            issues.append(
                _issue(
                    "decode",
                    "VIDEO_GAP",
                    f"{label}（{_clock(start)}）{reason}",
                    segment=segment,
                )
            )
        else:
            windows.append(
                {
                    "segment": segment,
                    "start": start,
                    "duration": win,
                    "ok": True,
                    "frames": frames,
                    "error": None,
                }
            )
    return windows, issues


_PAST_THE_END = {
    "body": ("SUBTITLE_OFFSET_BODY", "对白超出视频时长，可能是另一集或整体偏移"),
    "review": ("SUBTITLE_OFFSET_REVIEW", "片外还有对白，请核对是不是这一集的版本"),
    "tail": ("SUBTITLE_OFFSET_TAIL", "可以播放，片外只有片尾说明或宣传"),
}


def _check_subtitles(video_path, duration, roots, extra_paths=()):
    """检查同目录和关联外挂字幕的可读性与时间轴偏移，不解码视频。"""
    candidates = list(nearby_subtitles(video_path, roots))
    sidecar_langs = list(
        dict.fromkeys(
            str(o.get("language") or "und")
            for o in candidates
            if o.get("purpose") != "partial"
        )
    )
    paths, seen = [], set()
    for item in candidates:
        raw = item.get("path")
        if raw and raw not in seen:
            seen.add(raw)
            paths.append(Path(raw))
    for extra in extra_paths:
        if extra:
            resolved = str(Path(extra))
            if resolved not in seen:
                seen.add(resolved)
                paths.append(Path(resolved))

    issues = []
    for sub_path in paths:
        if sub_path.suffix.lower() not in TEXT or not sub_path.is_file():
            continue
        try:
            size = sub_path.stat().st_size
            if size > LIMIT_FILE:
                issues.append(
                    _issue(
                        "subtitle",
                        "SUBTITLE_INVALID",
                        f"字幕 {sub_path.name} 超过单文件大小限制",
                        detail=sub_path.name,
                    )
                )
                continue
            info = inspect_text(sub_path.name, sub_path.read_bytes())
        except (MediaError, OSError) as exc:
            msg = exc.message if isinstance(exc, MediaError) else "字幕文件不可读"
            issues.append(
                _issue(
                    "subtitle",
                    "SUBTITLE_INVALID",
                    f"字幕 {sub_path.name}：{msg}",
                    detail=sub_path.name,
                )
            )
            continue
        for text in cautions(info):
            issues.append(
                _issue("subtitle", "SUBTITLE_CAUTION", f"字幕 {sub_path.name}：{text}", detail=sub_path.name)
            )
        if duration and duration > 0:
            past = coverage(info, duration)
            if past:
                code, verdict = _PAST_THE_END[past["state"]]
                issues.append(
                    _issue(
                        "subtitle",
                        code,
                        f"字幕 {sub_path.name} {verdict}：{coverage_text(past, duration)}",
                        detail=sub_path.name,
                    )
                )
    return sidecar_langs, issues


def _flag_repeated_subtitles(items, rows):
    """两集的外挂中文字幕对白相同，其中一集装错了：时长对得上，只有比内容才看得出来。
    只列出来核对，不判断哪一集是对的，也不改动。"""
    lines = {}
    for row in rows:
        if row.get("published") and row.get("destination") and row.get("key"):
            found = [
                (path, spoken_lines(path)) for path in beside(row["destination"])
                if str(spoken_language(path) or "").startswith("zh")
            ]
            lines[row["key"]] = [(p, spoken) for p, spoken in found if len(spoken) >= MIN_LINES]
    for item in items:
        for path, _ in lines.get(item["key"], ()):
            others = {
                key: [spoken for _, spoken in found]
                for key, found in lines.items() if key != item["key"] and found
            }
            same = content_episode(path, others)
            if same:
                item["issues"]["subtitle"].append(
                    _issue(
                        "subtitle",
                        "SUBTITLE_REPEATED",
                        f"字幕 {path.name} 的对白和 {same} 的相同，有一集装错了，请核对内容",
                        detail=path.name,
                    )
                )
                if item["status"] == "ok":
                    item["status"] = "warning"
                    item["summary"] = f"容器未见异常，但字幕对白和 {same} 的相同，请核对内容"


def _summary(level, container_issues, decode_issues, subtitle_issues):
    if level == "sampled":
        if decode_issues and container_issues:
            return "发现容器异常且抽样解码报错（片头/中段/片尾抽样）"
        if decode_issues:
            return "抽样解码发现帧或解码错误（片头/中段/片尾抽样）"
        if container_issues:
            return "抽样解码（片头/中段/片尾，非全片解码）未报错，但容器存在异常"
        if subtitle_issues:
            return "抽样解码通过（片头/中段/片尾，非全片解码），但存在字幕时间轴问题"
        return "抽样解码通过（片头/中段/片尾，非全片解码）"
    if container_issues and subtitle_issues:
        return "轻量检查发现容器异常和字幕时间轴问题，建议对本文件执行抽样解码"
    if container_issues:
        return "轻量检查发现容器异常，建议对本文件执行抽样解码"
    if subtitle_issues:
        return "轻量检查未见容器异常，但存在字幕时间轴问题（未解码视频）"
    return "轻量检查未见异常（仅核对容器、元数据与字幕时间轴，未解码视频）"


def _with_durations(item, runtime, siblings):
    """补上几处时长的结论。对不上只提醒核对，不算文件损坏，也不触发抽样解码。"""
    found = item["durations"] = durations.describe(
        item.pop("_durations", None) or [], runtime=runtime, siblings=siblings
    )
    if found and found["verdict"] in {"conflict", "check"}:
        if item["status"] == "ok":
            item["status"] = "warning"
            item["summary"] = found["conclusion"]
    return item


def _status(container_issues, decode_issues, subtitle_issues):
    severe_container = any(i["code"] != "INDEX_MISSING" for i in container_issues)
    if decode_issues or severe_container:
        return "error"
    if container_issues or subtitle_issues:
        return "warning"
    return "ok"


def check_file(path, config, *, level="light", key="", roots=(), subtitle_paths=(), runtime=None):
    """检查单个视频文件，时长只和它自己比。"""
    return _with_durations(
        _check_file(
            path, config, level=level, key=key, roots=roots, subtitle_paths=subtitle_paths
        ),
        runtime,
        (),
    )


def _check_file(path, config, *, level, key, roots, subtitle_paths=(), plex=None):
    """检查单个视频文件。默认 level='light' 只读容器、元数据与字幕时间轴，不调用 ffmpeg 解码。"""
    if level not in VALID_LEVELS:
        raise MediaError("INVALID_LEVEL", "检查强度仅支持 light 或 sampled")
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        missing = _issue("container", "FILE_UNAVAILABLE", "媒体文件不存在或无法读取")
        return {
            "key": key,
            "path": str(path),
            "name": path.name,
            "size": 0,
            "check_level": level,
            "status": "error",
            "summary": "媒体文件不存在或无法读取",
            "checked_scope": [],
            "sampled_windows": None,
            "can_sample": False,
            "needs_sample": False,
            "metadata": None,
            "_durations": None,
            "issues": {"container": [missing], "decode": [], "subtitle": []},
        }

    try:
        raw_container, looked = container_check.check(path)
    except OSError:
        raw_container, looked = [{"code": "FILE_UNAVAILABLE", "message": "读取容器失败"}], []

    container_issues = [
        _issue("container", item["code"], item["message"]) for item in raw_container
    ]
    checked_scope = list(looked)

    metadata = None
    duration = None
    found_durations = []
    try:
        probed = probe(path, config, require_video=False)
        streams = probed.get("streams") or []
        fmt = probed.get("format") or {}
        try:
            duration = float(fmt.get("duration") or 0) or None
        except (TypeError, ValueError):
            duration = None
        found_durations = durations.sources(path, probed, plex)
        # 容器把时长写错时按视频轨算，否则片中的对白都会被当成超出片长。
        duration = durations.believable(
            [s for s in found_durations if s["source"] != "plex"]
        ) or duration
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        tracks = describe_tracks(streams, path)
        if video is None:
            container_issues.append(
                _issue("container", "NO_VIDEO_STREAM", "未检测到有效视频轨")
            )
        metadata = {
            "duration": round(duration, 3) if duration else None,
            "width": video.get("width") if video else None,
            "height": video.get("height") if video else None,
            "codec": video.get("codec_name") if video else None,
            "fps": tracks["fps"],
            "audio": tracks["audio"],
            "audio_channels": tracks["audio_channels"],
            "subtitles": tracks["subtitle_languages"],
            "sidecars": [],
        }
        checked_scope.append("媒体元数据")
    except MediaError as exc:
        if exc.code != "PROBE_UNAVAILABLE":
            container_issues.append(_issue("container", exc.code, exc.message))
    except OSError:
        container_issues.append(_issue("container", "FILE_UNAVAILABLE", "读取媒体元数据失败"))

    valid_roots = [r for r in roots if r] or [path.parent]
    sidecars, subtitle_issues = _check_subtitles(path, duration, valid_roots, subtitle_paths)
    if metadata is not None:
        metadata["sidecars"] = sidecars
    checked_scope.append("字幕时间轴")

    decode_issues = []
    sampled_windows = None
    if level == "sampled":
        sampled_windows, decode_issues = _sample_decode(path, duration, config)
        checked_scope.append("抽样解码（片头/中段/片尾，非全片解码）")

    return {
        "key": key,
        "path": str(path),
        "name": path.name,
        "size": size,
        "check_level": level,
        "status": _status(container_issues, decode_issues, subtitle_issues),
        "summary": _summary(level, container_issues, decode_issues, subtitle_issues),
        "checked_scope": checked_scope,
        "sampled_windows": sampled_windows,
        "can_sample": size > 0,
        "needs_sample": bool(container_issues),
        "metadata": metadata,
        "_durations": found_durations,
        "issues": {
            "container": container_issues,
            "decode": decode_issues,
            "subtitle": subtitle_issues,
        },
    }


def _row_target(row, roots):
    """优先检查已入库的成品文件，尚未入库时检查下载源文件。"""
    for field in ("destination", "source"):
        raw = row.get(field)
        if not raw:
            continue
        candidate = Path(raw)
        if field == "destination" and not row.get("published"):
            continue
        try:
            confined(candidate, roots)
        except (MediaError, OSError):
            continue
        if candidate.is_file():
            return candidate
    return None


def _row_subtitle_paths(row, roots):
    sub = row.get("subtitle")
    if not isinstance(sub, dict) or not sub.get("path"):
        return ()
    candidate = Path(sub["path"])
    try:
        confined(candidate, roots)
    except (MediaError, OSError):
        return ()
    return (candidate,) if candidate.is_file() else ()


def _collection_summary(requested_level, counts):
    if counts["total"] == 0:
        return "暂无可检查的本地媒体文件"
    problems = []
    if counts["container"]:
        problems.append(f"容器异常 {counts['container']} 个")
    if counts["decode"]:
        problems.append(f"解码错误 {counts['decode']} 个")
    if counts["subtitle"]:
        problems.append(f"字幕时间轴问题 {counts['subtitle']} 个")
    if counts["duration"]:
        problems.append(f"时长待核对 {counts['duration']} 个")
    if counts["sampled"]:
        scope = (
            f"已完成抽样解码 {counts['sampled']} 个（片头/中段/片尾，非全片解码）"
            + (f"、轻量检查 {counts['light']} 个" if counts["light"] else "")
        )
    elif requested_level == "sampled":
        scope = f"轻量检查 {counts['light']} 个均未见容器异常，未触发抽样解码"
    else:
        scope = f"已轻量检查 {counts['light']} 个文件（仅核对容器、元数据与字幕时间轴，未解码视频）"
    if not problems:
        return f"{scope}，未发现异常"
    return f"{scope}；发现{'、'.join(problems)}"


def check_collection(data_dir, config, collection, *, level="light", keys=None, plex=None):
    """按片单执行媒体健康检查。

    - ``level='light'``：只做容器、元数据与字幕时间轴检查，不调用 ffmpeg 解码。
    - ``level='sampled'``：指定 ``keys`` 时对这些文件做片头/中段/片尾抽样解码；
      未指定 ``keys`` 时先做轻量检查，只对发现容器异常的文件升级为抽样解码。
    - ``plex``：``{集: {seconds, path}}``，Plex 记录的时长，和文件里写的比一比。
    """
    if level not in VALID_LEVELS:
        raise MediaError("INVALID_LEVEL", "检查强度仅支持 light 或 sampled")
    with persistent_probe_cache(data_dir):
        return _check_collection_inner(
            data_dir, config, collection, level=level, keys=keys, plex=plex
        )


def _check_collection_inner(data_dir, config, collection, *, level="light", keys=None, plex=None):
    roots = [r for r in (*source_roots(data_dir, config), library_root(config, collection)) if r]
    wanted = set(keys) if keys else None
    rows = (collection.get("report") or {}).get("rows") or ()
    runtimes = {t.get("key"): t.get("runtime") for t in collection.get("targets") or ()}
    preprobe(
        [
            t
            for row in rows
            if (wanted is None or (row.get("key") or "") in wanted)
            and (t := _row_target(row, roots)) is not None
        ],
        config,
        data_dir=data_dir,
    )
    items = []
    for row in rows:
        key = row.get("key") or ""
        if wanted is not None and key not in wanted:
            continue
        target = _row_target(row, roots)
        if target is None:
            if wanted is not None:
                items.append(
                    _check_file(
                        row.get("destination") or row.get("source") or key,
                        config,
                        level=level,
                        key=key,
                        roots=roots,
                    )
                )
            continue
        known = (plex or {}).get(key)
        sub_paths = _row_subtitle_paths(row, roots)
        if level == "sampled" and wanted is not None:
            item = _check_file(
                target, config, level="sampled", key=key, roots=roots, subtitle_paths=sub_paths,
                plex=known,
            )
        else:
            item = _check_file(
                target, config, level="light", key=key, roots=roots, subtitle_paths=sub_paths,
                plex=known,
            )
            if level == "sampled" and item["needs_sample"] and item["can_sample"]:
                duration = (item.get("metadata") or {}).get("duration") or 0.0
                sampled_windows, decode_issues = _sample_decode(target, duration, config)
                item["check_level"] = "sampled"
                item["sampled_windows"] = sampled_windows
                item["issues"]["decode"] = decode_issues
                item["checked_scope"].append("抽样解码（片头/中段/片尾，非全片解码）")
                item["status"] = _status(
                    item["issues"]["container"], decode_issues, item["issues"]["subtitle"]
                )
                item["summary"] = _summary(
                    "sampled",
                    item["issues"]["container"],
                    decode_issues,
                    item["issues"]["subtitle"],
                )
        items.append(item)

    _flag_repeated_subtitles(items, rows)
    lengths = {i["key"]: durations.believable(i["_durations"] or []) for i in items}
    for item in items:
        season = item["key"].partition("E")[0]
        others = [
            length for key, length in lengths.items()
            if length and key != item["key"] and key.partition("E")[0] == season
        ]
        _with_durations(item, runtimes.get(item["key"]), others)

    counts = {
        "total": len(items),
        "ok": sum(i["status"] == "ok" for i in items),
        "container": sum(bool(i["issues"]["container"]) for i in items),
        "decode": sum(bool(i["issues"]["decode"]) for i in items),
        "subtitle": sum(bool(i["issues"]["subtitle"]) for i in items),
        "duration": sum(
            (i["durations"] or {}).get("verdict") in {"conflict", "check"} for i in items
        ),
        "light": sum(i["check_level"] == "light" for i in items),
        "sampled": sum(i["check_level"] == "sampled" for i in items),
    }
    return {
        "collection_id": str(collection["id"]),
        "requested_level": level,
        "summary": _collection_summary(level, counts),
        "counts": counts,
        "items": items,
    }
