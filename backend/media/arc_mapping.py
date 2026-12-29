"""Pre-map multi-season story-arc packs by arc name and in-arc episode order.

Multi-season BD releases often organize subdirectories by storyline/arc (for example
``Storyline 01 ...``, ``Storyline 02 ...``) in an order that differs from TMDB/TVDB
season order, while restarting episode numbering inside each arc folder.

This module matches each arc folder to a contiguous slice of target episodes (by arc
name against target episode titles, or by individual episode-title anchoring), maps
videos and companion subtitles with the exact same slice, and pauses ONLY questionable
arcs or entries (missing episodes, duplicate target occupation, or subtitle title
conflicts) while keeping unambiguous arcs ready.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import PurePosixPath

from opencc import OpenCC

from ..bd_structure import (
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    fold_title,
    has_decimal_episode,
    has_recap_marker,
    in_specials_directory,
    mask_titles,
    seasons_in,
    titles_of,
)

_HAN = re.compile(r"[\u3400-\u9fff]")
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")

# Generic wrapper folders skipped when locating the arc directory of a video or subtitle.
_WRAPPER_DIRS = frozenset(
    {
        "video",
        "videos",
        "subs",
        "subtitles",
        "subtitle",
        "sub",
        "chs",
        "cht",
        "sc",
        "tc",
        "zh",
        "zh-hans",
        "zh-hant",
        "ass",
        "srt",
        "ssa",
        "audio",
        "fonts",
        "font",
        "main",
    }
)

_GENERIC_ARC_WORDS = frozenset(
    {
        "storyline",
        "story",
        "arc",
        "season",
        "seasons",
        "special",
        "specials",
        "extra",
        "extras",
        "bonus",
        "bonuses",
        "ova",
        "oad",
        "sp",
        "sps",
        "subs",
        "subtitles",
        "subtitle",
        "sub",
        "bd",
        "bdrip",
        "bdremux",
        "bluray",
        "tv",
        "web",
        "webdl",
        "webrip",
        "movie",
        "video",
        "videos",
        "audio",
        "fonts",
        "scans",
        "vol",
        "volume",
        "disc",
        "disk",
        "box",
        "main",
        "other",
        "chs",
        "cht",
        "sc",
        "tc",
        "jp",
        "jpn",
        "eng",
        "zh",
        "chinese",
        "japanese",
        "english",
        "complete",
        "fin",
        "end",
        "正片",
        "本编",
        "本篇",
        "特典",
        "花絮",
        "字幕",
        "外挂字幕",
        "简体",
        "繁体",
        "双语",
        "全集",
        "合集",
    }
)

_TECH_BRACKET = re.compile(
    r"[\[【(（]\s*(?:"
    r"\d{3,4}[pi]|\d{3,4}x\d{3,4}|bd(?:rip|remux)?|blu[- .]?ray|web[- .]?(?:dl|rip)"
    r"|[xh]\.?26[45]|hevc|avc|av1|flac|aac|ac3|dts|ma10p|hi10p|\d{1,2}[- ]?bit"
    r"|chs|cht|sc|tc|scjp|tcjp|jpsc|jptc|jpn|eng|zh[-_]?(?:hans|hant|cn|tw)"
    r"|简[体中日]?|繁[体中日]?|双语|简繁|中日|外挂|内封|字幕|精校|修正|特效"
    r"|[a-f0-9]{8}|全?\s*\d{1,3}\s*[话話集回]|\d{1,3}\s*[-~～]\s*\d{1,3}(?:\s*[话話集回])?"
    r"|v\d+|fin|end|complete"
    r")(?:[\s._+/&-]+[^\])】）]*)?\s*[\]】)）]",
    re.IGNORECASE,
)

_ARC_PREFIX = re.compile(
    r"^(?:"
    r"(?:story\s*line|storyline|story|arc|chapter|chap|part|pt|vol(?:ume)?|disc|disk|act|book|stage|phase|side|file|case|no\.?|#)"
    r"[ ._-]*(?:\d{1,3}|[一二三四五六七八九十]+|[IVX]+)"
    r"|第\s*(?:\d{1,3}|[一二三四五六七八九十]+)\s*[篇篇章话話集部卷幕回]"
    r"|(?:篇|章|部|故事|外传|外傳)\s*\d{1,3}"
    r"|[\[【(（]?\s*\d{1,3}\s*[\]】)）]?"
    r")(?:\s*[-–—:：._·・]\s*|\s+)",
    re.IGNORECASE,
)

_ARC_SUFFIX = re.compile(
    r"(?:\s*[-–—:：._]\s*(?:story\s*line|storyline|arc|part)\s*\d{1,3}"
    r"|\s*[（(]?\s*(?:全\s*\d{1,3}\s*[话話集回]|\d{1,3}\s*[-~～]\s*\d{1,3}\s*[话話集回]?|ep\s*\d{1,3}\s*[-~～]\s*\d{1,3})\s*[)）]?"
    r")$",
    re.IGNORECASE,
)

# Trailing episode/part ordinal on a target episode title (to extract the arc stem).
_UNICODE_ROMAN = {
    "Ⅰ": 1,
    "Ⅱ": 2,
    "Ⅲ": 3,
    "Ⅳ": 4,
    "Ⅴ": 5,
    "Ⅵ": 6,
    "Ⅶ": 7,
    "Ⅷ": 8,
    "Ⅸ": 9,
    "Ⅹ": 10,
    "Ⅺ": 11,
    "Ⅻ": 12,
}
_ASCII_ROMAN_MAP = {
    "I": 1,
    "II": 2,
    "III": 3,
    "IV": 4,
    "V": 5,
    "VI": 6,
    "VII": 7,
    "VIII": 8,
    "IX": 9,
    "X": 10,
    "XI": 11,
    "XII": 12,
    "XIII": 13,
    "XIV": 14,
    "XV": 15,
    "XVI": 16,
    "XVII": 17,
    "XVIII": 18,
    "XIX": 19,
    "XX": 20,
}

_ROMAN_TOKEN = (
    r"[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ]{1,3}"
    r"|(?<![A-Za-z])(?:XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)(?![A-Za-z])"
)

_TARGET_ORDINAL_TAIL = re.compile(
    r"(?:"
    r"(?:[\s._\-–—:：·・]+|(?<=[\u3400-\u9fff]))"
    r"(?:"
    r"第\s*[0-9一二三四五六七八九十百]+\s*[话話集回章部篇]"
    r"|(?:ep(?:isode)?|part|pt|vol\.?|#)[ ._-]*\d{1,3}"
    r"|" + _ROMAN_TOKEN + r""
    r"|\d{1,3}"
    r"|(?:前|中|后|後|上|下|完结|完結)[篇编編部]?"
    r")"
    r"|\s*[（(]\s*(?:[0-9一二三四五六七八九十]+|"
    + _ROMAN_TOKEN
    + r"|前篇?|中篇?|后篇?|後篇?|上|中|下|完)\s*[)）]"
    r")$",
    re.IGNORECASE,
)

_TITLE_SEP = re.compile(r"\s*(?:[:：]|[-–—]{1,2}\s+|\s+[-–—]{1,2}\s+|[·・])\s*")

_SUB_EXT_AND_LANG = re.compile(
    r"(?:\.(?:zh(?:[-_](?:cn|tw|hk|hans|hant))?|chs|cht|scjp|tcjp|jpsc|jptc|sc|tc|jpn?|eng?|zho|chi|forced|sdh|cc|default|v\d+))*"
    r"\.(?:ass|ssa|srt|vtt|smi|sup|idx|sub|mkv|mp4|m4v|avi|m2ts|ts|webm|mov)$",
    re.IGNORECASE,
)

_SUB_TECH_WORDS = re.compile(
    r"(?<![a-z0-9])(?:bd(?:rip|remux)?|blu[- .]?ray|web[- .]?(?:dl|rip)|\d{3,4}[pi]|\d{3,4}x\d{3,4}"
    r"|[xh]\.?26[45]|hevc|avc|av1|flac|aac|ac3|dts|ma10p|hi10p|\d{1,2}[- ]?bit|10bit"
    r"|chs|cht|sc|tc|scjp|tcjp|jpsc|jptc|jpn|eng|zh[-_]?(?:hans|hant|cn|tw)|sub(?:s|titles?)?"
    r"|v\d+|fin|end|complete|raw|rip|tv|dvd|ova|oad"
    r"|netflix|nf|amzn|dsnp|crunchyroll|cr|bilibili|b[- ]?global|baha|abema|viu"
    r"|ani[- ]?one|catchplay|mewatch)(?![a-z0-9])"
    r"|简[体中日]?|繁[体中日]?|双语|简繁|繁简|中日|外挂|内封|字幕|精校|修正|校对|特效|正片|本篇|完结",
    re.IGNORECASE,
)

_SCOPED_EP = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,3}[ ._-]*e\d{1,4}(?:\s*[-–~～+&]\s*(?:s\d{1,3}[ ._-]*)?e?\d{1,4})?|\d{1,2}x\d{1,4})(?:v\d+)?(?![a-z0-9]|\.\d)",
    re.IGNORECASE,
)

_EP_NUMBER_TOKEN = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,3}[ ._-]*e\d{1,4}(?:\s*[-–~～+&]\s*(?:s\d{1,3}[ ._-]*)?e?\d{1,4})?|\d{1,2}x\d{1,4})(?:v\d+)?(?![a-z0-9]|\.\d)"
    r"|(?<![a-z0-9])(?:ep(?:isode)?|e|#)[ ._-]*(\d{1,3})(?:v\d+)?(?![a-z0-9]|\.\d)"
    r"|第\s*(\d{1,3})\s*[集话話回]"
    r"|[\[【]\s*(\d{1,3})(?:v\d+)?(?:\s*(?:end|fin|完))?\s*[\]】]"
    r"|(?:^|\s[-–—]\s+)(\d{1,3})(?:v\d+)?(?=$|[\s._\[(【]|\.(?!\d))",
    re.IGNORECASE,
)

_TRAILING_NUMBER = re.compile(r"(?:[\s._\-–—]+|(?<=[\u3400-\u9fff]))(\d{1,3})(?:v\d+)?$")
_TRAILING_ROMAN = re.compile(r"(?:[\s._\-–—]+|(?<=[\u3400-\u9fff]))(" + _ROMAN_TOKEN + r")$")


@lru_cache(maxsize=2)
def _converter(direction: str) -> OpenCC:
    return OpenCC(direction)


@lru_cache(maxsize=4096)
def simplify(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).replace("_", " ")
    return _converter("t2s").convert(raw) if _HAN.search(raw) else raw


_GENERIC_TITLE = re.compile(
    r"^(?:s\d{1,3}[ ._-]*e\d{1,4}(?:\s*[-–~～]\s*(?:s\d{1,3}[ ._-]*)?e?\d{1,4})?"
    r"|ep(?:isode)?[ ._-]*\d{1,4}|第\s*[0-9一二三四五六七八九十百]+\s*[集话話回]|\d{1,4})$",
    re.IGNORECASE,
)


def _meaningful(text: str) -> bool:
    raw = simplify(text).strip()
    if not raw or _GENERIC_TITLE.fullmatch(raw):
        return False
    folded = fold_title(raw)
    if not folded or folded.isdecimal() or folded in _GENERIC_ARC_WORDS:
        return False
    if _HAN.search(folded):
        return len(folded) >= 2
    return len(folded) >= 4


def _title_script(text: str) -> str:
    """Writing system of a title: titles in different ones cannot be compared literally."""
    if _KANA.search(text):
        return "kana"
    return "han" if _HAN.search(text) else "other"


def _parse_roman(token_str: str) -> int | None:
    s = token_str.strip()
    if not s:
        return None
    if s in _UNICODE_ROMAN:
        return _UNICODE_ROMAN[s]
    # Compound Unicode Roman numerals like ⅩⅣ -> 14.
    if all(ch in _UNICODE_ROMAN for ch in s):
        vals = [_UNICODE_ROMAN[ch] for ch in s]
        total = 0
        for i, v in enumerate(vals):
            if i + 1 < len(vals) and v < vals[i + 1]:
                total -= v
            else:
                total += v
        return total if total > 0 else None
    return _ASCII_ROMAN_MAP.get(s.upper())


def arc_directory(relative: str) -> tuple[str, str]:
    """Return ``(dir_key, folder_label)`` for the story-arc folder of ``relative``.

    Skips generic media wrapper folders such as ``Subs`` or ``Video``. Returns
    ``("", "")`` when the file is not inside an arc directory (e.g. root-level file,
    season-labelled directory, or specials/extras directory).
    """
    path = PurePosixPath(unicodedata.normalize("NFKC", str(relative)).replace("\\", "/"))
    parts = list(path.parts[:-1])
    while parts and parts[-1].strip("[]()【】 ").casefold() in _WRAPPER_DIRS:
        parts.pop()
    if not parts:
        return "", ""
    folder = parts[-1]
    if seasons_in(folder) or in_specials_directory(str(PurePosixPath(*parts, "x.mkv"))):
        return "", ""
    return "/".join(parts), folder


def extract_arc_names(folder_name: str, work: dict | None = None) -> list[str]:
    """Extract candidate simplified arc names from a subdirectory name."""
    raw = simplify(folder_name)
    if not raw.strip():
        return []
    # Strip explicit work titles first so a release root folder does not look like an arc.
    names = tuple(simplify(n) for n in titles_of(work or {}))
    cleaned = mask_titles(raw, names) if names else raw
    cleaned = _TECH_BRACKET.sub(" ", cleaned)

    raw_pieces: list[str] = []
    # Capture parenthesized / bracketed bilingual alternates before flattening brackets.
    for m in re.finditer(r"[\[【(（]([^\]】)）]+)[\]】)）]", cleaned):
        raw_pieces.append(m.group(1))
    without_brackets = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", cleaned)
    raw_pieces.insert(0, without_brackets)
    raw_pieces.append(re.sub(r"[\[\]()【】（）]", " ", cleaned))

    candidates: list[str] = []
    seen_folded: set[str] = set()
    for piece in raw_pieces:
        for seg in re.split(r"\s*[/／|｜]\s*", piece):
            val = seg.strip(" -–—:：._·・[]()【】（）「」『』《》")
            # Strip leading Storyline/Arc/number prefixes iteratively (e.g. "01. Storyline 01 ...").
            for _ in range(3):
                nxt = _ARC_PREFIX.sub("", val).strip(" -–—:：._·・[]()【】（）「」『』《》")
                if nxt == val:
                    break
                val = nxt
            val = _ARC_SUFFIX.sub("", val).strip(" -–—:：._·・[]()【】（）「」『』《》")
            if not _meaningful(val):
                continue
            folded = fold_title(val)
            if folded not in seen_folded:
                seen_folded.add(folded)
                candidates.append(val)
    candidates.sort(key=lambda s: len(fold_title(s)), reverse=True)
    return candidates


def _target_arc_stem(title: str) -> str:
    """Strip trailing episode/part ordinals and bracket decorations from a target title."""
    raw = simplify(title).strip()
    if not raw:
        return ""
    bracketed = re.match(r"^[「『【\[《]([^」』】\]》]+)[」』】\]》]", raw)
    if bracketed and _meaningful(bracketed.group(1)):
        return bracketed.group(1).strip()
    stem = raw
    for _ in range(2):
        nxt = _TARGET_ORDINAL_TAIL.sub("", stem).strip(" -–—:：._·・")
        if nxt == stem:
            break
        stem = nxt
    return stem


def _target_parts(title: str) -> tuple[str, str]:
    """Split ``"Arc Name: Episode Subtitle"`` into ``(prefix, subtitle)``."""
    raw = simplify(title).strip()
    if not raw:
        return "", ""
    bracketed = re.match(r"^[「『【\[《]([^」』】\]》]+)[」』】\]》]\s*(.*)$", raw)
    if bracketed:
        return bracketed.group(1).strip(), bracketed.group(2).strip(" -–—:：._·・")
    parts = _TITLE_SEP.split(raw, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    stem = _target_arc_stem(raw)
    if stem and stem != raw:
        return stem, raw[len(stem) :].strip(" -–—:：._·・")
    return raw, ""


def _phrase_matches_target(arc_name: str, target: dict) -> int:
    """Return match score (0 = no match, 1..3 = increasing specificity)."""
    arc_fold = fold_title(arc_name)
    if not _meaningful(arc_name):
        return 0
    explicit_arc = simplify(target.get("arc") or "")
    if explicit_arc and fold_title(explicit_arc) == arc_fold:
        return 3
    raw_title = simplify(target.get("title") or "")
    if not raw_title:
        return 0
    stem = _target_arc_stem(raw_title)
    prefix, _ = _target_parts(raw_title)
    if fold_title(stem) == arc_fold or fold_title(prefix) == arc_fold:
        return 3
    if fold_title(raw_title) == arc_fold:
        return 3
    # Prefix match with a strict boundary check so "银白之谷" never matches "银白之谷终章 Ⅰ".
    pattern = _boundary_pattern(arc_name)
    m = pattern.match(raw_title.lstrip("「『【[《 "))
    if m:
        rest = raw_title.lstrip("「『【[《 ")[m.end() :]
        if not rest or re.match(
            r"^(?:[\s\-–—:：._·・」』】\]》()（）]|第|[0-9]|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ]|(?:前|中|后|後|上|下|完))",
            rest,
        ):
            return 2
    # Segment match (e.g. "外传：银白之谷 Ⅰ").
    for seg in _TITLE_SEP.split(raw_title):
        seg_stem = _target_arc_stem(seg)
        if fold_title(seg_stem) == arc_fold or fold_title(seg) == arc_fold:
            return 1
    return 0


def _boundary_pattern(phrase: str) -> re.Pattern:
    words = re.findall(r"[^\W_]+", simplify(phrase))
    body = r"[\W_]*".join(map(re.escape, words))
    start = r"(?<![a-z0-9])" if words and words[0][0].isascii() else ""
    end = r"(?![a-z0-9])" if words and words[-1][-1].isascii() else ""
    return re.compile(start + body + end, re.IGNORECASE)


def _contiguous_slices(matched: list[dict]) -> list[list[dict]]:
    if not matched:
        return []
    ordered = sorted(matched, key=lambda t: (int(t["season"]), int(t["episode"])))
    slices: list[list[dict]] = [[ordered[0]]]
    for target in ordered[1:]:
        prev = slices[-1][-1]
        if (
            int(target["season"]) == int(prev["season"])
            and int(target["episode"]) == int(prev["episode"]) + 1
        ):
            slices[-1].append(target)
        else:
            slices.append([target])
    return slices


def extract_target_arc_names(targets: list[dict]) -> tuple[dict[str, set[str]], set[str]]:
    """Derive arc stems per target key and all distinct arc names across ``targets``."""
    per_key: dict[str, set[str]] = defaultdict(set)
    counts: Counter[str] = Counter()
    stem_display: dict[str, str] = {}
    for target in targets:
        key = target.get("key")
        if not key or target.get("season") in (None, 0):
            continue
        title = simplify(target.get("title") or "")
        for cand in (simplify(target.get("arc") or ""), _target_arc_stem(title), _target_parts(title)[0]):
            if _meaningful(cand):
                folded = fold_title(cand)
                per_key[key].add(folded)
                counts[folded] += 1
                stem_display.setdefault(folded, cand)
    # Any arc stem shared by >=2 episodes or explicitly attached to a target is a known arc name.
    known = {folded for folded, cnt in counts.items() if cnt >= 2}
    for target in targets:
        if target.get("arc") and _meaningful(target["arc"]):
            known.add(fold_title(simplify(target["arc"])))
    return per_key, known


def _strip_sub_suffix(leaf: str) -> str:
    return _SUB_EXT_AND_LANG.sub("", simplify(leaf)).strip()


def in_arc_numbers(
    relative: str,
    *,
    work: dict | None = None,
    arc_names: tuple[str, ...] = (),
    release: str = "",
) -> tuple[tuple[int, ...], str]:
    """Parse in-arc sequence number(s) from a file inside an arc directory.

    Returns ``(numbers, reason)`` where ``reason`` is ``"ok"``, ``"decimal_or_recap"``,
    ``"special"``, ``"conflict"``, or ``"missing"``.
    """
    path = PurePosixPath(unicodedata.normalize("NFKC", str(relative)).replace("\\", "/"))
    leaf = path.name
    stem = _strip_sub_suffix(leaf)
    masked = mask_titles(stem, tuple(simplify(n) for n in titles_of(work or {})))
    if has_decimal_episode(masked) or has_recap_marker(masked):
        return (), "decimal_or_recap"

    ev = episode_evidence(leaf, release, work=work, use_release_season=False)
    if ev.is_decimal_or_recap or ev.reason == "DECIMAL_OR_RECAP":
        return (), "decimal_or_recap"
    if ev.special or ev.season == 0:
        return (), "special"
    if ev.reason == "MAPPING_CONFLICT":
        return (), "conflict"
    if ev.numbers:
        return tuple(int(n) for n in ev.numbers), "ok"

    # Fallback: strip technical brackets and look for a trailing number or Roman numeral.
    cleaned = _TECH_BRACKET.sub(" ", stem)
    cleaned = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", cleaned).strip(" ._-")
    m = _TRAILING_NUMBER.search(cleaned)
    if m and m.group(1) not in {"360", "480", "540", "576", "720", "1080", "2160"}:
        n = int(m.group(1))
        if n > 0:
            return (n,), "ok"
    m = _TRAILING_ROMAN.search(cleaned)
    if m and (roman := _parse_roman(m.group(1))):
        return (roman,), "ok"
    # Bare leading number like "01 序幕.chs.ass"
    m = re.match(r"^(\d{1,3})(?:v\d+)?(?=$|[\s._\-–—])", cleaned)
    if m and int(m.group(1)) > 0:
        return (int(m.group(1)),), "ok"
    return (), "missing"


def _episode_title_fragment(
    relative: str,
    work: dict | None = None,
    arc_names: tuple[str, ...] = (),
    *,
    after_episode_only: bool = False,
) -> str:
    """Extract any descriptive episode title from a filename."""
    leaf = PurePosixPath(unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")).name
    stem = _strip_sub_suffix(leaf)
    # Remove bracketed technical/group tags first.
    no_brackets = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", stem)
    if after_episode_only:
        ep_m = _EP_NUMBER_TOKEN.search(no_brackets)
        if ep_m:
            no_brackets = no_brackets[ep_m.end() :]
        else:
            bare_m = re.match(r"^\s*\d{1,3}(?:v\d+)?(?:[\s._\-–—]+|(?<=[\d]))", no_brackets)
            if bare_m:
                no_brackets = no_brackets[bare_m.end() :]
            elif not _HAN.search(no_brackets):
                return ""
    # Mask work titles and known arc names.
    mask_list = tuple(simplify(n) for n in (*titles_of(work or {}), *arc_names) if n)
    cleaned = mask_titles(no_brackets, mask_list) if mask_list else no_brackets
    cleaned = _SUB_TECH_WORDS.sub(" ", cleaned)
    # Remove episode numbers and 4-digit years.
    cleaned = _EP_NUMBER_TOKEN.sub(" ", cleaned)
    cleaned = _TRAILING_NUMBER.sub(" ", cleaned)
    cleaned = _TRAILING_ROMAN.sub(" ", cleaned)
    cleaned = re.sub(r"(?:^|\s)\d{1,4}(?:v\d+)?(?=$|\s)", " ", cleaned)
    cleaned = re.sub(r"[\s._\-–—:：·・/\\]+", " ", cleaned).strip()
    return cleaned


def _anchor_by_episode_titles(
    videos: list[dict],
    regular_targets: list[dict],
    work: dict | None,
    arc_names: tuple[str, ...],
) -> list[dict] | None:
    """Anchor a contiguous target slice when individual filenames carry episode titles."""
    by_season: dict[int, dict[int, dict]] = defaultdict(dict)
    title_index: dict[str, list[dict]] = defaultdict(list)
    for t in regular_targets:
        season, ep = int(t["season"]), int(t["episode"])
        by_season[season][ep] = t
        raw = simplify(t.get("title") or "")
        _, sub = _target_parts(raw)
        for candidate in (raw, sub):
            if _meaningful(candidate):
                title_index[fold_title(candidate)].append(t)

    votes: Counter[tuple[int, int]] = Counter()
    max_num = 0
    for v in videos:
        nums, status = in_arc_numbers(v["relative"], work=work, arc_names=arc_names)
        if status != "ok" or len(nums) != 1:
            continue
        n = nums[0]
        max_num = max(max_num, n)
        frag = _episode_title_fragment(v["relative"], work=work, arc_names=arc_names)
        if not _meaningful(frag):
            continue
        hits = title_index.get(fold_title(frag), [])
        if len(hits) == 1:
            hit = hits[0]
            start_ep = int(hit["episode"]) - (n - 1)
            if start_ep >= 1:
                votes[(int(hit["season"]), start_ep)] += 1

    if not votes or len(votes) > 1:
        return None
    (season, start_ep), count = votes.most_common(1)[0]
    needed = 1 if len(videos) == 1 else 2
    if count < needed or max_num < 1:
        return None
    season_map = by_season.get(season, {})
    if not all((start_ep + i) in season_map for i in range(max_num)):
        return None
    return [season_map[start_ep + i] for i in range(max_num)]


def _match_folder_to_slice(
    folder_label: str,
    videos: list[dict],
    regular_targets: list[dict],
    work: dict | None,
) -> tuple[str, list[dict], str, str]:
    """Match an arc folder to a target slice.

    Returns ``(arc_label, slice_targets, match_reason, ambiguity_reason)``.
    ``ambiguity_reason`` is non-empty when the arc name matched multiple slices and
    could not be uniquely disambiguated.
    """
    candidates = extract_arc_names(folder_label, work)
    best: tuple[int, int, str, list[list[dict]]] | None = None
    for cand in candidates:
        scored = [
            (score, target)
            for target in regular_targets
            if (score := _phrase_matches_target(cand, target)) > 0
        ]
        if not scored:
            continue
        top = max(score for score, _ in scored)
        matched = [t for score, t in scored if score == top]
        slices = _contiguous_slices(matched)
        rank = (top, len(fold_title(cand)), len(matched))
        if best is None or rank > (best[0], best[1], sum(len(s) for s in best[3])):
            best = (top, len(fold_title(cand)), cand, slices)

    if best is not None:
        _, _, arc_label, slices = best
        if len(slices) == 1:
            return arc_label, slices[0], "arc_name", ""
        # Try disambiguating multiple slices by episode titles inside the folder.
        anchored = _anchor_by_episode_titles(videos, regular_targets, work, tuple(candidates))
        if anchored:
            anchored_keys = {t["key"] for t in anchored}
            fitting = [s for s in slices if anchored_keys <= {t["key"] for t in s}]
            if len(fitting) == 1:
                return arc_label, fitting[0], "arc_name", ""
        return arc_label, [], "", "ambiguous_arc"

    anchored = _anchor_by_episode_titles(videos, regular_targets, work, tuple(candidates))
    if anchored:
        label = candidates[0] if candidates else simplify(folder_label).strip()
        return label, anchored, "arc_title", ""

    return "", [], "", ""


def subtitle_title_conflict(
    label: str,
    target: dict | None,
    all_targets: list[dict],
    *,
    work: dict | None = None,
    video_name: str = "",
    arc_names: tuple[str, ...] | set[str] = (),
    all_arc_names: dict[str, str] | set[str] | None = None,
) -> str:
    """Detect whether a subtitle filename's title conflicts with its assigned target.

    Returns a Chinese explanation string when a conflict is detected, or ``""`` when
    consistent (or when the subtitle filename carries no descriptive title).
    """
    if not target or target.get("season") in (None, 0):
        return ""
    leaf = PurePosixPath(unicodedata.normalize("NFKC", str(label)).replace("\\", "/")).name
    stem = _strip_sub_suffix(leaf)
    # 片库按内容保存的字幕以校验值命名，不是片名。
    if not stem or re.fullmatch(r"[0-9a-f]{64}", stem):
        return ""

    # If the subtitle shares the exact video stem (plus language/format suffixes only),
    # only inspect extra dot-segments that are NOT in the video stem.
    video_stem = _strip_sub_suffix(
        PurePosixPath(unicodedata.normalize("NFKC", str(video_name)).replace("\\", "/")).name
    ) if video_name else ""
    inspect_text = stem
    if video_stem:
        v_fold = re.sub(r"(?<!\d)0+(?=\d)", "", video_stem.casefold())
        s_fold = re.sub(r"(?<!\d)0+(?=\d)", "", stem.casefold())
        if s_fold == v_fold:
            return ""
        if s_fold.startswith(v_fold + "."):
            inspect_text = stem[len(video_stem) + 1 :]

    work_names_simple = tuple(simplify(n) for n in titles_of(work or {}))
    cleaned_full = mask_titles(inspect_text, work_names_simple) if work_names_simple else inspect_text
    cleaned_full = _TECH_BRACKET.sub(" ", cleaned_full)
    cleaned_full = _SCOPED_EP.sub(" ", cleaned_full)

    target_key = target.get("key", "")
    target_title = simplify(target.get("title") or "")
    target_title_fold = fold_title(target_title)
    target_per_key, target_known_arcs = extract_target_arc_names(all_targets)
    own_arcs = set(target_per_key.get(target_key, ())) | {fold_title(a) for a in arc_names if _meaningful(a)}

    # Build display map of ALL known arc names across targets and pack folders.
    arc_display: dict[str, str] = {}
    for t in all_targets:
        if t.get("season") in (None, 0):
            continue
        t_raw = simplify(t.get("title") or "")
        for cand in (simplify(t.get("arc") or ""), _target_arc_stem(t_raw), _target_parts(t_raw)[0]):
            f = fold_title(cand)
            if f in target_known_arcs:
                arc_display.setdefault(f, cand)
    if isinstance(all_arc_names, dict):
        for k, v in all_arc_names.items():
            if _meaningful(v):
                arc_display.setdefault(fold_title(k), simplify(v))
    elif all_arc_names:
        for v in all_arc_names:
            if _meaningful(v):
                arc_display.setdefault(fold_title(v), simplify(v))

    # Rule 1: Subtitle filename explicitly names a DIFFERENT arc.
    for arc_fold, display in sorted(arc_display.items(), key=lambda kv: len(kv[0]), reverse=True):
        if arc_fold in own_arcs or (target_title_fold and arc_fold in target_title_fold):
            continue
        if _boundary_pattern(display).search(cleaned_full):
            return f"字幕标题指向「{display}」，与目标集 {target_key}（{target_title or target_key}）冲突"

    # Extract unbracketed episode title fragment from the subtitle filename.
    frag = _episode_title_fragment(
        inspect_text + ".ass",
        work=work,
        arc_names=tuple(a for a in arc_names if a),
    )
    # Also strip the target's own arc stem(s) so only the episode-specific subtitle remains.
    own_display = [arc_display[f] for f in own_arcs if f in arc_display]
    frag_stripped = mask_titles(frag, tuple(own_display)) if own_display and frag else frag
    frag_stripped = re.sub(r"[\s._\-–—:：·・/\\]+", " ", frag_stripped).strip()
    frag_fold = fold_title(frag_stripped)
    if not _meaningful(frag_stripped):
        return ""
    if target_title_fold and (frag_fold in target_title_fold or target_title_fold in frag_fold):
        return ""

    # Rule 2: Subtitle title fragment matches ANOTHER target episode's distinctive title.
    for other in all_targets:
        other_key = other.get("key")
        if not other_key or other_key == target_key or other.get("season") in (None, 0):
            continue
        other_raw = simplify(other.get("title") or "")
        _, other_sub = _target_parts(other_raw)
        for cand in (other_raw, other_sub):
            if not _meaningful(cand):
                continue
            cand_fold = fold_title(cand)
            if cand_fold in own_arcs or (target_title_fold and cand_fold in target_title_fold):
                continue
            if cand_fold == frag_fold or (len(cand_fold) >= 2 and _boundary_pattern(cand).search(frag_stripped)):
                return (
                    f"字幕标题与 {other_key}（{other_raw}）相符，"
                    f"与目标集 {target_key}（{target_title or target_key}）冲突"
                )

    # Check explicit Roman numeral mismatch when both target title and subtitle carry one.
    target_roman_m = _TRAILING_ROMAN.search(target_title)
    sub_roman_m = _TRAILING_ROMAN.search(
        re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", cleaned_full).strip(" ._-")
    )
    if target_roman_m and sub_roman_m:
        t_num = _parse_roman(target_roman_m.group(1))
        s_num = _parse_roman(sub_roman_m.group(1))
        if t_num and s_num and t_num != s_num:
            return (
                f"字幕标题序号（{sub_roman_m.group(1)}）与目标集 {target_key}"
                f"（{target_title}）不符"
            )

    # Rule 3: Subtitle carries an explicit unbracketed title AFTER the episode number
    # (or dot-suffix after video stem) that is not in the video filename and conflicts
    # with the target's descriptive title. Only a title in the same writing system counts:
    # a Latin tag or a Japanese title never matches a Chinese one, even for the right episode.
    generic_target = not target_title or bool(
        re.fullmatch(
            r"(?:s\d+e\d+|ep(?:isode)?\s*\d+|第\s*\d+\s*[集话話回]|\d+)",
            target_title,
            re.IGNORECASE,
        )
    )
    if not generic_target:
        from ..release_groups import credited_groups

        after_frag = _episode_title_fragment(
            inspect_text + ".ass",
            work=work,
            arc_names=tuple(a for a in arc_names if a),
            after_episode_only=inspect_text == stem,
        )
        after_stripped = (
            mask_titles(after_frag, tuple(own_display))
            if own_display and after_frag
            else after_frag
        )
        after_stripped = re.sub(r"[\s._\-–—:：·・/\\]+", " ", after_stripped).strip()
        after_fold = fold_title(after_stripped)
        if (
            _meaningful(after_stripped)
            and _title_script(after_stripped) == _title_script(target_title)
            and (not target_title_fold or (after_fold not in target_title_fold and target_title_fold not in after_fold))
        ):
            groups = {fold_title(g) for g in credited_groups(inspect_text) if g}
            video_frag_fold = (
                fold_title(
                    _episode_title_fragment(
                        video_name,
                        work=work,
                        arc_names=tuple(arc_names),
                        after_episode_only=True,
                    )
                )
                if video_name
                else ""
            )
            if (
                after_fold != video_frag_fold
                and after_fold not in own_arcs
                and after_fold not in groups
            ):
                return (
                    f"字幕文件名包含「{after_stripped}」，"
                    f"与目标集 {target_key}（{target_title}）标题不符"
                )
    return ""


@dataclass
class TransferArcPlan:
    video_mappings: dict[str, tuple[list[str], str]] = field(default_factory=dict)
    paused_videos: dict[str, dict] = field(default_factory=dict)
    arcs: list[dict] = field(default_factory=list)
    # dir_key / normalized folder_label / folded arc_label -> (arc_label, slice_targets)
    dir_slices: dict[str, tuple[str, list[dict]]] = field(default_factory=dict)
    folder_slices: dict[str, tuple[str, list[dict]]] = field(default_factory=dict)
    arc_slices: dict[str, tuple[str, list[dict]]] = field(default_factory=dict)
    all_arc_names: dict[str, str] = field(default_factory=dict)
    # target_key -> arc_label (for mapped arcs)
    key_arc: dict[str, str] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return bool(self.arcs)


def _valid_filename_prefix(
    relative: str, work: dict | None, arc_names: tuple[str, ...], release: str
) -> bool:
    ev = episode_evidence(
        PurePosixPath(relative.replace("\\", "/")).name,
        release,
        work=work,
        use_release_season=False,
    )
    if not ev.title_prefix:
        return True
    if not episode_title_conflicts(work, ev.title_prefix, release, relative):
        return True
    plain = simplify(re.sub(r"\[[^\]]*\]", " ", ev.title_prefix)).strip(" ._-")
    prefix_fold = fold_title(plain)
    if prefix_fold:
        return len(prefix_fold) >= 2 and any(
            (af := fold_title(a)) and (af in prefix_fold or prefix_fold in af)
            for a in arc_names
        )
    labels = re.findall(r"\[([^\]]+)\]", ev.title_prefix)[1:]
    if not labels:
        return True
    return any(
        (lf := fold_title(simplify(lbl)))
        and any((af := fold_title(a)) and (af in lf or lf in af) for a in arc_names)
        for lbl in labels
    )


def _group_by_arc_folder(videos) -> tuple[dict[str, list[dict]], dict[str, str]]:
    """Videos and folder label of every arc directory; videos outside one are left out."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    dir_labels: dict[str, str] = {}
    for v in videos:
        rel = v["relative"]
        dkey, label = arc_directory(rel)
        if not dkey:
            continue
        grouped[dkey].append(v)
        dir_labels[dkey] = label
    return grouped, dir_labels


def _match_arcs(grouped, dir_labels, regular_targets, work, result) -> list[dict]:
    """Phase 1: match each directory to its target slice."""
    pending_arcs: list[dict] = []
    for dkey in sorted(grouped):
        folder_label = dir_labels[dkey]
        dir_videos = grouped[dkey]
        arc_label, slice_targets, match_reason, ambiguity = _match_folder_to_slice(
            folder_label, dir_videos, regular_targets, work
        )
        if not arc_label and not slice_targets and not ambiguity:
            continue
        if arc_label:
            result.all_arc_names[fold_title(arc_label)] = arc_label
        pending_arcs.append(
            {
                "directory": dkey,
                "folder_label": folder_label,
                "arc": arc_label or simplify(folder_label).strip(),
                "slice": slice_targets,
                "match_reason": match_reason,
                "ambiguity": ambiguity,
                "videos": dir_videos,
                "arc_names": tuple(extract_arc_names(folder_label, work) or ([arc_label] if arc_label else [])),
            }
        )
    return pending_arcs


def _resolve_arc(arc, work, release, manual_keys) -> None:
    """Phase 2: resolve in-arc numbers and check this arc's completeness and range."""
    arc_label = arc["arc"]
    slice_targets = arc["slice"]
    slice_keys = [t["key"] for t in slice_targets]
    if arc["ambiguity"] or not slice_targets:
        arc["status"] = "paused"
        arc["reason"] = "ambiguous_arc"
        arc["message"] = f"篇目「{arc_label}」匹配到多个目标片段，已暂停该篇目预排，请人工核对"
        arc["paused_keys"] = []
        arc["tentative"] = {}
        return

    slice_len = len(slice_targets)
    slice_ep_map = {int(t["episode"]): t["key"] for t in slice_targets}
    tentative: dict[str, list[str]] = {}
    unparsed: list[dict] = []
    out_of_range: list[dict] = []
    parsed_nums: list[tuple[dict, tuple[int, ...]]] = []

    for v in arc["videos"]:
        nums, status = in_arc_numbers(
            v["relative"], work=work, arc_names=arc["arc_names"], release=release
        )
        if status != "ok" or not nums:
            unparsed.append(v)
            continue
        if not _valid_filename_prefix(v["relative"], work, arc["arc_names"], release):
            unparsed.append(v)
            continue
        parsed_nums.append((v, nums))

    # Support either 1..L in-arc numbering OR the slice's own season episode numbers.
    all_nums = [n for _, nums in parsed_nums for n in nums]
    use_slice_eps = (
        bool(all_nums)
        and any(n > slice_len for n in all_nums)
        and all(n in slice_ep_map for n in all_nums)
    )

    for v, nums in parsed_nums:
        if use_slice_eps:
            keys = [slice_ep_map[n] for n in nums]
        elif all(1 <= n <= slice_len for n in nums):
            keys = [slice_keys[n - 1] for n in nums]
        else:
            out_of_range.append(v)
            continue
        tentative[v["asset_id"]] = keys

    covered = {k for ks in tentative.values() for k in ks} | (manual_keys & set(slice_keys))
    missing = [k for k in slice_keys if k not in covered]

    arc["tentative"] = tentative
    arc["unparsed"] = unparsed
    arc["out_of_range"] = out_of_range
    arc["missing_keys"] = missing

    if out_of_range:
        arc["status"] = "paused"
        arc["reason"] = "episode_out_of_range"
        arc["message"] = (
            f"篇目「{arc_label}」包含超出目标范围（{slice_keys[0]}–{slice_keys[-1]}）的集号，"
            "已暂停该篇目预排，请人工核对"
        )
        arc["paused_keys"] = list(slice_keys)
    elif missing:
        arc["status"] = "paused"
        arc["reason"] = "missing_episodes"
        sample = "、".join(missing[:4]) + (f" 等 {len(missing)} 集" if len(missing) > 4 else "")
        arc["message"] = (
            f"篇目「{arc_label}」缺集（预期 {slice_len} 集，缺 {sample}），"
            "已暂停该篇目预排，请人工核对"
        )
        arc["paused_keys"] = list(slice_keys)
    elif unparsed:
        arc["status"] = "paused"
        arc["reason"] = "unparsed_episode"
        arc["message"] = f"篇目「{arc_label}」存在无法识别集号的文件，已暂停该篇目预排，请人工核对"
        arc["paused_keys"] = list(slice_keys)
    else:
        arc["status"] = "matched"
        arc["reason"] = None
        arc["message"] = None
        arc["paused_keys"] = []


def _place_arc(arc, duplicate_keys, result) -> None:
    """Phase 3: write one arc's mapping into ``result``, pausing keys other files also claim."""
    slice_targets = arc["slice"]
    slice_keys = [t["key"] for t in slice_targets]
    season = int(slice_targets[0]["season"]) if slice_targets else None
    tentative = arc.get("tentative", {})

    if arc["status"] == "paused":
        for v in arc["videos"]:
            result.paused_videos[v["asset_id"]] = {
                "code": "MAPPING_REQUIRED",
                "message": arc["message"],
                "relative": v["relative"],
                "asset_id": v["asset_id"],
                "suggested": tentative.get(v["asset_id"], []),
                "arc": arc["arc"],
            }
        mapped_video_count = 0
    else:
        arc_dups = [k for k in slice_keys if k in duplicate_keys]
        if arc_dups:
            arc["status"] = "paused"
            arc["reason"] = "duplicate_target"
            sample = "、".join(arc_dups[:4]) + (f" 等 {len(arc_dups)} 集" if len(arc_dups) > 4 else "")
            arc["message"] = f"篇目「{arc['arc']}」与其他文件重复占用 {sample}，已暂停冲突集，请人工核对"
            arc["paused_keys"] = arc_dups
        # Place matched videos into video_mappings; duplicate keys naturally become
        # MAPPING_CONFLICT in workflow.py so ONLY the colliding keys are blocked!
        for v in arc["videos"]:
            keys = tentative[v["asset_id"]]
            result.video_mappings[v["asset_id"]] = (keys, arc["match_reason"])
            for k in keys:
                if k not in duplicate_keys:
                    result.key_arc[k] = arc["arc"]
        mapped_video_count = sum(
            1
            for v in arc["videos"]
            if not any(k in duplicate_keys for k in tentative[v["asset_id"]])
        )

    result.arcs.append(
        {
            "directory": arc["directory"],
            "arc": arc["arc"],
            "season": season,
            "target_keys": slice_keys,
            "expected": len(slice_keys),
            "videos": mapped_video_count,
            "subtitles": 0,
            "status": arc["status"],
            "reason": arc["reason"],
            "message": arc["message"],
            "paused_keys": list(arc["paused_keys"]),
        }
    )


def plan_transfer_arcs(
    videos: list[dict],
    collection: dict,
    *,
    release: str = "",
    manual_by_dir: dict[str, set[str]] | None = None,
    explicit_keys: set[str] | None = None,
) -> TransferArcPlan:
    """Compute story-arc pre-mappings for seasonless videos of one transfer.

    ``videos`` is a list of ``{"asset_id": str, "relative": str}`` for ready,
    non-manual, non-extra main videos that do not carry an explicit season label.
    """
    result = TransferArcPlan()
    work = collection.get("work") or {}
    if work.get("kind") != "tv":
        return result
    targets = collection.get("targets") or []
    regular_targets = sorted(
        (t for t in targets if t.get("season") not in (None, 0) and t.get("episode") is not None),
        key=lambda t: (int(t["season"]), int(t["episode"])),
    )
    if not regular_targets:
        return result

    regular_seasons = {int(t["season"]) for t in regular_targets}
    grouped, dir_labels = _group_by_arc_folder(videos)
    if not grouped:
        return result

    # For a single-season collection, only activate arc mapping when >=2 subdirectories
    # restart local numbering or match distinct target arc slices (never interfere with
    # an ordinary single-folder season pack).
    if len(regular_seasons) == 1 and len(grouped) < 2:
        return result

    manual_by_dir = manual_by_dir or {}
    explicit_keys = set(explicit_keys or ())

    pending_arcs = _match_arcs(grouped, dir_labels, regular_targets, work, result)
    if not pending_arcs:
        return result

    # In a single-season collection, require at least 2 matched distinct arc slices so
    # an incidental folder name in a normal pack never hijacks standard numbering.
    if len(regular_seasons) == 1:
        distinct_slices = {tuple(t["key"] for t in a["slice"]) for a in pending_arcs if a["slice"]}
        if len(distinct_slices) < 2:
            return TransferArcPlan()

    claimed_by_key: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for key in explicit_keys:
        claimed_by_key[key].append(({"directory": "__explicit__", "arc": ""}, {"asset_id": "__explicit__"}))
    for arc in pending_arcs:
        dkey, arc_label, slice_targets = arc["directory"], arc["arc"], arc["slice"]
        result.dir_slices[dkey] = (arc_label, slice_targets)
        result.folder_slices[fold_title(simplify(arc["folder_label"]))] = (arc_label, slice_targets)
        if arc_label:
            result.arc_slices[fold_title(arc_label)] = (arc_label, slice_targets)
        _resolve_arc(arc, work, release, manual_by_dir.get(dkey, set()))
        if arc["status"] == "matched":
            for v in arc["videos"]:
                for k in arc["tentative"].get(v["asset_id"], ()):
                    claimed_by_key[k].append((arc, v))

    # Detect duplicate target occupation across arcs and within an arc.
    duplicate_keys = {k for k, owners in claimed_by_key.items() if len(owners) > 1}
    for arc in pending_arcs:
        _place_arc(arc, duplicate_keys, result)
    return result


def same_arc_folder(sub_relative: str, video_relative: str) -> bool:
    """Reject pairing a subtitle from one numbered arc folder (e.g. Storyline 10)
    with a video from a differently numbered arc folder (e.g. Storyline 02)."""
    _, sub_folder = arc_directory(sub_relative)
    _, vid_folder = arc_directory(video_relative)
    if not sub_folder or not vid_folder:
        return True
    s_simple, v_simple = simplify(sub_folder), simplify(vid_folder)
    if fold_title(s_simple) == fold_title(v_simple):
        return True
    # Only reject when both carry explicit arc/storyline ordinal prefixes that disagree.
    return not (_ARC_PREFIX.match(s_simple) and _ARC_PREFIX.match(v_simple))
def resolve_subtitle_key(
    relative: str,
    collection: dict,
    *,
    arc_plan: TransferArcPlan | None = None,
    release: str = "",
) -> tuple[str | None, str, str]:
    """Resolve a companion subtitle path using the same arc directory & in-arc ordering.

    Returns ``(target_key, arc_label, conflict_reason)``.
    """
    work = collection.get("work") or {}
    if work.get("kind") != "tv":
        return None, "", ""
    targets = collection.get("targets") or []
    regular_targets = sorted(
        (t for t in targets if t.get("season") not in (None, 0) and t.get("episode") is not None),
        key=lambda t: (int(t["season"]), int(t["episode"])),
    )
    if not regular_targets:
        return None, "", ""

    dkey, folder_label = arc_directory(relative)
    if not dkey:
        return None, "", ""

    arc_label, slice_targets = "", []
    if arc_plan and arc_plan.active:
        if dkey in arc_plan.dir_slices:
            arc_label, slice_targets = arc_plan.dir_slices[dkey]
        else:
            folder_key = fold_title(simplify(folder_label))
            if folder_key in arc_plan.folder_slices:
                arc_label, slice_targets = arc_plan.folder_slices[folder_key]
            elif not _ARC_PREFIX.match(simplify(folder_label)):
                for cand in extract_arc_names(folder_label, work):
                    if (ck := fold_title(cand)) in arc_plan.arc_slices:
                        arc_label, slice_targets = arc_plan.arc_slices[ck]
                        break
    if not slice_targets:
        arc_label, slice_targets, _, ambiguity = _match_folder_to_slice(
            folder_label, [{"relative": relative}], regular_targets, work
        )
        if ambiguity or not slice_targets:
            return None, arc_label, ""

    arc_names = tuple(extract_arc_names(folder_label, work) or ([arc_label] if arc_label else []))
    nums, status = in_arc_numbers(relative, work=work, arc_names=arc_names, release=release)
    if status != "ok" or len(nums) != 1:
        return None, arc_label, ""
    n = nums[0]
    if 1 <= n <= len(slice_targets):
        target = slice_targets[n - 1]
    else:
        target = next((t for t in slice_targets if int(t["episode"]) == n), None)
    if not target:
        return None, arc_label, ""

    all_arcs = arc_plan.all_arc_names if arc_plan else None
    conflict = subtitle_title_conflict(
        relative,
        target,
        targets,
        work=work,
        arc_names=arc_names,
        all_arc_names=all_arcs,
    )
    return target["key"], arc_label, conflict


def map_subtitle_pack(
    items: list[dict],
    collection: dict,
) -> dict[str, tuple[str | None, str]]:
    """Map items of an arc-organized subtitle pack to target keys with selective pausing.

    Returns ``{item_id: (hint_key, review_reason)}`` for items that belong to a matched
    arc folder. Items outside arc folders or with explicit season labels are omitted.
    """
    work = collection.get("work") or {}
    if work.get("kind") != "tv":
        return {}
    targets = collection.get("targets") or []
    by_key = {t["key"]: t for t in targets}
    regular_seasons = {t["season"] for t in targets if t.get("season") not in (None, 0)}

    candidates = []
    for item in items:
        label = item.get("label", "")
        if bonus_material(label, 0 if 0 in {t.get("season") for t in targets} else None, work):
            continue
        ev = episode_evidence(label, work=work, use_release_season=False)
        if ev.season is not None:
            continue
        dkey, _ = arc_directory(label)
        if not dkey:
            continue
        candidates.append({"asset_id": item["id"], "relative": label, "item": item})

    if not candidates:
        return {}
    if len(regular_seasons) == 1 and len({arc_directory(c["relative"])[0] for c in candidates}) < 2:
        return {}

    # Deduplicate same-folder same-episode language editions (e.g. 01.chs.ass & 01.cht.ass)
    # before planning arcs so multiple languages inside one folder are not flagged as
    # duplicate target occupation.
    grouped_editions: dict[tuple[str, tuple[int, ...]], list[dict]] = defaultdict(list)
    representatives: list[dict] = []
    rep_for_item: dict[str, str] = {}
    for c in candidates:
        dkey, folder_label = arc_directory(c["relative"])
        arc_names = tuple(extract_arc_names(folder_label, work))
        nums, status = in_arc_numbers(c["relative"], work=work, arc_names=arc_names)
        if status == "ok" and nums:
            slot = (dkey, nums)
            if slot not in grouped_editions:
                representatives.append({"asset_id": c["asset_id"], "relative": c["relative"]})
            grouped_editions[slot].append(c)
            rep_for_item[c["asset_id"]] = grouped_editions[slot][0]["asset_id"]
        else:
            representatives.append({"asset_id": c["asset_id"], "relative": c["relative"]})
            rep_for_item[c["asset_id"]] = c["asset_id"]

    plan = plan_transfer_arcs(representatives, collection)
    if not plan.active:
        return {}

    # Count how many distinct arc directories claim each target key.
    key_dirs: dict[str, set[str]] = defaultdict(set)
    for arc in plan.arcs:
        if arc["reason"] == "duplicate_target":
            for k in arc["paused_keys"]:
                key_dirs[k].add(arc["directory"])

    mapped: dict[str, tuple[str | None, str]] = {}
    for c in candidates:
        iid, label = c["asset_id"], c["relative"]
        rep_id = rep_for_item[iid]
        if rep_id in plan.paused_videos:
            paused = plan.paused_videos[rep_id]
            suggested = paused.get("suggested") or []
            hint = suggested[0] if len(suggested) == 1 else None
            mapped[iid] = (hint, paused["message"])
            continue
        if rep_id not in plan.video_mappings:
            continue
        keys, _ = plan.video_mappings[rep_id]
        if len(keys) != 1:
            continue
        key = keys[0]
        if key in key_dirs:
            mapped[iid] = (key, f"多个篇目重复占用 {key}，请手动核对")
            continue
        _, folder_label = arc_directory(label)
        arc_names = tuple(extract_arc_names(folder_label, work))
        conflict = subtitle_title_conflict(
            label,
            by_key.get(key),
            targets,
            work=work,
            arc_names=arc_names,
            all_arc_names=plan.all_arc_names,
        )
        mapped[iid] = (key, conflict)
    return mapped
