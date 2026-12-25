"""Conservative release-title checks for an entire selected TV season."""

import re
import unicodedata
from collections import defaultdict
from pathlib import PurePosixPath

from ..bd_structure import NUMERAL as _numeral
from ..bd_structure import SEASON_RANGE as _season_range
from ..bd_structure import (
    bonus_kind,
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    number,
    seasons_in,
)
from ..media.arc_mapping import plan_transfer_arcs
from ..media.core import (
    VIDEO_SUFFIXES,
    classify,
    confirmed_key,
    confirmed_part,
    episode_key,
    scoped_keys,
    season_continuations,
    source_keys,
    special_by_title,
    whole_parts,
)
from ..media.decisions import part_number
from ..media.release_assets import same_video_name
from ..media.subtitles import language
from ..release_seasons import episode_matches, named_part
from .torrents import TransferError

_range = re.compile(
    r"(?<![a-z0-9])(?<!\d\.)(?:s\d{1,2}[. _-]*)?(?:ep(?:isode)?[. ]*|e|第\s*)?"
    r"(\d{1,3})(?:v\d+)?\s*(?:集|話|话)?\s*[-–~～至到]\s*(?:s\d{1,2}[. _-]*e|ep(?:isode)?[. ]*|e|第\s*)?"
    r"(\d{1,3})(?:v\d+)?(?!\d|\.\d)",
    re.IGNORECASE,
)
_single = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,2}[. _-]*)?(?:ep(?:isode)?[. ]*|e)\d{1,3}(?:v\d+)?(?![a-z0-9])"
    r"|第\s*[\d一二三四五六七八九十百]+\s*[集話话回]"
    r"|[【\[]\s*\d{1,3}(?:v\d+)?(?:\s*[集話话])?(?:\s*(?:fin|end))?\s*[\]】]"
    r"|(?<![a-z0-9])(?!(?:4x3|16x9|16x10)(?![a-z0-9]))\d{1,2}x\d{1,3}(?:v\d+)?(?![a-z0-9])"
    r"|\s-\s+\d{1,3}(?:v\d+)?(?=\s*(?:[\[(]|\.(?:mkv|mp4)\b|$))",
    re.IGNORECASE,
)
# "S3 - 03 [1080p]": one episode of a later season. Read as a season range ("S3-03")
# it would leave the title without any episode number.
_lone = re.compile(
    r"\s-\s+\d{1,3}(?:v\d+)?(?=\s*(?:[\[(]|\.(?:mkv|mp4)\b|$))", re.IGNORECASE
)
_count = re.compile(
    rf"全\s*({_numeral})\s*[話话集回]|\b(\d{{1,3}})\s+episodes\b", re.IGNORECASE
)
# Volume, disc and box ranges say nothing about episode numbers.
_volumes = re.compile(
    r"(?<![a-z])(?:vol(?:ume)?s?|dis[ck]s?|(?:bd|dvd|blu-?ray)[ ._-]*box|cds?)[ ._-]*\d{1,3}"
    r"(?:(?:\s*[~～至到&+,、]\s*|[-–])(?:(?:vol(?:ume)?|dis[ck]|(?:bd|dvd|blu-?ray)[ ._-]*box|cd)[ ._-]*)?\d{1,3}"
    r"|\s+[-–]\s+(?:vol(?:ume)?|dis[ck]|(?:bd|dvd|blu-?ray)[ ._-]*box|cd)[ ._-]*\d{1,3})*(?!\d)"
    r"|(?:第\s*)?(?<!\d)\d{1,3}\s*[-–~～至到]\s*\d{1,3}\s*[卷巻盘盤碟枚]"
    r"|第\s*[\d一二三四五六七八九十]+\s*[-–~～至到]\s*[\d一二三四五六七八九十]+\s*[卷巻盘盤碟]",
    re.IGNORECASE,
)
_complete = re.compile(
    r"全集|全[話话卷巻]|全季度|\bcomplete\b|\bfull season\b", re.IGNORECASE
)


def status(title, collection):
    """Classify a title as covering the season, requiring review, or incompatible."""
    return title_evidence(title, collection)[0]


def title_evidence(title, collection):
    """``status`` plus why: ``vague`` means the title says nothing about episodes at all
    (typical of "[Group] Title [1080p]" BD packs), as opposed to a title whose episode or
    season labels are ambiguous; ``wider`` means the labelled episodes cover the season
    but run past it ("[01-26]" for a 25-episode season); ``part`` means the title covers
    one of the season's ``parts`` (see ``release_seasons``) rather than all of it."""
    if not (collection.get("policy") or {}).get("season_pack"):
        return None, ""
    verdict = _whole_evidence(title, collection)
    if verdict[0] == "incompatible" or (verdict[0] == "review" and collection.get("pack_part")):
        part = _part_evidence(title, collection)
        if part:
            return part[:2]
    return verdict


def partial_keys(title, collection):
    """标题写明只有所选范围里的几集时（「[14-18]」「S01E03」），返回是哪几集。"""
    _, advertised, spans = _labels(title)
    seasons = {t["season"] for t in collection["targets"]}
    regular = seasons - {0}
    evidence = episode_evidence(title, work=collection.get("work"))
    if evidence.special or evidence.season == 0:
        season = 0
    elif len(advertised or regular) == 1:
        season = next(iter(advertised or regular))
    else:
        return []
    if len(spans) == 1:
        numbers = range(spans[0][0], spans[0][1] + 1)
    elif not spans and len(evidence.numbers) == 1:
        numbers = evidence.numbers
    else:
        return []
    known = {target_key(t) for t in collection["targets"]}
    keys = [episode_key(season, n) for n in numbers]
    if len(known) == 1 and season == 0:
        return keys if set(keys) <= known else []
    return keys if set(keys) < known else []


def omission_detail(title, collection):
    """说明发行包为何被整季规则过滤，保留原始集号和季号供跨类型/特别篇核对。"""
    verdict, cause = title_evidence(title, collection)
    _, advertised, spans = _labels(title)
    evidence = episode_evidence(title, work=collection.get("work"))
    raw_episodes = []
    if spans:
        for a, b in spans:
            if b - a <= 60:
                raw_episodes.extend(range(a, b + 1))
            else:
                raw_episodes.extend([a, b])
    elif evidence.numbers:
        raw_episodes = [int(n) for n in evidence.numbers]
    raw_episodes = sorted(dict.fromkeys(raw_episodes))
    seasons = sorted(advertised)
    if verdict != "incompatible":
        return {"reason": "", "raw_episodes": raw_episodes, "seasons": seasons}
    if cause == "season":
        s_txt = "、".join(f"第{s}季" for s in seasons) if seasons else "其他季"
        reason = f"标题标注为 {s_txt}，与当前所选季不符"
    elif raw_episodes:
        ep_txt = (
            f"{raw_episodes[0]:02d}"
            if len(raw_episodes) == 1
            else f"{raw_episodes[0]:02d}–{raw_episodes[-1]:02d}"
        )
        reason = f"原始集号 {ep_txt} 与当前目标集号范围不一致"
    else:
        reason = "标题未覆盖所选目标范围"
    return {"reason": reason, "raw_episodes": raw_episodes, "seasons": seasons}


def special_offset_candidate(title, collection):
    """H66：特别篇（S00）检索时，保留带有原始 OVA/SP 集号（如 05）的候选以便指定偏移或映射。"""
    targets = collection.get("targets") or []
    seasons = {t.get("season") for t in targets}
    if seasons != {0}:
        return []
    verdict, cause = title_evidence(title, collection)
    if verdict != "incompatible" or cause != "episodes":
        return []
    _, advertised, spans = _labels(title)
    if advertised and not advertised <= {0}:
        return []
    evidence = episode_evidence(title, work=collection.get("work"))
    if evidence.season is not None and evidence.season != 0:
        return []
    if len(spans) == 1:
        a, b = spans[0]
        if a <= b and b - a + 1 <= max(24, len(targets) * 2):
            return list(range(a, b + 1))
    if not spans and evidence.numbers:
        return sorted(dict.fromkeys(int(n) for n in evidence.numbers))
    return []


def title_part(title, collection):
    """The part of the season this title covers on its own, or None when the title is
    about the whole season (or about nothing that was selected)."""
    if not (collection.get("policy") or {}).get("season_pack"):
        return None
    if collection.get("pack_part"):
        return collection["pack_part"]
    if _whole_evidence(title, collection)[0] != "incompatible":
        return None
    part = _part_evidence(title, collection)
    return part[2] if part else None


def web_scope(collection, title, offset=0):
    """固定这一个 WEB 合集的分段。偏移只能选中一段完整、已知的播出范围。"""
    if not (collection.get("policy") or {}).get("season_pack") or _combined(collection):
        return collection
    targets = collection["targets"]
    season = targets[0]["season"]
    if season == 0:
        return collection  # 特别篇没有分段。
    wanted = {t["episode"] for t in targets}
    parts = collection.get("parts") or []
    first, last = min(wanted), max(wanted)
    if (
        collection.get("link_source") and first > 1
        and wanted == set(range(first, last + 1))
        and not any(p["first"] == first and p["last"] == last for p in parts)
    ):
        # Bangumi 已核实的分割放送，即使元数据没有日期，也能按该范围重新编号。
        parts = [*parts, dict(season=season, first=first, last=last, label=None, index=0)]
        collection = {**collection, "parts": parts}
    if not parts:
        return collection
    pointed, part = named_part(title, parts, season)
    if not pointed:
        name, advertised, spans = _labels(title)
        count = _count.search(name)
        length = None
        if len(spans) == 1 and spans[0][0] == 1 and spans[0][1] > 1:
            length = spans[0][1]
        elif count and not spans and not _single.search(_count.sub(" ", name)):
            length = number(count[1] or count[2])
        if length and not advertised:
            start = offset + 1 if offset else first
            part = next(
                (p for p in parts if p["first"] == start and p["last"] == start + length - 1),
                None,
            )
            if offset and not part and length < len(wanted):
                raise TransferError("NOT_SEASON_PACK", "集号偏移与分段范围不符，请核对发行包", 422)
        if not part:
            part = title_part(title, collection)
    if not part:
        return collection
    return {**collection, "pack_part": part}


_paired_range = re.compile(
    r"(?<![a-z0-9])(\d{1,3})\s*\(\s*(\d{1,4})\s*\)\s*[-–~～至到]\s*(\d{1,3})\s*\(\s*(\d{1,4})\s*\)(?!\d)",
    re.IGNORECASE,
)


def _dual_span(spans):
    """两段等长的起止集号（如 01–24 与 73–96）视为同一季的季内编号与累计编号。"""
    if len(spans) != 2:
        return None
    (a1, b1), (a2, b2) = sorted(spans)
    if a1 < b1 and a2 > a1 and (b1 - a1) == (b2 - a2):
        return (a1, b1), (a2, b2)
    return None


def _labels(title):
    """The title without season ranges, dates, bit depths, resolutions and volume
    ranges, with the seasons and the episode ranges it names."""
    name = unicodedata.normalize("NFKC", title or "")
    advertised = seasons_in(name)
    name = _season_range.sub(" ", name)
    # Exclude dates, bit depths and resolutions from episode labels.
    name = re.sub(
        r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\b(?:8|10|12)[- ]bit\b|\[(?:480|720|1080|2160)\]",
        " ",
        name,
        flags=re.IGNORECASE,
    )
    name = _volumes.sub(" ", name)
    spans = []
    for a1, a2, b1, b2 in _paired_range.findall(name):
        lo1, hi1 = sorted((int(a1), int(a2)))
        lo2, hi2 = sorted((int(b1), int(b2)))
        if lo1 <= lo2:
            spans.append((lo1, lo2))
        if hi1 <= hi2:
            spans.append((hi1, hi2))
    if spans:
        name = _paired_range.sub(" ", name)
    spans.extend((int(a), int(b)) for a, b in _range.findall(name) if int(a) <= int(b))
    return name, advertised, spans


def episode_spans(title):
    return _labels(title)[2]


def has_episodes(title, *, allow_chapter_numbers=True):
    """电影搜索用。调用方先去掉章节范围；卷号、碟号由 _labels 排除。"""
    name, _, spans = _labels(title)
    # 电影标题里的「[02]」和「 - 02」也可能是章号，单凭它们不能认定为 TV。
    if allow_chapter_numbers:
        name = re.sub(r"[\[【]\s*\d{1,3}(?:v\d+)?\s*[\]】]", " ", _lone.sub(" ", name), flags=re.I)
    return bool(spans or _count.search(name) or _single.search(name))


def _part_evidence(title, collection):
    """``(status, "part", part)`` when the title covers one whole part of the season.

    A part is named either by its own episode numbers ("[29-38]") or by what releases
    call it — the season its ``label`` gives, or "Part 2" for the second part — counting
    from 01 or not ("S2 [01-10]", "S2 [29-38]", "2nd Season", "Part 2 [01-12]"). A count
    alone ("全10話") names no part.
    """
    targets = collection["targets"]
    seasons = {t["season"] for t in targets}
    if len(seasons) != 1:
        return None
    season = next(iter(seasons))
    wanted = {t["episode"] for t in targets}
    name, advertised, spans = _labels(title)
    if len(spans) > 1 or len(advertised) > 1:
        return None
    counts = _count.search(name)
    single = _single.search(_count.sub(" ", name) if counts else name) or _lone.search(
        unicodedata.normalize("NFKC", title or "")
    )
    parts = collection.get("parts") or []
    pointed, chosen = named_part(title, parts, season)
    if pinned := collection.get("pack_part"):
        if pointed and pinned != chosen:
            return None
        pointed, chosen = True, pinned
    for part in parts:
        first, last = part["first"], part["last"]
        if part.get("season") != season or not set(range(first, last + 1)) <= wanted:
            continue
        # A title that names a part is about that part and no other.
        if pointed and part != chosen:
            continue
        named = pointed
        if spans:
            start, end = spans[0]
            numbered = start <= first and last <= end and start != end
            local = named and (start, end) == (1, last - first + 1)
            if numbered or local:
                return "season", "part", part
            continue
        if single or not named:
            continue
        if counts and number(counts[1] or counts[2]) != last - first + 1:
            continue
        complete = counts or _complete.search(name)
        return ("season" if complete else "review"), "part", part
    return None


def _whole_evidence(title, collection):
    targets = collection["targets"]
    episodes = {t["episode"] for t in targets}
    seasons = {t["season"] for t in targets}
    name, advertised, spans = _labels(title)
    if advertised and not seasons.intersection(advertised):
        return "incompatible", "season"
    if len(seasons) > 1:
        # A single range/count cannot prove that all seasons are present. For a
        # season plus specials, apply the existing strict checks to the main run.
        regular = [t for t in targets if t["season"]]
        plain = _season_range.sub(" ", unicodedata.normalize("NFKC", title or ""))
        if len(seasons - {0}) == 1:
            state, reason = title_evidence(title, {**collection, "targets": regular})
            if state == "incompatible":
                return state, reason
        elif len(advertised) == 1 and not (seasons - {0}) <= advertised:
            return "incompatible", "season"
        elif _single.search(_range.sub(" ", plain)) and not _range.search(plain):
            return "incompatible", "episodes"
        return "review", "ambiguous"
    if len(advertised) > 1:
        return "review", "ambiguous"
    if len(spans) > 1:
        if dual := _dual_span(spans):
            first, last = dual[0]
            if all(first <= ep <= last for ep in episodes):
                exact = first == min(episodes) and last == max(episodes)
                return "season", "episodes" if exact else "wider"
        return "review", "ambiguous"
    if spans:
        first, last = spans[0]
        if first == last:
            return "incompatible", "episodes"
        if all(first <= ep <= last for ep in episodes):
            # 「wider」：范围盖住了这一季，但比这一季多（可能是同名的另一部或带了特典）。
            exact = first == min(episodes) and last == max(episodes)
            return "season", "episodes" if exact else "wider"
        # 续季只标累计集号（如 S04 [73-96]）时交由文件清单核对，不凭标题直接拒收。
        if (
            advertised
            and advertised == seasons
            and min(seasons) > 1
            and first > max(episodes)
            and (last - first + 1) == len(episodes)
        ):
            return "review", "ambiguous"
        # Some independent cours restart local numbering within their metadata season.
        if (
            (
                collection.get("link_source") and not advertised
                or (
                    min(episodes) > 1
                    and (not advertised or advertised <= seasons)
                    and re.search(r"(?<![a-z0-9])(?:part|cour)[ ._-]*\d|第\s*[1-9一二三四]\s*(?:クール|部分)", name, re.I)
                )
            )
            and first == 1
            and last >= len(episodes)
        ):
            return "review", "ambiguous"
        return "incompatible", "episodes"
    counts = _count.search(name)
    if counts:
        if _single.search(_count.sub(" ", name)):
            return "incompatible", "episodes"
        total = number(counts[1] or counts[2])
        if total < max(2, len(episodes)):
            return "incompatible", "episodes"
        return "season", "episodes" if total == len(episodes) else "wider"
    if _single.search(name):
        return "incompatible", "episodes"
    return ("season", "complete") if _complete.search(name) else ("review", "vague")


def title_summary(title, collection):
    """将标题推断单独归纳，与文件清单核对分开展示。"""
    if (collection.get("work") or {}).get("kind") == "movie":
        return None, ""
    verdict, cause = title_evidence(title, collection)
    if verdict is None:
        return None, ""
    _, advertised, spans = _labels(title)
    dual = _dual_span(spans)
    if dual:
        (a1, b1), (a2, b2) = dual
        span_text = f"第 {a1:02d}–{b1:02d} 集（累计 {a2}–{b2}）"
    elif spans:
        span_text = "、".join(f"第 {a:02d}–{b:02d} 集" for a, b in spans)
    else:
        span_text = ""
    if verdict == "season":
        if span_text:
            return verdict, f"标题判断：覆盖 {span_text}，以下以文件清单为准"
        return verdict, "标题判断：像是整季合集，以下以文件清单为准"
    if verdict == "review":
        if span_text:
            return verdict, f"标题判断：解析到 {span_text}（需核对清单），以下以文件清单为准"
        return verdict, "标题判断：未标明集数范围，以下以文件清单为准"
    detail = []
    if advertised:
        detail.append("季号第 " + "、".join(map(str, sorted(advertised))) + " 季")
    if span_text:
        detail.append("集数 " + span_text)
    extra = f"（解析为{'、'.join(detail)}）" if detail else ""
    return verdict, f"标题判断：与所选范围不符{extra}，以下以文件清单为准"


def require(title, collection):
    disposition, cause = title_evidence(title, collection)
    if disposition == "incompatible":
        _, advertised, spans = _labels(title)
        seasons = {t["season"] for t in collection["targets"]}
        episodes = {t["episode"] for t in collection["targets"]}
        if cause == "season" and advertised and seasons:
            raise TransferError(
                "NOT_SEASON_PACK",
                f"该发行包标注为第 {'、'.join(map(str, sorted(advertised)))} 季，"
                f"与所选第 {'、'.join(map(str, sorted(seasons)))} 季不符",
                422,
            )
        if spans and len(seasons) == 1 and episodes:
            parsed = "、".join(f"第 {a}–{b} 集" for a, b in spans)
            raise TransferError(
                "NOT_SEASON_PACK",
                f"该发行包标注的集数范围（{parsed}）与所选范围（第 {min(episodes)}–{max(episodes)} 集）不符",
                422,
            )
        raise TransferError(
            "NOT_SEASON_PACK", "该发行包标注的季或集数未覆盖所选整季", 422
        )


_video_suffixes = frozenset(VIDEO_SUFFIXES)


def is_video(name):
    return PurePosixPath(name.replace("\\", "/")).suffix.lower() in _video_suffixes


def manifest_status(paths, collection, *, release="", transfer_id=None):
    """Use only episode evidence from playable features, never their parent pack title."""
    paths = list(paths)
    if _combined(collection):
        return _combined_status(paths, collection, release, transfer_id)
    disposition = _manifest_status(
        paths, collection, release, transfer_id=transfer_id
    )
    if disposition == "incompatible" and needs_specials(
        paths, collection, release=release, transfer_id=transfer_id
    ):
        # An OVA series whose files say "OVA" while the provider lists a regular season.
        return "review"
    return disposition


def _combined(collection):
    return (collection.get("policy") or {}).get("season_pack") and len(
        {t["season"] for t in collection["targets"]}
    ) > 1


def _combined_status(paths, collection, release, transfer_id):
    wanted = {episode_key(t["season"], t["episode"]) for t in collection["targets"]}
    covered, ambiguous = _combined_coverage(paths, collection, release, transfer_id)
    missing = wanted - covered
    if not missing:
        return "season"
    if all(key.startswith("S00") for key in missing):
        # Never count a regular E01 as S00E01. Let the regular episodes publish
        # while unmatched specials remain outstanding in the library report.
        return "specials_pending"
    return "review" if ambiguous else "incompatible"


def _combined_coverage(paths, collection, release, transfer_id):
    """Match full season/episode pairs with the same mapper used at publication."""
    work = collection.get("work") or {"kind": "tv"}
    scope = {**collection, "work": work}
    wanted = {episode_key(t["season"], t["episode"]) for t in collection["targets"]}
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    continued = season_continuations(paths, scope, release)
    covered = set()
    ambiguous = False
    has_specials = any(k.startswith("S00") for k in wanted)
    arc_candidates = []
    for path in paths:
        if not is_video(path):
            continue
        assigned = mappings.get(f"{transfer_id}:{path}", mappings.get(path))
        if assigned is not None:
            continue
        if classify(path, 0 if has_specials else None, work) != "video":
            continue
        ev = episode_evidence(path, "", work=work, use_release_season=False)
        if ev.season is None:
            arc_candidates.append({"asset_id": f"{transfer_id}:{path}", "relative": path})
    arc_plan = plan_transfer_arcs(arc_candidates, scope, release=release)
    arc_dups = {
        k
        for arc in arc_plan.arcs
        if arc.get("reason") == "duplicate_target"
        for k in arc.get("paused_keys") or ()
    }
    for path in paths:
        if not is_video(path):
            continue
        aid = f"{transfer_id}:{path}"
        assigned = mappings.get(aid, mappings.get(path))
        if assigned is not None:
            keys = [assigned] if isinstance(assigned, str) else assigned
        elif aid in arc_plan.paused_videos:
            keys = []
            ambiguous = True
        elif aid in arc_plan.video_mappings:
            keys, _ = arc_plan.video_mappings[aid]
            if any(k in arc_dups for k in keys):
                keys = [k for k in keys if k not in arc_dups]
                ambiguous = True
        else:
            if classify(path, 0 if has_specials else None, work) != "video":
                continue
            keys, _ = source_keys(path, scope, release=release, continuations=continued)
            if has_specials and bonus_material(path, None, work) and any(
                not key.startswith("S00") for key in keys
            ):
                continue
            if not keys and not bonus_material(path, None, work):
                ambiguous = True
        if set(keys) <= wanted:
            covered.update(keys)
    return covered, ambiguous


def needs_specials(paths, collection, *, release="", transfer_id=None):
    """Whether the season is only complete when OVA and SP files count as episodes."""
    paths = list(paths)
    if _combined(collection):
        return False
    return (
        _manifest_status(paths, collection, release, transfer_id=transfer_id)
        not in (None, "season")
        and _manifest_status(
            paths, collection, release, specials=True, transfer_id=transfer_id
        )
        == "season"
    )


def covered_episodes(paths, collection, *, release=""):
    """这些文件里的正片对得上所选这一季的哪几集（和入库时同一套对集方法）。

    只看文件本身，不像 ``manifest_status`` 那样把「盖住了其中一段」也算整季。
    跨季片单返回空集。
    """
    if _combined(collection) or not collection.get("targets"):
        return set()
    return _coverage(list(paths), collection, release)[0]


def _coverage(paths, collection, release, specials=False, transfer_id=None):
    """``(集号, 从 01 数起的集号, 有没有认不出集号的正片)``：文件对上了所选季的哪几集。"""
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    season = collection["targets"][0]["season"]
    covered, relative, special = set(), set(), set()
    unknown = False
    running_pairs = []
    # "S2 [01]-[12]" after "S1 [01]-[12]" can be the second half of one long season.
    continued = season_continuations(paths, collection, release)
    for path in paths:
        # A file the user has already assigned needs no further evidence.
        if transfer_id is not None:
            assigned = mappings.get(f"{transfer_id}:{path}", mappings.get(path))
        else:
            assigned = mappings.get(path)
            if assigned is None:
                assigned = next(
                    (v for k, v in mappings.items() if k.endswith(":" + path)), None
                )
        if assigned is not None:
            for key in [assigned] if isinstance(assigned, str) else assigned:
                if match := re.fullmatch(r"S(\d+)E(\d+)", key):
                    if int(match[1]) == season:
                        covered.add(int(match[2]))
            continue
        path = PurePosixPath(unicodedata.normalize("NFKC", path).replace("\\", "/"))
        rel = str(path)
        work = collection.get("work")
        if path.suffix.lower() not in _video_suffixes or bonus_material(
            rel, 0 if specials else season, work
        ):
            continue
        evidence = episode_evidence(rel, release, work=work, use_release_season=False)
        if episode_title_conflicts(work, evidence.title_prefix, release, rel):
            continue
        # Files that name no season belong to the selected one.
        label = season if evidence.season is None else evidence.season
        target, offset = continued.get(label, (label, 0))
        if target != season:
            continue
        if evidence.numbers:
            mapped = [n + offset for n in evidence.numbers]
            if len(mapped) == 1 and len(evidence.running) == 1:
                running_pairs.append((mapped[0], evidence.running[0]))
            covered.update(mapped)
            if evidence.season is None:
                relative.update(evidence.numbers)
                if evidence.special:
                    special.update(evidence.numbers)
        else:
            unknown = True
    if bad := _inconsistent_running(running_pairs):
        covered -= bad
        unknown = True
    if season == 0 and relative:
        # 只收特别篇时，「01–13」多半是正篇：光有数字、又超出特别篇集数的不算特别篇。
        wanted = {t["episode"] for t in collection["targets"]}
        bare = relative - special
        if bare - wanted:
            covered, relative = covered - bare, relative - bare
    return covered, relative, unknown


def _manifest_status(paths, collection, release, specials=False, transfer_id=None):
    if not (collection.get("policy") or {}).get("season_pack"):
        return None
    targets = collection["targets"]
    season = targets[0]["season"]
    wanted = {t["episode"] for t in targets}
    covered, relative, unknown = _coverage(
        paths, collection, release, specials=specials, transfer_id=transfer_id
    )
    pinned = collection.get("pack_part")
    if pinned:
        span = set(range(pinned["first"], pinned["last"] + 1))
        # 已经明确指向别段的集号不能因另有一个文件无法识别而降级为可确认。
        if not span <= wanted or covered - span:
            return "incompatible"
        if covered == span:
            return "season"
        return "review" if unknown else "incompatible"
    if wanted <= covered:
        return "season"
    # A pack of one later season (or one cour) covers its own part of the selection.
    parts = collection.get("parts") or []
    pointed, chosen = named_part(release, parts, season)
    if any(
        part.get("season") == season
        and (part is chosen or not pointed)
        and (span := set(range(part["first"], part["last"] + 1))) <= wanted
        and span <= covered
        for part in parts
    ):
        return "season"
    # A verified split cour may restart episode numbering locally.
    if (
        collection.get("link_source")
        and min(wanted) > 1
        and set(range(1, len(wanted) + 1)) <= relative
    ):
        return "review"
    return "review" if unknown else "incompatible"


def select(collection, keys=None, offset=0, files=None):
    """把核对范围缩到这次选定的几集。``files`` 是逐个文件定下的集号，空字符串表示不入库。

    整季核对看的是整张片单；补一集、补几集、或者集号从 01 重新数的后半季，只看选定的集。
    """
    known = {target_key(t): t for t in collection["targets"]}
    keys = list(dict.fromkeys(keys or known))
    files = dict(files or {})
    if not set(keys) <= known.keys():
        raise TransferError("INVALID_INPUT", "所选的集不在这张片单里，请重新选择", 422)
    if not all(
        isinstance(name, str) and name and isinstance(key, str)
        and (not key or key in keys or _part_key(key) in keys)
        for name, key in files.items()
    ):
        raise TransferError("INVALID_INPUT", "文件只能对应所选的集，或者标为不入库", 422)
    order = {key: place for place, key in enumerate(known)}
    keys.sort(key=order.get)
    return {
        **{k: v for k, v in collection.items() if k != "pack_part"},
        "targets": [known[key] for key in keys],
        "library_targets": collection.get("library_targets") or collection["targets"],
        "selected": {"keys": keys, "offset": offset, "files": files},
    }


def _part_key(key):
    """「S01E02#1」是这一集的第 1 段；电影不这样写。"""
    found = re.fullmatch(r"(S\d+E\d+)#[1-9]\d?", key)
    return found and found[1]


def target_key(target):
    return target.get("key") or episode_key(target["season"], target["episode"])


def requested(collection, body):
    """按请求里的集号、偏移和文件对应缩小范围；没有这些的整季下载原样返回。"""
    keys, offset, files = body.get("target_keys"), body.get("episode_offset") or 0, body.get("files")
    if body.get("role") == "episode":
        wanted = files  # 单集下载本来就只有一集，用户定过文件时才需要记下来。
    else:
        wanted = keys or files or (offset and body.get("tier") != "web")
    if (
        not wanted
        or "selected" in collection
        or (collection.get("work") or {}).get("kind") == "movie"
    ):
        return collection
    if keys is not None and not (isinstance(keys, list) and all(isinstance(k, str) for k in keys)):
        raise TransferError("INVALID_INPUT", "所选的集无效，请重新选择", 422)
    if files is not None and not isinstance(files, dict) or len(files or {}) > 2000:
        raise TransferError("INVALID_INPUT", "文件与集号的对应无效", 422)
    if isinstance(offset, bool) or not isinstance(offset, int) or abs(offset) > 999:
        raise TransferError("INVALID_INPUT", "集号偏移须为 -999 到 999 之间的整数", 422)
    return select(collection, keys, offset, files)


def _inconsistent_running(pairs):
    """同一季带双编号的文件，累计号与季内集号的差值必须固定；返回差值不一致的集号。"""
    if len(pairs) < 2:
        return set()
    counts = defaultdict(int)
    for local, total in pairs:
        counts[total - local] += 1
    if len(counts) <= 1:
        return set()
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    # 若最高频差值不唯一，无法判定哪边正确，全部标为冲突。
    if ranked[0][1] == ranked[1][1]:
        return {local for local, _ in pairs}
    consensus = ranked[0][0]
    return {local for local, total in pairs if total - local != consensus}


def _published_keys(collection):
    return {
        row["key"]
        for row in (collection.get("report") or {}).get("rows") or ()
        if row.get("published") and row.get("key")
    }


def coverage(paths, collection, *, release="", transfer_id=None):
    """逐个文件列出对应哪一集，以及所选范围缺哪些集。入库时按同一套规则对集。

    ``state``：match 对上了；outside 是没选的集；duplicate 有别的文件也是这一集；unknown
    认不出；conflict 与文件名里的证据矛盾；ignored 用户定为不入库。
    """
    whole = {**collection, "targets": collection.get("library_targets") or collection["targets"]}
    scope = collection.get("selected") or {
        "keys": [target_key(t) for t in collection["targets"]], "offset": 0, "files": {}
    }
    wanted, work = set(scope["keys"]), collection.get("work")
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    regular = {t["season"] for t in collection["targets"]} - {0}
    bonus_season = 0 if any(key.startswith("S00") for key in wanted) else next(iter(regular), None)
    files, holders = [], defaultdict(list)
    for path in paths:
        if not is_video(path):
            continue
        assigned = mappings.get(f"{transfer_id}:{path}", mappings.get(path))
        chosen = confirmed_key(scope, path)
        if assigned is None and chosen is None and bonus_material(path, bonus_season, work):
            continue
        evidence = episode_evidence(path, release, work=work, use_release_season=False)
        if assigned is not None:
            keys, reason = [assigned] if isinstance(assigned, str) else list(assigned), "manual"
        else:
            keys, reason = scoped_keys(path, scope, whole, release=release)
        if not keys:
            state = "ignored" if reason in ("manual", "confirmed") else "unknown"
        elif reason == "confirmed" and _contradicts(path, chosen, evidence, whole):
            state = "conflict"
        else:
            state = "match" if set(keys) <= wanted else "outside"
        row = {
            "relative": path, "keys": keys, "state": state, "numbers": list(evidence.numbers),
            "running": list(evidence.running),
            "season": evidence.season, "special": evidence.special,
            "recap": evidence.is_decimal_or_recap, "confirmed": reason in ("manual", "confirmed"),
        }
        if len(keys) == 1:
            part = (
                confirmed_part(scope, path) if assigned is None
                else part_number(collection.get("decisions"), keys[0], f"{transfer_id}:{path}", path)
            )
            if part:
                row["part"] = part
        files.append(row)
        if state == "match":
            for key in keys:
                holders[key].append(row)
    # 校验同季双编号（如 01(73)–24(96)）差值是否固定，差值突变的标为 conflict。
    by_season = defaultdict(list)
    for row in files:
        if (
            row["state"] == "match"
            and not row["confirmed"]
            and len(row["keys"]) == 1
            and len(row["running"]) == 1
            and (m := re.fullmatch(r"S(\d+)E(\d+)", row["keys"][0]))
        ):
            by_season[int(m[1])].append((int(m[2]), row["running"][0], row))
    for entries in by_season.values():
        bad = _inconsistent_running([(ep, run) for ep, run, _ in entries])
        if bad:
            for ep, _, row in entries:
                if ep in bad:
                    row["state"] = "conflict"
                    key = row["keys"][0]
                    if key in holders and row in holders[key]:
                        holders[key].remove(row)
                        if not holders[key]:
                            holders.pop(key)
    for rows in holders.values():
        split = any(row.get("part") for row in rows)
        if whole_parts(row.get("part") for row in rows) if split else len(rows) == 1:
            continue
        for row in rows:
            row["state"] = "duplicate"
    published = _published_keys(collection)
    already_published = sorted(
        {
            k
            for f in files
            if f["state"] in ("match", "outside", "duplicate")
            for k in f["keys"]
            if k in published
        }
    )
    result = {
        "keys": scope["keys"],
        "offset": scope.get("offset") or 0,
        "files": files,
        "missing": [key for key in scope["keys"] if key not in holders],
        "already_published": already_published,
        "bonus_files": [],
    }
    if hint := _suggested_offset(files, collection["targets"], result):
        result["suggested_offset"] = hint
    return result


_ENCODING_RES = re.compile(r"(?<!\d)(2160|1080|720|480)[pi](?![a-z0-9])", re.I)
_ENCODING_CODEC = re.compile(r"(?<![a-z0-9])(AV1|HEVC|AVC|x265|x264|H\.?265|H\.?264)(?![a-z0-9])", re.I)
_ENCODING_DEPTH = re.compile(r"(?<![a-z0-9])(10|8|12)[- ]?bit|Hi10P|Ma10p(?![a-z0-9])", re.I)
_ENCODING_AUDIO = re.compile(r"(?<![a-z0-9])(FLAC|AAC|Opus|DTS(?:-HD)?|AC3|EAC3|TrueHD|LPCM)(?![a-z0-9])", re.I)
_GROUP_STRIP = re.compile(
    r"[\[【(（][^\]】)）]*(?:\d{3,4}[pi]|hevc|avc|av1|[xh]\.?26[45]|flac|aac|opus|dts|ac3|10[- ]?bit|"
    r"8[- ]?bit|hi10p|ma10p|bdrip|web[- ]?(?:dl|rip)|[a-f0-9]{8})[^\]】)）]*[\]】)）]"
    r"|(?<![a-z0-9])(?:\d{3,4}[pi]|hevc|avc|av1|[xh]\.?26[45]|flac|aac|opus|dts|ac3|10[- ]?bit|"
    r"8[- ]?bit|hi10p|ma10p|bdrip|web[- ]?(?:dl|rip))(?![a-z0-9])",
    re.I,
)


def _encoding_label(path):
    name = PurePosixPath(str(path).replace("\\", "/")).stem
    parts = []
    for pat in (_ENCODING_RES, _ENCODING_CODEC, _ENCODING_DEPTH, _ENCODING_AUDIO):
        if m := pat.search(name):
            parts.append(m.group(0))
    return " · ".join(dict.fromkeys(parts)) or None


def _content_group(path):
    stem = PurePosixPath(unicodedata.normalize("NFKC", str(path)).replace("\\", "/")).stem
    cleaned = _GROUP_STRIP.sub(" ", stem)
    cleaned = re.sub(r"[\s._-]+", " ", cleaned).strip(" -_.")
    return cleaned or stem


def movie_coverage(payload, collection, *, release=""):
    """电影发行包清单核对：区分纯音频、压缩包、正片多编码备选与礼仪/舞台问候等附加短片。"""
    scope = collection.get("selected") or {"keys": ["movie"], "offset": 0, "files": {}}
    work = collection.get("work") or {}
    sizes = dict(payload.file_sizes)
    base = {
        "keys": ["movie"],
        "offset": 0,
        "files": [],
        "missing": ["movie"],
        "already_published": [],
        "bonus_files": [],
    }
    if not payload.video_paths:
        if payload.audio_paths and not payload.archive_paths:
            return {
                **base,
                "content_kind": "audio",
                "ok": False,
                "message": f"文件清单仅含 {len(payload.audio_paths)} 个音频文件（原声或主题曲），不含正片视频",
            }
        if payload.archive_paths:
            return {
                **base,
                "content_kind": "archive",
                "ok": False,
                "message": f"文件清单仅含 {len(payload.archive_paths)} 个未解压压缩包，内容待核实",
            }
        return {
            **base,
            "content_kind": "empty",
            "ok": False,
            "message": "文件清单中没有可识别的视频文件",
        }

    files, bonus_files, active = [], [], []
    for path in payload.video_paths:
        chosen = confirmed_key(scope, path)
        encoding = _encoding_label(path)
        group = _content_group(path)
        size = sizes.get(path)
        if chosen is None and bonus_material(path, None, work):
            bonus_files.append(
                {
                    "relative": path,
                    "kind": bonus_kind(path, work) or "other",
                    "group": group,
                    "encoding": encoding,
                    "size_bytes": size,
                }
            )
            continue
        if chosen == "":
            state, keys = "ignored", []
        else:
            state, keys = "match", ["movie"]
        row = {
            "relative": path,
            "keys": keys,
            "state": state,
            "numbers": [],
            "running": [],
            "season": None,
            "special": False,
            "recap": False,
            "confirmed": chosen is not None,
            "encoding": encoding,
            "size_bytes": size,
            "variant_group": group,
        }
        files.append(row)
        if state == "match":
            active.append(row)

    if len(active) > 1:
        for row in active:
            row["state"] = "duplicate"
        msg = f"正片有 {len(active)} 种编码备选，请保留 1 个编码并排除其余版本"
        return {
            **base,
            "content_kind": "video",
            "files": files,
            "bonus_files": bonus_files,
            "missing": [],
            "ok": False,
            "message": msg,
        }
    if not active:
        return {
            **base,
            "content_kind": "video",
            "files": files,
            "bonus_files": bonus_files,
            "missing": ["movie"],
            "ok": False,
            "message": "清单里没有可用的电影正片（其余均为附加短片或已排除）",
        }
    return {
        **base,
        "content_kind": "video",
        "files": files,
        "bonus_files": bonus_files,
        "missing": [],
        "ok": True,
        "message": "",
    }


_SUBTITLE_CLAIM = re.compile(
    r"[简簡繁]{1,2}[体體中日英双雙]*(?:字幕)?|(?:内|內|外)[封挂掛嵌]|双语|雙語"
    r"|\b(?:CHS|CHT|GB|BIG5|JPSC|JPTC)(?:\b|(?=_))",
    re.I,
)


# An episode without its opening and ending credits, usually in a folder of its own.
_CREDITLESS = re.compile(r"(?<![a-z])(?:NC(?![a-z])|creditless)|无字幕?版|無字幕?版", re.I)


def _nearest(path, videos):
    """The videos in the folder closest to ``path``: the NC version of an episode often has
    the same file name in another folder."""
    parts = PurePosixPath(path).parent.parts

    def shared(video):
        found = 0
        for one, two in zip(parts, PurePosixPath(video).parent.parts, strict=False):
            if one != two:
                break
            found += 1
        return found

    best = max(map(shared, videos))
    return [v for v in videos if shared(v) == best]


def subtitle_files(videos, subtitles, title, work=None):
    """Which external subtitles in a listing belong to which video. The title's "简繁" is
    only a claim about the package: a video without a file of its own is not covered."""
    videos = [v for v in videos if is_video(v)]
    numbers = defaultdict(list)
    for video in videos:
        evidence = episode_evidence(video, "", work=work, use_release_season=False)
        if evidence.numbers and not bonus_material(video, None, work):
            numbers[evidence.season, evidence.special, tuple(evidence.numbers)].append(video)
    found, unmatched = defaultdict(list), []
    for path in subtitles:
        name = PurePosixPath(path)
        options = [v for v in videos if same_video_name(name.name, PurePosixPath(v))]
        if not options:
            evidence = episode_evidence(
                str(name.with_suffix(".mkv")), "", work=work, use_release_season=False
            )
            if evidence.numbers and not bonus_material(path, None, work):
                options = numbers[evidence.season, evidence.special, tuple(evidence.numbers)]
        if len(options) > 1:
            options = _nearest(path, options)
        if len(options) == 1:
            found[options[0]].append(path)
        else:
            unmatched.append(path)
    return {
        "claim": "、".join(dict.fromkeys(_SUBTITLE_CLAIM.findall(title))),
        "videos": [
            {
                "relative": video,
                "bonus": bool(bonus_material(video, None, work) or _CREDITLESS.search(video)),
                "languages": [language(path) for path in found[video]],
            }
            for video in videos
        ],
        "unmatched": unmatched,
    }


def _contradicts(path, key, evidence, collection):
    """用户定的集号和文件名明写的内容矛盾：小数集或总集篇定成了正篇，写明是正篇某一集的
    定成了特别篇，或者片名是另一部特别篇。"""
    if not key.startswith("S00"):
        return evidence.is_decimal_or_recap
    if evidence.season and evidence.numbers and not evidence.special:
        return True
    titled = special_by_title(path, collection["targets"], collection.get("work") or {})
    return bool(titled) and key not in titled


def _suggested_offset(files, targets, result):
    """发布集号从 01 重新数、所选却是后半季时，建议的集号偏移。"""
    numbers = {n for f in files if not f["special"] and f["season"] != 0 for n in f["numbers"]}
    episodes = {t["episode"] for t in targets}
    first = min(episodes)
    if (
        not result["missing"] or not numbers or min(numbers) != 1 or first == 1
        or len({t["season"] for t in targets}) != 1 or targets[0]["season"] == 0
        or episodes != set(range(first, max(episodes) + 1)) or max(numbers) > len(episodes)
        or result["offset"] == first - 1
    ):
        return None
    return first - 1


def describe(result):
    """核对没通过的原因，写明是哪几集、哪几个文件。"""
    files = result["files"]
    notes = []
    if result["missing"]:
        notes.append("缺 " + _names(result["missing"]))
    split = {k for f in files if f["state"] == "duplicate" and f.get("part") for k in f["keys"]}
    if split:
        notes.append(_names(sorted(split)) + " 的分段对不上，要从第 1 段起每段各一个文件")
    doubled = sorted({k for f in files if f["state"] == "duplicate" for k in f["keys"]} - split)
    if doubled:
        notes.append(_names(doubled) + " 有不止一个文件")
    outside = sorted({k for f in files if f["state"] == "outside" for k in f["keys"]})
    if outside:
        notes.append("文件里还有没选的 " + _names(outside))
    if clash := [f for f in files if f["state"] == "conflict"]:
        notes.append(
            "、".join(f"「{PurePosixPath(f['relative']).name}」与 {_names(f['keys'])} 不符" for f in clash[:3])
        )
    if unknown := [f for f in files if f["state"] == "unknown"]:
        recap = "（含小数集或总集篇）" if any(f["recap"] for f in unknown) else ""
        notes.append(f"{len(unknown)} 个文件认不出是哪一集{recap}")
    if result.get("already_published"):
        notes.append(f"其中 {_names(result['already_published'])} 已在媒体库中，属于重复内容")
    if result.get("suggested_offset"):
        notes.append(f"集号像是从 01 重新数的，可把集号偏移设为 {result['suggested_offset']}")
    return "，".join(notes)


def left_out(paths, collection, transfer_id=None):
    """用户在核对清单时定为不入库的视频。后来在片单里又指定过用途的不算。"""
    scope = collection.get("selected")
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    return {
        path for path in paths
        if scope and is_video(path) and confirmed_key(scope, path) == ""
        and path not in mappings and f"{transfer_id}:{path}" not in mappings
    }


def _names(keys):
    return "、".join(keys[:8]) + (f" 等 {len(keys)} 集" if len(keys) > 8 else "")


def settled(result):
    """所选的每一集都恰好有一个文件，其余文件都已经定为不入库。"""
    return not result["missing"] and all(f["state"] in ("match", "ignored") for f in result["files"])


def require_selected(paths, collection, *, release="", transfer_id=None):
    """按选定的几集核对清单：缺集、重复、多出来或认不出的文件，都要先由用户定下来。"""
    result = coverage(paths, collection, release=release, transfer_id=transfer_id)
    if settled(result):
        return result
    lacking = result["missing"] and all(
        f["state"] in ("match", "ignored", "outside") for f in result["files"]
    )
    raise TransferError(
        "NOT_SEASON_PACK" if lacking else "CHECK_SEASON_PACK",
        "文件清单与所选的集对不上：" + describe(result),
        422,
        coverage=result,
    )


def require_release(title, collection):
    """选定几集时，只拦标题明写着别的季的发行包；是哪几集由文件清单说了算。"""
    if any(key.startswith("S00") for key in collection["selected"]["keys"]):
        return
    seasons = {t["season"] for t in collection["targets"]}
    named = seasons_in(unicodedata.normalize("NFKC", title or ""))
    labels = {p.get("label") for p in collection.get("parts") or ()}
    if named and not named & (seasons | labels) and not collection["selected"]["offset"]:
        raise TransferError(
            "NOT_SEASON_PACK",
            "发行包标题写的是第 " + "、".join(map(str, sorted(named))) + " 季，和所选的集不符",
            422,
        )


def sole_feature(paths, collection, *, transfer_id=None):
    """目标和清单各只有一项时返回那个文件：确认覆盖和指定集号是同一件事，不必问两次。"""
    if len(collection["targets"]) != 1:
        return None
    files = coverage(paths, collection, transfer_id=transfer_id)["files"]
    return files[0]["relative"] if len(files) == 1 else None


def _hand_mapped(result, collection):
    """清单里的正片都由用户逐个指定了集号，就按指定的几集收，不再要求覆盖整季。"""
    known = {target_key(t) for t in collection["targets"]}
    kept = [f for f in result["files"] if f["keys"]]
    return (
        bool(kept)
        and all(f["confirmed"] and set(f["keys"]) <= known for f in kept)
        and all(f["state"] in ("match", "ignored") for f in result["files"])
    )


def require_manifest(
    paths,
    collection,
    confirmed=False,
    *,
    submitting=False,
    release="",
    transfer_id=None,
):
    paths = list(paths)
    if collection.get("selected"):
        require_selected(paths, collection, release=release, transfer_id=transfer_id)
        return
    disposition = manifest_status(
        paths, collection, release=release, transfer_id=transfer_id
    )
    if disposition != "incompatible" and (disposition != "review" or submitting or confirmed is True):
        return
    result = coverage(paths, collection, release=release, transfer_id=transfer_id)
    if _hand_mapped(result, collection):
        return
    if disposition == "incompatible":
        result["missing"] = _missing(paths, collection, release, transfer_id) or result["missing"]
        raise TransferError(
            "NOT_SEASON_PACK",
            "种子正片文件清单未覆盖所选整季：" + describe(result) + "。可以只收清单里有的集，或选择其他发行包",
            422,
            coverage=result,
        )
    # Once the task exists, unresolved filenames can be inspected against its
    # actual metadata. A vague release title alone never requires a declaration.
    raise TransferError(
        "CHECK_SEASON_PACK",
        "文件清单的集号或分季方式需要核对，请查看来源并确认覆盖整季"
        if len(collection["targets"]) > 1
        else "请核对清单里的文件是不是 " + target_key(collection["targets"][0]),
        422,
        coverage=result,
    )


def _missing(paths, collection, release, transfer_id):
    if _combined(collection):
        covered = _combined_coverage(paths, collection, release, transfer_id)[0]
    else:
        season = collection["targets"][0]["season"]
        covered = {
            episode_key(season, n)
            for n in _coverage(paths, collection, release, transfer_id=transfer_id)[0]
        }
    return [key for t in collection["targets"] if (key := target_key(t)) not in covered]


def _manual_single_key(rel, mappings, transfer_id=None):
    """从片单保存的 decisions.mappings 读取单集确认结果（支持 transfer_id:rel 与 rel）。"""
    if not isinstance(mappings, dict) or not mappings:
        return None
    val = mappings.get(f"{transfer_id}:{rel}") if transfer_id else None
    if val is None:
        val = mappings.get(rel)
    if val is None:
        return None
    if isinstance(val, list):
        if not val:
            return ""
        if len(val) == 1 and isinstance(val[0], str):
            return val[0]
        return tuple(str(k) for k in val)
    if isinstance(val, str):
        return val
    return None


def require_single_episode(
    paths,
    collection,
    target_key,
    *,
    episode_offset=0,
    release="",
    transfer_id=None,
):
    """Verify a single-episode RSS transfer contains exactly one main video matching target_key."""
    work = (collection or {}).get("work") or {}
    scope = (collection or {}).get("selected")
    mappings = ((collection or {}).get("decisions") or {}).get("mappings") or {}
    match = re.fullmatch(r"S(\d+)E(\d+)", str(target_key or ""))
    want_season = int(match[1]) if match else None
    want_ep = int(match[2]) if match else None

    videos = []
    for raw in paths:
        rel = str(PurePosixPath(unicodedata.normalize("NFKC", str(raw)).replace("\\", "/")))
        if not is_video(rel):
            continue
        chosen = confirmed_key(scope, rel)
        mapped = _manual_single_key(rel, mappings, transfer_id) if chosen is None else None
        if chosen == "" or mapped == "" or (
            chosen is None and mapped is None and bonus_material(rel, want_season, work)
        ):
            continue
        videos.append(rel)

    if not videos:
        raise TransferError(
            "NOT_SINGLE_EPISODE", "单集订阅任务未包含有效的正片视频文件", 422
        )
    if len(videos) != 1:
        raise TransferError(
            "NOT_SINGLE_EPISODE",
            f"单集订阅任务包含 {len(videos)} 个视频文件，已拒绝多集合集包",
            422,
        )

    if want_season is None or want_ep is None:
        return videos[0]
    if scope and confirmed_key(scope, videos[0]) == target_key:
        # 用户看过文件名、标题和日期后定的；和文件名明写的内容矛盾时仍然拦下。
        if collection.get("targets"):
            require_selected(paths, collection, release=release)
        return videos[0]

    offset = int(episode_offset or 0)
    fixed = bool(collection.get("season_fixed"))
    mapped = _manual_single_key(videos[0], mappings, transfer_id)
    if mapped is not None:
        if isinstance(mapped, tuple):
            raise TransferError(
                "NOT_SINGLE_EPISODE",
                f"已保存的映射包含多个集号（{'、'.join(mapped)}），无法匹配目标单集 {target_key}",
                422,
            )
        if mapped != target_key:
            raise TransferError(
                "NOT_SINGLE_EPISODE",
                f"已保存的映射指向 {mapped}，与目标 {target_key} 不符，请修改映射或核对目标集",
                422,
            )
        file_ev = episode_evidence(
            videos[0], "", default_season=want_season, work=work, use_release_season=False
        )
        if file_ev.numbers and not episode_matches(
            file_ev, want_season, want_ep, offset, collection.get("parts"), season_fixed=fixed
        ):
            actual_season = file_ev.season if file_ev.season is not None else want_season
            mapped_ep = int(file_ev.numbers[0]) + offset
            raise TransferError(
                "NOT_SINGLE_EPISODE",
                f"文件名明确标注为 S{actual_season:02d}E{mapped_ep:02d}，与已保存映射 {target_key} 冲突，请核对文件或调整偏移",
                422,
            )
        return videos[0]

    ev = episode_evidence(
        videos[0], release, default_season=want_season, work=work, use_release_season=False
    )
    if ev.is_decimal_or_recap:
        raise TransferError(
            "NOT_SINGLE_EPISODE", "单集视频为小数集或总集篇，已拦截", 422
        )
    if ev.numbers:
        if len(ev.numbers) != 1:
            raise TransferError(
                "NOT_SINGLE_EPISODE", "单集视频包含多集范围，与目标单集不符", 422
            )
        actual_season = ev.season if ev.season is not None else want_season
        mapped_ep = int(ev.numbers[0]) + offset
        if not episode_matches(
            ev, want_season, want_ep, offset, collection.get("parts"), season_fixed=fixed
        ):
            raise TransferError(
                "NOT_SINGLE_EPISODE",
                f"单集视频解析为 S{actual_season:02d}E{mapped_ep:02d}，与目标 {target_key} 不符",
                422,
            )
        return videos[0]

    if want_season == 0:
        # 特别篇常常只写片名：文件名或发行标题里的片名唯一对上这一集也算。
        specials = collection.get("targets") or []
        titled = special_by_title(videos[0], specials, work) or special_by_title(
            str(release).replace("/", " "), specials, work
        )
        if titled:
            if titled == [target_key]:
                return videos[0]
            raise TransferError(
                "NOT_SINGLE_EPISODE", f"片名对应的是 {titled[0]}，与目标 {target_key} 不符", 422
            )
    # Unnumbered single video file: require the torrent release title to prove target_key.
    rel_ev = episode_evidence(release, "", default_season=want_season, work=work)
    if episode_matches(
        rel_ev, want_season, want_ep, offset, collection.get("parts"), season_fixed=fixed
    ):
        return videos[0]
    raise TransferError(
        "NOT_SINGLE_EPISODE",
        f"无法确认单集视频文件对应目标 {target_key}",
        422,
    )
