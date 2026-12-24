"""一集视频的音轨各是什么语言：文件里的标签、发布说明、Plex 识别到的值，和用户听过以后的备注。

片库不改写音轨，也不因为语言没标明就拒绝片源。这里只读视频和 Plex，写下的只有备注。
"""

import json
import re
import subprocess
import tempfile
from pathlib import Path

from fastapi import HTTPException

from ..storage import json_dict
from .core import MediaError, confined, media_executable, probe
from .plan_summary import channel_label
from .publish import library_root, source_roots

CLIP_SECONDS = 8
#: 用户可以记下的语言。
LANGUAGES = ("ja", "zh", "yue", "en", "ko", "other")
_CODES = {
    "ja": "ja", "jpn": "ja", "zh": "zh", "zho": "zh", "chi": "zh", "cmn": "zh", "yue": "yue",
    "en": "en", "eng": "en", "ko": "ko", "kor": "ko",
}
# 「日英双语字幕」说的是字幕；只认单独写明是音轨、配音的，和字幕组写在标题里的语言名。
_CLAIMS = (
    ("ja", r"日语|日語|日配|日本語音声|\bJapanese\b"),
    ("en", r"英语|英語|英配|\bEnglish\b"),
    ("zh", r"国语|國語|普通话|普通話|国配|國配|中配|\bMandarin\b"),
    ("yue", r"粤语|粵語|粤配|粵配|\bCantonese\b"),
    ("ko", r"韩语|韓語|韩配|\bKorean\b"),
)
_NOT_AUDIO = r"(?![^\[\]【】()（）]{0,6}(?:字幕|sub))"


def spoken(code):
    """音轨标签里的语言；没写或写的是 und 时为 None。"""
    code = str(code or "").strip().casefold().split("-")[0]
    return None if code in ("", "und", "unknown", "mis", "zxx") else _CODES.get(code, code)


def claims(*texts):
    """发布说明里写明的音轨语言，按出现在 ``_CLAIMS`` 里的顺序。"""
    text = " ".join(filter(None, texts))
    return [lang for lang, words in _CLAIMS if re.search(rf"(?:{words}){_NOT_AUDIO}", text, re.I)]


def unmarked(streams):
    """有几条音轨没标语言。"""
    return sum(
        s.get("codec_type") == "audio"
        and spoken({k.lower(): v for k, v in (s.get("tags") or {}).items()}.get("language")) is None
        for s in streams
    )


def _located(library, cid, key):
    c = library.collection(cid)
    row = next((r for r in (c.get("report") or {}).get("rows") or () if r["key"] == key), None)
    if row is None:
        raise HTTPException(422, "所选集号不在当前片单里")
    config = library._config_for(c)
    roots = [library_root(config, c), *source_roots(library.folder, config)]
    paths = [row.get("destination") if row.get("published") else None, row.get("source")]
    for raw in filter(None, paths):
        try:
            path = confined(raw, [r for r in roots if r])
        except MediaError:
            continue
        if path.is_file():
            return c, row, config, path
    raise HTTPException(409, "这一集还没有可以读取的视频文件")


def _version(row):
    return row.get("version_id") or row["key"]


def _tracks(media):
    found = []
    for s in media["streams"]:
        if s.get("codec_type") != "audio":
            continue
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        found.append(
            {
                "index": int(s["index"]),
                "language": spoken(tags.get("language")),
                "title": tags.get("title", ""),
                "codec": str(s.get("codec_name") or "").upper(),
                "channels": channel_label(s) or "",
                "default": bool((s.get("disposition") or {}).get("default")),
            }
        )
    return found


def _plex_key(library, config, c, key):
    """这一集在 Plex 里的编号，按本地快照找，不发请求。"""
    from .. import plex, readiness

    by_id = readiness.plex_index(library.folder, config, cached_only=True)
    if by_id is None:
        return None
    movie = c["work"]["kind"] == "movie"
    target = next((t for t in c["targets"] if t["key"] == key), {})
    row = next((r for r in c["report"].get("rows") or () if r["key"] == key), {})
    slot = "movie" if movie else readiness._slot(target, row)
    watch = plex.watch_index(library.folder, config)
    for identity in sorted(readiness._identities(c["work"])):
        for item in by_id.get(("movie" if movie else "tv", identity), ()):
            entry = (watch.get(item.get("rating_key") or "") or {}).get(slot)
            if entry and str(entry["key"]).isdecimal():
                return str(entry["key"])
    return None


def _plex_streams(library, config, c, key, path):
    """Plex 对这个文件各条音轨的识别结果 ``(streams, 说明)``。只读一次条目，不改播放器设置。"""
    from .. import plex

    if not config.get("plex_url"):
        return None, "没有连接 Plex"
    rating_key = _plex_key(library, config, c, key)
    if not rating_key:
        return None, "Plex 里还没有这一集"
    try:
        with plex._session(config) as session:
            found = plex._read(
                session, config["plex_url"].rstrip("/"), f"/library/metadata/{rating_key}"
            )
    except plex.PlexError as exc:
        return None, str(exc)
    for item in found.get("Metadata") or ():
        for media in item.get("Media") or ():
            for part in media.get("Part") or ():
                if re.split(r"[\\/]", str(part.get("file") or ""))[-1] != path.name:
                    continue
                streams = [s for s in part.get("Stream") or () if s.get("streamType") == 2]
                return streams, ""
    return None, "Plex 里这一集是另一个文件"


def inspect(library, cid, key):
    """这一集每条音轨的几种说法，和它们是不是一致。"""
    c, row, config, path = _located(library, cid, key)
    media = probe(path, config)
    try:
        duration = float((media.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    tracks = _tracks(media)
    release = next(
        (
            t.get("title") or ""
            for t in c["report"].get("transfers") or ()
            if t.get("id") == row.get("transfer_id")
        ),
        "",
    )
    claimed = claims(release, row.get("relative"))
    seen, message = _plex_streams(library, config, c, key, path)
    notes = (c["decisions"].get("audio_notes") or {}).get(_version(row)) or {}
    size = path.stat().st_size
    for n, track in enumerate(tracks):
        stream = seen[n] if seen and len(seen) == len(tracks) else None
        track["plex"] = (
            {
                "language": spoken(stream.get("languageCode") or stream.get("languageTag")),
                "label": str(stream.get("displayTitle") or stream.get("language") or ""),
                "selected": bool(stream.get("selected")),
            }
            if stream
            else None
        )
        own = notes.get(str(track["index"]))
        track["note"] = (
            {"language": own["language"], "text": own["text"], "stale": own["size"] != size}
            if own
            else None
        )
        track["state"] = _state(track, claimed)
    if seen is not None and len(seen) != len(tracks):
        message = f"Plex 读到 {len(seen)} 条音轨，和文件里的 {len(tracks)} 条对不上"
    return {
        "key": key,
        "file": path.name,
        "duration": duration,
        "release": release,
        "claims": claimed,
        "tracks": tracks,
        "plex_message": message,
    }


def _state(track, claimed):
    if track["language"] is None:
        return "unmarked"
    if claimed and track["language"] not in claimed:
        return "conflict"
    if track["plex"] and track["plex"]["language"] != track["language"]:
        return "conflict"
    return "marked"


def clip(library, cid, key, index, at):
    """一条音轨里的几秒，WAV。"""
    _, _, config, path = _located(library, cid, key)
    if index not in {t["index"] for t in _tracks(probe(path, config))}:
        raise HTTPException(422, "视频里没有这条音轨")
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder, "clip.wav")
        try:
            subprocess.run(
                [
                    media_executable("ffmpeg", config), "-nostdin", "-v", "error",
                    "-protocol_whitelist", "file", "-ss", f"{at:.3f}", "-t", str(CLIP_SECONDS),
                    "-i", str(path), "-map", f"0:{index}", "-ac", "1", "-ar", "24000",
                    "-f", "wav", str(out),
                ],
                capture_output=True, timeout=60, check=False,
            )
            sound = out.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(503, "截取声音失败，请重试") from exc
    if len(sound) <= 44:
        raise HTTPException(404, "这个时间没有可以播放的声音")
    return sound


def annotate(library, cid, body):
    """记下用户听出来的语言和依据；语言留空就是删掉备注。视频文件不变。"""
    key, language = body.get("key"), body.get("language")
    text = str(body.get("text") or "").strip()
    if language and language not in LANGUAGES or len(text) > 200:
        raise HTTPException(422, "请选择听到的语言，说明不超过 200 字")
    with library.guard:
        c, row, config, path = _located(library, cid, key)
        index = body.get("index")
        if index not in {t["index"] for t in _tracks(probe(path, config))}:
            raise HTTPException(422, "视频里没有这条音轨")
        with library.store.tx() as run:
            decisions = json_dict(
                run("SELECT decisions FROM collections WHERE id=?", (cid,)).fetchone()[0]
            )
            notes = decisions.setdefault("audio_notes", {}).setdefault(_version(row), {})
            if language:
                notes[str(index)] = {
                    "language": language, "text": text, "size": path.stat().st_size,
                }
            else:
                notes.pop(str(index), None)
            run(
                "UPDATE collections SET decisions=?,updated=? WHERE id=?",
                (json.dumps(decisions, ensure_ascii=False), library.utcnow(), cid),
            )
            library.log(run, cid, "audio_note", f"{key} 音轨备注")
        library.changed.set()
    return inspect(library, cid, key)
