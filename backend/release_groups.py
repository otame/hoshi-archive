"""Release credits as written in BD titles. Episode identity is handled separately."""

import re
import unicodedata

GROUP_NAMES = (
    "VCB-Studio",
    "Moozzi2",
    "AI-Raws",
    "ANK-Raws",
    "Beatrice-Raws",
    "ReinForce",
    "Snow-Raws",
    "Kawaiika-Raws",
    "philosophy-raws",
    "U2-Rip",
    "Judas",
    "EMBER",
    "DBD-Raws",
    "Yousei-raws",
    "Coalgirls",
    "THORA",
    "Doki",
    "OZC",
    "UTW",
    "Commie",
)


def spelling(value):
    """A group name without case, spaces and separators, for comparing."""
    return re.sub(r"[\s_.-]+", "", unicodedata.normalize("NFKC", value).casefold())


_names = {spelling(name): name for name in GROUP_NAMES}
_names.update({"mozzi2": "Moozzi2", "ozcanime": "OZC"})
_tag = re.compile(r"\[([^\[\]]{1,120})\]|【([^【】]{1,120})】|\(([^()]{1,120})\)")
_joint = re.compile(r"\s*(?:[&+/×、|]|\s[xX]\s)\s*")
_revision = re.compile(r"[,，]\s*rev\d*$", re.IGNORECASE)
# 「…1080p-VCB-Studio.mkv」这样写在末尾的组名。前面要紧跟技术标签，才不会把作品名里的连字符当成它；
# 第 1 组是那个标签，第 2 组是组名。
TRAILING_GROUP = re.compile(
    r"((?:\]|\)|(?<![a-z\d])(?:BDRip|BluRay|HEVC|AV1|[xh]\.?26[45]|\d{3,4}p))[\s_]*)[-–][\s_]*([\w.-]+?)"
    r"(?=(?:\.(?:mkv|mp4|m2ts|ts|avi|webm|mka|ass|ssa|srt|zip|rar|7z|torrent))?$)",
    re.IGNORECASE,
)
_spec = re.compile(
    r"^(?:\d{1,4}(?:[-~]\d{1,4})?$|\d{3,4}[pi]\b|\d{3,4}x\d{3,4}\b|"
    r"S\d{1,2}(?:E\d+)?\b|E\d+\b|BD\b|BDRip\b|Blu[- ]?ray\b|HEVC\b|x26[45]\b|WEB[- ])",
    re.IGNORECASE,
)


def tag_members(tag):
    """The names in one bracket: its "rev" suffix dropped, a joint credit split apart."""
    return _joint.split(_revision.sub("", tag.strip()))


def canonical_name(value):
    """A known group in its usual spelling; a custom group as the user wrote it."""
    return _names.get(spelling(value), value.strip())


def preferred_name(value):
    """Normalize a known alias while preserving a user's custom release group."""
    return canonical_name(value).casefold()


def group_members(value):
    """The groups of a credit, a joint one such as 喵萌奶茶屋&LoliHouse split apart,
    each normalized as by preferred_name."""
    parts = _joint.split(unicodedata.normalize("NFKC", str(value or "")).strip())
    return {preferred_name(p) for p in parts if p.strip()}


def same_group(a, b):
    """Whether two credits share a group (a joint release counts for each member)."""
    return bool(group_members(a) & group_members(b))


def credited_groups(title):
    title = unicodedata.normalize("NFKC", title.strip())
    names = []
    for match in _tag.finditer(title):
        tag = next(part for part in match.groups() if part)
        for part in tag_members(tag):
            name = _names.get(spelling(part))
            if name and name not in names:
                names.append(name)
    if suffix := TRAILING_GROUP.search(title):
        name = _names.get(spelling(suffix[2]))
        if name and name not in names:
            names.append(name)
    if (
        not names
        and (prefix := re.match(r"[\[【]([^\]】]{1,100})[\]】]", title))
        and not _spec.match(prefix[1])
    ):
        names.append(prefix[1])
    return names
