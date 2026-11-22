"""Validate subtitles and safely import selected archive members into a private asset pool."""

import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .core import MediaError, infer_keys, token
from .release_assets import SIDECARS
from .season_subtitles import match_season
from ..sqlite_schema import ensure_schema

TEXT = {".ass", ".ssa", ".srt"}
LIMIT_FILE = 16 * 1024 * 1024
LIMIT_ARCHIVE = 512 * 1024 * 1024


@contextmanager
def database(data_dir):
    folder = Path(data_dir) / "media"
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "operations.sqlite3", timeout=30)
    db.row_factory = sqlite3.Row
    try:
        ensure_schema(
            db,
            """
          CREATE TABLE IF NOT EXISTS subtitles (collection TEXT, id TEXT, item TEXT, PRIMARY KEY(collection,id));
          CREATE TABLE IF NOT EXISTS requests (collection TEXT, id TEXT, state TEXT, result TEXT, updated REAL,
                                            PRIMARY KEY(collection,id));
          CREATE TABLE IF NOT EXISTS writes (dest TEXT PRIMARY KEY, source TEXT, identity TEXT, phase TEXT);
          CREATE TABLE IF NOT EXISTS published (collection TEXT, target TEXT, source TEXT, dest TEXT,
                                              PRIMARY KEY(collection,target));
          CREATE TABLE IF NOT EXISTS orders (library TEXT, identity TEXT, ordering TEXT, PRIMARY KEY(library,identity));
          CREATE TABLE IF NOT EXISTS episode_mux (
              dest TEXT, output TEXT, source TEXT NOT NULL, video TEXT NOT NULL,
              audio TEXT NOT NULL, summary TEXT NOT NULL, PRIMARY KEY(dest,output));
        """,
            version=2,
        )
        yield db
        db.commit()
    finally:
        db.close()


def pool(data_dir, collection):
    with database(data_dir) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT item FROM subtitles WHERE collection=? ORDER BY id",
                (str(collection["id"]),),
            )
        ]


def fits_episode(candidate, key):
    if candidate.get("reviewed_for"):
        return candidate["reviewed_for"] == key
    named, _ = infer_keys(candidate.get("label", ""))
    return (not candidate.get("key") or candidate["key"] == key) and (
        not named or key in named
    )


def can_assign(data_dir, collection, candidate_id, key):
    with database(data_dir) as db:
        record = db.execute(
            "SELECT item FROM subtitles WHERE collection=? AND id=?",
            (str(collection["id"]), candidate_id),
        ).fetchone()
    if record:
        return fits_episode(json.loads(record[0]), key)
    # Embedded and adjacent tracks exist only in the scan of this particular video.
    return any(
        candidate.get("id") == candidate_id
        for row in collection.get("report", {}).get("rows", [])
        if row["key"] == key
        for candidate in row.get("candidates", [])
    )


def language(label):
    text = str(label).casefold()
    for pattern, value in [
        (
            r"(?:zh[-_. ]?(?:hans|cn)|chs|scjp|jpsc|(?<![a-z])sc(?![a-z])|简体|简中|简日|簡體|简体中文|simplified|中文[（(]简)",
            "zh-Hans",
        ),
        (
            r"(?:zh[-_. ]?(?:hant|tw|hk)|cht|tcjp|jptc|(?<![a-z])tc(?![a-z])|繁体|繁中|繁日|繁體|traditional)",
            "zh-Hant",
        ),
        (r"(?<![a-z])(?:zh|zho|chi|chinese)(?![a-z])|中文|汉语|漢語", "zh"),
        (r"(?<![a-z])(?:eng|en|english)(?![a-z])|英文|英语", "en"),
        (r"(?<![a-z])(?:jpn|ja|japanese)(?![a-z])|日文|日语", "ja"),
    ]:
        if re.search(pattern, text):
            return value
    return "und"


def purpose(label):
    if re.search(
        r"forced|signs?|songs?|karaoke|招牌|标牌|强制|歌词|歌詞|仅特效",
        str(label),
        re.I,
    ):
        return "partial"
    if re.search(
        r"dialog(?:ue)?|complete|\bfull\b|完整|对白|對白|正片字幕", str(label), re.I
    ):
        return "dialogue"
    return "unknown"


def allowed(candidate, policy):
    lang = candidate.get("language")
    if not str(lang).startswith("zh"):
        return False
    if policy.get("strict_simplified") and lang != "zh-Hans":
        return False
    if not policy.get("allow_traditional", True) and lang == "zh-Hant":
        return False
    if policy.get("text_only") and candidate.get("bitmap"):
        return False
    return candidate.get("purpose") == "dialogue" and not candidate.get("invalid")


def _seconds(value):
    parts = re.split(r"[:,.]", value.strip())
    if len(parts) != 4:
        raise ValueError
    return (
        int(parts[0]) * 3600
        + int(parts[1]) * 60
        + int(parts[2])
        + int(parts[3]) / 10 ** len(parts[3])
    )


def inspect_text(name, content):
    if not content or len(content) > LIMIT_FILE:
        raise MediaError("SUBTITLE_INVALID", "字幕为空或超过单文件大小限制")
    for enc in ("utf-8-sig", "utf-16", "gb18030", "big5"):
        try:
            text = content.decode(enc)
            if "\x00" not in text:
                break
        except UnicodeError:
            pass
    else:
        raise MediaError("SUBTITLE_INVALID", "无法解码字幕文本")
    # utf-16 without BOM can decode arbitrary even-length text; prefer other
    # encodings for unmarked strings.
    if enc == "utf-16" and not content.startswith((b"\xff\xfe", b"\xfe\xff")):
        for encoding in ("gb18030", "big5"):
            try:
                text = content.decode(encoding)
                break
            except UnicodeError:
                continue
    ends, dialogue, samples = [], False, []
    ext = Path(name).suffix.lower()
    if ext == ".srt":
        blocks = re.split(r"\n\s*\n", text.replace("\r", "").strip())
        for block in blocks:
            m = re.search(
                r"(\d+:\d\d:\d\d[.,]\d+)\s*-->\s*(\d+:\d\d:\d\d[.,]\d+)[^\n]*\n(.+)",
                block,
                re.S,
            )
            if m and _seconds(m[2]) > _seconds(m[1]):
                ends.append(_seconds(m[2]))
                samples.append(m[3][:100])
        # A valid SRT timecode provides no distinction between dialogue, lyrics
        # and signs. A release label, provider declaration or user can confirm it.
    elif ext in {".ass", ".ssa"}:
        in_events = False
        fields = [
            "layer",
            "start",
            "end",
            "style",
            "name",
            "marginl",
            "marginr",
            "marginv",
            "effect",
            "text",
        ]
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                in_events = line.casefold() == "[events]"
            if not in_events:
                continue
            if line.lower().startswith("format:"):
                fields = [
                    x.strip().casefold() for x in line.split(":", 1)[1].split(",")
                ]
            if line.lower().startswith("dialogue:"):
                value = dict(
                    zip(fields, line.split(":", 1)[1].split(",", len(fields) - 1))
                )
                try:
                    start, end = _seconds(value["start"]), _seconds(value["end"])
                except (ValueError, KeyError):
                    continue
                if end > start and value.get("text", "").strip():
                    ends.append(end)
                    style = value.get("style", "")
                    if purpose(style) != "partial" and re.search(
                        r"default|dialog|正文|字幕|对白|對白|日字|中字|chs|cht|main",
                        style,
                        re.I,
                    ):
                        dialogue = True
                    samples.append(value["text"][:100])
    if not ends:
        raise MediaError("SUBTITLE_INVALID", "字幕中未找到有效且非空的时间轴")
    kind = purpose(name)
    if kind == "unknown" and dialogue:
        kind = "dialogue"
    return {
        "purpose": kind,
        "dialogue_timeline": (
            ext == ".srt"
            and len(
                {line for line in samples if re.search(r"[\u3400-\u9fff]{2}", line)}
            )
            >= 40
            and len({int(t // 120) for t in ends}) >= 5
        ),
        "end": max(ends),
        "preview": samples[:3],
        "language": language(name),
    }


def _safe_members(entries, extensions=TEXT):
    if len(entries) > 2000:
        raise MediaError("ARCHIVE_LIMIT", "压缩包条目数超过限制")
    total, names, selected = 0, set(), []
    for name, size, directory, link in entries:
        normalized = unicodedata.normalize("NFC", name).replace("\\", "/").rstrip("/")
        parts = normalized.split("/")
        if (
            link
            or not normalized
            or any(
                p in (".", "..", "")
                or ":" in p
                or p.rstrip(" .") != p
                or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM\d|LPT\d)(?:\..*)?", p, re.I)
                for p in parts
            )
            or normalized.casefold() in names
        ):
            raise MediaError("ARCHIVE_UNSAFE", "压缩包包含非安全路径、链接或重复条目")
        names.add(normalized.casefold())
        total += size
        if size < 0 or total > LIMIT_ARCHIVE:
            raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
        ext = PurePosixPath(normalized).suffix.lower()
        if ext in {".7z", ".zip", ".rar", ".tar", ".gz"}:
            raise MediaError("ARCHIVE_UNSAFE", "不处理嵌套压缩包")
        if not directory and ext in extensions:
            if size > LIMIT_FILE:
                raise MediaError("ARCHIVE_LIMIT", "单个字幕超过大小限制")
            selected.append(name)
    return selected


def unpack(name, content, extensions=TEXT):
    ext = Path(name).suffix.lower()
    if ext in extensions:
        return [(Path(name).name, content)]
    if len(content) > LIMIT_ARCHIVE:
        raise MediaError("ARCHIVE_LIMIT", "压缩包超过大小限制")
    try:
        if ext == ".zip":
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                # Discuz packs often mix UTF-8 with unflagged Chinese Windows
                # file names. ZipFile decodes the latter as CP437 by default.
                members = {}
                for member in z.infolist():
                    name = member.filename
                    if not member.flag_bits & 0x800:
                        try:
                            decoded = name.encode("cp437").decode("gb18030")
                            if re.search(r"[\u3400-\u9fff]", decoded):
                                name = decoded
                        except UnicodeError:
                            pass
                    if name in members:
                        raise MediaError("ARCHIVE_UNSAFE", "压缩包中有重复文件名")
                    members[name] = member
                chosen = _safe_members(
                    [
                        (
                            name,
                            m.file_size,
                            m.is_dir(),
                            stat.S_ISLNK(m.external_attr >> 16),
                        )
                        for name, m in members.items()
                    ],
                    extensions,
                )
                return [(n, z.read(members[n])) for n in chosen]
        if ext == ".7z":
            import py7zr

            with py7zr.SevenZipFile(io.BytesIO(content), "r") as z:
                chosen = _safe_members(
                    [
                        (
                            m.filename,
                            m.uncompressed or 0,
                            m.is_directory,
                            m.is_symlink or m.is_junction or m.is_socket,
                        )
                        for m in z.files
                    ],
                    extensions,
                )
                if not chosen:
                    return []
                with tempfile.TemporaryDirectory() as tmp:
                    z.extract(path=tmp, targets=chosen)
                    result = []
                    for n in chosen:
                        path = Path(tmp) / n
                        if (
                            not path.resolve().is_relative_to(Path(tmp).resolve())
                            or path.is_symlink()
                            or path.stat().st_size > LIMIT_FILE
                        ):
                            raise MediaError("ARCHIVE_UNSAFE", "压缩包展开后验证失败")
                        result.append((n, path.read_bytes()))
                    return result
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(
            "SUBTITLE_INVALID", "字幕压缩包无效或所需的解包组件不可用"
        ) from exc
    raise MediaError("SUBTITLE_FORMAT", "字幕支持 ASS、SSA、SRT、ZIP 和 7z")


def import_subtitles(
    data_dir, collection, filename, content, source="upload", metadata=None
):
    folder = Path(data_dir) / "media" / "subtitles"
    folder.mkdir(parents=True, exist_ok=True)
    items, issues = [], []
    try:
        members = unpack(filename, content, SIDECARS if source == "bundled" else TEXT)
        if not members:
            if source == "bundled":
                return {"items": [], "issues": []}
            raise MediaError("SUBTITLE_EMPTY", "压缩包中没有支持的字幕文件")
        companion_names = {name.replace("\\", "/").casefold() for name, _ in members}
        with database(data_dir) as db:
            for name, blob in members:
                ext = Path(name).suffix.lower()
                info = {"language": language(name), "purpose": purpose(name)}
                if ext in TEXT:
                    try:
                        info.update(inspect_text(name, blob))
                    except MediaError as exc:
                        issues.append(exc.issue(name=name))
                        if source != "bundled":
                            continue
                        info["invalid"] = exc.message
                elif ext in {".idx", ".sub", ".sup"}:
                    info["bitmap"] = True
                    if (
                        ext in {".idx", ".sub"}
                        and str(
                            PurePosixPath(name).with_suffix(
                                ".sub" if ext == ".idx" else ".idx"
                            )
                        ).casefold()
                        not in companion_names
                    ):
                        info["invalid"] = "缺少配套的 VobSub 文件"
                sha = hashlib.sha256(blob).hexdigest()
                path = folder / (sha + Path(name).suffix.lower())
                if not path.exists():
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                        f.write(blob)
                        temporary = f.name
                    os.replace(temporary, path)
                identity = [name, sha, source, (metadata or {}).get("key")]
                if source == "bundled":
                    identity.extend(
                        [
                            (metadata or {}).get("bundle_transfer"),
                            (metadata or {}).get("bundle_label"),
                        ]
                    )
                identifier = token(identity)[:24]
                item = {
                    **info,
                    **(metadata or {}),
                    "id": identifier,
                    "label": name,
                    "name": name,
                    "path": str(path),
                    "source": source,
                    "sha256": sha,
                    "format": path.suffix[1:],
                }
                if source == "upload" and not item.get("key"):
                    named, _ = infer_keys(name)
                    if len(named) == 1:
                        item["key"] = named[0]
                # Record only an episode-number hint. This common VCB naming form
                # contains no season or ordering information of its own.
                number = re.search(
                    r"\[(\d{1,3})(?:v\d+)?\](?:[. _-][A-Za-z-]+)*\.(?:ass|ssa|srt)$",
                    Path(name).name,
                    re.I,
                )
                if number:
                    item["episode_hint"] = int(number[1])
                items.append(item)
            if source == "vcb" and Path(filename).suffix.lower() in {".zip", ".7z"}:
                if purpose(filename) == "partial":
                    for item in items:
                        item["purpose"] = "partial"
                else:
                    match_season(collection, filename, metadata or {}, items, allowed)
            if not collection.get("subtitle_preview"):
                db.executemany(
                    "INSERT OR REPLACE INTO subtitles VALUES (?,?,?)",
                    [
                        (
                            str(collection["id"]),
                            i["id"],
                            json.dumps(i, ensure_ascii=False),
                        )
                        for i in items
                    ],
                )
    except MediaError as exc:
        issues.append(exc.issue())
    return {"items": items, "issues": issues}
