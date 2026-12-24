"""发行包标题里的作品名和日期。BD 手动搜索与自动洗版共用这些证据。"""

import re
import unicodedata
from datetime import UTC, datetime, timedelta

from .bd_structure import (
    NUMERAL,
    SEASON_RANGE,
    fold_title,
    mask_titles,
    number,
    titles_of,
    work_names,
)
from .release_groups import credited_groups, group_members, preferred_name
from .release_seasons import air_date

_BRACKETS = re.compile(r"\[([^\[\]]*)\]|【([^【】]*)】|\(([^()]*)\)|（([^（）]*)）")
_BILINGUAL = re.compile(r"\s*[/／|｜]\s*")
# 出现这些之后的内容都是技术参数，不再当作名字看。
_HARD_TECH = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|4k|uhd|bd[- .]?(?:rip|remux|box)|blu[- .]?ray|"
    r"hd[- .]?cam|cam[- .]?rip|hd[- .]?ts|telesync|telecine|"
    r"remux|hevc|avc|av1|[xh][. ]?26[45]|flac|aac|ac3|dts|opus|(?:8|10|12)[- ]?bit|hi10p|"
    r"ma10p|ma444)(?![a-z0-9])",
    re.IGNORECASE,
)
# 发行修订标记（如 v2 / rev2 / REPACK），与续集数字「2」分开解析。
_REVISION = re.compile(
    r"(?<![a-z0-9])(v\d{1,2}|rev[ ._-]?\d{1,2}|repack|proper)(?![a-z0-9])",
    re.IGNORECASE,
)
# 名字后面允许出现、但不算名字的内容。单独的数字不在其中：「作品名 2」是续作。
_NEUTRAL = re.compile(
    rf"(?<![a-z0-9])s(?:eason[ ._-]*)?\d{{1,2}}(?![a-z0-9])"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)\s+season\b"
    rf"|第\s*{NUMERAL}\s*(?:季|期|シリーズ)"
    rf"|\d{{1,3}}\s*[-–~～]\s*\d{{1,3}}"
    rf"|全\s*{NUMERAL}\s*[話话集回]|\b\d{{1,3}}\s+episodes\b"
    rf"|(?<!\d)(?:19|20)\d{{2}}(?!\d)"
    rf"|(?<![a-z0-9])(?:v\d{{1,2}}|rev[ ._-]?\d{{1,2}}|repack|proper)(?![a-z0-9])"
    rf"|(?<![a-z0-9])(?:tv|bd|dvd|fin|end|batch|the\s+complete\s+series|"
    rf"complete(?:\s+series)?|series)(?![a-z0-9])"
    # 特典只能跟在正片后面（「TV + SP」）；单独写 OVA / SP 的是另一个包。
    rf"|[+&＋]\s*(?:sps?|ovas?|oads?|specials?)(?![a-z0-9])"
    rf"|全集|合集|完结|完結|[tT][vV]全集",
    re.IGNORECASE,
)
_MOVIE_LEAD = re.compile(
    r"^(?:劇場版|剧场版|gekijou?ban|eiga|(?:the\s+)?movie)[\s:：._-]*", re.IGNORECASE
)
_MOVIE_TAIL = re.compile(
    r"(?<![a-z0-9])(?:the\s+)?movie(?![a-z0-9])|劇場版|剧场版", re.IGNORECASE
)
_YEAR = re.compile(r"(?<![0-9a-z])(19[5-9]\d|20\d{2})(?![0-9a-z])", re.IGNORECASE)
_RESOLUTION = re.compile(r"\d{3,4}x\d{3,4}", re.IGNORECASE)
# 元数据站记的是首播地的日期，发布站记的多是 UTC：留两天误差。BD 总在播出几个月后才出，
# 不会因为这两天误差放过一个不该要的包。
_AIRING_SLACK = timedelta(days=2)


FINAL = re.compile(r"完[结結][篇編编]|kanketsu[ ._-]*hen|final[ ._-]+chapter", re.I)
MOVIE = re.compile(r"[剧劇][場场]版|(?<![a-z])(?:movies?|gekijou?ban|eiga)(?![a-z])", re.I)
# 第 1–2 章、Dai 2 Shou、Chapters 1 & 2。单独的数字、季、卷、碟都不算章。
_NUM = r"(?:[0-9]{1,2}|[一二三四五六七八九十]{1,3})"
_PAIR = rf"({_NUM})(?:\s*([-–~至到+&、])\s*(?:第\s*)?({_NUM}))?"
CHAPTER = re.compile(
    rf"第\s*{_PAIR}\s*(?:章|部分|部(?!曲))"
    rf"|(?<![a-z0-9])dai[ ._-]*{_PAIR}[ ._-]*sh(?:ou?|ō)(?![a-z])"
    rf"|(?<![a-z0-9])(?:chapters?|parts?|ch\.?)[ ._-]*{_PAIR}(?![a-z0-9])"
    rf"|(?:{FINAL.pattern})[ ._-]*{_PAIR}(?![a-z0-9])",
    re.I,
)
FIRST = re.compile(r"前[篇編编]|(?<![a-z])zenpen(?![a-z])", re.I)
LAST = re.compile(r"[后後][篇編编]|(?<![a-z])kou?hen(?![a-z])", re.I)


def plain_text(value):
    return unicodedata.normalize("NFKC", value or "").replace("_", " ")


def release_revision(title, work=None):
    """提取发行修订标记（如 v2 / rev2 / REPACK），与续集数字和片名自有字符分开。"""
    text = plain_text(title)
    if work:
        text = mask_titles(text, titles_of(work))
    # 去掉片源技术参数里的偶发匹配（如 AV1 不会命中，但先去掉分辨率/编解码段更稳）。
    match = _REVISION.search(text)
    if not match:
        return None
    token = re.sub(r"[ ._-]+", "", match.group(1)).lower()
    return token.upper() if token in {"repack", "proper"} else token


def parts_in(text):
    parts = set()
    for match in CHAPTER.finditer(text):
        first, *pair = (n for n in match.groups() if n)
        parts.add(number(first))
        if pair:
            separator, last = pair
            parts.add(number(last))
            if separator in "-–~至到":
                parts.update(range(number(first), number(last) + 1))
    if FIRST.search(text):
        parts.add(1)
    if LAST.search(text):
        parts.add(2)
    return parts


def has_part(name):
    return bool(parts_in(plain_text(name)))


def series_name(name):
    """去掉章号、电影标记后再比对系列名，允许不同语言的章节写法。"""
    for marker in (CHAPTER, FINAL, MOVIE, FIRST, LAST):
        name = marker.sub(" ", name)
    return name


def _words(name):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(name)))


# 电影名后面跟着这些词时，前面那一截还是这部电影的叫法（「X The Movie」写成「X」）。
_MOVIE_WORDS = frozenset({"the", "movie", "gekijouban", "gekijoban", "eiga", "劇場版", "剧场版"})


def _movie_words(name):
    text = _MOVIE_LEAD.sub("", unicodedata.normalize("NFKC", name).strip())
    return [word.casefold() for word in _words(text)]


def movie_names(work):
    """电影的名字，去掉别名里只是系列名的那些。

    别名正好是这部电影另一个名字开头的一截、后面还有副标题（「ACCA13区監察課」之于
    「ACCA13区監察課 Regards」）时，它是系列名，TV 版的整季包也这样写。片名本身
    （title / original_title / english_title）照常保留。
    """
    names = [n for n in work_names(work) if isinstance(n, str) and n]
    own = {work.get(key) for key in ("title", "original_title", "english_title")}
    spelled = [_movie_words(n) for n in names]

    def series(name, words):
        return (
            name not in own
            and bool(words)
            and any(
                len(other) > len(words)
                and other[: len(words)] == words
                and not set(other[len(words) :]) <= _MOVIE_WORDS
                for other in spelled
            )
        )

    return [n for n, words in zip(names, spelled) if not series(n, words)]


_RECAP = re.compile(r"[总總総]集[篇編编]|sou?shuu?[ ._-]*hen", re.I)
_ORDINAL = re.compile(r"#\s*\d{1,2}(?!\d)")


def _film_subtitle(text):
    """去掉「劇場版」「総集編」「前編」「#1」这些标记后剩下的名字。"""
    return fold_title(_ORDINAL.sub(" ", _RECAP.sub(" ", series_name(plain_text(text)))))


def film_query(name):
    """从文件名里取出片名去元数据站搜：去掉各种括号、章节和电影标记。"""
    text = _BRACKETS.sub(" ", plain_text(name))
    return " ".join(_ORDINAL.sub(" ", _RECAP.sub(" ", series_name(text))).split()).strip(" -:")


def film_parts(work):
    """这部电影是第几章（前篇 1、后篇 2）；片名里没写时为空。"""
    return next((p for n in titles_of(work) if (p := parts_in(plain_text(n)))), set())


def other_chapter(work, name):
    """文件名写明的章节和这部电影的不是同一章。"""
    own, named = film_parts(work), parts_in(plain_text(name))
    return bool(own and named and own.isdisjoint(named))


def film_marked(name):
    """文件名带着电影、总集篇或前后篇这类标记。"""
    text = plain_text(name)
    return bool(MOVIE.search(text) or _RECAP.search(text) or parts_in(text))


def names_film(work, name):
    """文件名写的是不是这部电影，容许系列名和副标题之间夹着章号、前后篇。

    「劇場版総集編 ガールズバンドクライ #2 【後編】なぁ、未来。」就是
    「劇場版総集編 ガールズバンドクライ なぁ、未来。」。片名里去掉过标记的，文件名也得带
    电影或章节标记才算，免得同一个包里的 TV 集数（「作品名 - 01」）也当成电影。
    """
    marked = film_marked(name)
    rest = _film_subtitle(name)
    for title in movie_names(work):
        wanted = _film_subtitle(title)
        if len(wanted) < 2 or wanted not in rest:
            continue
        if marked or wanted == fold_title(title):
            return True
    return False


def name_patterns(work):
    patterns = []
    work = work or {}
    names = movie_names(work) if work.get("kind") == "movie" else work_names(work)
    for name in names:
        if not isinstance(name, str):
            continue
        words = _words(name)
        if len("".join(words)) < 2:
            continue
        # 拉丁字母的名字后面不能紧跟字母数字（Title ≠ Titles）；中日文名字后面常常
        # 不留空格直接写「第二季」，多出来的字交给 _neutral 判断。
        boundary = "" if ord(words[-1][-1]) >= 0x2E80 else r"(?![^\W_])"
        patterns.append(
            re.compile(
                r"[\W_]*" + r"[\W_]*".join(map(re.escape, words)) + boundary,
                re.IGNORECASE,
            )
        )
    return patterns


def _neutral(tail):
    """名字后面这一截是否只有季号、集数、年份这类不算名字的内容。"""
    hard = _HARD_TECH.search(tail)
    if hard:
        tail = tail[: hard.start()]
    tail = SEASON_RANGE.sub(" ", tail)
    tail = _NEUTRAL.sub(" ", tail)
    return not re.search(r"[^\W_]", tail)


def _segments(title):
    """标题里可能写着作品名的各段：括号外的文字，以及括号里的内容。"""
    text = unicodedata.normalize("NFKC", str(title or "")).replace("_", " ")
    inside = [next(p for p in m.groups() if p is not None) for m in _BRACKETS.finditer(text)]
    outside = _BRACKETS.sub("\n", text).split("\n")
    for chunk in [*outside, *inside]:
        # 整段也算一个候选：「Fate/stay night」里的斜杠不是双语分隔。
        for part in dict.fromkeys([chunk, *_BILINGUAL.split(chunk)]):
            part = part.strip(" \t-–._")
            if part:
                yield part


_TRAILING_GROUP = re.compile(
    r"((?:\]|\)|(?<![a-z\d])(?:BDRip|BluRay|HEVC|AV1|[xh]\.?26[45]|\d{3,4}p))[\s_]*)[-–][\s_]*([\w.-]+?)(?=(?:\.mkv|\.mp4)?$)",
    re.IGNORECASE,
)


def strip_release_groups(title, groups=None, *, keep_names=()):
    """把标题里的字幕组/压制组署名从作品名部分拆出来，返回 ``(正文, 组名片段)``。

    不改动原标题或 ``groups`` 列表（字幕组筛选仍照常工作）；如果括号里本身就是作品名，
    保留在正文里。
    """
    text = plain_text(title)
    keep = {fold_title(n) for n in keep_names if n}
    credits = list(groups) if groups else credited_groups(text)
    known = set()
    for credit in credits:
        known.update(group_members(credit))
        if norm := preferred_name(credit):
            known.add(norm)
    known.discard("")
    if not known:
        return text, ""
    removed = []

    def is_group_tag(content):
        inner = re.sub(r"[,，]\s*rev\d*$", "", content.strip(), flags=re.IGNORECASE)
        if not inner or fold_title(inner) in keep:
            return False
        members = group_members(inner)
        return bool(members) and members <= known

    def repl(match):
        content = next(p for p in match.groups() if p is not None)
        if is_group_tag(content):
            removed.append(content.strip())
            return " "
        return match.group(0)

    body = _BRACKETS.sub(repl, text)
    if suffix := _TRAILING_GROUP.search(body):
        if preferred_name(suffix[2]) in known and fold_title(suffix[2]) not in keep:
            removed.append(suffix[2].strip())
            body = body[: suffix.start()] + suffix[1] + body[suffix.end() :]
    return " ".join(body.split()), " / ".join(dict.fromkeys(removed))


def _is_latin_token(word):
    return all(ord(c) < 0x2E80 for c in word)


def title_match_fragment(text, candidates):
    """在 ``text`` 中查找候选片名并返回命中的原文片段。

    纯拉丁/短英文片名要求完整单词边界，避免把 ``SKY`` 误命中在 ``Skyline``
    之类的词里。
    """
    clean = plain_text(text)
    if not clean:
        return None
    ordered = sorted(
        (str(c) for c in candidates if isinstance(c, str) and c.strip()),
        key=lambda s: len(fold_title(s)),
        reverse=True,
    )
    for cand in ordered:
        words = _words(cand)
        joined = "".join(words)
        if len(joined) < 2:
            continue
        start_b = r"(?<![a-z0-9])" if _is_latin_token(words[0][0]) else ""
        end_b = r"(?![a-z0-9])" if _is_latin_token(words[-1][-1]) else ""
        pat = re.compile(
            start_b + r"[\W_]*".join(map(re.escape, words)) + end_b,
            re.IGNORECASE,
        )
        if match := pat.search(clean):
            return match.group(0).strip()
    return None


def names_work_fragment(title, work, *, patterns=None):
    """标题里是否有一段正好是这部作品的名字；命中时返回原文片段，否则为 None。"""
    if patterns is None:
        patterns = name_patterns(work)
    if not patterns:
        return None
    movie = (work or {}).get("kind") == "movie"
    for part in _segments(title):
        variants = [part]
        if movie and (lead := _MOVIE_LEAD.match(part)):
            variants.append(part[lead.end() :])
        for text in variants:
            for pattern in patterns:
                match = pattern.match(text)
                if not match:
                    continue
                tail = text[match.end() :]
                if movie:
                    tail = _MOVIE_TAIL.sub(" ", tail)
                if _neutral(tail):
                    return match.group(0).strip()
    return None


def names_work(title, work, *, patterns=None):
    """标题里是否有一段正好是这部作品的名字（后面只跟季号、集数或技术标记）。"""
    return names_work_fragment(title, work, patterns=patterns) is not None


def _air_years(collection):
    years = set()
    work_year = (collection.get("work") or {}).get("year")
    for target in collection.get("targets") or []:
        raw = str(target.get("date") or target.get("air_date") or "")[:4]
        if raw.isdecimal():
            years.add(int(raw))
    if not years and isinstance(work_year, int):
        years.add(work_year)
    elif not years and str(work_year or "").isdecimal():
        years.add(int(work_year))
    return years


def title_years(title, collection):
    text = _RESOLUTION.sub(" ", unicodedata.normalize("NFKC", str(title or "")))
    # 作品名里自带的数字（如「机甲 2087」）不是年份。
    text = mask_titles(text, titles_of(collection.get("work") or {}))
    return {int(y) for y in _YEAR.findall(text)}


def year_conflict_detail(title, collection):
    """返回 ``(是否年份冲突, 标题年份集合, 目标播出年份集合)``。"""
    aired = _air_years(collection)
    found = title_years(title, collection)
    if not aired or not found:
        return False, found, aired
    low, high = min(aired) - 1, max(aired) + 3
    return not any(low <= year <= high for year in found), found, aired


def year_conflicts(title, collection):
    """标题里写了年份，但和这一季的播出年份对不上（多半是同名的另一部）。"""
    return year_conflict_detail(title, collection)[0]


def _last_aired(collection):
    """片单里最晚播出的一集是哪天；集都没有日期时退到作品的首播日。"""
    days = (
        air_date(t.get("date") or t.get("air_date")) for t in collection.get("targets") or []
    )
    return max(filter(None, days), default=None) or air_date((collection.get("work") or {}).get("date"))


def _first_aired(collection, target_key=None):
    """单集或整季最早的播出日。"""
    targets = collection.get("targets") or []
    if target_key:
        for t in targets:
            if t.get("key") == target_key:
                day = air_date(t.get("date") or t.get("air_date"))
                if day is not None:
                    return day
    days = [
        d for t in targets if (d := air_date(t.get("date") or t.get("air_date"))) is not None
    ]
    return min(days) if days else air_date((collection.get("work") or {}).get("date"))


def published_before_target(item, collection, target_key=None, *, pack=False):
    """发布时间早于目标集或所选季的播出日期：返回 ``(冲突, 发布日期字符串, 播出日期字符串)``。"""
    try:
        published = datetime.fromisoformat(str(item.get("published") or ""))
    except ValueError:
        return False, "", ""
    if published.tzinfo:
        published = published.astimezone(UTC)
    aired = _last_aired(collection) if pack else _first_aired(collection, target_key)
    if aired is None:
        return False, "", ""
    pub_day = published.date()
    return pub_day < aired - _AIRING_SLACK, pub_day.isoformat(), aired.isoformat()


def published_before_airing(item, collection):
    """发行包发布时，片单里最后一集还没播出。不知道发布时间或播出日期时不判断。"""
    return published_before_target(item, collection, pack=True)[0]


# 另一个剪辑或放映版本：不是同一部片子的旧版，不能互相替换。
_EDITION = re.compile(
    r"director|extended|uncut|unrated|edition|remaster|sing[ ._-]*along|monochrome"
    r"|(?<![a-z0-9])(?:imax|4dx|3d)(?![a-z0-9])|(?<![a-z])ver(?:sion)?[ ._]*\d"
    r"|[导導]演|[剪编編]辑版|加长|加長|完全版|未删减|重制|黑白|ディレクターズ|応援",
    re.IGNORECASE,
)
_FILM_NUMBER = re.compile(
    r"(?:movie|film|gekijou?ban|劇場版|剧场版)[ ._-]*0*(\d{1,2})(?!\d)", re.IGNORECASE
)


# 章号单独放在括号里：「[系列名 完結編][02(Main Ver.)]」。只在片名本身分章时这样读。
_BRACKETED = re.compile(r"[\[【]\s*0*(\d{1,2})(?=\s*[\]】(（])")


def same_film(name, collection):
    """文件名说的就是片单这部电影的同一个版本。用来决定旧文件能不能删，拿不准就当不是。

    章节要一致（文件没写也不行），没有片名之外的「Movie 2」、导演剪辑版、对不上的年份；
    片名要么完整写着，要么是系列名加上同一章。
    """
    work = collection.get("work") or {}
    text = plain_text(name)
    own = film_parts(work)
    parts = parts_in(text) or (own and {int(n) for n in _BRACKETED.findall(text)})
    if parts != own or year_conflicts(text, collection):
        return False
    titles = [plain_text(title) for title in titles_of(work)]
    if _EDITION.search(text) and not any(_EDITION.search(title) for title in titles):
        return False
    numbers = set(_FILM_NUMBER.findall(text))
    if numbers and not numbers & {n for title in titles for n in _FILM_NUMBER.findall(title)}:
        return False
    if names_work(text, work):
        return True
    # 系列名加上同一章：只用自己写明了这一章的片名或别名，光有系列名的不算。
    rest = _film_subtitle(text)
    return bool(own) and any(
        parts_in(title) == own and len(series := _film_subtitle(title)) >= 2 and series in rest
        for title in titles
    )
