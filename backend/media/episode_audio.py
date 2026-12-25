"""Match a release's external soundtracks and stream-copy them into verified Matroska files."""

import re
import subprocess
import time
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
    progressed,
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


# A bonus CD named after its release: "Title Blu-ray封入特典CD", "Title 特典CD (flac).rar".
_BONUS_CD = re.compile(
    r"(?:特典|ドラマ|(?<![a-z])(?:bonus|drama)[ _-]*)CD\s*\d*"
    r"(?:[ ._-]*(?:[\[【(][^\]】)]*[\]】)]|flac|wav|mp3))*(?:\.(?:zip|7z|rar))?$",
    re.IGNORECASE,
)
# "Title BD + 特典CD" holds the show as well: its audio can be an episode's soundtrack.
_INCLUDES = re.compile(r"(?:[+&,、/]|と|含|附|附带|附帶|及|和|与|與|(?<![a-z])(?:with|and|w))$", re.IGNORECASE)
# Formats that come as separate soundtracks of a video, never as an album.
_SOUNDTRACKS = frozenset(
    ".mka .ac3 .eac3 .ec3 .ddp .dts .dtshd .dtsma .dts-hd .thd .truehd".split()
)


def _bonus_cd(part):
    found = _BONUS_CD.search(part)
    return bool(found) and not _INCLUDES.search(part[: found.start()].rstrip())


def collectible_audio(relative):
    """Album audio, which is not published and goes with the download it came in.

    A folder that only ends in "特典CD" counts below the release's own folder: the title
    of a whole release may end that way too.
    """
    path = PurePosixPath(
        unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    )
    suffix = path.suffix.lower()
    if suffix not in AUDIO_SUFFIXES:
        return False
    folders = path.parts[:-1]
    return any(_ALBUM.search(part.strip(" []【】()")) for part in folders) or (
        suffix not in _SOUNDTRACKS and any(map(_bonus_cd, folders[1:]))
    )


_COMMENTARY = (
    r"(?:audio[ _-]*)?commentar(?:y|ies)|オーディオコメンタリー|评论音轨|評論音軌"
)
_AUDIO_ROLE = r"audio(?:[ _-]*tracks?)?|音[轨軌]|音声|音聲"
_AUDIO_LABEL = re.compile(
    rf"(?:[ ._\[\]()\-]+(?:{_COMMENTARY}|{_AUDIO_ROLE}|{_DELAY.pattern}|[1257]\.[01](?:ch)?|"
    r"dts(?:[ _.-]*hd(?:[ _.-]*ma)?)?|truehd|atmos|aac|ac3|eac3|flac|"
    r"jpn|eng|chi|chs|cht|ja|en|zh(?:[-_](?:cn|tw|hant|hans))?|"
    r"japanese|english|mandarin|cantonese|日语|日語|国语|國語|粤语|粵語)"
    r"[\] )]*)+$",
    re.IGNORECASE,
)


_GROUP = re.compile(r"^\s*[\[【][^\]】]*[\]】]\s*")
_TECHNICAL = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\]|【[^】]*】)\s*$")


def _bare_title(stem):
    """A file name without its leading "[Group]" and trailing "(BDRip 1080p)" labels."""
    stem = _GROUP.sub("", stem, count=1)
    while (shorter := _TECHNICAL.sub("", stem)) != stem:
        stem = shorter
    return re.sub(r"[\W_]+", " ", stem.casefold()).strip()


def _same_title(name, candidates):
    """The one video a soundtrack is named after, less the group and the format labels:
    "Extra/Title_DTS HD-MA_5.1.mka" beside "[Group] Title (BDRip 1080p FLAC).mkv". The
    soundtrack must say that it is one, and no second video may bear the same title."""
    title = _AUDIO_LABEL.sub("", name.stem)
    if title == name.stem or name.suffix.lower() not in _SOUNDTRACKS:
        return None
    wanted = _bare_title(title)
    same = {
        path for path, _, video in candidates
        if wanted and _bare_title(PurePosixPath(video).stem) == wanted
    }
    return same.pop() if len(same) == 1 else None


def _audio_destination(relative, candidates, folders, selected, collection, release, continuations):
    # A film title or a bonus label alone can also describe a song or another cut.
    # Prefer the longest complete video stem followed only by audio labels.
    name = PurePosixPath(unicodedata.normalize("NFKC", relative).replace("\\", "/"))
    stem = name.stem.casefold()
    named = defaultdict(list)
    for candidate in candidates:
        video_stem = PurePosixPath(candidate[2]).stem.casefold()
        if stem.startswith(video_stem) and (
            stem == video_stem or _AUDIO_LABEL.fullmatch(stem[len(video_stem) :])
        ):
            named[video_stem].append(candidate)
    if named:
        candidates = named[max(named, key=len)]
        video_name = PurePosixPath(candidates[0][2]).stem
    elif _AUDIO_LABEL.fullmatch(" " + name.stem):
        # A label such as Japanese 5.1 has no episode identity. It needs one
        # video beside it, or one beside its dedicated Audio directory.
        folder = name.parent
        neighbors = folders.get(folder, set())
        if not neighbors and re.fullmatch(_AUDIO_ROLE, folder.name, re.IGNORECASE):
            neighbors = folders.get(folder.parent, set())
        if len(neighbors) == 1:
            video = next(iter(neighbors))
            return video if video in selected else None
        return None
    else:
        video_name = _AUDIO_LABEL.sub("", name.stem) or name.stem
    # A Commentary folder can hold sidecars for the main feature.
    parents = [
        "Audio" if re.fullmatch(_COMMENTARY, p, re.IGNORECASE) else p
        for p in name.parts[:-1]
    ]
    label = PurePosixPath(*parents, video_name + name.suffix)
    movie = collection["work"]["kind"] == "movie"
    if not named and (
        movie or classify_in(collection, label.with_suffix(".mkv")) == "extra"
    ):
        video = _same_title(name, candidates)
        return video if video in selected else None
    dest = association(
        str(label), candidates, collection, release=release, continuations=continuations
    )
    if dest not in selected:
        return None
    # Movie features and extras have no episode numbers to check.
    if movie or not selected[dest]:
        return dest
    # "01 - Song title" is often an album track. An episode number alone is insufficient.
    if re.match(r"^\d{1,3}\s+[-–]\s+\S", label.stem) and not any(
        path == dest and same_video_name(label, PurePosixPath(name))
        for path, _, name in candidates
    ):
        return None
    keys, reason = source_keys(
        label, collection, release=release, continuations=continuations
    )
    if reason == "MAPPING_CONFLICT":
        return None
    if keys:
        source_numbers = {key for path, key, _ in candidates if path == dest}
        if set(keys) != source_numbers:
            return None
        if source_numbers != selected[dest] and not named:
            return None
    return dest


def indexed_audio(assets, found, roots, collection, *, extra_videos=frozenset()):
    sidecars = [a for a in assets if Path(a["path"]).suffix.lower() in AUDIO_SUFFIXES]
    if not sidecars:
        return {}
    by_transfer = defaultdict(list)
    folders = defaultdict(lambda: defaultdict(set))
    selected = defaultdict(set)
    for key, items in found.items():
        for item in items:
            selected[item["path"]].add(key)

    continuations = transfer_continuations(assets, collection)
    # An equally named video in an unselected season or alternate edition also
    # participates in ambiguity detection, even though it cannot be a destination.
    for asset in assets:
        relative = asset.get("relative") or Path(asset["path"]).name
        category = (
            "extra"
            if (asset.get("transfer_id"), relative) in extra_videos
            else classify_in(collection, relative)
        )
        if category not in {"video", "extra"}:
            continue
        path = Path(asset["path"]).resolve()
        transfer = asset.get("transfer_id")
        name = unicodedata.normalize("NFKC", relative).replace("\\", "/")
        folders[transfer][PurePosixPath(name).parent].add(path)
        if category == "extra" and not selected.get(path):
            selected[path] = set()
            keys = [None]
        elif collection["work"]["kind"] == "movie":
            keys = ["movie"]
        else:
            # Sidecars carry the release's episode numbering, including when
            # the user mapped that source episode to a different library season.
            source_numbers, _ = source_keys(
                relative,
                collection,
                release=asset.get("release", ""),
                continuations=continuations.get(transfer),
            )
            keys = source_numbers or selected.get(path, ())
        for key in keys:
            by_transfer[transfer].append((path, key, name))

    assigned = defaultdict(dict)
    for asset in sidecars:
        path = Path(asset["path"])
        relative = asset.get("relative") or path.name
        if collectible_audio(relative) or classify_in(collection, relative) != "audio":
            continue
        release = asset.get("release", "")
        transfer = asset.get("transfer_id")
        dest = _audio_destination(
            relative,
            by_transfer[transfer],
            folders[transfer],
            selected,
            collection,
            release,
            continuations.get(transfer),
        )
        if dest is None:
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
    actual = probe(output, config, include_data_hash=True)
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


def _run_ffmpeg(cmd, output, timeout=600):
    """Run FFmpeg and return its exit status and messages. Several times a second the growth
    of `output` goes to `core.watching`, which may raise to end the process early."""
    deadline, written = time.monotonic() + timeout, 0
    with subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as process:
        try:
            while True:
                try:
                    _, errors = process.communicate(timeout=0.2)
                    return process.returncode, errors
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise MediaError("AUDIO_MUX_FAILED", "FFmpeg 封装超时") from None
                size = output.stat().st_size
                progressed(max(0, size - written))
                written = max(written, size)
        except BaseException:
            process.kill()
            raise


def mux_episode(video, audio, output, config):
    """Create a new staging file. Never modify the inputs or overwrite an existing file."""
    video, output = Path(video), Path(output)
    paths = [video, *(Path(p) for p in audio)]
    if len(paths) < 2 or len({p.resolve() for p in paths}) != len(paths):
        raise MediaError("AUDIO_MUX_FAILED", "外挂音轨列表为空或含有重复文件")
    try:
        signatures = [stamp(p) for p in paths]
        primary = probe(video, config, include_data_hash=True)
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
            status, errors = _run_ffmpeg(cmd, output)
            if status or errors.strip():
                detail = errors.strip().splitlines()
                raise MediaError(
                    "AUDIO_MUX_FAILED",
                    "FFmpeg 封装失败："
                    + (detail[-1][:240] if detail else str(status)),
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
