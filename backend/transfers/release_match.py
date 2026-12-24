"""发行包和字幕包手动搜索的相关性判断。只决定展示顺序，不作为自动下载依据。"""

import re

from ..bd_structure import bonus_kind, bonus_material, fold_title, seasons_in, titles_of
from ..release_titles import CHAPTER as _CHAPTER
from ..release_titles import FINAL as _FINAL
from ..release_titles import MOVIE as _MOVIE
from ..release_titles import (
    has_part,
    name_patterns,
    names_work_fragment,
    parts_in,
    published_before_airing,
    release_revision,
    series_name,
    strip_release_groups,
    title_match_fragment,
    year_conflict_detail,
)
from ..release_titles import plain_text as _text
from . import season_pack, sources

__all__ = ["ORDER", "Matcher", "has_part", "parts_in", "series_name"]

ORDER = {"exact": 0, "possible": 1, "uncertain": 2, "conflict": 3}

_WEB_TAG = re.compile(r"(?<![a-z0-9])web[- .]?(?:dl|rip)(?![a-z0-9])", re.I)
_SPECIAL = re.compile(
    r"(?<![a-z])(?:ova|oad|recap|gaiden)(?![a-z])|[总總総]集[篇編编]|外[传傳]", re.I
)
_TV_MIXED = re.compile(
    r"(?<![a-z0-9])tv(?![a-z0-9]|rip)|电视版|電視版|tv版|剧集|劇集", re.I
)
_BONUS_LABELS = {
    "manner": "观影礼仪短片",
    "greeting": "舞台问候",
    "preview": "预告或宣传片",
    "interview": "访谈或花絮",
    "credits": "无字幕片头片尾",
    "menu": "碟片菜单",
    "comic": "漫画短片",
    "recap": "总集篇或回顾",
    "short": "特典短片",
}


class Matcher:
    def __init__(self, collection):
        self.collection = collection
        self.work = collection["work"]
        self.movie = self.work.get("kind") == "movie"
        self.patterns = name_patterns(self.work)
        self.seasons = {t.get("season") for t in collection.get("targets", [])}
        self.raw_names = [_text(name) for name in titles_of(self.work)]
        self.names = {fold_title(name) for name in self.raw_names}
        self.special = any(_SPECIAL.search(name) for name in self.raw_names)
        self.movie_title = any(_MOVIE.search(name) for name in self.raw_names)
        self.tv_title = any(_TV_MIXED.search(name) for name in self.raw_names)
        if self.movie:
            self.raw_series = [
                cleaned
                for name in self.raw_names
                if len(fold_title(cleaned := " ".join(series_name(name).split()))) >= 2
            ]
            self.series = {fold_title(name) for name in self.raw_series}
            self.final = any(_FINAL.search(name) for name in self.raw_names)
            # 以主标题为准，别名可能是整套电影的统称。
            self.parts = next((p for name in self.raw_names if (p := parts_in(name))), set())

    def match(self, item):
        level, reason, _ = self.match_detail(item)
        return level, reason

    def match_fields(self, item):
        """返回影响本次匹配判断的具体字段，供界面比较原版、修订版与来源差异。"""
        text = _text(item.get("title") or "")
        body, group_text = strip_release_groups(
            text, item.get("groups"), keep_names=self.raw_names
        )
        fields = []
        if item.get("match_fragment"):
            fields.append(f"片名命中：{item['match_fragment']}")
        if rev := release_revision(body, self.work):
            fields.append(f"修订标记：{rev}")
        conflict, found_years, aired_years = year_conflict_detail(body, self.collection)
        if conflict:
            fields.append(
                f"年份不符：{'、'.join(map(str, sorted(found_years)))} ≠ {'、'.join(map(str, sorted(aired_years)))}"
            )
        elif found_years:
            fields.append(f"年份：{'、'.join(map(str, sorted(found_years)))}")
        if self.movie:
            if parts := parts_in(body):
                fields.append(f"章节：第{'、'.join(map(str, sorted(parts)))}章")
            if seasons := seasons_in(_CHAPTER.sub(" ", body)):
                fields.append(f"季号标记：{'、'.join(f'S{s:02d}' for s in sorted(seasons))}")
        if group_text and item.get("match_level") == "uncertain" and not item.get("match_fragment"):
            fields.append(f"仅组名命中：{group_text}")
        return fields

    def match_detail(self, item):
        primary = self._match_title(item["title"], item)
        if not item.get("_titles"):
            return primary
        matches = [primary, *(self._match_title(t, item) for t in item["_titles"])]
        level, reason, fragment = min(matches, key=lambda m: ORDER[m[0]])
        if any(m[0] == "conflict" for m in matches):
            if level in {"exact", "possible"}:
                return "possible", "同一发行包的标题互相矛盾，请核对来源", fragment
            return primary
        if level != primary[0]:
            reason = f"同一发行包的另一标题与目标相符（{reason}）"
        return level, reason, fragment

    def _match_title(self, title, item):
        text = _text(title)
        body, group_text = strip_release_groups(
            text, item.get("groups"), keep_names=self.raw_names
        )
        # 电影常直接写作「片名.年份.WEB-DL.1080p」，没有方括号分隔片名和片源。
        name = _WEB_TAG.sub(" ", body) if self.movie else body
        exact_hit = names_work_fragment(name, self.work, patterns=self.patterns)
        if self.movie:
            level, reason, fragment = self._movie(text, body, group_text, exact_hit)
        else:
            level, reason, fragment = self._tv(text, body, group_text, exact_hit, item)
        if level in {"exact", "possible"} and not item.get("pack_part"):
            conflict, found_years, aired_years = year_conflict_detail(body, self.collection)
            if conflict:
                f_txt = "、".join(map(str, sorted(found_years)))
                a_txt = "、".join(map(str, sorted(aired_years)))
                return "uncertain", f"标题年份（{f_txt}）与目标作品年份（{a_txt}）不符", fragment
            if published_before_airing(item, self.collection):
                return "uncertain", "发布时目标作品尚未上映或播完", fragment
        return level, reason, fragment

    def _movie(self, text, body, group_text, exact_hit):
        if sources.is_audio_release(body):
            return "conflict", "标注为主题曲或原声音乐，不含正片视频", None
        if sources.is_archive_release(body):
            return "uncertain", "压缩包内容未核实，请先检查文件清单", None
        if bonus_material(body, None, self.work):
            kind = bonus_kind(body, self.work)
            label = _BONUS_LABELS.get(kind, "附加短片")
            return "conflict", f"标注为{label}，非电影正片", None
        parts = parts_in(body)
        final = bool(_FINAL.search(body))
        film = bool(_MOVIE.search(body)) or final
        # 去掉章节范围后再找集号，避免把「第1-2章」误作 TV 第 1–2 集。
        rest = _CHAPTER.sub(" ", body)
        seasons = seasons_in(rest)
        mixed_tv = bool(not self.tv_title and _TV_MIXED.search(rest))
        if seasons or season_pack.has_episodes(rest) or mixed_tv:
            series_hit = exact_hit or title_match_fragment(body, self.raw_series)
            if film and (not parts or self.parts & parts):
                return "possible", "同时标有剧集和电影，请核对合集", series_hit
            if seasons:
                return "conflict", "标注为 TV " + "、".join(f"第{s}季" for s in sorted(seasons)), None
            return "conflict", "标注了 TV 集数", None
        if self.parts and parts and self.parts.isdisjoint(parts):
            return "conflict", "章节不符，仅标注第" + "、".join(map(str, sorted(parts))) + "章", None
        if not self.special and _SPECIAL.search(body) and not (film or exact_hit):
            return "conflict", "标注为 OVA、外传或总集篇", None
        series_hit = exact_hit or title_match_fragment(body, self.raw_series)
        if not series_hit:
            # 发行组可能把长系列名简写成一个词。仅在另有电影或完结篇标记时采用，
            # 简称只给「可能匹配」，不能凭相同的章号把另一部电影排在前面。
            if film and any(
                word in key
                for word in re.findall(r"[a-z]{7,}|[\u4e00-\u9fff]{2,}", series_name(body).casefold())
                for key in self.series
            ):
                return "possible", "片名可能是简称，请核对电影版本", None
            if group_text and any(
                key in fold_title(group_text) for key in self.series
            ):
                return "uncertain", f"关键词仅出现在字幕组名「{group_text}」中，未命中作品名", None
            return "uncertain", "未能核实作品名", None
        if self.parts:
            if not parts:
                if film:
                    return "possible", "未标明章节", series_hit
                return "uncertain", "只有系列名，无法确认章节", series_hit
            if parts != self.parts:
                return "possible", "合集包含目标章节，请核对文件", series_hit
            if self.final and not final and not exact_hit:
                return "possible", "章节相符，未标明完结篇", series_hit
            return "exact", "片名和章节相符", series_hit
        if exact_hit:
            rev = release_revision(body, self.work)
            if rev:
                return "exact", f"片名相符（修订版 {rev}）", exact_hit
            return "exact", "片名相符", exact_hit
        if film:
            return "possible", "系列名和电影标记相符", series_hit
        return "uncertain", "未能确认是目标电影", series_hit

    def _tv(self, text, body, group_text, exact_hit, item):
        # 整季和并入同一季的续作已由 season_pack 核对，不再按字面季号排除。
        hit = exact_hit or title_match_fragment(body, self.raw_names)
        related = bool(hit)
        if item.get("pack_part"):
            if related:
                return "possible", "覆盖所选季的一部分", hit
            return "uncertain", "分段相符，未能核实作品名", None
        seasons = seasons_in(body)
        if seasons and self.seasons and seasons.isdisjoint(self.seasons):
            return "conflict", "季号与所选季不符", None
        if not seasons and not item.get("coverage") and 0 not in self.seasons:
            if _MOVIE.search(body) and not self.movie_title:
                return "conflict", "标注为剧场版", None
            if _SPECIAL.search(body) and not self.special and not exact_hit:
                return "uncertain", "可能是 OVA、外传或总集篇", hit
        if not seasons and any(s and s > 1 for s in self.seasons):
            return "uncertain", "未标明所选季", hit
        if exact_hit and seasons:
            return "exact", "片名和季号相符", exact_hit
        if exact_hit:
            return "possible", "片名相符，未标明季号", exact_hit
        if related:
            return "possible", "标题含有作品名，请核对版本", hit
        if group_text and any(len(key) >= 2 and key in fold_title(group_text) for key in self.names):
            return "uncertain", f"关键词仅出现在字幕组名「{group_text}」中，未命中作品名", None
        return "uncertain", "未能核实作品名", None
