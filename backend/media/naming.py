"""Names chosen in settings for TV show / movie folders and video files.

Show and movie folders use one of a few fixed formats. Episode and movie file names
are small Jinja2 templates, rendered in a sandbox that only allows variables, filters
and if blocks. The TV season folder (S01) and the file extension are always added here.

A work that already has files in the library keeps its folder, and a published video
keeps its file name (see workflow.build_plan), so changing the settings only affects
works and files organized afterwards.
"""

import json
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from jinja2 import StrictUndefined, TemplateError, UndefinedError, nodes
from jinja2.exceptions import SecurityError, TemplateSyntaxError
from jinja2.filters import FILTERS
from jinja2.sandbox import SandboxedEnvironment

from ..db import readonly_library
from .core import MediaError, clean_segment, episode_key, provider_tag

FOLDER_FORMATS = ("title", "title_year", "title_year_id")
DEFAULT_FOLDER_FORMAT = "title"
DEFAULT_EPISODE_TEMPLATE = (
    "{{season_episode}} - {{title}}{% if year %} ({{year}}){% endif %}"
)
DEFAULT_MOVIE_TEMPLATE = "{{title}}"
LEGACY_MOVIE_TEMPLATE = "{{title}}{% if year %} ({{year}}){% endif %}"
TEMPLATE_LIMIT = 500
# Room is left for the extension and subtitle suffixes such as ".zh-Hans.forced.ass".
STEM_LIMIT = 200


@dataclass(frozen=True)
class Naming:
    folder_format: str
    episode_template: str
    movie_folder_format: str = "title_year_id"
    movie_template: str = LEGACY_MOVIE_TEMPLATE
    # A work folder already in use, which takes precedence over the format.
    folder: str | None = None


# The layout before these settings existed: "Title (Year) {tmdb-ID}".
LEGACY_NAMING = Naming(
    "title_year_id",
    DEFAULT_EPISODE_TEMPLATE,
    "title_year_id",
    LEGACY_MOVIE_TEMPLATE,
)


def configured_naming(config):
    """Naming from settings. Saved settings always carry folder formats and templates
    (the defaults use title only for folders and movie files); a config without them
    keeps the original layout."""
    folder_format = config.get("tv_folder_format")
    template = config.get("tv_episode_template")
    movie_folder_format = config.get("movie_folder_format")
    movie_template = config.get("movie_file_template")
    return Naming(
        folder_format
        if folder_format in FOLDER_FORMATS
        else LEGACY_NAMING.folder_format,
        template
        if isinstance(template, str) and template.strip()
        else DEFAULT_EPISODE_TEMPLATE,
        movie_folder_format
        if movie_folder_format in FOLDER_FORMATS
        else LEGACY_NAMING.movie_folder_format,
        movie_template
        if isinstance(movie_template, str) and movie_template.strip()
        else LEGACY_MOVIE_TEMPLATE,
    )


def _year(work):
    year = str(work.get("year") or "")
    return year if re.fullmatch(r"\d{4}", year) else ""


def show_folder(work, folder_format):
    title = clean_segment(work.get("title") or work.get("original_title"))
    if folder_format == "title":
        return title
    year = _year(work)
    name = f"{title} ({year})" if year else title
    if folder_format == "title_year":
        return name
    tag = provider_tag(work)
    return name + (" {" + tag + "}" if tag else "")


# --- Episode template -------------------------------------------------------

_ALLOWED_NODES = (
    nodes.Output,
    nodes.TemplateData,
    nodes.If,
    nodes.Name,
    nodes.Const,
    nodes.Filter,
    nodes.Test,
    nodes.CondExpr,
    nodes.Compare,
    nodes.Operand,
    nodes.And,
    nodes.Or,
    nodes.Not,
    nodes.Concat,
    nodes.Add,
    nodes.Sub,
    nodes.Neg,
    nodes.Pos,
    nodes.Keyword,
)
# Filters whose output stays close to the size of their input.
_FILTERS = (
    "capitalize",
    "d",
    "default",
    "first",
    "format",
    "int",
    "last",
    "length",
    "lower",
    "replace",
    "string",
    "title",
    "trim",
    "truncate",
    "upper",
)
_WIDE_FORMAT = re.compile(r"%[-+ #0]*(?:\d{3,}|\*)|%[-+ #0]*\d*\.(?:\d{3,}|\*)")


def _format(value, *args, **kwargs):
    if _WIDE_FORMAT.search(str(value)):
        raise SecurityError("format 的宽度最多两位数")
    return FILTERS["format"](value, *args, **kwargs)


class _Sandbox(SandboxedEnvironment):
    def __init__(self):
        super().__init__(undefined=StrictUndefined, autoescape=False)
        self.filters = {name: FILTERS[name] for name in _FILTERS}
        self.filters["format"] = _format
        self.globals = {}


_ENV = _Sandbox()

TEMPLATE_VARIABLES = (
    ("title", "作品标题"),
    ("original_title", "原名"),
    ("year", "年份，没有时为空"),
    ("tmdbid", "TMDB ID，没有时为空"),
    ("season", "季号（数字）"),
    ("episode", "集号（数字），合并集为第一集"),
    ("end_episode", "合并集的最后一集，单集时与 episode 相同"),
    ("season_episode", "季集编号，如 S01E03、S01E01-E02"),
    ("episode_title", "单集标题，没有时为空"),
)
MOVIE_TEMPLATE_VARIABLES = (
    ("title", "作品标题"),
    ("original_title", "原名"),
    ("year", "年份，没有时为空"),
    ("tmdbid", "TMDB ID，没有时为空"),
)


def _template_error(message):
    return MediaError("NAMING_TEMPLATE", "文件名模板" + message)


@lru_cache(maxsize=32)
def _compiled(source):
    if len(source) > TEMPLATE_LIMIT:
        raise _template_error(f"不能超过 {TEMPLATE_LIMIT} 个字符")
    try:
        tree = _ENV.parse(source)
        for node in tree.find_all(nodes.Node):
            if not isinstance(node, _ALLOWED_NODES):
                raise _template_error("只支持变量、过滤器和 if 条件")
        return _ENV.from_string(tree)
    except TemplateSyntaxError as exc:
        unknown = re.search(r"No filter named '([^']+)'", exc.message or "")
        if unknown:
            raise _template_error(f"不支持过滤器 {unknown[1]}") from None
        raise _template_error(
            f"语法错误（第 {exc.lineno} 行）：{exc.message}"
        ) from None


def _render(template, values):
    try:
        return template.render(values)
    except UndefinedError as exc:
        name = re.search(r"'([^']+)' is undefined", str(exc))
        if name and name[1] == "fileExt":
            raise _template_error("不需要 {{fileExt}}，扩展名会自动加上") from None
        raise _template_error(
            f"使用了未知变量 {name[1]}" if name else f"渲染失败：{exc}"
        ) from None
    except SecurityError as exc:
        raise _template_error(f"包含不允许的操作：{exc}") from None
    except (TemplateError, TypeError, ValueError, OverflowError) as exc:
        raise _template_error(f"渲染失败：{exc}") from None


def _text(value):
    try:
        return clean_segment(value) if value not in (None, "") else ""
    except MediaError:
        return ""


def _tmdb_id(work):
    if work.get("provider") == "tmdb":
        value = work.get("source_id")
    else:
        ids = work.get("external_ids") or {}
        value = ids.get("tmdb") or ids.get("tmdb_id")
    value = str(value or "")
    return value if value.isdigit() else ""


def template_values(work, targets):
    series = sorted((int(t["season"]), int(t["episode"])) for t in targets)
    season, first = series[0]
    last = series[-1][1]
    key = episode_key(season, first) + (f"-E{last:02d}" if len(series) > 1 else "")
    lead = next(
        t for t in targets if (int(t["season"]), int(t["episode"])) == (season, first)
    )
    title = clean_segment(work.get("title") or work.get("original_title"))
    return {
        "title": title,
        "original_title": _text(work.get("original_title")) or title,
        "year": _year(work),
        "tmdbid": _tmdb_id(work),
        "season": season,
        "episode": first,
        "end_episode": last,
        "season_episode": key,
        "episode_title": _text(lead.get("title")),
    }


def movie_template_values(work):
    title = clean_segment(work.get("title") or work.get("original_title"))
    return {
        "title": title,
        "original_title": _text(work.get("original_title")) or title,
        "year": _year(work),
        "tmdbid": _tmdb_id(work),
    }


def _cut(text, size):
    """Drop `size` bytes from the end of the text on a character boundary."""
    raw = text.encode("utf-8")
    return raw[: max(0, len(raw) - size)].decode("utf-8", "ignore").rstrip(" ._-")


def _finish(rendered, *, movie=False):
    text = " ".join(rendered.split())
    if "/" in text or "\\" in text:
        raise _template_error(
            "不能包含 / 或 \\：电影文件夹在上方单独设置"
            if movie
            else "不能包含 / 或 \\：季文件夹固定为 S01 这类名称，剧集文件夹在上方单独设置"
        )
    if not text.strip(" ."):
        raise _template_error("的结果为空")
    return clean_segment(text, limit=10_000)


_SHORTENABLE = ("title", "original_title", "episode_title")
_MOVIE_SHORTENABLE = ("title", "original_title")


def episode_stem(work, targets, template=DEFAULT_EPISODE_TEMPLATE):
    """The episode file name without its extension."""
    compiled = _compiled(template)
    values = template_values(work, targets)
    for _ in range(8):
        stem = _finish(_render(compiled, values))
        excess = len(stem.encode("utf-8")) - STEM_LIMIT
        if excess <= 0:
            return stem
        # Shorten the titles rather than lose the episode number at the end.
        longest = max(_SHORTENABLE, key=lambda k: len(values[k].encode("utf-8")))
        room = len(values[longest].encode("utf-8")) - 12
        if room <= 0:
            break
        values[longest] = _cut(values[longest], min(excess, room))
    return _finish(_cut(stem, len(stem.encode("utf-8")) - STEM_LIMIT))


def movie_stem(work, template=DEFAULT_MOVIE_TEMPLATE):
    """The movie file name without its extension."""
    compiled = _compiled(template)
    values = movie_template_values(work)
    for _ in range(8):
        stem = _finish(_render(compiled, values), movie=True)
        excess = len(stem.encode("utf-8")) - STEM_LIMIT
        if excess <= 0:
            return stem
        longest = max(_MOVIE_SHORTENABLE, key=lambda k: len(values[k].encode("utf-8")))
        room = len(values[longest].encode("utf-8")) - 12
        if room <= 0:
            break
        values[longest] = _cut(values[longest], min(excess, room))
    return _finish(_cut(stem, len(stem.encode("utf-8")) - STEM_LIMIT), movie=True)


# --- Settings validation and preview ----------------------------------------

_SAMPLE_WORK = {
    "kind": "tv",
    "provider": "tmdb",
    "source_id": "900001",
    "title": "星轨档案",
    "original_title": "Hoshi no Kiroku",
    "year": 2023,
}
_SAMPLES = (
    [{"season": 1, "episode": 3, "title": "初次观测"}],
    [
        {"season": 1, "episode": 1, "title": "启程"},
        {"season": 1, "episode": 2, "title": "回声"},
    ],
    [{"season": 0, "episode": 1, "title": "特别篇"}],
    [{"season": 2, "episode": 1, "title": ""}],
)
_SAMPLE_MOVIE = {
    "kind": "movie",
    "provider": "tmdb",
    "source_id": "900002",
    "title": "星轨档案 剧场版",
    "original_title": "Hoshi no Kiroku: The Movie",
    "year": 2025,
}
_SAMPLE_MOVIE_NO_META = {
    "kind": "movie",
    "provider": "tvdb",
    "source_id": "810002",
    "title": "白银航路 剧场版",
    "original_title": "Shirogane Kouro",
    "year": None,
}


def preview_naming(folder_format, template):
    """Example paths for the settings page. Raises MediaError for unusable settings.

    Every episode name must carry its own season/episode number: Plex reads it, and
    without it two episodes could be given the same name.
    """
    if folder_format not in FOLDER_FORMATS:
        raise MediaError("NAMING_FOLDER", "剧集文件夹格式无效")
    if not isinstance(template, str) or not template.strip():
        raise _template_error("不能为空")
    long_title = {**_SAMPLE_WORK, "title": "星轨档案" * 40, "year": None}
    examples, seen = [], set()
    for work in (_SAMPLE_WORK, long_title):
        folder = show_folder(work, folder_format)
        for targets in _SAMPLES:
            key = template_values(work, targets)["season_episode"]
            stem = episode_stem(work, targets, template)
            if key.casefold() not in stem.casefold():
                raise _template_error(
                    f"需要包含季集编号（如 {key}），建议保留 {{{{season_episode}}}}，"
                    "Plex 依此识别每一集"
                )
            if (work is _SAMPLE_WORK, stem.casefold()) in seen:
                raise _template_error("让不同的集得到了相同的文件名")
            seen.add((work is _SAMPLE_WORK, stem.casefold()))
            if work is _SAMPLE_WORK:
                season = int(targets[0]["season"])
                examples.append(f"{folder}/S{season:02d}/{stem}.mkv")
    return examples


def preview_movie_naming(folder_format, template):
    """Example movie paths for the settings page. Raises MediaError for unusable settings."""
    if folder_format not in FOLDER_FORMATS:
        raise MediaError("NAMING_FOLDER", "电影文件夹格式无效")
    if not isinstance(template, str) or not template.strip():
        raise _template_error("不能为空")
    long_movie = {
        **_SAMPLE_MOVIE_NO_META,
        "source_id": "810003",
        "title": "星轨档案 剧场版" * 30,
        "original_title": "Hoshi no Kiroku " * 20,
    }
    examples, seen = [], set()
    for work in (_SAMPLE_MOVIE, _SAMPLE_MOVIE_NO_META, long_movie):
        folder = show_folder(work, folder_format)
        stem = movie_stem(work, template)
        if stem.casefold() in seen:
            raise _template_error("让不同的电影得到了相同的文件名，建议包含 {{title}}")
        seen.add(stem.casefold())
        if work is not long_movie:
            examples.append(f"{folder}/{stem}.mkv")
    return examples


# --- Folder already used in the library --------------------------------------


def _fold(name):
    return unicodedata.normalize("NFC", name).casefold()


def _collection_works(data_dir, ids):
    if not ids:
        return {}
    with readonly_library(data_dir, timeout=30, row_factory=None) as db:
        if db is None:
            return {}
        rows = db.execute("SELECT id,work FROM collections").fetchall()
    works = {}
    for cid, raw in rows:
        if cid in ids:
            try:
                works[cid] = json.loads(raw)
            except ValueError:
                continue
    return works


def _work_folder(parts, kind):
    """The work's folder, relative to the library, of a file at ``parts`` below it. A
    movie's is the one it lies in; a show's is the first, above its season folders."""
    return os.sep.join(parts[:-1]) if kind == "movie" else parts[0]


def _plex_folder(collection, root, taken):
    """The folder in `root` where Plex already has this work, whoever put it there: a
    second folder for one work would split it in the Plex library. A file that names the
    film outranks one that only Plex's match speaks for, and one that names another
    chapter or year does not count."""
    from ..release_titles import other_chapter, same_film, year_conflicts

    kind, found = collection["work"].get("kind"), Counter()
    for name in collection.get("plex_files") or ():
        path = Path(name)
        if not path.is_relative_to(root):
            continue
        parts = path.relative_to(root).parts
        # A show nested deeper (by genre, say) has no folder of its own directly in `root`.
        if len(parts) < 2 or (kind == "tv" and len(parts) > 3):
            continue
        folder = _work_folder(parts, kind)
        if _fold(folder) in taken or _fold(parts[0]) in taken or not (root / folder).is_dir():
            continue
        named = False
        if kind == "movie":
            if other_chapter(collection["work"], path.stem) or year_conflicts(path.stem, collection):
                continue
            named = same_film(path.stem, collection)
        found[folder] += 1000 if named else 1
    return min(found, key=lambda folder: (-found[folder], folder)) if found else None


def show_naming(data_dir, config, collection, root):
    """Naming for one collection, with the work folder resolved.

    The folder this work's files already occupy in `root` is kept (preferring this
    collection's own, then another collection's, then the one Plex has the work in), as
    is an existing folder named with its provider ID. Otherwise the configured format is
    used, adding the year and then the provider ID when another work already uses the
    shorter name.
    """
    from .publish import _work_identities
    from .subtitles import database

    naming = configured_naming(config)
    work = collection["work"]
    kind = work.get("kind")
    if kind not in ("tv", "movie"):
        return naming
    root = Path(root).resolve()
    prefix = str(root) + os.sep
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT collection,dest FROM published WHERE dest>=? AND dest<?",
            (prefix, prefix + "\U0010ffff"),
        ).fetchall()
    own = str(collection["id"])
    placed = []
    for cid, dest in rows:
        try:
            parts = Path(dest).relative_to(root).parts
        except ValueError:
            continue
        if len(parts) >= 2:
            placed.append((str(cid), _work_folder(parts, kind)))
    works = _collection_works(data_dir, {cid for cid, _ in placed} - {own})
    mine = _work_identities(work)
    own_rows, kin_rows, taken = Counter(), Counter(), set()
    for cid, folder in placed:
        other = works.get(cid)
        if cid == own:
            own_rows[folder] += 1
        elif (
            other is not None
            and other.get("kind") == kind
            and _work_identities(other) & mine
        ):
            kin_rows[folder] += 1
        else:
            taken.update((_fold(folder), _fold(folder.split(os.sep)[0])))
    for counts in (own_rows, kin_rows):
        if counts:
            return replace(naming, folder=counts.most_common(1)[0][0])
    if folder := _plex_folder(collection, root, taken):
        return replace(naming, folder=folder)
    # A folder named with this work's provider ID can only be this work's, for
    # example one holding only extras or organized by an earlier version.
    tagged = show_folder(work, "title_year_id")
    if provider_tag(work) and (root / tagged).is_dir():
        return replace(naming, folder=tagged)
    base_format = naming.movie_folder_format if kind == "movie" else naming.folder_format
    start = FOLDER_FORMATS.index(base_format)
    for folder_format in FOLDER_FORMATS[start:]:
        name = show_folder(work, folder_format)
        if _fold(name) not in taken:
            return replace(naming, folder=name)
    return replace(naming, folder=show_folder(work, "title_year_id"))
