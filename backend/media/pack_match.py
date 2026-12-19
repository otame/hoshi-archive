"""手动查找字幕包。搜索词负责找帖，片单和附件名负责核对版本。"""

import re
import unicodedata
from functools import lru_cache
from pathlib import PurePosixPath

from opencc import OpenCC

from ..bd_structure import NUMERAL, fold_title, seasons_in, titles_of
from ..release_titles import names_work, year_conflicts
from ..transfers import release_match
from ..transfers.search import latin_title, title_cores
from .season_subtitles import title_terms

_HAN = re.compile(r"[\u4e00-\u9fff]+")
_SEASON = re.compile(
    rf"第\s*{NUMERAL}\s*[季期]|(?<![a-z0-9])(?:s(?:eason)?\s*\d{{1,2}}|\d{{1,2}}(?:st|nd|rd|th) season)\b",
    re.I,
)
_TAGS = re.compile(
    r"(?<![a-z0-9])(?:chs|cht|sc|tc|jpch|jpsc|jptc|jpn|zho|subs|web|[0-9a-f]{7,8})(?![a-z0-9])"
    r"|全季字幕|简繁|简体|繁体|双语|中日|简日|繁日|字幕",
    re.I,
)


@lru_cache(maxsize=2)
def _converter(direction):
    return OpenCC(direction)


@lru_cache(maxsize=4096)
def _simplify(text):
    text = unicodedata.normalize("NFKC", text).replace("_", " ")
    return _converter("t2s").convert(text) if _HAN.search(text) else text


def _spellings(text):
    yield text
    if _HAN.search(text):
        simple = _simplify(text)
        yield simple
        yield _converter("s2t").convert(simple)


def _base(name):
    name = re.sub(r"^(?:电影|映画)\s*", "", name)
    return " ".join(_SEASON.sub(" ", release_match.series_name(name)).split()).strip(" -:")


def _cores(names):
    """只用较长的连续汉字补搜，避免单独搜「剧场版」「完结篇」或章号。"""
    for name in names:
        yield from (word for word in _HAN.findall(_base(name)) if len(word) >= 4)


def _variants(names):
    # 长译名首尾各四个字都要相同，中间最多容许多两个字。
    return [
        re.compile(word[:4] + rf"[\u4e00-\u9fff]{{0,{len(word) - 6}}}" + word[-4:])
        for word in set(_cores(names)) if len(word) >= 9
    ]


def _terms(work, cores, seasons):
    names = titles_of(work)
    if not names:
        return []
    primary = names[0]
    # Discuz 只接收 40 字符。超长的分章电影保留带章号的后半段。
    first = primary[-40:] if release_match.has_part(primary) else primary
    terms = [first]
    alternate = list(dict.fromkeys(_spellings(first)))[1:]
    terms.extend(t for t in alternate if len(first) + 1 + len(t) <= 40)
    if len(seasons) == 1 and (season := next(iter(seasons))) and season > 1:
        base = _base(primary)
        if base and len(base) <= 36:
            terms.append(f"{base} S{season:02d}")
            if _HAN.search(base) and season <= 10:
                terms.append(f"{base} 第{'零一二三四五六七八九十'[season]}季")
    for core in _cores([primary]):
        terms.extend(_spellings(core))
        # 「学园校园偶像」与「学园学园偶像」之类的译名分歧。短词只用于
        # 召回，收到帖子后还会核对名称的后半段。
        if len(core) >= 9:
            terms.extend(_spellings(core[:4]))
    terms.extend([*alternate, *cores, *names[1:]])
    terms.extend([_base(primary), *title_terms(work)])
    return list(dict.fromkeys(t for t in terms if len(fold_title(t)) >= 2))


def _patterns(names):
    """拉丁字母按词边界匹配，避免 AIR 命中 Fairy 等标题。"""
    patterns = []
    for name in {fold_title(n) for n in names}:
        if len(name) < 2 or name in {"tv", "bd", "ova", "oad", "movie"}:
            continue
        start = r"(?<![a-z0-9])" if name[0].isascii() else ""
        end = r"(?![a-z0-9])" if name[-1].isascii() else ""
        patterns.append(re.compile(start + r"[\W_]*".join(name) + end, re.I))
    return patterns


def _target(work):
    target = dict(work)
    for key in ("title", "original_title", "english_title"):
        if target.get(key):
            target[key] = _simplify(target[key])
    for key in ("aliases", "romanized_titles"):
        target[key] = [_simplify(n) for n in target.get(key) or [] if isinstance(n, str)]
    if target.get("kind") == "tv":
        # 「作品 第二季」和「作品_S2」是同一个片名，季号仍由片单核对。
        names = titles_of(target)
        target["aliases"].extend(
            _SEASON.sub(" ", name).strip() for name in title_terms(target)
            if _SEASON.search(name) or name not in names
        )
    return target


class PackMatcher:
    def __init__(self, collection, keyword=""):
        work = collection["work"]
        # 手填关键词只改变检索范围。保留原片单的片名、类型、年份和季号。
        target = _target(work)
        self.matcher = release_match.Matcher({**collection, "work": target})
        query = {"title": keyword} if keyword else work
        names = [_simplify(name) for name in titles_of(query)]
        latin = title_cores(filter(latin_title, names), partial=False)
        self.terms = _terms(query, latin, self.matcher.seasons)
        self.patterns = _patterns([*names, *map(_base, names), *_cores(names), *latin])
        self.variants = _variants(titles_of(target))
        self.patterns.extend(_variants(names) if keyword else self.variants)

    def related(self, title):
        text = _simplify(title)
        return any(p.search(text) for p in self.patterns)

    def _translated_chapter(self, text):
        return (
            bool(self.matcher.parts)
            and self.matcher.parts == release_match.parts_in(text)
            and any(p.search(text) for p in self.variants)
            and not year_conflicts(text, self.matcher.collection)
        )

    def rank(self, title, archive=""):
        text = _simplify(title)
        if archive:
            label = _simplify(PurePosixPath(archive).stem)
            # 同帖可能有分季、分章的多个附件。不能让帖名掩盖附件明确写出的冲突。
            level, reason = self.matcher.match({"title": label})
            if level == "conflict":
                return level, "附件" + reason
            level, reason = self.matcher.match({"title": text})
            if level == "conflict":
                return level, reason
            text += " / " + label
        text = _TAGS.sub(" ", text)
        level, reason = self.matcher.match({"title": text})
        if level == "conflict":
            return level, reason
        if not self.matcher.movie:
            seasons = seasons_in(text)
            if not seasons and release_match.has_part(text):
                return "uncertain", "标有电影章节，请核对是否为剧集"
            if level == "possible" and not names_work(
                text, self.matcher.work, patterns=self.matcher.patterns
            ):
                return "uncertain", "只匹配到部分片名，请核对是否为同一作品"
            if level == "exact" and len(seasons) > 1:
                return "possible", "包含多季，请核对附件范围"
        elif level == "uncertain" and self._translated_chapter(text):
            return "possible", "片名译法相近，章节相符，请核对版本"
        return level, reason

    def score(self, title):
        """帖子的展示顺序，以及证据是否足以停止补搜。"""
        level, _ = self.rank(title)
        enough = level == "exact"
        if level == "possible":
            # 第一季经常省略季号。续季或分章电影不能由同系列的旧帖挡住。
            if self.matcher.movie:
                enough = self._translated_chapter(_simplify(title))
            else:
                enough = not any(s and s > 1 for s in self.matcher.seasons)
        return release_match.ORDER[level], enough
