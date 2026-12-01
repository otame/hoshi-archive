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
from ..media.core import VIDEO_SUFFIXES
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
    if not (collection.get("policy") or {}).get("season_pack"):
        return None
    targets = collection["targets"]
    episodes = {t["episode"] for t in targets}
    seasons = {t["season"] for t in targets}
    name = unicodedata.normalize("NFKC", title or "")
    advertised = seasons_in(name)
    name = _season_range.sub(" ", name)
    if advertised and not seasons.intersection(advertised):
        return "incompatible"
    # Exclude dates, bit depths and resolutions from episode labels.
    name = re.sub(
        r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\b(?:8|10|12)[- ]bit\b|\[(?:480|720|1080|2160)\]",
        " ",
        name,
        flags=re.IGNORECASE,
    )
    name = _volumes.sub(" ", name)
    spans = [(int(a), int(b)) for a, b in _range.findall(name) if int(a) <= int(b)]
    if len(spans) > 1 or len(advertised) > 1:
        return "review"
    if spans:
        first, last = spans[0]
        if first == last:
            return "incompatible"
        if all(first <= ep <= last for ep in episodes):
            return "season"
        # Some independent cours restart local numbering within their metadata season.
        if (
            collection.get("link_source")
            and not advertised
            and first == 1
            and last >= len(episodes)
        ):
            return "review"
        return "incompatible"
    counts = _count.search(name)
    if counts:
        if _single.search(_count.sub(" ", name)):
            return "incompatible"
        return (
            "season"
            if number(counts[1] or counts[2]) >= max(2, len(episodes))
            else "incompatible"
        )
    if _single.search(name):
        return "incompatible"
    return "season" if _complete.search(name) else "review"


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
    disposition = _manifest_status(
        paths, collection, release, transfer_id=transfer_id
    )
    if disposition == "incompatible" and needs_specials(
        paths, collection, release=release, transfer_id=transfer_id
    ):
        # An OVA series whose files say "OVA" while the provider lists a regular season.
        return "review"
    return disposition


def needs_specials(paths, collection, *, release="", transfer_id=None):
    """Whether the season is only complete when OVA and SP files count as episodes."""
    paths = list(paths)
    return (
        _manifest_status(paths, collection, release, transfer_id=transfer_id)
        not in (None, "season")
        and _manifest_status(
            paths, collection, release, specials=True, transfer_id=transfer_id
        )
        == "season"
    )


def _manifest_status(paths, collection, release, specials=False, transfer_id=None):
    if not (collection.get("policy") or {}).get("season_pack"):
        return None
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    targets = collection["targets"]
    season = targets[0]["season"]
    wanted = {t["episode"] for t in targets}
    covered, relative = set(), set()
    unknown = False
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
        if evidence.season is not None and evidence.season != season:
            continue
        if evidence.numbers:
            covered.update(evidence.numbers)
            if evidence.season is None:
                relative.update(evidence.numbers)
        else:
            unknown = True
    if wanted <= covered:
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
