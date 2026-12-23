"""Conservative release-title checks for an entire selected TV season."""

import re
import unicodedata
from pathlib import PurePosixPath

from ..bd_structure import NUMERAL as _numeral
from ..bd_structure import SEASON_RANGE as _season_range
from ..bd_structure import (
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    number,
    seasons_in,
)
from ..media.arc_mapping import plan_transfer_arcs
from ..media.core import VIDEO_SUFFIXES, classify, episode_key, season_continuations, source_keys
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
    spans = [(int(a), int(b)) for a, b in _range.findall(name) if int(a) <= int(b)]
    return name, advertised, spans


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
    if len(spans) > 1 or len(advertised) > 1:
        return "review", "ambiguous"
    if spans:
        first, last = spans[0]
        if first == last:
            return "incompatible", "episodes"
        if all(first <= ep <= last for ep in episodes):
            # 「wider」：范围盖住了这一季，但比这一季多（可能是同名的另一部或带了特典）。
            exact = first == min(episodes) and last == max(episodes)
            return "season", "episodes" if exact else "wider"
        # Some independent cours restart local numbering within their metadata season.
        if (
            collection.get("link_source")
            and not advertised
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


def require(title, collection):
    disposition = status(title, collection)
    if disposition == "incompatible":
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
    """Validate full season/episode pairs with the same mapper used at publication."""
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
    missing = wanted - covered
    if not missing:
        return "season"
    if all(key.startswith("S00") for key in missing):
        # Never count a regular E01 as S00E01. Let the regular episodes publish
        # while unmatched specials remain outstanding in the library report.
        return "specials_pending"
    return "review" if ambiguous else "incompatible"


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
    covered, relative = set(), set()
    unknown = False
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
            covered.update(n + offset for n in evidence.numbers)
            if evidence.season is None:
                relative.update(evidence.numbers)
        else:
            unknown = True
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


def require_manifest(
    paths,
    collection,
    confirmed=False,
    *,
    submitting=False,
    release="",
    transfer_id=None,
):
    disposition = manifest_status(
        paths, collection, release=release, transfer_id=transfer_id
    )
    if disposition == "incompatible":
        raise TransferError(
            "NOT_SEASON_PACK", "种子正片文件清单未覆盖所选整季，请选择其他发行包", 422
        )
    # Once the task exists, unresolved filenames can be inspected against its
    # actual metadata. A vague release title alone never requires a declaration.
    if disposition == "review" and not submitting and confirmed is not True:
        raise TransferError(
            "CHECK_SEASON_PACK",
            "文件清单的集号或分季方式需要核对，请查看来源并确认覆盖整季",
            422,
        )


def require_single_episode(
    paths,
    collection,
    target_key,
    *,
    episode_offset=0,
    release="",
):
    """Verify a single-episode RSS transfer contains exactly one main video matching target_key."""
    work = (collection or {}).get("work") or {}
    match = re.fullmatch(r"S(\d+)E(\d+)", str(target_key or ""))
    want_season = int(match[1]) if match else None
    want_ep = int(match[2]) if match else None

    videos = []
    for raw in paths:
        rel = str(PurePosixPath(unicodedata.normalize("NFKC", str(raw)).replace("\\", "/")))
        if not is_video(rel):
            continue
        if bonus_material(rel, want_season, work):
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

    offset = int(episode_offset or 0)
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
        if not episode_matches(ev, want_season, want_ep, offset, collection.get("parts")):
            raise TransferError(
                "NOT_SINGLE_EPISODE",
                f"单集视频解析为 S{actual_season:02d}E{mapped_ep:02d}，与目标 {target_key} 不符",
                422,
            )
        return videos[0]

    # Unnumbered single video file: require the torrent release title to prove target_key.
    rel_ev = episode_evidence(release, "", default_season=want_season, work=work)
    if episode_matches(rel_ev, want_season, want_ep, offset, collection.get("parts")):
        return videos[0]
    raise TransferError(
        "NOT_SINGLE_EPISODE",
        f"无法确认单集视频文件对应目标 {target_key}",
        422,
    )
