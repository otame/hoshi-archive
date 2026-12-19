"""BD 和字幕包手动搜索的相关性判断。只决定展示顺序，不作为自动下载依据。"""

import re
import unicodedata

from ..bd_structure import fold_title, number, seasons_in, titles_of
from ..release_titles import name_patterns, names_work, published_before_airing, year_conflicts
from . import season_pack

ORDER = {"exact": 0, "possible": 1, "uncertain": 2, "conflict": 3}

_FINAL = re.compile(r"完[结結][篇編编]|kanketsu[ ._-]*hen|final[ ._-]+chapter", re.I)
_MOVIE = re.compile(r"[剧劇][場场]版|(?<![a-z])(?:movies?|gekijou?ban|eiga)(?![a-z])", re.I)
_SPECIAL = re.compile(
    r"(?<![a-z])(?:ova|oad|recap|gaiden)(?![a-z])|[总總総]集[篇編编]|外[传傳]", re.I
)
# 第 1–2 章、Dai 2 Shou、Chapters 1 & 2。单独的数字、季、卷、碟都不算章。
_NUM = r"(?:[0-9]{1,2}|[一二三四五六七八九十]{1,3})"
_PAIR = rf"({_NUM})(?:\s*([-–~至到+&、])\s*(?:第\s*)?({_NUM}))?"
_CHAPTER = re.compile(
    rf"第\s*{_PAIR}\s*(?:章|部分|部(?!曲))"
    rf"|(?<![a-z0-9])dai[ ._-]*{_PAIR}[ ._-]*sh(?:ou?|ō)(?![a-z])"
    rf"|(?<![a-z0-9])(?:chapters?|parts?|ch\.?)[ ._-]*{_PAIR}(?![a-z0-9])"
    rf"|(?:{_FINAL.pattern})[ ._-]*{_PAIR}(?![a-z0-9])",
    re.I,
)
_FIRST = re.compile(r"前[篇編编]|(?<![a-z])zenpen(?![a-z])", re.I)
_LAST = re.compile(r"[后後][篇編编]|(?<![a-z])kou?hen(?![a-z])", re.I)


def _text(value):
    return unicodedata.normalize("NFKC", value or "").replace("_", " ")


def parts_in(text):
    parts = set()
    for match in _CHAPTER.finditer(text):
        first, *pair = (n for n in match.groups() if n)
        parts.add(number(first))
        if pair:
            separator, last = pair
            parts.add(number(last))
            if separator in "-–~至到":
                parts.update(range(number(first), number(last) + 1))
    if _FIRST.search(text):
        parts.add(1)
    if _LAST.search(text):
        parts.add(2)
    return parts


def has_part(name):
    return bool(parts_in(_text(name)))


def series_name(name):
    """去掉章号、电影标记后再比对系列名，允许不同语言的章节写法。"""
    for marker in (_CHAPTER, _FINAL, _MOVIE, _FIRST, _LAST):
        name = marker.sub(" ", name)
    return name


class Matcher:
    def __init__(self, collection):
        self.collection = collection
        self.work = collection["work"]
        self.movie = self.work.get("kind") == "movie"
        self.patterns = name_patterns(self.work)
        self.seasons = {t.get("season") for t in collection.get("targets", [])}
        names = [_text(name) for name in titles_of(self.work)]
        self.names = {fold_title(name) for name in names}
        self.special = any(_SPECIAL.search(name) for name in names)
        self.movie_title = any(_MOVIE.search(name) for name in names)
        if self.movie:
            self.series = {
                key for name in names if len(key := fold_title(series_name(name))) >= 2
            }
            self.final = any(_FINAL.search(name) for name in names)
            # 以主标题为准，别名可能是整套电影的统称。
            self.parts = next((p for name in names if (p := parts_in(name))), set())

    def match(self, item):
        primary = self._match_title(item["title"], item)
        if not item.get("_titles"):
            return primary
        matches = [primary, *(self._match_title(t, item) for t in item["_titles"])]
        level, reason = min(matches, key=lambda m: ORDER[m[0]])
        if any(m[0] == "conflict" for m in matches):
            if level in {"exact", "possible"}:
                return "possible", "同一发行包的标题互相矛盾，请核对来源"
            return primary
        if level != primary[0]:
            reason = f"同一发行包的另一标题与目标相符（{reason}）"
        return level, reason

    def _match_title(self, title, item):
        text = _text(title)
        exact = names_work(text, self.work, patterns=self.patterns)
        if self.movie:
            level, reason = self._movie(text, exact)
        else:
            level, reason = self._tv(text, exact, item)
        if level in {"exact", "possible"} and not item.get("pack_part"):
            if published_before_airing(item, self.collection):
                return "uncertain", "发布时目标作品尚未上映或播完"
            if year_conflicts(text, self.collection):
                return "uncertain", "标题年份与目标作品不符"
        return level, reason

    def _movie(self, text, exact):
        parts = parts_in(text)
        final = bool(_FINAL.search(text))
        film = bool(_MOVIE.search(text)) or final
        # 去掉章节范围后再找集号，避免把「第1-2章」误作 TV 第 1–2 集。
        rest = _CHAPTER.sub(" ", text)
        seasons = seasons_in(rest)
        if seasons or season_pack.has_episodes(rest):
            if film and (not parts or self.parts & parts):
                return "possible", "同时标有剧集和电影，请核对合集"
            if seasons:
                return "conflict", "标注为 TV " + "、".join(f"第{s}季" for s in sorted(seasons))
            return "conflict", "标注了 TV 集数"
        if self.parts and parts and self.parts.isdisjoint(parts):
            return "conflict", "章节不符，仅标注第" + "、".join(map(str, sorted(parts))) + "章"
        if not self.special and _SPECIAL.search(text) and not (film or exact):
            return "conflict", "标注为 OVA、外传或总集篇"
        folded = fold_title(text)
        if not exact and not any(key in folded for key in self.series):
            # 发行组可能把长系列名简写成一个词。仅在另有电影或完结篇标记时采用，
            # 简称只给「可能匹配」，不能凭相同的章号把另一部电影排在前面。
            if film and any(
                word in key
                for word in re.findall(r"[a-z]{7,}|[\u4e00-\u9fff]{2,}", series_name(text).casefold())
                for key in self.series
            ):
                return "possible", "片名可能是简称，请核对电影版本"
            return "uncertain", "未能核实作品名"
        if self.parts:
            if not parts:
                if film:
                    return "possible", "未标明章节"
                return "uncertain", "只有系列名，无法确认章节"
            if parts != self.parts:
                return "possible", "合集包含目标章节，请核对文件"
            if self.final and not final and not exact:
                return "possible", "章节相符，未标明完结篇"
            return "exact", "片名和章节相符"
        if exact:
            return "exact", "片名相符"
        if film:
            return "possible", "系列名和电影标记相符"
        return "uncertain", "未能确认是目标电影"

    def _tv(self, text, exact, item):
        # 整季和并入同一季的续作已由 season_pack 核对，不再按字面季号排除。
        folded = fold_title(text)
        related = exact or any(len(key) >= 2 and key in folded for key in self.names)
        if item.get("pack_part"):
            if related:
                return "possible", "覆盖所选季的一部分"
            return "uncertain", "分段相符，未能核实作品名"
        seasons = seasons_in(text)
        if seasons and self.seasons and seasons.isdisjoint(self.seasons):
            return "conflict", "季号与所选季不符"
        if not seasons and not item.get("coverage") and 0 not in self.seasons:
            if _MOVIE.search(text) and not self.movie_title:
                return "conflict", "标注为剧场版"
            if _SPECIAL.search(text) and not self.special and not exact:
                return "uncertain", "可能是 OVA、外传或总集篇"
        if not seasons and any(s and s > 1 for s in self.seasons):
            return "uncertain", "未标明所选季"
        if exact and seasons:
            return "exact", "片名和季号相符"
        if exact:
            return "possible", "片名相符，未标明季号"
        if related:
            return "possible", "标题含有作品名，请核对版本"
        return "uncertain", "未能核实作品名"
