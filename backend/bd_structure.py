"""Read episode/season evidence from BD release paths, before and after transfer."""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

NUMERAL = r"[0-9零〇一壱二弐貳贰两兩三参參四五六七八九十百]{1,8}"
_season = re.compile(
    rf"(?<![a-z0-9])s(?:eason[ ._-]*)?(\d{{1,2}})(?=e\d|[^a-z0-9]|$)|第\s*({NUMERAL})\s*(?:季|期|シリーズ)",
    re.IGNORECASE,
)
SEASON_RANGE = re.compile(
    r"(?<![a-z0-9])(?:s|seasons?\s+)(\d{1,2})\s*[-–~]\s*(?:s)?(\d{1,2})(?![a-z0-9])",
    re.IGNORECASE,
)


def number(label):
    if label.isdecimal():
        return int(label)
    digits = dict(zip("零〇一二两兩三四五六七八九", "0012223456789"))
    digits.update(dict(zip("壱弐貳贰参參", "122233")))
    total, pending = 0, ""
    for c in label:
        if c in "十百":
            total += int(pending or "1") * (10 if c == "十" else 100)
            pending = ""
        else:
            pending += digits[c]
    return total + int(pending or "0")


def seasons_in(text):
    seasons = {number(a or b) for a, b in _season.findall(text)}
    seasons.update(
        int(n)
        for n in re.findall(
            r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", text, re.IGNORECASE
        )
    )
    for first, last in SEASON_RANGE.findall(text):
        seasons.update(range(int(first), int(last) + 1))
    return seasons


_extra = re.compile(
    r"ノン(?:クレジット|テロップ)(?:op|ed|[・\s]*(?:オープニング|エンディング))|"
    r"(?:^|[\W_])(?:NCOP|NCED|OP|ED|PV|CM|IV(?=[ ._-]*\d)|MV|menu|trailers?|samples?|previews?|"
    r"creditless|opening|ending|interviews?|commentary|tokuten|特典映像|映像特典|"
    r"特典|花絮|特報|番宣|予告|预告|預告|片头|片頭|片尾)(?:[ ._-]*\d+[a-z]?)?(?:v\d+)?(?=$|[\W_])",
    re.IGNORECASE,
)
_special = re.compile(
    r"(?:^|[\W_])(?:SPs?|TVSP|OVA|OAD)(?:[ ._-]*\d+)?(?=$|[\W_])", re.IGNORECASE
)
_extra_directory = re.compile(
    r"(?:BD[ ._-]*)?(?:extras?|bonus(?:es)?)(?:[ ._-]*(?:material|videos?|disc|BD|DVD|\d+))*",
    re.IGNORECASE,
)


def bonus_material(label, season):
    # Release roots and archive names often advertise the *contents*: "TV + SP".
    # Only a member's own designation or a dedicated child folder identifies it as a bonus.
    parts = PurePosixPath(str(label).replace("\\", "/")).parts
    for index, part in enumerate(parts):
        if re.search(r"[+&]|附带|附帶|\b(?:with|and)\b", part, re.IGNORECASE):
            # Ignore only the trailing inclusion label, retain e.g. "Extras/TV + SP".
            part = re.split(
                r"\s*(?:[+&]|附带|附帶|\bwith\b|\band\b)\s*(?=(?:SPs?|specials?|OP|ED|OVA|OAD|extras?|bonus|tokuten)\b|特典|映像特典)",
                part,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
        name = (
            PurePosixPath(part).stem
            if re.search(r"\.[a-z0-9]{2,4}$", part, re.IGNORECASE)
            else part
        )
        if index == len(parts) - 1 and (episode := _scoped.search(name)):
            # Some releases append the episode's actual English title after its
            # key. "Opening Night" and "The Ending" are not credit sequences.
            tail = name[episode.end() :]
            if re.match(r"\s*[-–]\s*", tail) and not re.search(
                r"\b(?:clean|creditless|credits?|theme)\b", tail, re.IGNORECASE
            ):
                tail = re.sub(
                    r"\b(?:opening|ending)\b(?=\s+[a-z])|(?<=[a-z] )\b(?:opening|ending)\b",
                    "",
                    tail,
                    flags=re.IGNORECASE,
                )
                part = name[: episode.end()] + tail
        if _extra.search(part) or _extra_directory.fullmatch(name.strip("[]() ")):
            return True
        if season != 0 and (
            _special.search(part)
            or re.fullmatch(r"specials?(?:[ ._-]*\d+)?", name, re.IGNORECASE)
        ):
            return True
    return False


_technical = re.compile(
    r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\[(?:360|480|540|576|720|1080|2160)\]",
    re.IGNORECASE,
)
_scoped = re.compile(
    r"(?<![a-z0-9])(?:s(\d{1,3})[ ._-]*e|(\d{1,2})x)(\d{1,4})(?!\d|\.\d)", re.IGNORECASE
)
_continuation = re.compile(
    r"\s*([-–~～+&]?)\s*(?:s(\d{1,3})[ ._-]*e|(e(?:p)?)|(?<=[-–~～]))(\d{1,4})(?!\d)",
    re.IGNORECASE,
)
_tagged = re.compile(
    rf"(?<![^\W_])(?:ep(?:isode)?|e|\#)[ ._-]*(?P<ep>\d{{1,3}})(?:v\d+)?(?![^\W_]|\.\d)"
    rf"|第\s*(?P<cjk>{NUMERAL})\s*[集話话回]"
    r"|[\[【]\s*(?P<bracket>\d{1,3})(?:v\d+)?(?:\s*[-–~～]\s*(?P<last>\d{1,3}))?(?:\s+(?:end|fin))?\s*[\]】]"
    r"|(?:^|\s[-–]\s+)(?P<bare>\d{1,3})(?:v\d+)?(?=$|[ _\[(【]|\.(?!\d))",
    re.IGNORECASE,
)

# Unbracketed numbers are also used for discs, volumes, and numbered titles.
# Only strip recognizable release metadata and corroborate the remaining title.
_release_tail = re.compile(r"[ _.]*(?:\[([^\[\]]+)\]|\(([^()]+)\))$")
_technical_tag = re.compile(
    r"(?<![a-z0-9])(?:bd(?:rip|remux)?|blu[ ._-]?ray|(?:\d{3,4}x)?\d{3,4}[pi]?|"
    r"(?:x|h[.]?)26[45]|avc|hevc|av1|flac|aac|ac3|dts|hi10p|ma10p|\d{1,2}[ ._-]?bit|"
    r"pgs|(?:japanese|english|chinese)\s+subtitles?)"
    r"(?![a-z0-9])",
    re.IGNORECASE,
)
_crc = re.compile(r"(?:CRC(?:32)?[ _:=-]*)?[a-f\d]{8}", re.IGNORECASE)
_plain = re.compile(r"[ _.]+(\d{1,3})(?:v\d+)?$", re.IGNORECASE)
_subtitle_labels = re.compile(
    r"(?:\.(?:zh(?:[-_](?:cn|tw|hans|hant))?|chs|cht|scjp|tcjp|jpsc|jptc|sc|tc|jpn|eng|forced|sdh))+"
    r"(?:\.\[[^\[\]]+\])?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EpisodeEvidence:
    season: int | None = None
    numbers: tuple = ()
    reason: str = "MAPPING_REQUIRED"
    title_prefix: str = ""


def fold_title(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value)).casefold())


def work_names(work):
    return [
        work.get("title"),
        work.get("original_title"),
        work.get("english_title"),
        *(work.get("aliases") or []),
        *(work.get("romanized_titles") or []),
    ]


def _release_alias(aliases, candidate, release):
    # A pack may list several shows. Only an explicit bilingual title list
    # corroborates a new spelling, not an incidental occurrence elsewhere.
    for part in re.split(r"[\[\]()【】]", release or ""):
        fields = re.split(r"\s*[/／|｜]\s*", part)
        if len(fields) < 2:
            continue
        names = {
            fold_title(
                re.split(
                    r"\s+(?=\d{1,2}[- ]?bit\b|\d{3,4}[pi]\b|BDRip\b|BD-BOX\b)",
                    field,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0]
            )
            for field in fields
        }
        if candidate in names and names.intersection(aliases):
            return True
    return False


def episode_title_conflicts(work, prefix, release="", relative=""):
    aliases = {fold_title(n) for n in work_names(work or {}) if n}
    if not aliases:
        return False
    words = _season.sub("", re.sub(r"\[[^\]]*\]", "", prefix)).strip(" ._-")
    if words:
        if any(len(n) >= 2 and n in fold_title(words) for n in aliases):
            return False
        if re.fullmatch(
            r"(?:show|episodes?|ep|video|raw|bd|bdrip|本編|正片)", words, re.IGNORECASE
        ):
            return False
        return not _release_alias(aliases, fold_title(words), release)

    # [Group][Title][01] declares the work. A bare [01] may get that evidence
    # from its containing release directory. Generic directories say nothing.
    labels = re.findall(r"\[([^\]]+)\]", prefix)[1:]
    if not labels:
        parent = PurePosixPath(str(relative).replace("\\", "/")).parent.name
        if re.fullmatch(r"[ ._-]*(?:\[[^\]]+\][ ._-]*){2,}", parent):
            labels = re.findall(r"\[([^\]]+)\]", parent)[1:]
    titles = [
        t
        for t in labels
        if not (_technical_tag.match(t) or _crc.fullmatch(t) or _season.fullmatch(t))
    ]
    return bool(titles) and not any(
        fold_title(t) in aliases
        or fold_title(_season.sub("", t)) in aliases
        or _sequel_season(aliases, t)
        or _release_alias(aliases, fold_title(t), release)
        for t in titles
    )


def _sequel_season(aliases, title, primary_titles=()):
    # VCB series packs can label sibling seasons "Title", "Title II", "Title 3".
    # A number already in the work title (e.g. "魔王2099") supplies no season.
    title = re.sub(r"\[[^\]]*\]", "", title).strip(" ._-")
    match = re.fullmatch(
        r"(.+?)[ ._-]+(II|III|IV|V|VI|VII|VIII|IX|X|[2-9]|second|third|fourth)",
        title,
        re.IGNORECASE,
    )
    if not match:
        return None
    base, full = fold_title(match[1]), fold_title(title)
    if (
        base not in aliases
        or full in aliases
        and (full in primary_titles or base not in primary_titles)
    ):
        return None
    suffix = match[2].casefold()
    ordinals = {
        "ii": 2,
        "iii": 3,
        "iv": 4,
        "v": 5,
        "vi": 6,
        "vii": 7,
        "viii": 8,
        "ix": 9,
        "x": 10,
        "second": 2,
        "third": 3,
        "fourth": 4,
    }
    return int(suffix) if suffix.isdecimal() else ordinals[suffix]


def _plain_episode(stem, aliases, release):
    # E.g. "[Group]_Show_01v2_(1920x1080_Blu-ray_FLAC)_[DEADBEEF]".
    core = _subtitle_labels.sub("", stem).rstrip(" _.")
    while tail := _release_tail.search(core):
        tag = tail[1] or tail[2]
        if not (_technical_tag.search(tag) or _crc.fullmatch(tag)):
            break
        core = core[: tail.start()].rstrip(" _.")
    match = _plain.search(core)
    if not match or not aliases or match[1] in {"360", "480", "540", "576", "720"}:
        return None
    title = re.sub(r"\[[^\]]*\]", "", core[: match.start()]).strip(" ._-")
    if fold_title(re.sub(r"\[[^\]]*\]", "", core)) in aliases:
        return None
    # Parenthesized technical fields can be preceded by another numeric token
    # (e.g. "Vol. 01"). Require the complete prefix to name this actual work.
    base = _season.sub(" ", title).strip(" ._-")
    if fold_title(base) in aliases or _sequel_season(aliases, title):
        return match
    return (
        match if base and _release_alias(aliases, fold_title(base), release) else None
    )


def episode_evidence(
    relative, release="", default_season=None, *, work=None, use_release_season=True
):
    path = PurePosixPath(
        unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    )
    # Strip only the actual extension. Dots in titles and subtitle language labels are meaningful.
    stem = _technical.sub(lambda m: " " * len(m[0]), path.stem)
    aliases = {fold_title(n) for n in work_names(work or {}) if n}
    scoped = _scoped.search(stem)
    if scoped:
        season = int(scoped[1] or scoped[2])
        numbers = [int(scoped[3])]
        offset = scoped.end()
        while following := _continuation.match(stem, offset):
            sep, next_season, _, n = following.groups()
            end = int(n)
            if (next_season and int(next_season) != season) or not numbers[
                -1
            ] < end <= numbers[0] + 50:
                return EpisodeEvidence(reason="MAPPING_CONFLICT")
            if sep in ("-", "–", "~", "～"):
                numbers.extend(range(numbers[-1] + 1, end + 1))
            elif end == numbers[-1] + 1:
                numbers.append(end)
            else:
                return EpisodeEvidence(reason="MAPPING_CONFLICT")
            offset = following.end()
        if _scoped.search(stem, offset) or _tagged.search(stem, offset):
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        start, reason = scoped.start(), "explicit"
    else:
        matches = list(_tagged.finditer(stem))
        if matches and matches[0].start() == 0 and matches[0]["bare"]:
            # A numeric title prefix such as "91 Days" or "86" is not an episode.
            initial = matches[0]["bare"]
            if any(
                name.startswith(initial) and fold_title(stem).startswith(name)
                for name in aliases
            ):
                matches.pop(0)
        if len(matches) > 1:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        if matches:
            match = matches[0]
            first = number(
                next(match[k] for k in ("ep", "cjk", "bracket", "bare") if match[k])
            )
            last = int(match["last"] or first)
        elif match := _plain_episode(stem, aliases, release):
            first = last = int(match[1])
        else:
            return EpisodeEvidence()
        if not first <= last <= first + 50:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        numbers = list(range(first, last + 1))
        season, start, reason = None, match.start(), "season_directory"

    scopes = [s for part in (*path.parts[:-1], stem) if (s := seasons_in(part))]
    if use_release_season and release and (s := seasons_in(release)):
        scopes.append(s)
    if work:
        primary_titles = {
            fold_title(work[k])
            for k in ("title", "original_title", "english_title")
            if work.get(k)
        }
        for part in (*path.parts[:-1], stem[:start]):
            if sequel := _sequel_season(aliases, part, primary_titles):
                scopes.append({sequel})
    if season is not None:
        scopes.append({season})
    if scopes:
        common = set.intersection(*scopes)
        if len(common) != 1:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        season = common.pop()
    elif default_season is not None:
        season, reason = default_season, "selected_season"
    return EpisodeEvidence(season, tuple(numbers), reason, stem[:start])
