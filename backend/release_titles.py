"""发行包标题里的作品名和日期。BD 手动搜索与自动洗版共用这些证据。"""

import re
import unicodedata
from datetime import UTC, date, datetime, timedelta

from .bd_structure import NUMERAL, SEASON_RANGE, mask_titles, titles_of, work_names

_BRACKETS = re.compile(r"\[([^\[\]]*)\]|【([^【】]*)】|\(([^()]*)\)|（([^（）]*)）")
_BILINGUAL = re.compile(r"\s*[/／|｜]\s*")
# 出现这些之后的内容都是技术参数，不再当作名字看。
_HARD_TECH = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|4k|uhd|bd[- .]?(?:rip|remux|box)|blu[- .]?ray|"
    r"remux|hevc|avc|av1|[xh][. ]?26[45]|flac|aac|ac3|dts|opus|(?:8|10|12)[- ]?bit|hi10p|"
    r"ma10p|ma444)(?![a-z0-9])",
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


def names_work(title, work, *, patterns=None):
    """标题里是否有一段正好是这部作品的名字（后面只跟季号、集数或技术标记）。"""
    if patterns is None:
        patterns = name_patterns(work)
    if not patterns:
        return False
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
                    return True
    return False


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


def year_conflicts(title, collection):
    """标题里写了年份，但和这一季的播出年份对不上（多半是同名的另一部）。"""
    aired = _air_years(collection)
    found = title_years(title, collection)
    if not aired or not found:
        return False
    low, high = min(aired) - 1, max(aired) + 3
    return not any(low <= year <= high for year in found)


def _day(value):
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _last_aired(collection):
    """片单里最晚播出的一集是哪天；集都没有日期时退到作品的首播日。"""
    days = [
        _day(t.get("date") or t.get("air_date")) for t in collection.get("targets") or []
    ]
    days = [d for d in days if d]
    return max(days) if days else _day((collection.get("work") or {}).get("date"))


def published_before_airing(item, collection):
    """发行包发布时，片单里最后一集还没播出。不知道发布时间或播出日期时不判断。"""
    try:
        published = datetime.fromisoformat(str(item.get("published") or ""))
    except ValueError:
        return False
    if published.tzinfo:
        published = published.astimezone(UTC)
    aired = _last_aired(collection)
    return aired is not None and published.date() < aired - _AIRING_SLACK
