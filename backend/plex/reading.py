"""读取 Plex 媒体库：列出电影、剧集和分集，逐个分级，缺码流信息的批量补读元数据。"""

import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from ..media.ledger import _CONTAINER_SUBFOLDER_RE, summarize_tier
from ..settings import known_media_roots
from .client import _fetch_metadata_chunk, _items, _section_summary, _sections, _session
from .paths import _path_name, _path_parent, _tracking_prefixes, canonical_path
from .rows import _accessible_media_parts, _available, _ids, _watch_fields
from .tiers import _REASON_PRIORITY, _ItemClassifier, _part_container

_meta_batch = 50
_CN_SEASON_DIGITS = {
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "七",
    "8": "八",
    "9": "九",
    "10": "十",
}


def _parse_end_episode(start_num: int, raw_last) -> int:
    if raw_last in (None, "") or isinstance(raw_last, bool):
        return start_num
    try:
        last = int(raw_last)
    except (ValueError, TypeError):
        return start_num
    return last if start_num <= last <= start_num + 100 else start_num


def _record_season_reason(season_reasons: dict, season: str, tier: str, reason: str):
    if tier not in {"bd", "dvd", "web"} or not reason or reason == "unknown":
        return
    per_season = season_reasons.setdefault(season, {})
    prev = per_season.get(tier)
    if not prev or _REASON_PRIORITY.get(reason, 90) < _REASON_PRIORITY.get(prev, 90):
        per_season[tier] = reason


def _season_folder_mentions_season(folder_name: str, season_str: str) -> bool:
    if not folder_name or not season_str or not season_str.isdecimal():
        return False
    num = int(season_str)
    if num <= 0:
        return bool(re.search(r"(?<![a-z0-9])(?:s0?0|specials?|ova|sp)(?![a-z0-9])", folder_name, re.IGNORECASE))
    padded = f"{num:02d}"
    pat = (
        rf"(?<![a-z0-9])(?:s0*{num}|season[ ._-]*0*{num}|part[ ._-]*{num}|cour[ ._-]*{num}"
        rf"|{num}(?:nd|rd|th)\s*season)(?![a-z0-9])"
    )
    if re.search(pat, folder_name, re.IGNORECASE):
        return True
    cn = _CN_SEASON_DIGITS.get(str(num))
    if cn and f"第{cn}季" in folder_name:
        return True
    return f"第{num}季" in folder_name or f"第{padded}季" in folder_name


def _record_episode_result(show: dict, season: str, start_num: int, last: int, ep_tier: str, ep_reason: str, parts_obs: list[list[str]]):
    tier_map = show["season_tiers"].setdefault(season, {})
    ep_parts_map = show.setdefault("season_ep_parts", {}).setdefault(season, {})
    for ep_num in range(start_num, last + 1):
        ep_key = str(ep_num)
        prev = tier_map.get(ep_key)
        tier_map[ep_key] = summarize_tier([prev, ep_tier]) if prev else ep_tier
        existing_obs = ep_parts_map.setdefault(ep_key, [])
        for obs in parts_obs:
            # Replace placeholder unknown entry for same canonical file when enriched, else append.
            if obs[0]:
                replaced = False
                for idx, old in enumerate(existing_obs):
                    if old[0] == obs[0]:
                        if _REASON_PRIORITY.get(obs[2], 99) < _REASON_PRIORITY.get(old[2], 99):
                            existing_obs[idx] = obs
                        replaced = True
                        break
                if not replaced:
                    existing_obs.append(obs)
            elif not existing_obs or obs[1] != "unknown":
                existing_obs.append(obs)
        # Recompute slot tier cleanly from deduplicated file observations for this episode.
        if existing_obs:
            slot_tier = summarize_tier([o[1] for o in existing_obs])
            if slot_tier:
                tier_map[ep_key] = slot_tier
    _record_season_reason(show["season_reasons"], season, ep_tier, ep_reason)


class _ListedEpisode(NamedTuple):
    """An available episode from the first pass, classified only in the second."""

    show: dict
    season: str
    start: int
    last: int
    item: dict


class _TvSection(NamedTuple):
    roots: list[str]
    shows: dict[str, dict]
    episodes: list[_ListedEpisode]


class _EpisodeDirIndex(NamedTuple):
    """How one TV section's episode folders are shared, keyed by canonical folder path."""

    roots: set[str]
    seasons: dict[str, set[tuple[int, str]]]
    containers: dict[str, set[str]]
    has_season_subfolder: set[str]


@dataclass
class _PendingMovie:
    """A movie whose listing lacked stream details, waiting for its full metadata."""

    work: dict
    row: dict
    roots: list[str]

    def apply(self, classifier: _ItemClassifier, fetched_row):
        tier, reason, _, parts_obs = classifier.from_metadata(self.row, fetched_row, self.roots)
        _set_movie_source(self.work, tier, reason, parts_obs)


@dataclass
class _PendingEpisode:
    """An episode whose listing lacked stream details, waiting for its full metadata."""

    episode: _ListedEpisode
    roots: list[str]
    dir_flags: Callable[[str], tuple[bool, bool]]

    def apply(self, classifier: _ItemClassifier, fetched_row):
        ep = self.episode
        ep_tier, ep_reason, _, parts_obs = classifier.from_metadata(
            ep.item, fetched_row, self.roots, self.dir_flags
        )
        if ep_tier != "unknown" or parts_obs:
            _record_episode_result(
                ep.show, ep.season, ep.start, ep.last, ep_tier, ep_reason, parts_obs
            )


class _MetadataBatch:
    """Bounded buffer of items needing full metadata, fetched every _meta_batch keys across all sections."""

    def __init__(self, session, base, classifier: _ItemClassifier):
        self._session = session
        self._base = base
        self._classifier = classifier
        self._pending: list[tuple[str, _PendingMovie | _PendingEpisode]] = []

    def add(self, rating_key: str, entry: _PendingMovie | _PendingEpisode):
        self._pending.append((rating_key, entry))
        self.flush(force=False)

    def flush(self, force=False):
        if not self._pending or (not force and len(self._pending) < _meta_batch):
            return
        keys = [rating_key for rating_key, _ in self._pending]
        fetched = _fetch_metadata_chunk(self._session, self._base, keys)
        for rating_key, entry in self._pending:
            entry.apply(self._classifier, fetched.get(rating_key))
        self._pending.clear()


def _new_work(meta: dict, sec_info: dict, kind: str) -> dict:
    return {
        "kind": kind,
        "section_key": sec_info["key"],
        "section_title": sec_info["title"],
        "section_locations": sec_info["locations"],
        "ids": _ids(meta),
        "titles": [t for t in [meta.get("title"), meta.get("originalTitle")] if t],
        "year": str(meta.get("year") or "")[:4],
        "seasons": {},
        "episode_ids": {},
        "rating_key": str(meta.get("ratingKey") or ""),
    }


def _set_movie_source(work: dict, tier: str, reason: str, parts_obs: list[list[str]]):
    work["source_tier"] = tier
    work["source_reason"] = reason
    work["movie_parts"] = parts_obs


def _movie_stacks(meta: dict) -> list[list[str]]:
    """分段播放的版本，各段按 Plex 的顺序。看不到的段也列上，免得把半部电影当成整部。"""
    stacks = []
    for media in meta.get("Media") or ():
        parts = media.get("Part") if isinstance(media, dict) else None
        files = [str(p.get("file") or "") for p in parts or () if isinstance(p, dict)]
        if len(files) > 1:
            stacks.append([canonical_path(f) if f.strip() else "" for f in files])
    return stacks


def _read_movies(session, base, section_key, sec_info, roots, *, classifier, batch, watch) -> list[dict]:
    """List one movie section: classify each available movie and queue those that need metadata."""
    movies = []
    for meta in _items(session, base, section_key, 1):
        if not _available(meta):
            continue
        work = _new_work(meta, sec_info, "movie")
        if watch is not None and work["rating_key"]:
            watch.append((work["rating_key"], "", 0, 0, 0, *_watch_fields(meta)))
        tier, reason, needs_enrich, parts_obs = classifier.from_listing(meta, roots)
        _set_movie_source(work, tier, reason, parts_obs)
        work["movie_stacks"] = _movie_stacks(meta)
        movies.append(work)
        rk = str(meta.get("ratingKey") or "")
        if needs_enrich and rk.isdecimal():
            batch.add(rk, _PendingMovie(work, meta, roots))
    return movies


def _read_show_headers(session, base, section_key, sec_info) -> dict[str, dict]:
    """List one TV section's shows as empty TV works keyed by rating key."""
    shows = {}
    for meta in _items(session, base, section_key, 2):
        work = _new_work(meta, sec_info, "tv")
        ordering = str(meta.get("showOrdering") or "").strip()
        if ordering:
            work["show_ordering"] = ordering
        work["season_tiers"] = {}
        work["season_reasons"] = {}
        work["season_ep_parts"] = {}
        shows[str(meta["ratingKey"])] = work
    return shows


def _read_show_episodes(
    session, base, section_key, shows, global_show_seasons, watch
) -> list[_ListedEpisode]:
    """List one TV section's available episodes and place each in its show, without classifying yet."""
    listed = []
    for item in _items(session, base, section_key, 4):
        show = shows.get(str(item.get("grandparentRatingKey")))
        if not show or not _available(item):
            continue
        season = str(item.get("parentIndex", ""))
        number = str(item.get("index", ""))
        if not season.isdecimal() or not number.isdecimal():
            continue
        start_num = int(number)
        last = _parse_end_episode(start_num, item.get("index2"))
        parts = show["seasons"].setdefault(season, set())
        parts.update(range(start_num, last + 1))
        for gid in show["ids"]:
            global_show_seasons[gid].add(season)
        listed.append(_ListedEpisode(show, season, start_num, last, item))
        if watch is not None and item.get("ratingKey"):
            watch.append(
                (
                    str(item["ratingKey"]),
                    show["rating_key"],
                    int(season),
                    start_num,
                    last,
                    *_watch_fields(item),
                )
            )
        _record_episode_position(show, item, int(season), start_num, last)
    return listed


def _record_episode_position(show: dict, item: dict, season_num: int, start_num: int, last: int):
    """Map the episode's own external IDs to its span and note files that hold several episodes."""
    pos = [season_num, start_num, last] if last > start_num else [season_num, start_num]
    for guid in _ids(item):
        show["episode_ids"][guid] = pos
    if last > start_num:
        show.setdefault("multi_episodes", []).append([season_num, start_num, last])
    title = str(item.get("title") or "").strip()
    air_date = str(item.get("originallyAvailableAt") or "").strip()[:10]
    if title or air_date:
        ep_meta = show.setdefault("season_ep_meta", {}).setdefault(str(season_num), {})
        ep_meta[str(start_num)] = {"title": title, "date": air_date}


def _index_episode_dirs(roots, episodes: list[_ListedEpisode]) -> _EpisodeDirIndex:
    """Record which seasons and containers share each episode folder, and which folders hold season subfolders."""
    root_canon_set = {canonical_path(r) for r in roots if canonical_path(r)}
    dir_seasons: dict[str, set[tuple[int, str]]] = defaultdict(set)
    dir_containers: dict[str, set[str]] = defaultdict(set)
    grand_has_season_sub: set[str] = set()
    for ep in episodes:
        for media, part in _accessible_media_parts(ep.item):
            raw_f = part.get("file") if isinstance(part.get("file"), str) else ""
            if not raw_f.strip():
                continue
            cf = canonical_path(raw_f)
            pdir = _path_parent(cf)
            if not pdir:
                continue
            dir_seasons[pdir].add((id(ep.show), ep.season))
            cont = _part_container(media, part)
            if cont:
                dir_containers[pdir].add(cont)
            pname = _path_name(pdir)
            if _CONTAINER_SUBFOLDER_RE.fullmatch(pname.strip()):
                gdir = _path_parent(pdir)
                if gdir:
                    grand_has_season_sub.add(gdir)
    return _EpisodeDirIndex(root_canon_set, dir_seasons, dir_containers, grand_has_season_sub)


def _episode_dir_flags(
    index: _EpisodeDirIndex, season: str, multi_season: bool
) -> Callable[[str], tuple[bool, bool]]:
    """Build the part_dir_flags callback: may a file's parent / grandparent folder name vote on its source?"""

    def dir_flags(canon_file: str) -> tuple[bool, bool]:
        if not canon_file:
            return False, False
        pdir = _path_parent(canon_file)
        if not pdir or pdir in index.roots:
            return False, False
        pname = _path_name(pdir)
        gdir = _path_parent(pdir)
        gname = _path_name(gdir) if gdir else ""
        parent_shared = (
            len(index.seasons.get(pdir, ())) > 1
            or len(index.containers.get(pdir, ())) > 1
            or pdir in index.has_season_subfolder
        )
        # Flat show directory for Season 2+/Specials directly under a library root
        # is a show-level folder unless it explicitly names that season.
        if (
            not parent_shared
            and season != "1"
            and not _CONTAINER_SUBFOLDER_RE.fullmatch(pname.strip())
            and not _season_folder_mentions_season(pname, season)
            and (gdir in index.roots or not gdir)
        ):
            parent_shared = True
        allow_parent = not parent_shared
        grand_shared = (
            multi_season
            or not gdir
            or gdir in index.roots
            or len(index.containers.get(pdir, ())) > 1
            or (season != "1" and not _season_folder_mentions_season(gname, season))
        )
        allow_grand = allow_parent and not grand_shared
        return allow_parent, allow_grand

    return dir_flags


def _classify_tv_section(
    tv: _TvSection,
    global_show_seasons: dict[str, set[str]],
    classifier: _ItemClassifier,
    batch: _MetadataBatch,
):
    """Classify one TV section's listed episodes with folder-role and cross-library season awareness."""
    index = _index_episode_dirs(tv.roots, tv.episodes)
    for ep in tv.episodes:
        multi_season = len(ep.show["seasons"]) > 1 or any(
            len(global_show_seasons.get(gid, ())) > 1 for gid in ep.show["ids"]
        )
        dir_flags = _episode_dir_flags(index, ep.season, multi_season)
        ep_tier, ep_reason, needs_enrich, parts_obs = classifier.from_listing(
            ep.item, tv.roots, dir_flags
        )
        _record_episode_result(
            ep.show, ep.season, ep.start, ep.last, ep_tier, ep_reason, parts_obs
        )
        rk = str(ep.item.get("ratingKey") or "")
        if needs_enrich and rk.isdecimal():
            batch.add(rk, _PendingEpisode(ep, tv.roots, dir_flags))


def _finish_shows(shows: dict[str, dict]) -> tuple[list[dict], int]:
    """Sort each show's season episodes; return the shows that have any, and their episode count."""
    kept = []
    episodes = 0
    for show in shows.values():
        show["seasons"] = {s: sorted(eps) for s, eps in show["seasons"].items()}
        if show["seasons"]:
            episodes += sum(map(len, show["seasons"].values()))
            kept.append(show)
    return kept, episodes


@dataclass
class _PartialRefresh:
    """刷新所依赖的完整快照。需要补读全库时清空 keys，写入时也按全量处理。"""

    keys: set[str]
    sections: list[dict]
    works: list[dict]
    attempted: float

    def include_cached_seasons(self, fresh: dict[str, set[str]]) -> bool:
        """为片源分级补上其他库的季。若其他库的单季/多季判定也变了，必须重读那些库。"""
        previous: dict[str, set[str]] = defaultdict(set)
        retained: dict[str, set[str]] = defaultdict(set)
        for work in self.works:
            if work["kind"] != "tv":
                continue
            for gid in work["ids"]:
                previous[gid].update(work["seasons"])
                if work["section_key"] not in self.keys:
                    retained[gid].update(work["seasons"])
        if any(
            (len(previous[gid]) > 1) != (len(seasons | fresh.get(gid, set())) > 1)
            for gid, seasons in retained.items()
        ):
            return False
        for gid, seasons in retained.items():
            fresh[gid].update(seasons)
        return True


def _read_library_full(
    config,
    *,
    stream_cache: dict[str, tuple[str, str]] | None = None,
    fallback_cache: dict[str, tuple[str, str]] | None = None,
    stale_sigs: set[str] | None = None,
    watch: list | None = None,
    partial: _PartialRefresh | None = None,
):
    base = config["plex_url"].rstrip("/")
    base_roots = known_media_roots(config)
    tracking_prefixes = _tracking_prefixes(config)
    works = []
    episodes = 0
    cache_writes: dict[str, tuple[str, str]] = {}
    classifier = _ItemClassifier(
        tracking_prefixes, stream_cache, fallback_cache, cache_writes, stale_sigs
    )

    with _session(config) as session:
        sections = _sections(session, base)
        section_summaries = [_section_summary(sec) for sec in sections]
        available_keys = {sec["key"] for sec in section_summaries}
        # 其他库也可能新增、删除、改名或搬家。发生变化时不能拼接旧快照。
        if partial and (partial.sections != section_summaries or not partial.keys < available_keys):
            partial.keys.clear()
        # One batch spans every section and both passes, so leftover movies ride with TV episodes.
        batch = _MetadataBatch(session, base, classifier)

        # First pass: list every selected section. TV episodes are only buffered, so the second pass
        # knows cross-library season counts for the same external ID.
        tv_sections: list[_TvSection] = []
        global_show_seasons: dict[str, set[str]] = defaultdict(set)

        def read_section(section, sec_info):
            sec_roots = [*base_roots, *sec_info["locations"]]
            if section["type"] == "movie":
                movies = _read_movies(
                    session,
                    base,
                    section["key"],
                    sec_info,
                    sec_roots,
                    classifier=classifier,
                    batch=batch,
                    watch=watch,
                )
                works.extend(movies)
            else:
                shows = _read_show_headers(session, base, section["key"], sec_info)
                listed = _read_show_episodes(
                    session, base, section["key"], shows, global_show_seasons, watch
                )
                tv_sections.append(_TvSection(sec_roots, shows, listed))

        deferred = []
        for section, sec_info in zip(sections, section_summaries, strict=True):
            if partial and partial.keys and sec_info["key"] not in partial.keys:
                deferred.append((section, sec_info))
            else:
                read_section(section, sec_info)
        if partial and deferred and tv_sections and not partial.include_cached_seasons(global_show_seasons):
            partial.keys.clear()
            for section, sec_info in deferred:
                read_section(section, sec_info)

        # Second pass: classify buffered TV episodes; a section's shows are final once its batch is flushed.
        for tv in tv_sections:
            _classify_tv_section(tv, global_show_seasons, classifier, batch)
            batch.flush(force=True)
            shows, count = _finish_shows(tv.shows)
            works += shows
            episodes += count

        batch.flush(force=True)

    return (
        works,
        {"sections": len(sections), "works": len(works), "episodes": episodes},
        section_summaries,
        cache_writes,
    )


def read_library(config):
    works, counts, _, _ = _read_library_full(config)
    return works, counts
