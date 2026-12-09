"""Match separate episode soundtracks and stream-copy them into verified Matroska files."""

import re
import subprocess
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath

from .core import (
    AUDIO_SUFFIXES,
    NATIVE_MEDIA_FORMATS,
    MediaError,
    classify_in,
    confined,
    media_executable,
    probe,
    source_keys,
    stamp,
    transfer_continuations,
)
from .matroska import external_segments
from .release_assets import association, same_video_name

_DELAY = re.compile(
    r"(?<![a-z])delay[\s._]*(?:-(?=[+-]))?([+-]?\d+)\s*ms(?![a-z])", re.IGNORECASE
)
_ALBUM = re.compile(
    r"^(?:cds?\s*\d*|(?:bonus|drama|music|character|soundtrack)[ _-]*cd|"
    r"(?:original[ _-]+)?soundtracks?|ost|music|albums?|character[ _-]+songs?)"
    r"(?:$|[\W_])|^(?:原声|原聲|サウンドトラック|ドラマCD|特典CD)",
    re.IGNORECASE,
)


def collectible_audio(relative):
    path = PurePosixPath(
        unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    )
    return path.suffix.lower() in AUDIO_SUFFIXES and any(
        _ALBUM.search(part.strip(" []【】()")) for part in path.parts[:-1]
    )


_COMMENTARY = (
    r"(?:audio[ _-]*)?commentar(?:y|ies)|オーディオコメンタリー|评论音轨|評論音軌"
)
_AUDIO_LABEL = re.compile(
    r"(?:[ ._\[\]()\-]+(?:" + _COMMENTARY + r"|[1257]\.[01](?:ch)?|"
    r"dts(?:[ _.-]*hd(?:[ _.-]*ma)?)?|truehd|atmos|aac|ac3|eac3|flac|jpn|eng|chi|chs|cht)"
    r"[\] )]*)+$",
    re.IGNORECASE,
)


def _identity_label(relative):
    path = PurePosixPath(unicodedata.normalize("NFKC", relative).replace("\\", "/"))
    # Commentary as a sidecar role is different from a standalone commentary bonus video.
    parents = [
        "Audio" if re.fullmatch(_COMMENTARY, p, re.IGNORECASE) else p
        for p in path.parts[:-1]
    ]
    stem = _AUDIO_LABEL.sub("", path.stem) or path.stem
    return str(PurePosixPath(*parents, stem + path.suffix))


def indexed_audio(assets, found, roots, collection):
    if collection["work"]["kind"] != "tv":
        return {}
    by_transfer = defaultdict(list)
    selected = defaultdict(set)
    for key, items in found.items():
        for item in items:
            path = item["path"]
            selected[path].add(key)
            by_transfer[item["asset"].get("transfer_id")].append(
                (path, key, item["relative"])
            )

    continuations = transfer_continuations(assets, collection)
    # An equally named video in an unselected season or alternate edition also
    # participates in ambiguity detection, even though it cannot be a destination.
    for asset in assets:
        relative = asset.get("relative") or Path(asset["path"]).name
        if classify_in(collection, relative) != "video":
            continue
        path = Path(asset["path"]).resolve()
        if path not in selected:
            keys, _ = source_keys(
                relative,
                collection,
                release=asset.get("release", ""),
                continuations=continuations.get(asset.get("transfer_id")),
            )
            for key in keys:
                by_transfer[asset.get("transfer_id")].append((path, key, relative))

    assigned = defaultdict(dict)
    for asset in assets:
        path = Path(asset["path"])
        relative = asset.get("relative") or path.name
        if path.suffix.lower() not in AUDIO_SUFFIXES or collectible_audio(relative):
            continue
        release = asset.get("release", "")
        candidates = by_transfer[asset.get("transfer_id")]
        continued = continuations.get(asset.get("transfer_id"))
        label = _identity_label(relative)
        dest = association(
            label, candidates, collection, release=release, continuations=continued
        )
        if dest not in selected:
            continue
        # "01 - Song title" is a common album track; an episode number alone
        # cannot tie that recording to a differently named episode.
        if re.match(r"^\d{1,3}\s+[-–]\s+\S", PurePosixPath(label).stem) and not any(
            path == dest and same_video_name(label, PurePosixPath(name))
            for path, _, name in candidates
        ):
            continue
        keys, reason = source_keys(
            label, collection, release=release, continuations=continued
        )
        if reason == "MAPPING_CONFLICT" or (keys and set(keys) != selected[dest]):
            continue
        record = {"path": str(path), "relative": relative, "stamp": None}
        try:
            path = confined(path, roots)
            signature = stamp(path)
            if not (
                asset.get("complete", True)
                and path.is_file()
                and signature[2] > 0
                and asset.get("size") in (None, signature[2])
            ):
                raise MediaError("AUDIO_FILE_UNAVAILABLE", "外挂音轨尚未完整下载")
            record.update(path=str(path), stamp=signature)
        except (OSError, MediaError) as exc:
            record["error"] = (
                str(exc) if isinstance(exc, MediaError) else "外挂音轨文件不可用"
            )
        assigned[dest][str(path)] = record
    return {
        video: [items[k] for k in sorted(items)] for video, items in assigned.items()
    }


def _audio(info):
    return [s for s in info["streams"] if s["codec_type"] == "audio"]


def _tags(item):
    return {key.casefold(): value for key, value in item.get("tags", {}).items()}


def _track_duration(track):
    # FFmpeg writes Matroska duration tags as the end timestamp, including any initial delay.
    if track.get("duration"):
        return float(track["duration"])
    match = re.fullmatch(r"(\d+):(\d+):([\d.]+)", _tags(track).get("duration", ""))
    if match:
        return (
            int(match[1]) * 3600
            + int(match[2]) * 60
            + float(match[3])
            - float(track.get("start_time", 0))
        )
    return None


def _validate_output(output, expected, primary, best, config):
    actual = probe(output, config)
    observed = actual["streams"]
    if len(observed) != len(expected):
        raise MediaError("AUDIO_MUX_VERIFY_FAILED", "封装后轨道数量不符")
    # Matroska demuxers enumerate attachments after playable tracks.
    for kind in {s["codec_type"] for s in expected}:
        before = [s for s in expected if s["codec_type"] == kind]
        after = [s for s in observed if s["codec_type"] == kind]
        if len(after) != len(before):
            raise MediaError("AUDIO_MUX_VERIFY_FAILED", "封装后丢失了媒体轨道")
        for i, (src, dst) in enumerate(zip(before, after)):
            fields = ["codec_name", "channels", "sample_rate", "width", "height"]
            if kind == "attachment":
                fields.extend(["extradata_size", "extradata_hash"])
            flags = {k for k, v in src.get("disposition", {}).items() if v}
            if kind == "audio":
                flags.discard("default")
                if i == best:
                    flags.add("default")
            out_flags = {k for k, v in dst.get("disposition", {}).items() if v}
            if flags != out_flags or any(src.get(k) != dst.get(k) for k in fields):
                raise MediaError(
                    "AUDIO_MUX_VERIFY_FAILED", "封装后轨道格式、声道或播放标志不符"
                )
            if kind in {"video", "audio"}:
                before_len, after_len = _track_duration(src), _track_duration(dst)
                # Raw demuxers may estimate duration from bitrate; compare known stream timings
                # only for container tracks with authoritative start/end or Matroska duration tags.
                if (
                    before_len
                    and after_len
                    and "duration" in _tags(src)
                    and abs(before_len - after_len) > 0.25
                ):
                    raise MediaError(
                        "AUDIO_MUX_VERIFY_FAILED", "封装后媒体轨道时长不符"
                    )
            tags, out_tags = _tags(src), _tags(dst)
            for key in ("title", "language", "filename", "mimetype"):
                if tags.get(key) not in (None, "", "und") and tags[key] != out_tags.get(
                    key
                ):
                    raise MediaError(
                        "AUDIO_MUX_VERIFY_FAILED", "封装后轨道语言、名称或附件信息不符"
                    )
    chapters = primary.get("chapters", [])
    copies = actual.get("chapters", [])
    if len(chapters) != len(copies) or any(
        _tags(a) != _tags(b)
        or any(
            abs(float(a[k]) - float(b[k])) > 0.002 for k in ("start_time", "end_time")
        )
        for a, b in zip(chapters, copies)
    ):
        raise MediaError("AUDIO_MUX_VERIFY_FAILED", "封装后章节信息不符")


def mux_episode(video, audio, output, config):
    """Create a new staging file. Never modify the inputs or overwrite an existing file."""
    video, output = Path(video), Path(output)
    paths = [video, *(Path(p) for p in audio)]
    if len(paths) < 2 or len({p.resolve() for p in paths}) != len(paths):
        raise MediaError("AUDIO_MUX_FAILED", "外挂音轨列表为空或含有重复文件")
    try:
        signatures = [stamp(p) for p in paths]
        primary = probe(video, config)
        if external_segments(str(video), tuple(signatures[0])):
            raise MediaError("AUDIO_MUX_FAILED", "视频引用了外部片段，无法独立封装")
        expected = list(primary["streams"])
        original = _audio(primary)
        inputs, mapping = [], ["-map", "0"]
        for idx, path in enumerate(paths):
            if idx:
                info = probe(path, config, require_video=False)
                tracks = _audio(info)
                if not tracks or any(
                    s["codec_type"] == "video"
                    and not s.get("disposition", {}).get("attached_pic")
                    for s in info["streams"]
                ):
                    raise MediaError(
                        "AUDIO_MUX_FAILED", f"外挂文件没有可独立使用的音轨：{path.name}"
                    )
                if external_segments(str(path), tuple(signatures[idx])):
                    raise MediaError("AUDIO_MUX_FAILED", "外挂音轨依赖外部片段")
                expected.extend(tracks)
                mapping.extend(["-map", f"{idx}:a"])
                # Common eac3to sidecars store their required A/V offset in the filename.
                delay = _DELAY.search(path.stem)
                # FFmpeg normally rebases each input to zero. Matroska sidecars can
                # carry an intentional offset in their first packet's timestamp.
                info_format = info["format"]
                offset = (
                    float(info_format.get("start_time", 0))
                    if "matroska" in info_format["format_name"]
                    else 0
                )
                if delay:
                    offset += int(delay[1]) / 1000
                if offset:
                    inputs.extend(["-itsoffset", f"{offset:.6f}"])
            inputs.extend(
                [
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    NATIVE_MEDIA_FORMATS,
                    "-i",
                    str(path.resolve()),
                ]
            )
        tracks = [s for s in expected if s["codec_type"] == "audio"]
        if any(not s.get("channels") for s in tracks):
            raise MediaError("AUDIO_MUX_FAILED", "无法确认所有音轨的声道数")
        best = max(
            range(len(tracks)),
            key=lambda i: (
                tracks[i]["channels"],
                i < len(original) and bool(tracks[i]["disposition"]["default"]),
            ),
        )
        dispositions = []
        for i in range(len(tracks)):
            dispositions.extend(
                [f"-disposition:a:{i}", "+default" if i == best else "-default"]
            )
        cmd = [
            media_executable("ffmpeg", config),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-xerror",
            "-y",
            *inputs,
            *mapping,
            "-map_metadata",
            "0",
            "-map_chapters",
            "0",
            "-c",
            "copy",
            *dispositions,
            "-default_mode",
            "passthrough",
            "-f",
            "matroska",
            str(output.absolute()),
        ]
        # The publisher supplies a private staging name; exclusive creation also rejects symlinks.
        with output.open("xb"):
            pass
        try:
            try:
                run = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=600,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise MediaError("AUDIO_MUX_FAILED", "FFmpeg 封装超时") from None
            if run.returncode or run.stderr.strip():
                detail = run.stderr.strip().splitlines()
                raise MediaError(
                    "AUDIO_MUX_FAILED",
                    "FFmpeg 封装失败："
                    + (detail[-1][:240] if detail else str(run.returncode)),
                )
            _validate_output(output, expected, primary, best, config)
            if signatures != [stamp(p) for p in paths]:
                raise MediaError("SOURCE_CHANGED", "封装期间源文件已变化")
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return {
            "channels": tracks[best]["channels"],
            "track": best + 1,
            "added": len(tracks) - len(original),
        }
    except OSError as exc:
        raise MediaError(
            "AUDIO_MUX_FAILED", f"无法读取或写入音轨封装文件：{exc}"
        ) from exc
