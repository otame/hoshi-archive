"""成品旁边的字幕和画面对不对得上：核对固定偏移，把独立片尾的几句对白换算过去。

这里只给建议。用户确认之后，平移后的字幕作为这一集选中的字幕交给平常的入库流程，由它先写
临时文件、核对内容，再原子替换片库自己写的那一份；片尾只在选定的那个分段旁边新建一份字幕，
正片的字幕和另一种语言的片尾都不动。

偏移用内封字幕的出现时间来量：片头、片中、片尾各取一段，字幕换行和分句可以不同，只比开始
时间。三段量出的差值一致才算固定偏移，不一致多半是剪辑不同，平移修不好。
"""

import bisect
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from functools import lru_cache
from pathlib import Path
from statistics import median

from fastapi import HTTPException

from ..schemas.errors import inactive
from ..storage import dump
from .core import VIDEO_SUFFIXES, MediaError, confined, media_executable, probe, stamp, token
from .library_subtitles import beside, spoken_language
from .movie_parts import stored
from .publish import library_root, owns_file
from .subtitles import (
    ASS_FIELDS,
    TEXT,
    _ass_fields,
    _seconds,
    _subtitle_encodings,
    coverage,
    coverage_text,
    database,
    inspect_text,
    parse_cues,
    purpose,
)

#: 每段读多长。按 0.2 秒的容差比较，差不到 0.3 秒的不提示。
WINDOW = 150
TOLERANCE = 0.2
SMALLEST = 0.3
#: 自动量偏移的范围；手动填写可以更大。
SEARCH = 30.0
LARGEST = 600.0
_SEGMENTS = (("head", 0.05), ("middle", 0.5), ("tail", 0.85))
_NAMES = {"head": "片头", "middle": "片中", "tail": "片尾"}
_ENDING = re.compile(
    r"(?<![a-z])(?:nc)?ed(?:ing)?\d*(?![a-z])|(?<![a-z])end[ ._-]?(?:roll|credits?)|(?<![a-z])credits?(?![a-z])|片尾",
    re.I,
)
_BONUS_FOLDERS = {"other", "others", "credits", "featurettes", "extras", "特典"}


# ---- 时间轴 ----------------------------------------------------------------


def _merged(starts):
    """重绘和逐帧特效会让一句话出现很多次，挨得很近的只算第一次。"""
    kept, last = [], None
    for start in sorted(starts):
        if last is None or start - last >= 0.3:
            kept.append(start)
        last = start
    return kept


def dialogue_starts(cues):
    """对白的开始时间，不算招牌、歌词和定位到画面上的文字。"""
    spoken = [
        c for c in cues
        if purpose(c.style) != "partial" and not re.search(r"\\(?:pos|move)\s*\(", c.text)
    ]
    return _merged(c.start for c in (spoken if 2 * len(spoken) >= len(cues) else cues))


def _pairs(reference, starts, offset):
    """平移以后和参照对上的句子：``[(参照, 原来的开始时间)]``，一句只用一次。"""
    found, used = [], set()
    for ref in reference:
        i = bisect.bisect_left(starts, ref - offset - TOLERANCE - 1e-6)
        near = []
        while i < len(starts) and starts[i] <= ref - offset + TOLERANCE + 1e-6:
            if i not in used:
                near.append((abs(ref - offset - starts[i]), i))
            i += 1
        if near:
            i = min(near)[1]
            used.add(i)
            found.append((ref, starts[i]))
    return found


def _best_offset(pairs):
    """最多句子一致的差值（参照减字幕）。"""
    bins = Counter()
    for reference, starts in pairs:
        for ref in reference:
            low = bisect.bisect_left(starts, ref - SEARCH)
            high = bisect.bisect_right(starts, ref + SEARCH)
            bins.update(round((ref - s) * 20) for s in starts[low:high])
    if not bins:
        return None
    top = max(bins, key=lambda b: (sum(bins[b + i] for i in range(-3, 4)), -abs(b)))
    matched = [m for ref, starts in pairs for m in _pairs(ref, starts, top / 20)]
    return round(median(r - s for r, s in matched), 3) if matched else None


def compare(windows, offset=None):
    """``windows``：``[(段, 参照的开始时间, 字幕的开始时间)]``，返回量出的偏移和依据。

    给了 ``offset`` 时按它算平移后的结果，用来预览手动填写的数值。"""
    usable = [(name, ref, starts) for name, ref, starts in windows if min(len(ref), len(starts)) >= 4]
    found = {"state": "insufficient", "suggested": None, "windows": []}
    best = _best_offset([(ref, starts) for _, ref, starts in usable]) if len(usable) > 1 else None
    shown = offset if offset is not None else best or 0.0
    for name, ref, starts in windows:
        own = _best_offset([(ref, starts)]) if (name, ref, starts) in usable else None
        count = min(len(ref), len(starts))
        # 这一段自己量出的差值要有过半句子支持才列出来，否则只是碰巧。
        if own is not None and 2 * len(_pairs(ref, starts, own)) < count:
            own = None
        found["windows"].append(
            {
                "segment": name,
                "samples": count,
                "before": len(_pairs(ref, starts, 0)),
                "after": len(_pairs(ref, starts, shown)),
                "offset": own,
            }
        )
    if best is None:
        return found
    total = sum(min(len(ref), len(starts)) for _, ref, starts in usable)
    matched = [len(_pairs(ref, starts, best)) for _, ref, starts in usable]
    agreed = all(
        2 * hit >= min(len(ref), len(starts)) for hit, (_, ref, starts) in zip(matched, usable)
    )
    if sum(matched) < 8 or not agreed or sum(matched) < 0.6 * total:
        differing = {w["offset"] for w in found["windows"] if w["offset"] is not None}
        found["state"] = (
            "inconsistent"
            if len(differing) > 1 and max(differing) - min(differing) > SMALLEST
            else "insufficient"
        )
    elif abs(best) < SMALLEST:
        found["state"] = "aligned"
    else:
        found.update(state="offset", suggested=best)
    return found


# ---- 改写时间，正文不动 ------------------------------------------------------


def _decoded(name, raw):
    for enc in _subtitle_encodings(name, raw):
        try:
            text = raw.decode(enc)
        except UnicodeError:
            continue
        if "\x00" not in text:
            if enc == "utf-8-sig" and not raw.startswith(b"\xef\xbb\xbf"):
                enc = "utf-8"
            return text, enc
    raise MediaError("SUBTITLE_INVALID", "无法解码字幕文本")


def _ass_time(value):
    total = round(value * 100)
    return f"{total // 360000}:{total // 6000 % 60:02d}:{total // 100 % 60:02d}.{total % 100:02d}"


def _srt_time(value, mark):
    total = round(value * 1000)
    return (
        f"{total // 3600000:02d}:{total // 60000 % 60:02d}:{total // 1000 % 60:02d}{mark}{total % 1000:03d}"
    )


def _moved(value, offset, form, *args):
    return form(max(0.0, value + offset), *args)


def _shift_ass(text, offset, after):
    lines, in_events, fields = [], False, list(ASS_FIELDS)
    for line in text.splitlines(keepends=True):
        bare = line.strip()
        low = bare.lower()
        if bare.startswith("["):
            in_events = low == "[events]"
        elif in_events and low.startswith("format:"):
            fields = [x.strip().casefold() for x in bare.split(":", 1)[1].split(",")]
        elif in_events and low.startswith(("dialogue:", "comment:")):
            head, _, rest = line.partition(":")
            values = rest.split(",", len(fields) - 1)
            try:
                known = _ass_fields(bare, fields)
                start, end = _seconds(known["start"]), _seconds(known["end"])
            except (ValueError, KeyError):
                if after is None:
                    lines.append(line)
                continue
            if after is not None and (start < after or low.startswith("comment:")):
                continue
            for field, value in (("start", start), ("end", end)):
                i = fields.index(field)
                values[i] = values[i].replace(values[i].strip(), _moved(value, offset, _ass_time))
            line = head + ":" + ",".join(values)
        lines.append(line)
    return "".join(lines)


_SRT_TIMES = re.compile(r"(\d+:\d\d:\d\d([.,])\d+)(\s*-->\s*)(\d+:\d\d:\d\d([.,])\d+)")


def _shift_srt(text, offset, after):
    def move(m):
        return (
            _moved(_seconds(m[1]), offset, _srt_time, m[2]) + m[3]
            + _moved(_seconds(m[4]), offset, _srt_time, m[5])
        )

    if after is None:
        return _SRT_TIMES.sub(move, text)
    kept = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
        m = _SRT_TIMES.search(block)
        if m and _seconds(m[1]) >= after:
            kept.append(f"{len(kept) + 1}\n{_SRT_TIMES.sub(move, block[m.start():], count=1)}\n")
    return "\n".join(kept)


def shifted(name, raw, offset, *, after=None):
    """每句对白平移 ``offset`` 秒以后的字幕文件。给了 ``after`` 时只留从这个时间开始的对白。
    写回原来的编码，样式和正文一个字都不变；对不上时抛出错误，不产生半份文件。"""
    text, enc = _decoded(name, raw)
    ext = Path(name).suffix.lower()
    old = [c for c in parse_cues(ext, text) if after is None or c.start >= after]
    if not old:
        raise MediaError("SUBTITLE_INVALID", "没有可以平移的对白")
    if min(c.end for c in old) + offset <= 0:
        raise MediaError("SUBTITLE_SHIFT", "这样平移会让开头的对白落到片头之前，请核对数值")
    moved = (_shift_srt if ext == ".srt" else _shift_ass)(text, offset, after)
    new = parse_cues(ext, moved)
    same = len(new) == len(old) and all(
        a.text.strip() == b.text.strip()
        and abs(b.end - a.end - offset) < 0.011
        and abs(b.start - max(0.0, a.start + offset)) < 0.011
        for a, b in zip(old, new)
    )
    if not same:
        raise MediaError("SUBTITLE_SHIFT", "平移后的字幕和原文对不上，没有写入")
    return moved.encode(enc)


# ---- 参照 --------------------------------------------------------------------


@lru_cache(maxsize=64)
def _track_events(path, signature, spans, exe):
    """内封字幕在几段时间里的出现时间：``{轨道: [(时间, 字节数)]}``。不解码视频。"""
    try:
        result = subprocess.run(
            [
                exe, "-v", "error", "-protocol_whitelist", "file", "-select_streams", "s",
                "-read_intervals", ",".join(f"{start:.0f}%+{WINDOW}" for start in spans),
                "-show_entries", "packet=stream_index,pts_time,size", "-of", "json",
                str(Path(path).resolve()),
            ],
            capture_output=True, timeout=120, check=True,
        )
        packets = json.loads(result.stdout).get("packets") or ()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise MediaError("PROBE_FAILED", "读不出内封字幕的时间，稍后再试") from exc
    found = {}
    for packet in packets:
        try:
            event = float(packet["pts_time"]), int(packet.get("size") or 0)
        except (KeyError, ValueError):
            continue
        found.setdefault(int(packet["stream_index"]), []).append(event)
    return {index: sorted(events) for index, events in found.items()}


def _track_starts(events, bitmap):
    if bitmap:
        # 图形字幕每句后面跟一个很小的清屏包；清屏之前再来的是同一句的重绘。
        starts, showing = [], False
        for time, size in events:
            clear = size < 100
            if not clear and not showing:
                starts.append(time)
            showing = not clear
        return _merged(starts)
    return _merged(time for time, _ in events)


def _spans(duration):
    if duration <= 3 * WINDOW:
        return [(name, duration * i / 3, duration * (i + 1) / 3) for i, (name, _) in enumerate(_SEGMENTS)]
    starts = [(name, min(duration * at, duration - WINDOW)) for name, at in _SEGMENTS]
    return [(name, start, start + WINDOW) for name, start in starts]


def _reference(video, media, duration, config):
    """用来比对的内封字幕：对白轨里句子最多的一条，文本轨优先。"""
    from .workflow import _embedded, _with_track_languages

    tracks = {
        int(o["id"].removeprefix("track:")): o
        for o in _embedded(_with_track_languages(media["streams"], video))
        if o["purpose"] != "partial"
    }
    if not tracks or not duration:
        return None
    spans = _spans(duration)
    # 音频编码的预留样本会让起点变成负数，播放时并不算进时间轴。
    first = max(0.0, float((media.get("format") or {}).get("start_time") or 0))
    events = _track_events(
        str(video), tuple(stamp(video)), tuple(start for _, start, _ in spans),
        media_executable("ffprobe", config),
    )
    found = []
    for index, option in tracks.items():
        starts = [t - first for t in _track_starts(events.get(index, []), option["bitmap"])]
        if starts:
            found.append((not option["bitmap"], len(starts), -index, option, starts))
    if not found:
        return None
    _, _, _, option, starts = max(found)
    return {"label": option["label"], "language": option["language"], "starts": starts, "spans": spans}


# ---- 一集的情况 ----------------------------------------------------------------


def _located(library, cid, key):
    c = library.collection(cid)
    row = next((r for r in (c.get("report") or {}).get("rows") or () if r["key"] == key), None)
    if row is None:
        raise HTTPException(422, "所选集号不在当前片单里")
    raw = row.get("destination")
    if not row.get("published") or not raw or not Path(raw).is_file():
        raise HTTPException(409, "这一集还没有入库，入库以后才能核对字幕时间")
    config = library._config_for(c)
    root = library_root(config, c)
    return c, row, config, root, confined(raw, [root])


def _probed(path, config):
    media = probe(path, config)
    try:
        return media, float((media.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return media, 0.0


_ORDER = {"zh-Hans": 0, "zh-Hant": 1, "zh": 2, "und": 3}


def _files(data_dir, video):
    with database(data_dir) as db:
        found = [
            {"path": p, "name": p.name, "language": spoken_language(p), "managed": owns_file(db, p)}
            for p in beside(video)
            if p.suffix.lower() in TEXT
        ]
    return sorted(
        (f for f in found if f["language"] in _ORDER and purpose(f["name"]) != "partial"),
        key=lambda f: (_ORDER[f["language"]], not f["managed"], f["name"]),
    )


def _picked(files, name):
    if not files:
        raise HTTPException(409, "媒体库里这一集旁边没有可以核对的中文文本字幕")
    found = next((f for f in files if f["name"] == name), None) if name else files[0]
    if found is None:
        raise HTTPException(409, "字幕文件已变化，请刷新后重新核对")
    return found


def _plain(text):
    text = re.sub(r"\{[^}]*\}|<[^>]+>", "", text)
    return " ".join(re.sub(r"\\[Nnh]", " ", text).split())[:120]


def _written_name(video, item):
    lang = item["language"]
    return f"{video.stem}.{'zh' if lang.startswith('zh') else lang}{item['path'].suffix.lower()}"


def _samples(windows, cues, offset):
    """每段挑一句，给出平移前后的时间，用来对照画面。"""
    found = []
    for name, reference, starts in windows:
        pairs = _pairs(reference, starts, offset) or [(None, s) for s in starts]
        if not pairs:
            continue
        ref, start = pairs[len(pairs) // 2]
        cue = next((c for c in cues if abs(c.start - start) < 1e-6), None)
        if cue:
            found.append(
                {
                    "segment": name,
                    "text": _plain(cue.text),
                    "start": cue.start,
                    "end": cue.end,
                    "reference": round(ref, 3) if ref is not None else None,
                }
            )
    return found


_MESSAGES = {
    "no_reference": "视频里没有可以用来比对的内封字幕，请对照画面手动填写偏移。",
    "insufficient": "能对上的句子太少，量不出可靠的偏移，请对照画面判断。",
    "aligned": "片头、片中、片尾都和内封字幕对得上，不用调整。",
}


def _message(found):
    if found["state"] == "offset":
        way = "晚" if found["suggested"] > 0 else "早"
        return f"字幕应当再{way}约 {abs(found['suggested']):.2f} 秒，三段的差值一致。确认后才会写入。"
    if found["state"] == "inconsistent":
        parts = "，".join(
            f"{_NAMES[w['segment']]} {w['offset']:+.2f} 秒"
            for w in found["windows"] if w["offset"] is not None
        )
        return f"各段差值不一致（{parts}），不是固定偏移，多半是剪辑不同，整体平移修不好。"
    return _MESSAGES[found["state"]]


def inspect(library, cid, key, *, file=None, offset=None):
    """这一集的字幕和画面差多少。只读，不写任何文件。"""
    c, row, config, root, video = _located(library, cid, key)
    media, duration = _probed(video, config)
    files = _files(library.folder, video)
    item = _picked(files, file)
    raw = item["path"].read_bytes()
    text = inspect_text(item["name"], raw)
    cues = parse_cues(item["path"].suffix.lower(), _decoded(item["name"], raw)[0])
    past = coverage(text, duration)
    starts = dialogue_starts(cues)
    reference = _reference(video, media, duration, config)
    spans = reference["spans"] if reference else _spans(duration or text["end"])
    windows = [
        (
            name,
            [r for r in (reference["starts"] if reference else ()) if low <= r <= high],
            starts[bisect.bisect_left(starts, low - SEARCH):bisect.bisect_right(starts, high + SEARCH)],
        )
        for name, low, high in spans
    ]
    found = compare(windows, offset) if reference else {
        "state": "no_reference", "suggested": None, "windows": []
    }
    shown = offset if offset is not None else found["suggested"] or 0.0
    target = video.with_name(_written_name(video, item))
    return {
        "key": key,
        "video": str(video),
        "duration": duration,
        "files": [
            {"name": f["name"], "language": f["language"], "managed": f["managed"]} for f in files
        ],
        "file": item["name"],
        "identity": token(stamp(item["path"])),
        "managed": item["managed"],
        "writes_to": target.name,
        "blocked": _unwritable(c, video, item),
        "cues": text["cues"],
        "first": min(c.start for c in cues),
        "last": past["inside"] if past and past["inside"] is not None else text["end"],
        "end": text["end"],
        "coverage": {"state": past["state"], "text": coverage_text(past, duration)} if past else None,
        "reference": (
            {"label": reference["label"], "language": reference["language"]} if reference else None
        ),
        "offset": shown,
        "message": _message(found),
        "samples": _samples(windows, cues, shown),
        "endings": _endings(library.folder, video, media, duration, cues, config, root),
        **found,
    }


def frame(library, cid, key, at):
    """视频在某个时间的画面，JPEG。"""
    _, _, config, _, video = _located(library, cid, key)
    _, duration = _probed(video, config)
    if not 0 <= at <= duration:
        raise HTTPException(422, "时间超出视频时长")
    try:
        result = subprocess.run(
            [
                media_executable("ffmpeg", config), "-nostdin", "-v", "error",
                "-protocol_whitelist", "file", "-ss", f"{at:.3f}", "-i", str(video),
                "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=480:-2",
                "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
            ],
            capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(503, "截取画面失败，请重试") from exc
    if not result.stdout:
        raise HTTPException(404, "这个时间没有可以显示的画面")
    return result.stdout


# ---- 确认写入 -------------------------------------------------------------------


def _confirmed_file(library, video, body):
    item = _picked(_files(library.folder, video), body.get("file") or "")
    if token(stamp(item["path"])) != body.get("identity"):
        raise HTTPException(409, "字幕文件已变化，请刷新后重新核对")
    return item, item["path"].read_bytes()


def _unwritable(c, video, item):
    """这份字幕不能平移后写回的原因。"""
    target = video.with_name(_written_name(video, item))
    if not item["managed"]:
        return "这份字幕不是片库写入的，只给出结论，不会改动它"
    if stored(c["decisions"], video):
        return "分段电影的字幕按段配，请在「只补单集/S00」里换一份"
    if target != item["path"] and target.exists():
        return f"写回去会盖掉另一份字幕 {target.name}，请先在这一集里选用要留的那份"
    return ""


def _active(c):
    if c["cancelled"] or c.get("state") != "active":
        raise inactive()


def _save_asset(data_dir, raw, ext):
    folder = Path(data_dir) / "media" / "subtitles"
    folder.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(raw).hexdigest()
    path = folder / (sha + ext)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
            f.write(raw)
        os.replace(f.name, path)
    return path, sha


def apply_offset(library, cid, body):
    """把确认过的偏移写成这一集新选中的字幕，由入库流程替换片库写的那一份。"""
    from .decisions import record_subtitle, record_subtitle_swap
    from .ledger import legacy_version_id

    key, offset = body.get("key"), body.get("offset")
    if (
        isinstance(offset, bool) or not isinstance(offset, (int, float))
        or not 0.01 <= abs(offset) <= LARGEST
    ):
        raise HTTPException(422, f"请填写 0.01 到 {LARGEST:.0f} 秒之间的偏移")
    with library.guard:
        c, row, _, _, video = _located(library, cid, key)
        _active(c)
        item, raw = _confirmed_file(library, video, body)
        if reason := _unwritable(c, video, item):
            raise HTTPException(409, reason)
        try:
            moved = shifted(item["name"], raw, float(offset))
        except MediaError as exc:
            raise HTTPException(422, exc.message) from exc
        path, sha = _save_asset(library.folder, moved, item["path"].suffix.lower())
        label = f"{item['name']}（平移 {offset:+.3f} 秒）"
        chosen = {
            **inspect_text(item["name"], moved),
            "id": token(["timing", cid, key, sha])[:24],
            "label": label,
            "name": label,
            "path": str(path),
            "source": "timing",
            "sha256": sha,
            "format": path.suffix[1:],
            "language": item["language"],
            "purpose": "dialogue",
            "trusted": True,
            "key": key,
            "reviewed_for": key,
        }
        with database(library.folder) as db:
            db.execute(
                "INSERT OR REPLACE INTO subtitles VALUES (?,?,?)",
                (cid, chosen["id"], json.dumps(chosen, ensure_ascii=False)),
            )
        version = row.get("version_id") or legacy_version_id(cid, key)
        record_subtitle(c["decisions"], key, chosen["id"], version_id=version)
        record_subtitle_swap(c["decisions"], key, chosen["id"])
        now = library.utcnow()
        with library.store.tx() as run:
            run(
                "UPDATE collections SET decisions=?,updated=?,next_run=0 WHERE id=?",
                (dump(c["decisions"]), now, cid),
            )
            library.log(
                run, cid, "subtitle_confirm",
                f"{key} 的字幕 {item['name']} 平移 {offset:+.3f} 秒，等待写入", now=now,
            )
        library.changed.set()
    return {"key": key, "file": _written_name(video, item), "offset": offset}


# ---- 独立片尾 -------------------------------------------------------------------


def _picture(media):
    video = next((s for s in media["streams"] if s.get("codec_type") == "video"), {})
    return [video.get(k) for k in ("codec_name", "width", "height", "r_frame_rate")]


_SPOKEN = ((r"(?<![a-z])(?:jpn?|japanese|ja)(?![a-z])|日", "ja"), (r"(?<![a-z])(?:eng?|english)(?![a-z])|英", "en"))
_CODES = {"jpn": "ja", "eng": "en"}


def _branch_language(path, media):
    for stream in media["streams"]:
        if stream.get("codec_type") == "audio":
            tag = str((stream.get("tags") or {}).get("language") or "")
            if tag and tag != "und":
                return _CODES.get(tag, tag)
            break
    return next((lang for pattern, lang in _SPOKEN if re.search(pattern, path.stem, re.I)), "und")


def _ending_files(video):
    folders = [video.parent]
    try:
        folders += [
            p for p in video.parent.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.casefold() in _BONUS_FOLDERS
        ]
        return sorted(
            p for folder in folders for p in folder.iterdir()
            if p != video and p.suffix.lower() in VIDEO_SUFFIXES and not p.is_symlink()
            and _ENDING.search(p.stem.removeprefix(video.stem))
        )
    except OSError:
        return []


def _endings(data_dir, video, media, duration, cues, config, root):
    """正片之后的对白，分别换算到每一种独立片尾上。两种语言的片尾是二选一，各算各的。"""
    late = [c for c in cues if duration and c.start >= duration - 0.5]
    if not late:
        return []
    found = []
    for path in _ending_files(video):
        try:
            confined(path, [root])
            branch, length = _probed(path, config)
        except (MediaError, OSError):
            continue
        blocked = ""
        if _picture(branch) != _picture(media):
            blocked = "画面规格和正片不同，不能确认是同一套片源"
        elif max(c.end for c in late) > duration + length + 2:
            blocked = "换算后的对白超出这段片尾"
        elif any(spoken_language(p) in {"zh", "zh-Hans", "zh-Hant"} for p in beside(path)):
            blocked = "这段片尾已经有中文字幕"
        found.append(
            {
                "path": str(path),
                "name": path.name,
                "language": _branch_language(path, branch),
                "duration": length,
                "total": duration + length,
                "blocked": blocked,
                "cues": [
                    {
                        "text": _plain(c.text),
                        "start": round(max(0.0, c.start - duration), 3),
                        "end": round(c.end - duration, 3),
                    }
                    for c in late
                ],
            }
        )
    return found


def apply_ending(library, cid, body):
    """只给用户选定的那一段片尾新建字幕。原来的字幕、正片和另一种片尾都不动。"""
    from .subtitle_only import _suffix, _write_sidecar, request_scan

    key = body.get("key")
    with library.guard:
        c, _, config, root, video = _located(library, cid, key)
        _active(c)
        item, raw = _confirmed_file(library, video, body)
        media, duration = _probed(video, config)
        ext = item["path"].suffix.lower()
        cues = parse_cues(ext, _decoded(item["name"], raw)[0])
        branch = next(
            (
                b for b in _endings(library.folder, video, media, duration, cues, config, root)
                if b["path"] == body.get("ending")
            ),
            None,
        )
        if branch is None:
            raise HTTPException(409, "片尾文件已变化，请刷新后重新核对")
        if branch["blocked"]:
            raise HTTPException(422, branch["blocked"])
        try:
            part = shifted(item["name"], raw, -duration, after=duration - 0.5)
        except MediaError as exc:
            raise HTTPException(422, exc.message) from exc
        ending = Path(branch["path"])
        spoken = item["language"] if str(item["language"]).startswith("zh") else "zh"
        dest = ending.with_name(ending.stem + _suffix(item["name"], spoken))
        _write_sidecar(library.folder, root, dest, part)
        now = library.utcnow()
        with library.store.tx() as run:
            library.log(
                run, cid, "subtitle_only",
                f"已为片尾 {ending.name} 写入 {len(branch['cues'])} 句字幕（未改动正片字幕）", now=now,
            )
    request_scan(library, root, video)
    return {"key": key, "ending": str(ending), "file": dest.name, "cues": len(branch["cues"])}
