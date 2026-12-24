"""Read episode/season evidence from BD release paths, before and after transfer."""

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath

NUMERAL = r"[0-9零〇一壱二弐貳贰两兩三参參四五六七八九十百]{1,8}"
_ordinal_season = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", re.IGNORECASE
)
_season = re.compile(
    rf"(?<![a-z0-9])s(?:eason(?:[ ._]+|-(?!\s))?)?(\d{{1,2}})(?=e\d|[^a-z0-9]|$)"
    rf"|第\s*({NUMERAL})\s*(?:季|期|シリーズ)",
    re.IGNORECASE,
)
SEASON_RANGE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?:s|seasons?\s+)(\d{1,2})\s*[-–~～]\s*(?:s|season[ ._-]*)(\d{1,2})"
    r"|seasons\s+(\d{1,2})\s*[-–~～]\s*(\d{1,2})"
    r"|(?:s|season[ ._-]*)(\d{1,2})(?:\s*[~～]\s*|[-–])(\d{1,2})(?!\s*[-–~～]\s*\d|v\d)"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)


def number(label):
    if label.isdecimal():
        return int(label)
    digits = {str(d): str(d) for d in range(10)}
    digits.update(dict(zip("零〇一二两兩三四五六七八九", "0012223456789")))
    digits.update(dict(zip("壱弐貳贰参參", "122233")))
    total, pending = 0, ""
    for c in label:
        if c in "十百":
            total += int(pending or "1") * (10 if c == "十" else 100)
            pending = ""
        else:
            pending += digits[c]
    return total + int(pending or "0")


def season_fragments(text):
    """Return ``(seasons, fragments)`` parsed from ``text``, keeping matched snippets."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    seasons = set()
    fragments = []
    masked = raw
    for match in _ordinal_season.finditer(raw):
        seasons.add(int(match[1]))
        fragments.append(match[0])
    if fragments:
        masked = _ordinal_season.sub(lambda m: " " * len(m[0]), masked)
    range_spans = []
    for match in SEASON_RANGE.finditer(masked):
        nums = [int(g) for g in match.groups() if g is not None]
        if len(nums) == 2 and nums[0] <= nums[1]:
            seasons.update(range(nums[0], nums[1] + 1))
            fragments.append(match[0])
            range_spans.append(match.span())
    if range_spans:
        chars = list(masked)
        for start, end in range_spans:
            chars[start:end] = [" "] * (end - start)
        masked = "".join(chars)
    for match in _season.finditer(masked):
        seasons.add(number(match[1] or match[2]))
        fragments.append(match[0])
    return seasons, list(dict.fromkeys(fragments))


def seasons_in(text):
    return season_fragments(text)[0]


_extra = re.compile(
    r"ノン(?:クレジット|テロップ)(?:op|ed|[・\s]*(?:オープニング|エンディング))|"
    r"(?:^|[\W_])(?:NCOP|NCED|OP|ED|PV|CM|MV|menu|trailers?|samples?|previews?|"
    r"creditless|opening|ending|interviews?|commentary|announcements?|teasers?|promo|tokuten|特典映像|映像特典|"
    r"特典|花絮|特報|番宣|予告|预告|預告|菜单|菜單|选单|選單|メニュー|"
    r"(?:无字幕|無字幕)?(?:片头|片頭|片尾)|(?:无字幕|無字幕)[ ._-]*(?:op|ed)|"
    r"マナー(?:講座|ムービー)|舞台(?:挨拶|あいさつ)|"
    r"观影礼仪|觀影禮儀|映前礼仪|映前禮儀|礼仪短片|禮儀短片|礼仪映像|禮儀映像|礼仪动画|禮儀動畫|"
    r"(?:cinema|theater|theatre|movie)?[ ._-]*(?:manner|etiquette)(?:[ ._-]*(?:movies?|videos?|shorts?|clips?|cms?|pvs?|spots?))?|"
    r"舞台问候|舞台問候|舞台致辞|舞台致辭|映后见面会|映後見面會|首映礼|首映禮|stage[ ._-]*greetings?)"
    # "NCOP映像", "予告編", "观影礼仪短片": CJK names join the kind of reel to its label.
    r"(?:映像|動画|ムービー|短片|动画|動畫|视频|視頻|讲座|講座|[編篇集])?(?:[ ._-]*\d+[a-z]?)?(?:v\d+)?(?=$|[\W_])",
    re.IGNORECASE,
)
# 漫画短片（Motion Comic、有声漫画）带着和正片一样的 01、02，不是正片的集。
_COMIC = (
    r"(?:manga|(?:motion|voice|video|digital)[ ._-]*comics?|"
    r"(?:动态|動態|有声|有聲)?(?:漫画|漫畫)|まんが|マンガ|(?:(?:モーション|ボイス)[・ ]?)?コミック)"
    r"(?:[ ._-]*(?:movies?|videos?|specials?|shorts?|映像|動画|动画|短片|[编編]))?"
)
_comic = re.compile(
    rf"(?:^|[\W_]){_COMIC}(?:[ ._-]*(?:第\s*)?\d+[话話集]?)?(?:v\d+)?(?=$|[\W_])", re.IGNORECASE
)
# 目录名只有「漫画」和季、卷、碟片这类说明时才算漫画目录；发行包的总目录常顺带写着附送漫画。
_comic_directory = re.compile(
    rf"(?:(?:bd|dvd|sps?|bonus|extras?|特典|tv|s(?:eason)?[ ._-]*\d+|vol(?:ume)?[ ._-]*\d+|\d+)[\W_]*)*"
    rf"(?:{_COMIC}|comics?)(?:[\W_]*(?:s(?:eason)?[ ._-]*\d+|vol(?:ume)?[ ._-]*\d+|\d+))*",
    re.IGNORECASE,
)
_leading_group = re.compile(r"^\s*[\[【]([^\]】]*)[\]】](?=.*[^\W\d_])")


def _comic_reel(parts, names):
    """文件名自己标着漫画，或者放在专门的漫画目录里。发布组名字里的 Manga 不算。"""
    folded = [unicodedata.normalize("NFKC", str(p)) for p in parts]
    if any(
        _comic_directory.fullmatch(mask_titles(p, names).strip("[]()【】 _-.")) for p in folded[:-1]
    ):
        return True
    stem = re.sub(r"\.[a-z0-9]{2,4}$", "", folded[-1], flags=re.IGNORECASE)
    group = _leading_group.match(stem)
    if group and not re.fullmatch(rf"\s*{_COMIC}[\s\d_.-]*", group[1], re.IGNORECASE):
        stem = stem[group.end() :]
    stem = mask_titles(stem, names)
    if episode := _scoped.search(stem) or _numbered_title.search(stem):
        # 集号后面接着的是这一集的标题：「S01E05 - The Manga Artist」是正片。
        tail = stem[episode.end() :]
        details = _release_details.search(tail)
        words = re.findall(r"[^\W\d_]+", _comic.sub(" ", tail[: details.start()] if details else tail))
        if any(w.casefold() not in _qualifiers for w in words):
            stem = stem[: episode.end()] + (tail[details.start() :] if details else "")
    return bool(_comic.search(stem))


_KINDS = (
    ("manner", r"观影礼仪|觀影禮儀|映前礼仪|映前禮儀|礼仪短片|禮儀短片|礼仪映像|禮儀映像|礼仪动画|禮儀動畫|"
               r"マナー(?:講座|ムービー)|(?<![a-z])(?:manner|etiquette)(?![a-z])"),
    ("greeting", r"舞台问候|舞台問候|舞台致辞|舞台致辭|映后见面会|映後見面會|首映礼|首映禮|"
                 r"舞台(?:挨拶|あいさつ)|(?<![a-z])stage[ ._-]*greetings?(?![a-z])"),
    ("recap", r"总集|總集|総集|回顾|回顧|振り返り|(?<![a-z])(?:recap|digest)(?![a-z])"),
    ("menu", r"菜单|菜單|选单|選單|メニュー|(?<![a-z])menu(?![a-z])"),
    ("interview", r"访谈|訪談|インタビュー|座谈|座談|(?<![a-z])(?:interviews?|commentary|talk|IV(?=\d))"),
    ("preview", r"予告|预告|預告|特報|番宣|(?<![a-z])(?:PV|CM|trailers?|teasers?|previews?|promo)(?![a-z])"),
    ("credits", r"片头|片頭|片尾|オープニング|エンディング|"
                r"(?<![a-z])(?:NC)?(?:OP|ED)(?![a-z])|(?<![a-z])(?:creditless|opening|ending)(?![a-z])"),
)


def bonus_kind(label, work=None):
    """附加视频大致是什么，给用户挑着保留或忽略：recap、menu、interview、preview、credits、
    comic（漫画短片）、short（独立短剧）；看不出来时为 None。"""
    names = titles_of(work)
    parts = PurePosixPath(str(label).replace("\\", "/")).parts
    if _comic_reel(parts, names):
        return "comic"
    text = unicodedata.normalize("NFKC", mask_titles("/".join(parts[-2:]), names))
    for kind, pattern in _KINDS:
        if re.search(pattern, text, re.IGNORECASE):
            return kind
    return "short" if in_shorts_directory(label) else None


_special = re.compile(
    r"(?:^|[\W_])(?:SPs?|TVSP|OVA|OAD)(?:[ ._-]*\d+)?(?=$|[\W_])", re.IGNORECASE
)
# "[IV01]" is an interview reel. "Overlord IV - 01" is the first episode of season four.
_interview = re.compile(
    r"(?:^|[\W_])IV\d{1,2}(?=$|[\W_])|(?:^|[\[(【])\s*IV[ ._-]*\d{1,2}(?=$|[\W_])",
    re.IGNORECASE,
)
_extra_directory = re.compile(
    r"(?:BD[ ._-]*)?(?:extras?|bonus(?:es)?)(?:[ ._-]*\d+)?(?:[ ._-]+(?:material|videos?|disc|BD|DVD|\d+))*",
    re.IGNORECASE,
)


def titles_of(work):
    return tuple(n for n in work_names(work or {}) if isinstance(n, str) and n)


@lru_cache(maxsize=512)
def _title_pattern(names):
    patterns = []
    for name in names:
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name))
        if len("".join(words)) >= 4:
            patterns.append(r"[\W_]*".join(map(re.escape, words)))
    if not patterns:
        return None
    patterns.sort(key=len, reverse=True)
    return re.compile(
        r"(?<![^\W_])(?:" + "|".join(patterns) + r")(?![^\W_])", re.IGNORECASE
    )


def mask_titles(text, names, fill=" "):
    """Blank out the work's own titles, so that words in them are not read as labels.

    Positions are kept. "Interviews with Monster Girls" and "Fluorite Eye's Song" would
    otherwise look like an interview reel and a lyrics track.
    """
    pattern = _title_pattern(tuple(names)) if names else None
    return pattern.sub(lambda m: fill * len(m[0]), text) if pattern else text


_numbered_title = re.compile(
    r"(?:(?:^|\s[-–]\s+)\d{1,3}(?:v\d+)?|[\[【]\s*\d{1,3}(?:v\d+)?\s*[\]】])\s+[-–]\s+(?=\S)",
    re.IGNORECASE,
)
_title_word = re.compile(
    r"(?<![^\W_])(?:opening|ending|interviews?|previews?|trailers?|samples?|menu)(?![^\W_])",
    re.IGNORECASE,
)
_release_details = re.compile(
    r"[\[(【]|(?<![a-z0-9])(?:\d{3,4}[pi]|BD(?:Rip|Remux)?|Blu[- .]?ray|WEB[- .]?(?:DL|Rip)"
    r"|[xh][. ]?26[45]|HEVC|AVC|AV1|FLAC|AAC|10[- ]?bit)(?![a-z0-9])",
    re.IGNORECASE,
)
# Words that only qualify a reel ("Next Episode Preview") and do not make it an episode title.
_qualifiers = frozenset(
    "web next episode ep tv bd dvd disc vol volume cast staff textless version ver jp "
    "japanese english chinese special bonus promo teaser main short long final".split()
)
_stopwords = frozenset("of the with a an to for in on at by from and or".split())


def _episode_title(tail):
    """Remove reel words that are part of a descriptive episode title, e.g. "The Interview"."""
    if re.search(r"\b(?:clean|creditless|credits?|theme)\b", tail, re.IGNORECASE):
        return tail
    details = _release_details.search(tail)
    body = tail[: details.start()] if details else tail
    words = [
        w.casefold() for w in re.findall(r"[^\W\d_]+", _title_word.sub(" ", body))
    ]
    meaningful = [w for w in words if w not in _stopwords]
    if not words or (meaningful and all(w in _qualifiers for w in meaningful)):
        return tail
    return _title_word.sub("", body) + tail[len(body) :]


_shorts_dir = re.compile(
    r"迷你[动動][画畫]|小[剧劇][场場]|ミニアニメ|ミニ劇場|"
    r"(?:mini|short)[ ._-]*anime|shorts?|番外篇?|特典[动動][画畫]|OVA|OAD|特[别別]篇",
    re.I,
)


def in_shorts_directory(label):
    path = PurePosixPath(unicodedata.normalize("NFKC", str(label)).replace("\\", "/"))
    return any(_shorts_dir.fullmatch(p.strip("[]()【】 ")) for p in path.parts[:-1])


def in_specials_directory(label):
    """Only a dedicated directory counts, not a release title advertising 'TV + SP'."""
    path = PurePosixPath(unicodedata.normalize("NFKC", str(label)).replace("\\", "/"))
    return in_shorts_directory(label) or any(
        part.strip("[]()【】 ").casefold() in {"sp", "sps", "special", "specials"}
        for part in path.parts[:-1]
    )


def bonus_material(label, season, work=None):
    if season != 0 and in_shorts_directory(label):
        return True
    names = titles_of(work)
    primary = tuple(
        (work or {}).get(k)
        for k in ("title", "original_title", "english_title")
        if (work or {}).get(k)
    )
    if _comic_reel(PurePosixPath(str(label).replace("\\", "/")).parts, names):
        # 元数据站把漫画短片列成特别篇、文件名又写明 S00Exx 时，按那一集收。
        numbered = _scoped.search(PurePosixPath(str(label).replace("\\", "/")).name)
        return not (season == 0 and numbered and numbered[1] and int(numbered[1]) == 0)
    # Release roots and archive names often advertise the *contents*: "TV + SP".
    # Only a member's own designation or a dedicated child folder identifies it as a bonus.
    parts = PurePosixPath(str(label).replace("\\", "/")).parts
    # A BD gallery can itself be an MKV. Keep it as a playable bonus, including
    # when looking for possible S00 episodes. A title containing "Images" alone
    # isn't sufficient evidence.
    if (
        len(parts) >= 2
        and parts[-2].casefold() in {"图集", "圖集", "gallery", "images"}
        and re.search(r"\[(?:images|gallery|图集|圖集)\]", parts[-1], re.I)
        and not _scoped.search(parts[-1])
    ):
        return True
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
        # A special or OVA marker is only part of the name when a primary title has it.
        marked = mask_titles(part, primary)
        # Preserve non-whitespace prefix for interview anchor checks so "Overlord IV - 01"
        # does not collapse to leading spaces + "IV - 01" when "Overlord" is masked.
        interview_part = mask_titles(part, names, fill="_")
        part = mask_titles(part, names)
        if index == len(parts) - 1:
            stem = mask_titles(name, names)
            if episode := _scoped.search(stem) or _numbered_title.search(stem):
                # Some releases append the episode's actual English title after its
                # key. "Opening Night" and "The Ending" are not credit sequences.
                part = stem[: episode.end()] + _episode_title(stem[episode.end() :])
                iv_stem = mask_titles(name, names, fill="_")
                interview_part = iv_stem[: episode.end()] + _episode_title(
                    iv_stem[episode.end() :]
                )
        if (
            _extra.search(part)
            or _interview.search(interview_part)
            or _extra_directory.fullmatch(name.strip("[]() "))
        ):
            return True
        if season != 0 and (
            _special.search(marked)
            or re.fullmatch(r"specials?(?:[ ._-]*\d+)?", name, re.IGNORECASE)
        ):
            return True
    return False


_technical = re.compile(
    r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\[(?:360|480|540|576|720|1080|2160)\]",
    re.IGNORECASE,
)
_known_ext = re.compile(
    r"\.(?:mkv|mp4|m4v|avi|m2ts|ts|webm|mov|wmv|asf|mpg|mpeg|mts|m2t|ogm|flv|rmvb|rm|divx|3gp"
    r"|ass|ssa|srt|sub|idx|sup|vtt|mka|flac|aac|ac3|eac3|ec3|ddp|dts|dtshd|dtsma|thd|truehd"
    r"|m4a|wav|w64|mp3|ape|tak|wv|ogg|opus|wma|tta|aiff|aif|torrent)$",
    re.IGNORECASE,
)
_TECH_DECIMAL_TAGS = frozenset(
    {
        "1.0",
        "2.0",
        "2.1",
        "3.0",
        "3.1",
        "4.0",
        "5.0",
        "5.1",
        "6.1",
        "7.1",
        "7.2",
        "23.97",
        "23.98",
        "23.976",
        "24.0",
        "24.00",
        "25.0",
        "29.97",
        "30.0",
        "50.0",
        "59.94",
        "60.0",
        "119.88",
        "120.0",
    }
)
_decimal_explicit = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,3}[ ._-]*e|ep(?:isode)?[ ._-]*|e[ ._-]*)(?P<val>\d{1,3}\.\d{1,2})(?:v\d{1,2})?(?!\d)"
    r"|第\s*(?P<cjk>\d{1,3}\.\d{1,2})\s*[集話话回]"
    r"|(?:^|\s[-–]\s+)(?P<bare>\d{1,3}\.\d{1,2})(?:v\d{1,2})?(?=$|[ _\[(【]|\.(?!\d))",
    re.IGNORECASE,
)
_decimal_bracket = re.compile(
    r"[\[【]\s*(?P<val>\d{1,3}\.\d{1,2})(?:v\d{1,2})?(?:\s+(?:总集篇|總集篇|総集編|recap|sp|special))?\s*[\]】]",
    re.IGNORECASE,
)
_recap_marker = re.compile(
    r"总集篇|總集篇|総集編|(?<![a-z0-9])recap(?![a-z0-9])",
    re.IGNORECASE,
)


def has_decimal_episode(text: str) -> bool:
    """Detect decimal episode markers (e.g. 07.5, S01E07.5, [12.5]) while ignoring audio/fps tags."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    if _decimal_explicit.search(raw):
        return True
    for m in _decimal_bracket.finditer(raw):
        val = m.group("val")
        # Normalize leading zeros like 05.1 -> 5.1 before checking technical tag table.
        whole, frac = val.split(".", 1)
        norm = f"{int(whole)}.{frac}"
        if norm not in _TECH_DECIMAL_TAGS:
            return True
    return False


def has_recap_marker(text: str) -> bool:
    """Detect recap / compilation markers without altering integer episode parsing."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return bool(_recap_marker.search(raw))
_scoped = re.compile(
    r"(?<![a-z0-9])(?:s(\d{1,3})[ ._-]*e|(\d{1,2})x)(\d{1,4})(?:v(\d{1,2}))?(?!\d|\.\d)",
    re.IGNORECASE,
)
_continuation = re.compile(
    r"\s*([-–~～+&]?)\s*(?:s(\d{1,3})[ ._-]*e|(e(?:p)?)|(?<=[-–~～]))(\d{1,4})(?:v(\d{1,2}))?(?!\d)",
    re.IGNORECASE,
)
_tagged = re.compile(
    rf"(?<![^\W_])(?:ep(?:isode)?|e|\#)[ ._-]*(?P<ep>\d{{1,3}})(?:v(?P<ep_rev>\d{{1,2}}))?"
    r"(?:\s*\(\s*(?P<ep_abs>\d{1,4})\s*\)(?:v(?P<ep_abs_rev>\d{1,2}))?)?(?![^\W_]|\.\d)"
    rf"|第\s*(?P<cjk>{NUMERAL})\s*[集話话回](?:\s*v(?P<cjk_rev>\d{{1,2}}))?"
    # "[09(57)]": the season's episode with the running number since season 1.
    r"|[\[【]\s*(?P<bracket>\d{1,3})(?:v(?P<bracket_rev>\d{1,2}))?"
    r"(?:\s*\(\s*(?P<absolute>\d{1,4})\s*\)(?:v(?P<absolute_rev>\d{1,2}))?)?"
    r"(?:\s*[-–~～]\s*(?P<last>\d{1,3})(?:v(?P<last_rev>\d{1,2}))?)?(?:\s*(?:end|fin|完))?\s*[\]】]"
    r"|(?:^|\s[-–]\s+)(?P<bare>\d{1,3})(?:v(?P<bare_rev>\d{1,2}))?"
    r"(?:\s*\(\s*(?P<bare_abs>\d{1,4})\s*\)(?:v(?P<bare_abs_rev>\d{1,2}))?)?(?=$|[ _\[(【]|\.(?!\d))"
    r"|(?<=[\s_])(?P<pair>\d{1,3})(?:v(?P<pair_rev>\d{1,2}))?"
    r"\((?P<pair_abs>\d{1,4})\)(?:v(?P<pair_abs_rev>\d{1,2}))?(?=$|[\s_\[(【]|\.(?!\d))",
    re.IGNORECASE,
)
_scoped_running = re.compile(r"\s*\(\s*(\d{1,4})\s*\)(?:v(\d{1,2}))?(?=$|[\s_\[(【]|\.(?!\d))", re.IGNORECASE)
_special_episode = re.compile(
    r"(?<![^\W_])(?:ova|oad|sp|tvsp)[ ._-]*(\d{1,3})(?:v(\d{1,2}))?(?:\s*[-–~～]\s*(\d{1,3})(?:v(\d{1,2}))?)?(?![^\W_]|\.\d)",
    re.IGNORECASE,
)
# 「[特別篇] - 02」：编号紧跟在特别篇标记后面，是特别篇自己的第 2 集。
# 「06 特别篇」的编号在前，仍按正篇的集号读。
_labelled_special = re.compile(
    r"(?:特[别別]篇|特別編|番外[篇編]?)(?:[^\w+&]|_)*第?\s*(\d{1,3})(?:v\d{1,2})?(?![\w.]*\d|\w)",
    re.IGNORECASE,
)
_standalone_rev = re.compile(r"[\[【(]\s*v(\d{1,2})\s*[\]】)]", re.IGNORECASE)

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
_plain = re.compile(r"(?<!\d)[ _.]+(\d{1,3})(?:v(\d{1,2}))?$", re.IGNORECASE)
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
    revision: int = 1
    is_decimal_or_recap: bool = False
    # The running number since season one, when a label also gives one: "[01(13)]".
    running: tuple = ()
    # The number came from a special's own label, such as "SP01" or "OVA 2".
    special: bool = False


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
        return not (
            _release_alias(aliases, fold_title(words), release)
            or _shortened_folder_title(aliases, words, relative, release)
        )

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


def _title_words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())


def _shortened_folder_title(aliases, words, relative, release=""):
    """A file that shortens the title its own folder spells out.

    "Komi-san S1 [01]" inside "[Group] Komi-san wa, Komyushou Desu. S1 [Ma10p_1080p]":
    the folder names this work, and the file keeps only the leading words of that name.
    """
    short = _title_words(words)
    if len("".join(short)) < 4:
        return False
    for part in PurePosixPath(str(relative).replace("\\", "/")).parts[:-1]:
        title = _season.sub(" ", re.sub(r"\[[^\]]*\]", " ", part))
        full = _title_words(title)
        if (
            len(full) > len(short)
            and full[: len(short)] == short
            and (
                fold_title(title) in aliases
                or _release_alias(aliases, fold_title(title), release)
            )
        ):
            return True
    return False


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
    base_no_year = re.sub(r"\s*[\(\[（](?:19[5-9]\d|20\d{2})[\)\]）]\s*$", "", base).strip(" ._-")
    if (
        fold_title(base) in aliases
        or (base_no_year and fold_title(base_no_year) in aliases)
        or _sequel_season(aliases, title)
    ):
        return match
    return (
        match if base and _release_alias(aliases, fold_title(base), release) else None
    )


def _parse_rev(*values):
    revs = [int(v) for v in values if v and str(v).isdecimal()]
    return max(1, max(revs)) if revs else 1


def _is_year_token(value):
    return 1950 <= value <= 2099


def _split_relative(relative, names):
    """Split a path into NFKC-normalized segments without breaking work titles like '1/2'."""
    raw = str(relative or "").replace("\\", "/")
    protected = raw
    if names:
        pattern = _title_pattern(tuple(names))
        if pattern:
            protected = pattern.sub(lambda m: m[0].replace("/", "\x00"), protected)
    protected = re.sub(r"(?<!\d)\d/\d(?=\s|$|[\]）)_-])", lambda m: m[0].replace("/", "\x00"), protected)
    if not _known_ext.search(raw):
        protected = re.sub(r"\s+/\s+", lambda m: m[0].replace("/", "\x00"), protected)
    parts = [
        unicodedata.normalize("NFKC", seg.replace("\x00", "/"))
        for seg in protected.split("/")
        if seg and seg != "."
    ]
    return parts or [""]


def episode_evidence(
    relative, release="", default_season=None, *, work=None, use_release_season=True
):
    names = titles_of(work)
    parts = _split_relative(relative, names)
    # Strip only a known media/subtitle extension. Dots in titles and decimal episode
    # labels like "Show - 07.5 [1080p]" must remain intact.
    leaf = parts[-1]
    ext_match = _known_ext.search(leaf)
    raw_stem = leaf[: ext_match.start()] if ext_match else leaf
    stem = _technical.sub(lambda m: " " * len(m[0]), raw_stem)
    masked_stem = mask_titles(stem, names) if names else stem
    aliases = {fold_title(n) for n in work_names(work or {}) if n}
    revision, running, special = 1, (), False
    scoped = _scoped.search(masked_stem)
    if scoped:
        season = int(scoped[1] or scoped[2])
        numbers = [int(scoped[3])]
        revision = _parse_rev(scoped[4])
        offset = scoped.end()
        if run_match := _scoped_running.match(masked_stem, offset):
            cand = int(run_match[1])
            if not _is_year_token(cand) and cand >= numbers[0]:
                running = (cand,)
                revision = max(revision, _parse_rev(run_match[2]))
                offset = run_match.end()
        while following := _continuation.match(masked_stem, offset):
            sep, next_season, _, n, cont_rev = following.groups()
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
            revision = max(revision, _parse_rev(cont_rev))
            offset = following.end()
        # "S00E01 - 第01集" 把同一个集号写了两遍，不是冲突；两个数不同时才分不清是哪一集。
        if _scoped.search(masked_stem, offset) or any(
            not m["cjk"] or m["last"] or m["absolute"] or [number(m["cjk"])] != numbers
            for m in _tagged.finditer(masked_stem, offset)
        ):
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        start, reason = scoped.start(), "explicit"
    else:
        matches = list(_tagged.finditer(masked_stem))
        if matches:
            # Drop tight 'pair' false positives like '720(2024)' or '10(2024)'.
            matches = [
                m
                for m in matches
                if not (
                    m["pair"]
                    and (
                        m["pair"] in {"360", "480", "540", "576", "720"}
                        or _is_year_token(int(m["pair_abs"]))
                    )
                )
            ]
        if matches and matches[0].start() == 0 and matches[0]["bare"]:
            # A numeric title prefix such as "91 Days" or "86" is not an episode.
            initial = matches[0]["bare"]
            if any(
                name.startswith(initial) and fold_title(stem).startswith(name)
                for name in aliases
            ):
                matches.pop(0)
        if len(matches) > 1:
            # [Group][86][01]: a bracketed number can be the title itself.
            titles = [
                m
                for m in matches[:-1]
                if m["bracket"] and not m["last"] and not m["absolute"]
            ]
            if len(titles) == len(matches) - 1 and all(
                fold_title(m["bracket"]) in aliases for m in titles
            ):
                matches = matches[-1:]
        if len(matches) > 1:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        if matches:
            match = matches[0]
            first = number(
                next(match[k] for k in ("ep", "cjk", "bracket", "bare", "pair") if match[k])
            )
            abs_raw = match["absolute"] or match["ep_abs"] or match["bare_abs"] or match["pair_abs"]
            if abs_raw and not _is_year_token(int(abs_raw)):
                if match["last"]:
                    # Never guess what a range like "[09(57)-10]" covers.
                    return EpisodeEvidence()
                # "[09(57)]", "- 01(73)", "01(73)" and "[57(09)]" pair the season's episode
                # with the running number since season one; the running number is never smaller.
                first, total = sorted((first, int(abs_raw)))
                running = (total,)
            last = int(match["last"] or first)
            revision = _parse_rev(
                match["ep_rev"],
                match["ep_abs_rev"],
                match["cjk_rev"],
                match["bracket_rev"],
                match["absolute_rev"],
                match["last_rev"],
                match["bare_rev"],
                match["bare_abs_rev"],
                match["pair_rev"],
                match["pair_abs_rev"],
            )
        elif match := _plain_episode(stem, aliases, release):
            first = last = int(match[1])
            revision = _parse_rev(match[2])
        else:
            specials = list(_special_episode.finditer(masked_stem))
            if len(specials) > 1:
                return EpisodeEvidence(reason="MAPPING_CONFLICT")
            if not specials:
                if has_decimal_episode(masked_stem) or has_recap_marker(masked_stem):
                    return EpisodeEvidence(
                        reason="DECIMAL_OR_RECAP", is_decimal_or_recap=True
                    )
                return EpisodeEvidence()
            match = specials[0]
            first = int(match[1])
            last = int(match[3] or first)
            revision = _parse_rev(match[2], match[4])
            special = True
        if not first <= last <= first + 50:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        numbers = list(range(first, last + 1))
        season, start, reason = None, match.start(), "season_directory"
        if first == last and not running:
            special = special or any(
                int(m[1]) == first for m in _labelled_special.finditer(masked_stem)
            )

    if revision == 1 and (rev_tag := _standalone_rev.search(stem[start:])):
        revision = _parse_rev(rev_tag[1])

    scopes = [s for part in (*parts[:-1], stem) if (s := seasons_in(part))]
    if use_release_season and release and (s := seasons_in(release)):
        scopes.append(s)
    if work:
        primary_titles = {
            fold_title(work[k])
            for k in ("title", "original_title", "english_title")
            if work.get(k)
        }
        for part in (*parts[:-1], stem[:start]):
            if sequel := _sequel_season(aliases, part, primary_titles):
                scopes.append({sequel})
    if season is not None:
        scopes.append({season})
    if season == 0:
        # A season's pack names its specials "S00E15": the pack's "S01" says which
        # season the pack is for, not which season these files belong to.
        scopes = [{0}]
    if scopes:
        common = set.intersection(*scopes)
        if len(common) != 1:
            return EpisodeEvidence(reason="MAPPING_CONFLICT")
        season = common.pop()
    elif default_season is not None:
        season, reason = default_season, "selected_season"
    return EpisodeEvidence(
        season, tuple(numbers), reason, stem[:start], revision, False, running, special
    )
