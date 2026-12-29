"""Validate subtitles and safely import selected archive members into a private asset pool."""

import bz2
import hashlib
import io
import json
import logging
import lzma
import os
import re
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import zipfile
import zlib
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from ..bd_structure import mask_titles, titles_of
from ..db import operations_path, transaction
from ..logging_setup import log_swallowed
from .core import (
    PASSWORD_CODES,
    WRONG_OR_DAMAGED,
    MediaError,
    _probe_store,
    infer_keys,
    media_executable,
    password_needed,
    password_wrong,
    stamp,
    token,
)
from .release_assets import SIDECARS
from .season_subtitles import match_season

log = logging.getLogger(__name__)

TEXT = {".ass", ".ssa", ".srt"}
LIMIT_FILE = 16 * 1024 * 1024
LIMIT_ARCHIVE = 512 * 1024 * 1024
# How many of the last cues are kept to tell closing notes from dialogue (see `coverage`).
TAIL = 4
CLOSING = 40
# What publishers and subtitle groups put after the episode: adverts, credits, previews.
_AFTERWORD = re.compile(
    r"[发發]售|[蓝藍]光|blu-?ray|(?<![a-z])(?:bd|dvd|staff|www)(?![a-z])|初回|特典|售[价價]|定[价價]"
    r"|出版|[单單]行本|漫[画畫]|原作|小[说說]|官[网網方]|[预預]告|敬[请請]|好[评評]|字幕[组組社]|翻[译譯]"
    r"|校[对對]|[时時][间間]?[轴軸]|招募|[制製]作|文[库庫]|[书書]籍|下回|下一?[集话話]|次回",
    re.I,
)
# How much of an episode is read to tell what an unlabelled embedded track contains.
SAMPLE_SECONDS = 90
SAMPLE_TIMEOUT = 60

_OPERATIONS_BASE_SCHEMA = """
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
  CREATE TABLE IF NOT EXISTS library_roots (root TEXT PRIMARY KEY, ident TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS fonts (sha256 TEXT PRIMARY KEY, path TEXT NOT NULL, name TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS probe_cache (
      cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated REAL NOT NULL
  );
  CREATE INDEX IF NOT EXISTS ix_probe_cache_updated ON probe_cache(updated);
"""


def _migrate_operations_v4(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS episode_versions (
            id TEXT PRIMARY KEY,
            collection TEXT NOT NULL,
            target TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'unknown',
            revision INTEGER NOT NULL DEFAULT 1,
            release_group TEXT NOT NULL DEFAULT '',
            transfer_id TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            source_stamp TEXT NOT NULL DEFAULT '',
            dest TEXT NOT NULL DEFAULT '',
            sidecars TEXT NOT NULL DEFAULT '[]',
            subtitle_snapshot TEXT NOT NULL DEFAULT '{}',
            state TEXT NOT NULL DEFAULT 'installed',
            pinned_tier TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL DEFAULT 0,
            updated REAL NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_ep_ver_collection ON episode_versions(collection, target)"
    )
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS ux_ep_ver_installed
           ON episode_versions(collection, target) WHERE state = 'installed'"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS swaps (
            id TEXT PRIMARY KEY,
            collection TEXT NOT NULL,
            target TEXT NOT NULL,
            from_version TEXT,
            to_version TEXT NOT NULL,
            phase TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT '{}',
            quarantine_dir TEXT NOT NULL DEFAULT '',
            purge_after REAL NOT NULL DEFAULT 0,
            created REAL NOT NULL DEFAULT 0,
            updated REAL NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_swaps_active ON swaps(phase, purge_after)"
    )
    conn.execute(
        """INSERT OR IGNORE INTO episode_versions(
               id, collection, target, tier, revision, source, dest, state
           )
           SELECT 'legacy:' || collection || ':' || target,
                  collection, target, 'unknown', 1, source, dest, 'installed'
           FROM published"""
    )


def _migrate_operations_v5(conn):
    # Episodes and extras that a BD release replaced in another (or older) version.
    # `item` is the episode key, or "extra:" + the extra's download source path.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS replaced (
            collection TEXT NOT NULL,
            item TEXT NOT NULL,
            by_collection TEXT NOT NULL DEFAULT '',
            by_version TEXT NOT NULL DEFAULT '',
            transfer TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT '',
            dest TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(collection, item)
        )"""
    )
    # One BD replacement in progress: old files (moved aside or still in place), the
    # new file it waits for, and the phase, so an interruption is finished or undone.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS replace_jobs (
            id TEXT PRIMARY KEY,
            collection TEXT NOT NULL,
            target TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT '{}',
            phase TEXT NOT NULL,
            created REAL NOT NULL DEFAULT 0,
            updated REAL NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_replace_jobs ON replace_jobs(collection, phase)"
    )


def _migrate_operations_v6(conn):
    # Files being prepared in the staging folder (see backend/media/staging.py). `request`
    # identifies the inputs and the destination, so orders that need the same file share it.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS staging_jobs (
            id TEXT PRIMARY KEY,
            request TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            root TEXT NOT NULL,
            dest TEXT NOT NULL,
            inputs TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'queued',
            file TEXT NOT NULL DEFAULT '',
            identity TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '{}',
            code TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            due REAL NOT NULL DEFAULT 0
        )"""
    )
    # Which orders wait for a job. `done` rows only count finished items for the progress
    # shown, until the order has nothing left to wait for.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS staging_wants (
            collection TEXT NOT NULL,
            item TEXT NOT NULL,
            job TEXT NOT NULL,
            done INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(collection, item, job)
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_staging_wants ON staging_wants(job)")
    # Orders to wake. Kept until the wake-up is stored in the library database, because an
    # order being processed right now would overwrite it.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS staging_notices (
            collection TEXT PRIMARY KEY,
            id TEXT NOT NULL
        )"""
    )
    # The plan a user confirmed for an order that must not be written without a preview.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS approvals (
            collection TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'active'
        )"""
    )
    # Copies whose content was compared with the source, by the identity of both files.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS verified (
            dest TEXT PRIMARY KEY,
            identity TEXT NOT NULL,
            source TEXT NOT NULL,
            source_identity TEXT NOT NULL
        )"""
    )


def _migrate_operations_v7(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS ix_published_dest ON published(dest)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_ep_ver_dest ON episode_versions(dest)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_ep_ver_transfer "
        "ON episode_versions(collection, transfer_id, state)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_writes_source ON writes(source)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_replaced_by ON replaced(by_collection)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_requests_id ON requests(id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_subtitles_path "
        "ON subtitles(json_extract(item,'$.path'))"
    )


def _migrate_operations_v8(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS probe_cache(
               cache_key TEXT PRIMARY KEY,
               payload TEXT NOT NULL,
               updated REAL NOT NULL
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_probe_cache_updated ON probe_cache(updated)"
    )


def database(data_dir):
    """media/operations.sqlite3 上的一次事务（见 backend.db.transaction）。"""
    path = operations_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    return transaction(
        path,
        _OPERATIONS_BASE_SCHEMA,
        {
            4: _migrate_operations_v4,
            5: _migrate_operations_v5,
            6: _migrate_operations_v6,
            7: _migrate_operations_v7,
            8: _migrate_operations_v8,
        },
        base_version=3,
        timeout=30,
    )


def pool(data_dir, collection):
    with database(data_dir) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT item FROM subtitles WHERE collection=? ORDER BY id",
                (str(collection["id"]),),
            )
        ]


def recorded_label(db, path):
    """片库按内容保存的字幕（``<sha256>.ass``）原来叫什么。别的路径或没有记录时为 None。"""
    path = Path(path)
    if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
        return None
    row = db.execute(
        "SELECT json_extract(item,'$.label') FROM subtitles WHERE json_extract(item,'$.path')=? LIMIT 1",
        (str(path),),
    ).fetchone()
    return row[0] if row and row[0] else None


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
    report = collection.get("report") or {}
    if any(
        (candidate.get("ref") or candidate.get("id")) == candidate_id
        for row in report.get("rows", [])
        if row["key"] == key
        for candidate in row.get("candidates", [])
    ):
        return True
    shared = (report.get("subtitle_candidates") or {}).get(candidate_id)
    return bool(shared and fits_episode(shared, key))


def candidate_preview(data_dir, collection, candidate_id, limit=12):
    """展开候选字幕时按需读取预览对白，避免把整份预览正文在每一集里重复传输。"""
    with database(data_dir) as db:
        record = db.execute(
            "SELECT item FROM subtitles WHERE collection=? AND id=?",
            (str(collection["id"]), candidate_id),
        ).fetchone()
    item = json.loads(record[0]) if record else None
    if item is None:
        report = collection.get("report") or {}
        shared = (report.get("subtitle_candidates") or {}).get(candidate_id)
        if isinstance(shared, dict):
            item = shared
        else:
            for row in report.get("rows", []):
                for cand in row.get("candidates", []):
                    if (cand.get("ref") or cand.get("id")) == candidate_id:
                        item = cand
                        break
                if item:
                    break
    if not item:
        return None
    lines = list(item.get("preview") or [])
    path = item.get("path")
    if path and Path(path).is_file():
        try:
            raw = Path(path).read_bytes()
            ext = Path(path).suffix.lower()
            if ext in TEXT:
                text = _decode_subtitle_bytes(item.get("label") or Path(path).name, raw)
                cues = parse_cues(ext, text)
                lines = [c.text[:160] for c in cues[:limit] if c.text]
        except (MediaError, OSError):
            pass
    return {
        "id": candidate_id,
        "label": item.get("label") or "",
        "language": item.get("language") or "und",
        "sha256": item.get("sha256") or "",
        "preview": lines[:limit],
    }


_HANS = (
    r"(?:(?<![a-z])(?:zh[-_. ]?(?:hans|cn)|chs|scjp|jpsc|sc|simplified)(?![a-z])"
    r"|简体|简中|简日|簡體|简体中文|中文[（(]简)"
)
_HANT = (
    r"(?:(?<![a-z])(?:zh[-_. ]?(?:hant|tw|hk)|cht|tcjp|jptc|tc|traditional)(?![a-z])"
    r"|繁体|繁中|繁日|繁體)"
)
# Older packs name the text encoding instead of the script: "01.GB.ass", "01_BIG5.ass", "GB/01.ass".
_ENCODINGS = (("zh-Hans", r"gb(?:k|2312|18030)?"), ("zh-Hant", r"big-?5"))
_KIND_TAG = re.compile(r"(?:forced|default|sdh|cc|full|v\d)$")


def _tagged_script(leaf):
    """The Chinese script a subtitle's name ends with; "" when it does not say, and "zh"
    when it names both. The end of the name is about this file, the rest about the release."""
    stem = re.sub(r"\.(?:ass|ssa|srt|vtt|smi|sup|sub|idx)$", "", leaf)
    if stem == leaf:
        return next((v for v, name in _ENCODINGS if re.fullmatch(name, leaf)), "")
    parts = [p for p in re.split(r"[.\s\[\]()（）【】]+", stem) if p]
    while len(parts) > 1 and _KIND_TAG.fullmatch(parts[-1]):
        parts.pop()
    tag = parts[-1] if parts else ""
    if re.search(r"en[-_]gb$", tag):
        return ""
    found = {
        value
        for (value, encoding), script in zip(_ENCODINGS, (_HANS, _HANT))
        if re.search(script, tag)
        or re.search(rf"(?:^|[^a-z0-9]){encoding}(?![a-z0-9])", tag)
    }
    return "zh" if len(found) == 2 else next(iter(found), "")


def _match_language(text):
    for pattern, value in [
        (_HANS, "zh-Hans"),
        (_HANT, "zh-Hant"),
        (
            r"(?<![a-z])(?:zh|zho|chi|chinese|cmn|yue|mandarin|cantonese)(?![a-z])"
            r"|中文|汉语|漢語|普通话|普通話|(?<!中)国语|(?<!中)國語|粤语|粵語",
            "zh",
        ),
        (r"(?<![a-z])(?:eng|en|english)(?![a-z])|英文|英语", "en"),
        # A bare "jp" counts only as a language suffix ("01.jp.ass") or a folder ("JP/").
        (
            (
                r"(?<![a-z])(?:jpn|ja|japanese)(?![a-z])"
                r"|(?<![a-z])jp(?=\.[a-z0-9]+$|/)|日文|日语|日本語|日語"
            ),
            "ja",
        ),
        (r"(?<![a-z])ze(?![a-z])", "zh"),
    ]:
        if re.search(pattern, text):
            return value
    return "und"


def language(label):
    raw = str(label)
    leaf = PurePosixPath(raw.replace("\\", "/")).name
    if tagged := _tagged_script(leaf.casefold()):
        return tagged
    if leaf and leaf != raw:
        detected = _match_language(leaf.casefold())
        if detected != "und":
            return detected
    detected = _match_language(raw.casefold())
    if detected != "und":
        return detected
    folders = re.split(r"[\\/]", raw.casefold())[:-1]
    return next((v for f in reversed(folders) if (v := _tagged_script(f.strip("[]()（）【】 ")))), "und")


_DUBS = (
    ("普通话", r"普通话|普通話|(?<!中)国语|(?<!中)國語|国配|國配|(?<![a-z])(?:mandarin|cmn)(?![a-z])"),
    ("粤语", r"粤语|粵語|粤配|粵配|广东话|廣東話|(?<![a-z])(?:cantonese|yue)(?![a-z])"),
    ("台湾配音", r"台配|台湾配音|台灣配音|臺灣配音"),
)
_REGIONS = (
    ("香港 TVB", r"(?<![a-z])tvb(?![a-z])|翡翠台"),
    ("香港洲立", r"洲立"),
    ("香港", r"香港|港版|港译|港譯|(?<![a-z])(?:zh[-_](?:hant[-_])?hk|hong kong)(?![a-z])"),
    ("台湾", r"台湾|台灣|臺灣|台版|台译|台譯|(?<![a-z])(?:zh[-_](?:hant[-_])?tw|taiwan)(?![a-z])"),
    ("大陆", r"大陆|大陸|内地|內地|(?<![a-z])zh[-_](?:hans[-_])?cn(?![a-z])"),
)


def edition(label, names=()):
    """Which dub a Chinese subtitle was made for and which region translated it, as far as
    its label says: ``{"dub", "region"}`` without the parts it does not name. Two subtitles
    in one script are only the same thing when these agree."""
    text = mask_titles(unicodedata.normalize("NFKC", str(label)), names).casefold()
    found = {}
    for field, options in (("dub", _DUBS), ("region", _REGIONS)):
        named = [name for name, pattern in options if re.search(pattern, text)]
        # "香港 TVB" says more than "香港"; two dubs in one label say nothing.
        if field == "region" and named or len(named) == 1:
            found[field] = named[0]
    return found


def purpose(label, names=()):
    """`names` are the work's own titles: words inside them are not subtitle labels."""
    label = mask_titles(unicodedata.normalize("NFKC", str(label)), names)
    if re.search(
        r"(?<![a-z])(?:forced|signs?|songs?|karaoke)(?![a-z])"
        r"|招牌|标牌|强制|強制|歌词|歌詞|仅特效",
        label,
        re.I,
    ):
        return "partial"
    if re.search(
        r"dialog(?:ue)?|complete|\bfull\b|完整|对白|對白|正片字幕", label, re.I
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


@lru_cache(maxsize=8192)
def _script_of(char):
    """1 for a character only simplified Chinese uses, -1 for a traditional one, else 0."""
    if _converter("s2t").convert(char) != char:
        return 1
    return -1 if _converter("t2s").convert(char) != char else 0


@lru_cache(maxsize=2)
def _converter(direction):
    from opencc import OpenCC

    return OpenCC(direction)


# Words modern Japanese does not write, among the characters both languages have a code for.
_CHINESE_WORDS = frozenset("你您她們这這麼很吧呢啊呀嗎吗沒哪啦")


@lru_cache(maxsize=8192)
def _only_chinese(char):
    """Whether a character shows that a line without kana is Chinese and not Japanese."""
    if char in _CHINESE_WORDS:
        return True
    try:
        char.encode("cp932")
    except UnicodeEncodeError:
        return True
    return False


def text_language(lines):
    """Chinese and its script read from the dialogue itself, for a subtitle whose name does
    not say; "und" without enough evidence. Japanese lines of a bilingual one don't count,
    and neither does Japanese that happens to be written without kana."""
    chinese = japanese = script = marked = certain = 0
    for line in lines:
        for part in re.split(r"\\[Nn]|\n", re.sub(r"\{[^}]*\}", "", line)):
            if re.search(r"[\u3040-\u30ff]", part):
                # Karaoke puts every syllable of a song on a line of its own.
                japanese += len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", part)) >= 3
            elif len(han := re.findall(r"[\u3400-\u9fff]", part)) >= 2:
                chinese += 1
                certain += any(map(_only_chinese, han))
                signs = [_script_of(c) for c in han]
                script += sum(signs)
                marked += sum(map(abs, signs))
    if chinese < 20 or chinese < 0.3 * (chinese + japanese) or certain < 0.1 * chinese:
        return "und"
    if marked >= 10 and abs(script) >= 0.6 * marked:
        return "zh-Hans" if script > 0 else "zh-Hant"
    return "zh"


ASS_FIELDS = (
    "layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text",
)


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


def _subtitle_encodings(name, content):
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        yield "utf-16"
    if b"\x00" in content and len(content) % 2 == 0:
        if content[1::2].count(0) >= content[0::2].count(0):
            yield from ("utf-16-le", "utf-16-be")
        else:
            yield from ("utf-16-be", "utf-16-le")
    yield "utf-8-sig"
    if language(name) == "zh-Hant" or "big5" in str(name).casefold():
        yield from ("big5", "gb18030")
    else:
        yield from ("gb18030", "big5")


def _decoded(name, content):
    for enc in _subtitle_encodings(name, content):
        try:
            text = content.decode(enc)
            if "\x00" not in text:
                return text, enc
        except UnicodeError:
            pass
    raise MediaError("SUBTITLE_INVALID", "无法解码字幕文本")


def _decode_subtitle_bytes(name, content):
    return _decoded(name, content)[0]


_ASS_HEAD = "[Script Info]"
BROKEN_HEAD = "文件头损坏，播放器打不开这份 ASS 字幕"


def broken_head(ext, text):
    """ASS 的文件头播放器认不出。ffmpeg 和 Plex 只容许一个 BOM（解码时已去掉）和几个空行，
    后面必须就是 ``[Script Info]``。"""
    return ext in {".ass", ".ssa"} and not text.lstrip("\r\n").startswith(_ASS_HEAD)


def _mended_head(text):
    """只把文件头改成能认的样子，其余一字不动。挤进首行的署名留成注释。"""
    text = text.lstrip("\ufeff\r\n\t ")
    newline = "\r\n" if "\r\n" in text else "\n"
    first, _, rest = text.partition("\n")
    if found := re.match(r"(.*?)\[?[ \t]*Script Info[ \t]*\](.*)", first.rstrip("\r"), re.I):
        # 只有一两个乱码字符的前缀不是署名。
        extra = " ".join(p for x in found.groups() if len(p := x.strip("\ufeff\ufffd[; \t")) > 1)
        note = f"; {extra}{newline}" if extra else ""
        return f"{_ASS_HEAD}{newline}{note}{rest}"
    return f"{_ASS_HEAD}{newline}{text}"


def as_playable(name, content):
    """``(写入用的字节, 改了什么)``，只处理播放器打不开的两种情况：Plex 认不出部分 UTF-16
    字幕，按原文转成带 BOM 的 UTF-8（``converted_from``）；ASS 文件头损坏时只修文件头
    （``repaired_head``）。对白和时间轴有一处对不上就保持原样。其他编码要靠猜，不转。"""
    ext = Path(name).suffix.lower()
    if ext not in TEXT:
        return content, {}
    changes = {}
    try:
        text, enc = _decoded(name, content)
        fixed = text
        if broken_head(ext, text):
            fixed = _mended_head(text)
            changes["repaired_head"] = True
        if enc.startswith("utf-16"):
            changes["converted_from"] = "UTF-16"
            enc = "utf-8-sig"
        elif enc == "utf-8-sig" and not content.startswith(b"\xef\xbb\xbf"):
            enc = "utf-8"
        if not changes:
            return content, {}
        written = fixed.encode(enc)
        if parse_cues(ext, _decode_subtitle_bytes(name, written)) != parse_cues(ext, text):
            return content, {}
    except (MediaError, UnicodeError, ValueError):
        return content, {}
    return written, changes


class Cue(NamedTuple):
    start: float
    end: float
    text: str
    style: str = ""


def _ass_fields(line, fields):
    return dict(zip(fields, line.split(":", 1)[1].split(",", len(fields) - 1)))


def parse_cues(ext, text):
    """Every timed, non-empty line of a decoded subtitle that is shown at all, in file order."""
    return [c for c in _events(ext, text) if c.end > c.start]


def _unshown(events):
    """中文对白里结束不晚于开始的几条，播放时不会出现。0 秒处的多是字幕组的备注，不算。"""
    starts = sorted(
        c.start for c in events
        if c.end <= c.start and c.start > 0
        and re.search(r"[\u3400-\u9fff]", re.sub(r"\{[^}]*\}", "", c.text))
    )
    return {"count": len(starts), "at": starts[:5]} if starts else None


def _events(ext, text):
    cues = []
    if ext == ".srt":
        for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
            m = re.search(
                r"(\d+:\d\d:\d\d[.,]\d+)\s*-->\s*(\d+:\d\d:\d\d[.,]\d+)[^\n]*\n(.+)",
                block,
                re.S,
            )
            if m:
                cues.append(Cue(_seconds(m[1]), _seconds(m[2]), m[3]))
    elif ext in {".ass", ".ssa"}:
        in_events, fields = False, ASS_FIELDS
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                in_events = line.casefold() == "[events]"
            if not in_events:
                continue
            if line.lower().startswith("format:"):
                fields = [x.strip().casefold() for x in line.split(":", 1)[1].split(",")]
            if line.lower().startswith("dialogue:"):
                value = _ass_fields(line, fields)
                try:
                    start, end = _seconds(value["start"]), _seconds(value["end"])
                except (ValueError, KeyError):
                    continue
                if value.get("text", "").strip():
                    cues.append(Cue(start, end, value["text"], value.get("style", "")))
    return cues


_ASS_RES_X = re.compile(r"(?im)^\s*PlayResX\s*:\s*(\d{3,4})\s*$")
_ASS_RES_Y = re.compile(r"(?im)^\s*PlayResY\s*:\s*(\d{3,4})\s*$")
_PATH_LAYOUT_RE = re.compile(r"(?<![a-z0-9])(\d{3,4}\s*[x×]\s*\d{3,4})(?![a-z0-9])", re.I)


def extract_layout(name, text=""):
    """提取字幕版式分辨率：优先读取 ASS Script Info 中的 PlayResX×PlayResY，其次路径/文件名。"""
    if text:
        mx = _ASS_RES_X.search(text)
        my = _ASS_RES_Y.search(text)
        if mx and my:
            return f"{int(mx.group(1))}x{int(my.group(1))}"
    if m := _PATH_LAYOUT_RE.search(str(name or "")):
        return re.sub(r"\s*[x×]\s*", "x", m.group(1).lower())
    return ""


def inspect_text(name, content, names=()):
    if not content or len(content) > LIMIT_FILE:
        raise MediaError("SUBTITLE_INVALID", "字幕为空或超过单文件大小限制")
    text, encoding = _decoded(name, content)
    dialogue = False
    ext = Path(name).suffix.lower()
    layout = extract_layout(name, text if ext in {".ass", ".ssa"} else "")
    # A valid SRT timecode provides no distinction between dialogue, lyrics
    # and signs. A release label, provider declaration or user can confirm it.
    events = _events(ext, text)
    cues = [c for c in events if c.end > c.start]
    unshown = _unshown(events)
    for cue in cues:
        if cue.style and purpose(cue.style) != "partial" and re.search(
            r"default|dialog|正文|字幕|对白|對白|日字|中字|chs|cht|main"
            r"|zheng_?wen|zimu|duibai", cue.style, re.I
        ):
            dialogue = True
    ends, lines = [c.end for c in cues], [c.text for c in cues]
    samples = [line[:100] for line in lines]
    if not ends:
        raise MediaError("SUBTITLE_INVALID", "字幕中未找到有效且非空的时间轴")
    kind = purpose(name, names)
    if kind == "unknown" and dialogue:
        kind = "dialogue"
    named = language(name)
    read = text_language(lines)
    # The name decides which script it is; a text that clearly reads as the other one is
    # pointed out, not relabelled.
    disputed = read if {named, read} == {"zh-Hans", "zh-Hant"} else None
    # "softSub(eng)" copied from the video's name describes the video's own track. English text
    # never reads as Chinese, so the dialogue is right.
    if named not in ("und", "zh", "en"):
        read = "und"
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
        "tail": sorted(ends)[-TAIL:],
        "closing": [
            [c.start, c.end, bool(_AFTERWORD.search(c.text))]
            for c in sorted(cues, key=lambda c: c.end)[-CLOSING:]
        ],
        "cues": len(ends),
        "preview": samples[:3],
        "language": named if read == "und" else read,
        **({"unshown": unshown} if unshown else {}),
        **({"encoding": "UTF-16"} if encoding.startswith("utf-16") else {}),
        **({"broken_head": True} if broken_head(ext, text) else {}),
        **({"layout": layout} if layout else {}),
        **({"language_source": "content"} if read != "und" else {}),
        **({"language_conflict": disputed} if disputed else {}),
    }


def clock(seconds):
    minutes, secs = divmod(max(0, int(round(float(seconds)))), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def unshown_text(info):
    """播放时不会出现的那几条对白，说明条数和时间；没有时为空。"""
    found = info.get("unshown")
    if not found:
        return ""
    at = "、".join(map(clock, found["at"])) + ("等处" if found["count"] > len(found["at"]) else "")
    return f"有 {found['count']} 条中文字幕的显示时长为 0，播放时可能看不到（{at}）"


def cautions(info):
    """不影响选用、但值得看一眼的地方。"""
    return [
        text for text in (
            unshown_text(info),
            "这份字幕是 UTF-16 编码，Plex 可能认不出；用「只补字幕」重新写入会按原文转成 UTF-8"
            if info.get("encoding") == "UTF-16" else "",
            f"原文件是 {info['converted_from']} 编码，已按原文转成 UTF-8，对白和时间不变"
            if info.get("converted_from") else "",
            "原文件的文件头损坏、播放器打不开，已只修文件头，对白和时间不变"
            if info.get("repaired_head") else "",
        ) if text
    ]


@lru_cache(maxsize=2048)
def _closing_of(path):
    """Assets imported before `closing` was recorded are named by their content, so reading
    one again gives what the import would record today."""
    try:
        return inspect_text(path, Path(path).read_bytes())["closing"]
    except (MediaError, OSError):
        return None


def coverage(item, duration):
    """How a subtitle that runs past the end of its video divides into dialogue inside the
    video and lines after it; None when it fits.

    ``state`` is "tail" when only closing notes are late: a few of them, or a longer run
    that reads like an advert or credits after the dialogue has covered the whole video.
    "review" is the same share of late lines without that evidence, which a person has to
    look at. "body" means that the dialogue itself does not fit.
    """
    limit = duration + max(2, duration * 0.005)
    if not duration or item.get("end", 0) <= limit:
        return None
    cues, closing = item.get("cues", 0), item.get("closing")
    if closing is None and item.get("path") and item.get("sha256"):
        closing = _closing_of(item["path"])
    if closing is None:
        tail = item.get("tail") or ()
        late = sum(t > limit for t in tail)
        fits = late < len(tail) and cues >= 10 * late
        inside = max((t for t in tail if t <= limit), default=None)
        return {"state": "tail" if fits else "body", "late": late, "inside": inside, "from": None,
                "to": item["end"], "afterword": False}
    after = [c for c in closing if c[1] > limit]
    inside = [c for c in closing if c[1] <= limit]
    found = {
        "state": "body",
        "late": len(after),
        "inside": max((c[1] for c in inside), default=None),
        "from": min(c[0] for c in after),
        "to": item["end"],
        "afterword": 4 * sum(c[2] for c in after) >= len(after),
    }
    if inside and cues >= 10 * len(after):
        # A line still being spoken when the video ends is dialogue, not something after it.
        apart = found["inside"] >= 0.85 * duration and found["from"] >= duration - 2
        found["state"] = (
            "tail" if len(after) < TAIL or apart and found["afterword"] else "review"
        )
    return found


def overrun(item, duration):
    """Whether a subtitle runs past the end of its video (see `coverage`)."""
    found = coverage(item, duration)
    return found and found["state"]


def coverage_text(found, duration):
    """The late lines of a subtitle in words, with where to look."""
    if found["from"] is None:
        return f"末句 {clock(found['to'])}，视频 {clock(duration)}"
    count = f"{found['late']} 条" if found["late"] < CLOSING else f"至少 {found['late']} 条"
    inside = "片内没有对白" if found["inside"] is None else f"片内对白到 {clock(found['inside'])}"
    return (
        f"{inside}，片长 {clock(duration)}，"
        f"另有 {count}在片外（{clock(found['from'])}–{clock(found['to'])}）"
    )


def sample_tracks(path, indexes, duration, config):
    """Some dialogue from embedded text tracks, as {stream index: [line]}. Reads one or two
    short windows instead of the whole file; empty where a track cannot be read."""
    st = Path(path).stat()
    sig = (st.st_dev, st.st_ino or str(Path(path).resolve()), st.st_size, st.st_mtime_ns)
    duration = float(duration or 0)
    idx_tuple = tuple(indexes)
    exe = media_executable("ffmpeg", config)
    data_dir = getattr(_probe_store, "data_dir", None)
    db_key = None
    if data_dir is not None:
        # v1 可能留下 ffmpeg 失败时写入的空结果。
        db_key = token(["sample-tracks-v2", sig, idx_tuple, duration, exe])
        try:
            with database(data_dir) as db:
                row = db.execute(
                    "SELECT payload FROM probe_cache WHERE cache_key=?", (db_key,)
                ).fetchone()
            if row:
                parsed = json.loads(row["payload"])
                if isinstance(parsed, dict):
                    return {int(k): v for k, v in parsed.items()}
        except Exception:
            log_swallowed(log, "读取字幕抽样缓存失败", logging.DEBUG)
    try:
        result = dict(_sampled_tracks(str(path), sig, idx_tuple, duration, exe))
    except (OSError, subprocess.SubprocessError):
        # 在 LRU 外处理错误，临时失败不能写入内存或持久化缓存。
        return {}
    if data_dir is not None and db_key is not None:
        try:
            with database(data_dir) as db:
                db.execute(
                    "INSERT OR REPLACE INTO probe_cache(cache_key, payload, updated) VALUES(?,?,?)",
                    (db_key, json.dumps(result, ensure_ascii=False, separators=(",", ":")), time.time()),
                )
        except Exception:
            log_swallowed(log, "写入字幕抽样缓存失败", logging.DEBUG)
    return result


def extract_track(path, index, form, config):
    """One whole embedded text track as ``(suffix, bytes)``. ASS keeps its styles."""
    ext = ".ass" if form in {"ass", "ssa"} else ".srt"
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder, "track" + ext)
        try:
            run = subprocess.run(
                [
                    media_executable("ffmpeg", config), "-nostdin", "-v", "error",
                    "-protocol_whitelist", "file", "-i", str(Path(path).resolve()),
                    "-map", f"0:{index}", "-c:s", ext[1:], "-f", ext[1:], str(out),
                ],
                capture_output=True, timeout=600, check=False,
            )
            raw = out.read_bytes() if run.returncode == 0 and out.is_file() else b""
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaError("SUBTITLE_EXTRACT", "读不出这条内封字幕") from exc
    if not raw:
        raise MediaError("SUBTITLE_EXTRACT", "读不出这条内封字幕")
    return ext, raw


def _parse_srt_lines(text):
    blocks = re.findall(r"-->[^\n]*\n(.+?)(?=\n\s*\n|\Z)", text.replace("\r", ""), re.S)
    lines = [re.sub(r"<[^>]+>|\{[^}]*\}", "", b).strip() for b in blocks]
    return list(dict.fromkeys(filter(None, lines)))


def _stream_single_track(exe, resolved, start, track_index, limit=20):
    """Stream one track via pipe:1 and terminate ffmpeg as soon as `limit` lines arrive."""
    command = [
        exe, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-ss", f"{start:.0f}", "-t", str(SAMPLE_SECONDS), "-i", resolved,
        "-map", f"0:{track_index}", "-c:s", "srt", "-f", "srt", "pipe:1",
    ]
    lines = []
    seen = set()
    buf = ""
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        # 等一行字幕时可能一直没有输出，超时必须能独立于管道读取生效。
        timeout = threading.Timer(SAMPLE_TIMEOUT, proc.kill)
        timeout.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                chunk = raw.decode("utf-8", "replace").replace("\r", "")
                buf += chunk
                if chunk == "\n":
                    for line in _parse_srt_lines(buf):
                        if line not in seen:
                            seen.add(line)
                            lines.append(line)
                    buf = ""
                    if len(lines) >= limit:
                        return lines
            if code := proc.wait():
                raise subprocess.CalledProcessError(code, command)
            if buf:
                lines.extend(line for line in _parse_srt_lines(buf) if line not in seen)
        finally:
            timeout.cancel()
            timeout.join()
            if proc.poll() is None:
                proc.kill()
    return lines


@lru_cache(maxsize=512)
def _sampled_tracks(path, signature, indexes, duration, exe):
    found = {}
    resolved = str(Path(path).resolve())
    # Past the opening, then past the middle for an episode that starts out quiet.
    starts = (duration * 0.25, duration * 0.6) if duration > 2 * SAMPLE_SECONDS else (0,)
    for start in starts:
        wanted = [i for i in indexes if len(found.get(i, ())) < 20]
        if not wanted:
            break
        if len(wanted) == 1:
            idx = wanted[0]
            got = _stream_single_track(exe, resolved, start, idx, limit=20)
            if got:
                existing = found.setdefault(idx, [])
                for line in got:
                    if line not in existing:
                        existing.append(line)
            continue
        with tempfile.TemporaryDirectory() as folder:
            command = [
                exe, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                "-ss", f"{start:.0f}", "-t", str(SAMPLE_SECONDS), "-i", resolved,
            ]
            for i in wanted:
                command += ["-map", f"0:{i}", "-c:s", "srt", "-f", "srt", str(Path(folder, f"{i}.srt"))]
            subprocess.run(command, capture_output=True, timeout=SAMPLE_TIMEOUT, check=True)
            for i in wanted:
                text = Path(folder, f"{i}.srt").read_text("utf-8", "replace")
                found.setdefault(i, []).extend(_parse_srt_lines(text))
    return tuple(found.items())


def settled_languages(items, decisions):
    """Content of the subtitles whose Chinese the user settled: ``{sha256: language}``. Plain
    "zh" only counts while nothing says which script it is."""
    corrected = (decisions or {}).get("subtitle_languages") or {}
    found = {}
    for item in items:
        spoken = corrected.get(item["id"]) or item["language"]
        settled = item["id"] in corrected or item.get("language_source") == "user"
        if not item.get("sha256") or not (settled or item.get("reviewed_for")):
            continue
        if spoken in ("zh-Hans", "zh-Hant"):
            found[item["sha256"]] = spoken
        elif spoken == "zh":
            found.setdefault(item["sha256"], spoken)
    return found


def opening_lines(path, config, track=None, limit=6):
    """The first lines of a subtitle file, or of an embedded text track, with their times."""
    path = Path(path)
    if track is None:
        if path.suffix.lower() not in TEXT:
            return []
        ext, text = path.suffix.lower(), _decode_subtitle_bytes(path.name, path.read_bytes())
    else:
        # The opening of an episode is enough to tell it from the one of another season.
        run = subprocess.run(
            [
                media_executable("ffmpeg", config), "-nostdin", "-v", "error",
                "-protocol_whitelist", "file", "-t", "300", "-i", str(path.resolve()),
                "-map", f"0:{int(track)}", "-c:s", "srt", "-f", "srt", "pipe:1",
            ],
            capture_output=True, timeout=60, check=False,
        )
        ext, text = ".srt", run.stdout.decode("utf-8", "replace")
    found, seen = [], set()
    for cue in sorted(parse_cues(ext, text)):
        line = re.sub(r"<[^>]+>|\{[^}]*\}", "", cue.text).replace("\\N", " ").strip()
        if line and line not in seen and purpose(cue.style) != "partial":
            seen.add(line)
            found.append({"start": round(cue.start, 2), "text": line[:100]})
        if len(found) == limit:
            break
    return found


def describe_subtitle(path, label):
    """Size, language and first lines of a subtitle file, or why it cannot be read."""
    path = Path(path)
    size = path.stat().st_size
    found = {"label": label, "size": size, "language": language(label), "preview": []}
    if not size:
        return {**found, "problem": "文件是空的"}
    if path.suffix.lower() not in TEXT:
        return found
    if size > LIMIT_FILE:
        return {**found, "problem": "超过单个字幕的大小限制"}
    try:
        text = inspect_text(label, path.read_bytes())
    except MediaError as exc:
        return {**found, "problem": exc.message}
    return {**found, "language": text["language"], "preview": text["preview"]}


def decoded_name(member):
    """Discuz packs often mix UTF-8 with unflagged Chinese Windows file names.

    ZipFile decodes the latter as CP437 by default.
    """
    name = member.filename
    if not member.flag_bits & 0x800:
        try:
            decoded = name.encode("cp437").decode("gb18030")
            if re.search(r"[\u3400-\u9fff]", decoded):
                name = decoded
        except UnicodeError:
            pass
    return name


def _safe_members(
    entries, extensions=TEXT, *, limit_file=None, limit_total=None, nested=False
):
    limit_file = limit_file or LIMIT_FILE
    limit_total = limit_total or LIMIT_ARCHIVE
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
        if size < 0 or total > limit_total:
            raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
        ext = PurePosixPath(normalized).suffix.lower()
        if not nested and ext in {".7z", ".zip", ".rar", ".tar", ".gz"}:
            raise MediaError(
                "ARCHIVE_UNSAFE",
                f"不处理嵌套压缩包：里面还有「{normalized}」。整个包都没有读取，内层压缩包不会自动展开",
            )
        if not directory and ext in extensions:
            if size > limit_file:
                raise MediaError("ARCHIVE_LIMIT", "压缩包内单个文件超过大小限制")
            selected.append(name)
    return selected


def zip_members(archive, extensions, **limits):
    """Validate all paths before reading any member, including names after decoding."""
    members = {}
    raw_seen = set()
    for member in archive.infolist():
        if member.filename in raw_seen:
            raise MediaError("ARCHIVE_UNSAFE", "压缩包中有重复文件名")
        raw_seen.add(member.filename)
        name = decoded_name(member)
        if name in members:
            raise MediaError("ARCHIVE_UNSAFE", "压缩包中有重复文件名")
        members[name] = member
    chosen = _safe_members(
        [
            (name, m.file_size, m.is_dir(), stat.S_ISLNK(m.external_attr >> 16))
            for name, m in members.items()
        ],
        extensions,
        **limits,
    )
    return {name: members[name] for name in chosen}


def seven_zip_members(archive, extensions, **limits):
    return _safe_members(
        [
            (
                m.filename,
                m.uncompressed or 0,
                m.is_directory,
                m.is_symlink or m.is_junction or m.is_socket,
            )
            for m in archive.files
        ],
        extensions,
        **limits,
    )


def check_7z_bounds(archive, limit_total):
    """Bound total 7z solid-block unpack bytes before invoking py7zr.extract()."""
    streams = getattr(getattr(archive, "header", None), "main_streams", None)
    unpackinfo = getattr(streams, "unpackinfo", None)
    folders = getattr(unpackinfo, "folders", None) or []
    total = 0
    for folder in folders:
        getter = getattr(folder, "get_unpack_size", None)
        sizes = [(getter() if callable(getter) else 0) or 0]
        if getattr(folder, "unpacksizes", None):
            sizes.extend(s or 0 for s in folder.unpacksizes)
        block = max(sizes)
        if block < 0:
            raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
        total += block
        if total > limit_total:
            raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
    if not total and getattr(archive, "files", None):
        for member in archive.files:
            size = getattr(member, "uncompressed", 0) or 0
            if size < 0:
                raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
            total += size
            if total > limit_total:
                raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
    return total


def _zip_decrypter(member, pwd, fp):
    """Read a member's encryption header from `fp`; return the decrypter and its overhead.

    Needs a member read by pyzipper, which knows WinZip AES as well as legacy ZipCrypto.
    """
    from pyzipper.zipfile import CRCZipDecrypter
    from pyzipper.zipfile_aes import AESZipDecrypter

    if getattr(member, "wz_aes_version", None) is not None:
        size = AESZipDecrypter.encryption_header_length(member)
        decrypter = AESZipDecrypter(member, pwd, fp.read(size))
        return decrypter, size, AESZipDecrypter.hmac_size
    size = CRCZipDecrypter.encryption_header_length
    return CRCZipDecrypter(member, pwd, fp.read(size)), size, 0


def stream_zip_bounded(
    archive, member, limit, budget=None, chunk_size=65536, password=None
):
    """Yield decompressed chunks of a ZIP member while strictly bounding memory and output size.

    `password=None` means the caller cannot ask for one, so encrypted members are refused.
    A str password is encoded as UTF-8; bytes are used as they are.
    """
    encrypted = bool(member.flag_bits & 0x1)
    if encrypted and password is None:
        raise MediaError("ARCHIVE_UNSAFE", "不支持加密压缩包")
    if encrypted and not password:
        raise password_needed()
    pwd = None
    if encrypted:
        pwd = password if isinstance(password, bytes) else password.encode("utf-8")
    method = member.compress_type
    size = 0

    def _account(chunk):
        nonlocal size
        size += len(chunk)
        if size > limit:
            raise MediaError("ARCHIVE_LIMIT", "压缩包内单个文件超过大小限制")
        if budget is not None:
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")

    if method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        with archive.open(member, pwd=pwd) as stream:
            while chunk := stream.read(chunk_size):
                _account(chunk)
                yield chunk
        return

    if method not in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
        raise MediaError("ARCHIVE_UNSAFE", "压缩包使用了不受支持的压缩算法")

    # zipfile hands BZIP2 and LZMA output over without a size bound, so decompress here.
    fp = archive.fp
    fp.seek(member.header_offset)
    header = fp.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise zipfile.BadZipFile("Invalid local file header")
    fname_len, extra_len = struct.unpack("<HH", header[26:30])
    fp.seek(member.header_offset + 30 + fname_len + extra_len)
    comp_remaining = member.compress_size
    decrypter, trailer = None, 0
    if encrypted:
        decrypter, overhead, trailer = _zip_decrypter(member, pwd, fp)
        comp_remaining -= overhead + trailer
        if comp_remaining < 0:
            raise zipfile.BadZipFile("Truncated encrypted member")

    def read(n):
        nonlocal comp_remaining
        data = fp.read(min(n, comp_remaining))
        comp_remaining -= len(data)
        return decrypter.decrypt(data) if decrypter and data else data

    if method == zipfile.ZIP_BZIP2:
        decompressor = bz2.BZ2Decompressor()
    else:
        if comp_remaining < 4:
            raise zipfile.BadZipFile("Truncated LZMA header")
        _, _, prop_size = struct.unpack("<BBH", read(4))
        if prop_size > comp_remaining or prop_size > 64:
            raise zipfile.BadZipFile("Invalid LZMA properties")
        props = read(prop_size)
        decompressor = lzma.LZMADecompressor(
            lzma.FORMAT_RAW,
            filters=[lzma._decode_filter_properties(lzma.FILTER_LZMA1, props)],
        )
    crc = 0
    while not decompressor.eof:
        if decompressor.needs_input:
            if comp_remaining <= 0:
                break
            raw = read(chunk_size)
            if not raw:
                raise zipfile.BadZipFile("Truncated compressed stream")
            out = decompressor.decompress(raw, max_length=chunk_size)
        else:
            out = decompressor.decompress(b"", max_length=chunk_size)
        if out:
            _account(out)
            crc = zlib.crc32(out, crc)
            yield out
    if trailer:
        # The AES authentication code covers every encrypted byte, padding included.
        while comp_remaining > 0:
            if not read(chunk_size):
                raise zipfile.BadZipFile("Truncated compressed stream")
        decrypter.check_hmac(fp.read(trailer))
    # WinZip AES-2 leaves the CRC at zero and relies on the authentication code.
    unchecked = getattr(member, "wz_aes_version", None) == 2 and member.CRC == 0
    if not unchecked and (crc & 0xFFFFFFFF) != member.CRC:
        raise zipfile.BadZipFile(f"Bad CRC-32 for file {member.filename!r}")


def read_zip_bounded(archive, member, limit, budget=None, password=None):
    return b"".join(
        stream_zip_bounded(archive, member, limit, budget=budget, password=password)
    )


def _zip_passwords(password):
    """ZIP does not say how a password is encoded: AES packs use UTF-8, while older
    tools on Chinese Windows encode it in the system code page (GBK)."""
    tried = [password.encode("utf-8")]
    try:
        legacy = password.encode("gb18030")
    except UnicodeEncodeError:
        return tried
    return tried + [legacy] if legacy not in tried else tried


def unpack(name, content, extensions=TEXT, password=None):
    """Read the subtitle members of an archive.

    `password` is what the user typed, or "" before they were asked. None means nobody
    can be asked, as for packs bundled in a release, so encrypted archives are refused.
    `content` is the file's bytes. A RAR that came with a download may instead be the
    Path of its first volume, so that its later volumes are read from beside it.
    """
    ext = Path(name).suffix.lower()
    if ext in extensions:
        return [(Path(name).name, content)]
    if not isinstance(content, Path) and len(content) > LIMIT_ARCHIVE:
        raise MediaError("ARCHIVE_LIMIT", "压缩包超过大小限制")
    try:
        if ext == ".zip":
            import pyzipper

            # pyzipper reads WinZip AES members as well as everything zipfile reads.
            with pyzipper.AESZipFile(io.BytesIO(content)) as z:
                budget = [LIMIT_ARCHIVE]
                result = []
                for n, member in zip_members(z, extensions).items():
                    encrypted = member.flag_bits & 0x1 and password
                    failure = None
                    for pwd in _zip_passwords(password) if encrypted else [password]:
                        try:
                            blob = read_zip_bounded(
                                z, member, LIMIT_FILE, budget=budget, password=pwd
                            )
                            break
                        except MediaError:
                            raise
                        except Exception as exc:
                            if not encrypted:
                                raise
                            failure = exc
                    else:
                        # pyzipper raises RuntimeError when the password check fails.
                        if isinstance(failure, RuntimeError):
                            raise password_wrong() from failure
                        raise password_wrong(WRONG_OR_DAMAGED) from failure
                    result.append((n, blob))
                return result
        if ext == ".7z":
            import py7zr
            from py7zr.exceptions import PasswordRequired

            try:
                z = py7zr.SevenZipFile(
                    io.BytesIO(content), "r", password=password or None
                )
            except PasswordRequired as exc:  # The file names are encrypted.
                raise password_needed() from exc
            except Exception as exc:
                if password:
                    raise password_wrong(WRONG_OR_DAMAGED) from exc
                raise
            with z:
                if z.needs_password() and not password:
                    raise password_needed()
                check_7z_bounds(z, LIMIT_ARCHIVE)
                chosen = seven_zip_members(z, extensions)
                if not chosen:
                    return []
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_root = Path(tmp).resolve()
                    try:
                        z.extract(path=tmp, targets=chosen)
                    except Exception as exc:
                        # 7z stores no password check value: a wrong one breaks the data.
                        if password and z.needs_password():
                            raise password_wrong(WRONG_OR_DAMAGED) from exc
                        raise
                    result, total = [], 0
                    for n in chosen:
                        path = tmp_root / PurePosixPath(n.replace("\\", "/"))
                        if (
                            not path.resolve().is_relative_to(tmp_root)
                            or path.is_symlink()
                            or not path.is_file()
                        ):
                            raise MediaError("ARCHIVE_UNSAFE", "压缩包展开后验证失败")
                        size = path.stat().st_size
                        total += size
                        if size > LIMIT_FILE or total > LIMIT_ARCHIVE:
                            raise MediaError("ARCHIVE_LIMIT", "压缩包展开大小超过限制")
                        result.append((n, path.read_bytes()))
                    return result
        if ext == ".rar":
            from . import rar

            def read(path, volumes):
                chosen = _safe_members(rar.entries(path, password, volumes), extensions)
                if not chosen:
                    return []
                return rar.read(
                    path, chosen, LIMIT_FILE, LIMIT_ARCHIVE, password, volumes
                )

            if isinstance(content, Path):
                return read(content, True)
            # unrar only opens archives by path.
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "pack.rar"
                path.write_bytes(content)
                return read(path, False)
    except MediaError as exc:
        if password is None and exc.code in PASSWORD_CODES:
            raise MediaError("ARCHIVE_UNSAFE", "不支持加密压缩包") from exc
        raise
    except Exception as exc:
        raise MediaError(
            "SUBTITLE_INVALID", "字幕压缩包无效或所需的解包组件不可用"
        ) from exc
    raise MediaError("SUBTITLE_FORMAT", "字幕支持 ASS、SSA、SRT、ZIP、7z 和 RAR")


def bundle_key(path, signature, transfer, later_volumes=()):
    """Receipt of one subtitle archive imported from a download.

    A RAR set also binds the identity of its later volumes, so that a changed volume
    is read again; a single archive keeps the key it always had.
    """
    parts = [str(path), signature, transfer]
    if later_volumes:
        parts.append([[str(v), stamp(v)] for v in later_volumes])
    return "bundle-v2:" + token(parts)


def import_subtitles(
    data_dir,
    collection,
    filename,
    content,
    source="upload",
    metadata=None,
    password=None,
):
    folder = Path(data_dir) / "media" / "subtitles"
    folder.mkdir(parents=True, exist_ok=True)
    items, issues = [], []
    names = titles_of(collection.get("work"))
    try:
        members = unpack(
            filename, content, SIDECARS if source == "bundled" else TEXT, password
        )
        if not members:
            if source == "bundled":
                return {"items": [], "issues": []}
            raise MediaError("SUBTITLE_EMPTY", "压缩包中没有支持的字幕文件")
        companion_names = {name.replace("\\", "/").casefold() for name, _ in members}
        with database(data_dir) as db:
            for name, blob in members:
                ext = Path(name).suffix.lower()
                info = {"language": language(name), "purpose": purpose(name, names)}
                blob, changes = as_playable(name, blob)
                info.update(changes)
                if ext in TEXT:
                    try:
                        info.update(inspect_text(name, blob, names))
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
                            PurePosixPath(name.replace("\\", "/")).with_suffix(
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
                from ..release_groups import credited_groups
                from ..release_titles import release_revision

                rel_norm = name.replace("\\", "/")
                parent = PurePosixPath(rel_norm).parent.as_posix()
                folder_label = "" if parent in ("", ".") else parent
                groups = credited_groups(rel_norm)
                rev = release_revision(PurePosixPath(rel_norm).name, collection.get("work"))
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
                    **({"folder": folder_label} if folder_label else {}),
                    **({"group": groups[0]} if groups else {}),
                    **({"revision": rev} if rev else {}),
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
            # 论坛帖子和喵萌的整季包：按这一季的集号对集，对上的才会被自动选用。
            if source in ("vcb", "nekomoe") and Path(filename).suffix.lower() in {
                ".zip",
                ".7z",
                ".rar",
            }:
                if purpose(filename, names) == "partial":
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
