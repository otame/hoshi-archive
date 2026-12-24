"""从 Plex 认领：把 Plex 媒体库里已经有的作品收进片库。

片库和自动洗版只认入库台账里的集。Plex 里早就有、不是本应用下载的作品，在这里按
「剧集的一季」或「一部电影」认领：给它建一张片单，把现有文件原样登记为已入库
（见 ``media/adoption.py``），片源（BD / WEB）取 Plex 同步时的判断。

认领只写数据库，不移动、不改名、不删除任何文件，所以下面几种情况宁可跳过：

- 同一集在 Plex 里有多个版本，或者季目录里还有别的文件也是这一集——登记成 BD 之后，
  入库流程会把另一个当成旧版本清掉；
- 这几集在片库里已经有文件（包括另一个媒体库里的同一集），或者同一个目录下已经有这一季的片单；
- 文件不在本应用的媒体库目录里，或者本机看不到 Plex 报告的文件；
- 一个文件包含多集、特别篇（S00）、没有 TMDB / TVDB 编号的条目；
- 文件还在旧版的「Season 01」目录里——入库前的命名整理会把登记过的文件搬进「S01」。

分割放送的作品，TMDB 常常只有一季、集号一路往下数，媒体库里却把后半段放成「第 2 季」
（``S02E13``，或者重新从 ``S02E01`` 数起）。这时和认发行包一样（``release_seasons``），
按放送日期把 TMDB 的那一季切成几段，Plex 的第 N 季对应第 N 段；集号对得上才认领，
片单只管这一段的集。

Plex 常常装在另一台机器上，经 SMB / NFS 读同一批文件，报告的路径（``/Volumes/video/...``）
和本机看到的（``/volume1/video/...``）不一样。两边的对照不用设置，也不按目录名去猜：
每个 Plex 媒体库抽几个文件，在本机的媒体库目录和它们的上一级下面找结尾相同、真实存在的
文件，对上的那一段前缀就是对照（见 ``plex.library_mounts``）。认领时每个文件仍要在本机找得到才算。
"""

import json
import logging
import re
import threading
import time
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from . import plex
from .catalog.common import CatalogError
from .catalog.metadata import get_episodes, get_work
from .catalog.plex_matches import (
    _build_or_get_index,
    _resolve_slot_observations,
    _work_slot_observations,
)
from .media.adoption import adopt
from .media.core import MediaError, episode_key
from .media.ledger import classify_source_text, summarize_tier
from .media.library_roots import ensure_root
from .media.movie_parts import STACKED
from .media.publish import _path_key
from .media.replace import _outside_videos, version_folders
from .media.subtitles import database
from .orders import GROUP_ORDER
from .readiness import _identities
from .release_groups import credited_groups
from .release_seasons import stretches
from .schemas import requests as rq
from .schemas import responses as rs
from .schemas.base import returns
from .schemas.errors import SettingsError
from .settings_ui import settings_path
from .storage import compute_collection_identity, dump
from .upgrade import rules as upgrade_rules

router = APIRouter()
log = logging.getLogger(__name__)

# 和选季页新建片单时的默认偏好一致：同一季之后再手动下载、或洗版换 BD，落在同一张片单上。
POLICY = {
    "preview": False,
    "strict_simplified": False,
    "text_only": False,
    "allow_traditional": True,
}
# 旧版布局的季目录：命名整理（layout_migration）会搬动里面登记过的文件。
_LEGACY_SEASON = re.compile(r"Season \d+", re.IGNORECASE)
_TIER_LABELS = {"bd": "bdrip", "web": "web"}


def _provider_ids(work):
    ids = {}
    for value in work.get("ids") or ():
        provider, _, number = str(value).partition(":")
        if provider in ("tmdb", "tvdb") and number.isdecimal():
            ids.setdefault(provider, number)
    return ids


def _roots(config):
    """可以认领的目录：``[(目录, 作品类型, 片单类型)]``，嵌套时更深的目录排前面。"""
    tv = str(config.get("tv_root") or "").strip()
    tracking = str(config.get("tracking_root") or "").strip()
    movie = str(config.get("movie_root") or "").strip()
    found = []
    if tracking and (not tv or Path(tracking).resolve() != Path(tv).resolve()):
        found.append((tracking, "tv", "tracking"))
    if tv:
        found.append((tv, "tv", "archive"))
    if movie:
        found.append((movie, "movie", "archive"))
    return sorted(found, key=lambda r: len(str(Path(r[0]).resolve())), reverse=True)


def _local(config, plex_file, mounts=()):
    """Plex 报告的文件在本机上的位置；哪里都找不到时返回最可能的那个路径。"""
    candidates = []
    tracking_plex = str(config.get("plex_tracking_root") or "").strip()
    tracking_local = str(config.get("tracking_root") or config.get("tv_root") or "").strip()
    if tracking_plex and tracking_local:
        rel = plex._relative_parts(plex_file, tracking_plex)
        if rel is not None:
            candidates.append(Path(tracking_local).joinpath(*rel))
    candidates.append(Path(plex_file))
    for plex_prefix, local in mounts:
        rel = plex._relative_parts(plex_file, plex_prefix)
        if rel:
            candidates.append(Path(local).joinpath(*rel))
    for candidate in candidates:
        found = plex.local_file(candidate)
        if found is not None:
            return found
    return candidates[0]


def _home(roots, kind, path):
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for root, root_kind, collection_kind in roots:
        if root_kind == kind and resolved.is_relative_to(Path(root).resolve()):
            return root, collection_kind
    return None


def _unit_id(section, provider, kind, source_id, season):
    return ":".join(
        [str(section), provider, kind, str(source_id), "movie" if season is None else str(season)]
    )


def _plex_order(work, provider, kind):
    """Plex 给这部剧选的集序在星轨里的写法：选的是 TMDB 剧集组时是那个剧集组，否则是播出集序。

    Plex 没公开剧集组在设置里怎么写，只认里面带着的剧集组编号。"""
    if provider != "tmdb" or kind != "tv":
        return "aired"
    found = re.search(r"[0-9a-f]{24}", str(work.get("show_ordering") or "").lower())
    return GROUP_ORDER + found[0] if found else "aired"


def _plex_units(config, works):
    """Plex 快照里能认领的单位：剧集的一季，或一部电影。同一个库里编号相同的条目合并。"""
    section_tiers = config.get("plex_section_tiers") or {}
    default = config.get("default_provider") or "tmdb"
    units = {}
    for work in works:
        kind = "movie" if work.get("kind") == "movie" else "tv"
        ids = _provider_ids(work)
        provider = default if default in ids else next(iter(sorted(ids)), "")
        source_id = ids.get(provider, "")
        title = next(iter(work.get("titles") or ()), "") or "未命名作品"
        section = str(work.get("section_key") or "")
        base = {
            "section_key": section,
            "section_title": str(work.get("section_title") or ""),
            "kind": kind,
            "provider": provider,
            "source_id": source_id,
            "title": title,
            "year": str(work.get("year") or ""),
            # Plex 按剧集组排的剧，季集号是剧集组的：认领成同一个剧集组的片单。
            "order": _plex_order(work, provider, kind),
        }
        if kind == "movie":
            slots = {None: ["movie"]}
        else:
            slots = {}
            for raw_season, episodes in (work.get("seasons") or {}).items():
                try:
                    season = int(raw_season)
                except (TypeError, ValueError):
                    continue
                if season >= 1:
                    slots[season] = [(season, int(ep)) for ep in episodes or ()]
        for season, wanted in slots.items():
            # 没有编号的条目各算各的，只为了在清单里说明为什么不能认领。
            uid = _unit_id(
                section,
                provider or "plex",
                kind,
                source_id or work.get("rating_key") or id(work),
                season,
            )
            unit = units.setdefault(uid, {**base, "id": uid, "season": season, "slots": {}})
            for slot in wanted:
                tier, _, files = _resolve_slot_observations(
                    _work_slot_observations(work, slot, section_tiers)
                )
                key = "movie" if slot == "movie" else episode_key(*slot)
                found = unit["slots"].setdefault(key, {"files": [], "tier": tier})
                found["files"].extend(
                    f for f, _, _ in files if f and f not in found["files"]
                )
                if slot == "movie":
                    found.setdefault("stacks", []).extend(work.get("movie_stacks") or ())
    return list(units.values())


def _collections(library):
    """片库里现有的片单：``{(provider, kind, source_id): [{root, targets, published, files}]}``。"""
    published, files = {}, {}
    with database(library.folder) as db:
        for row in db.execute("SELECT collection, target, dest FROM published"):
            published.setdefault(str(row["collection"]), set()).add(row["target"])
            files.setdefault(str(row["collection"]), set()).add(str(row["dest"]))
    found = {}
    for row in library.store.all(
        "SELECT id, work, targets, library_root FROM collections "
        "WHERE state NOT IN ('deleting','deleted')"
    ):
        try:
            work, targets = json.loads(row["work"]), json.loads(row["targets"])
        except (TypeError, ValueError):
            continue
        if not isinstance(work, dict) or not isinstance(targets, list):
            continue
        ref = (
            str(work.get("provider") or ""),
            "movie" if work.get("kind") == "movie" else "tv",
            str(work.get("source_id") or ""),
        )
        found.setdefault(ref, []).append(
            {
                "id": str(row["id"]),
                "root": str(row["library_root"] or ""),
                "targets": {t.get("key") for t in targets if isinstance(t, dict)},
                "published": published.get(str(row["id"]), set()),
                "files": files.get(str(row["id"]), set()),
            }
        )
    return found


def _same_root(left, right):
    try:
        return bool(left and right) and Path(left).resolve() == Path(right).resolve()
    except OSError:
        return False


def _taken(existing, ref, root):
    """这部作品已经不能再认领的集：别的片单里已经有文件的，和同一目录下已有片单要管的。

    另一个目录的片单只是把这一集列为目标、手里并没有文件时不算：追番目录里的 WEB 和
    剧集库里的 BD 本来就可以各有一张片单，BD 入库时再把 WEB 换掉。
    """
    keys = set()
    for other in existing.get(ref, ()):
        keys |= other["published"]
        if root and _same_root(other["root"], root):
            keys |= other["targets"]
    return keys


def _remap(season, keys, available):
    """Plex 的「第 N 季」在元数据里不存在时，对到只有一季的那部作品的第 N 段上。

    返回 ``(这一段的集, {元数据的集: Plex 的集})``；对不上、或者两种数法都说得通时返回 None。
    """
    regular = {t["season"] for t in available if t.get("season")}
    if season is None or season < 2 or len(regular) != 1:
        return None
    rows = sorted(
        (t for t in available if t.get("season") in regular), key=lambda t: t["episode"]
    )
    spans = stretches(rows)
    if season > len(spans):
        return None
    first, last = spans[season - 1]
    cour = [row for row in rows if first <= row["episode"] <= last]
    by_number = {row["episode"]: row for row in cour}
    start = cour[0]["episode"] - 1
    numbers = {}
    for key in keys:
        found = re.fullmatch(r"S\d+E(\d+)", key)
        if not found:
            return None
        numbers[key] = int(found[1])
    # 两种数法：集号接着上一段往下数（S02E13 就是第 13 集），或者每段从 1 数起。
    candidates = []
    for offset in (0, start):
        if all(n + offset in by_number for n in numbers.values()):
            candidates.append({by_number[n + offset]["key"]: key for key, n in numbers.items()})
    if len(candidates) != 1:
        return None
    return cour, candidates[0]


def _movie_parts(config, slot, first, mounts):
    """分段电影的各段在本机上的位置，按 Plex 的播放顺序：``(各段, 不能认领的原因)``。"""
    stack = next((s for s in slot.get("stacks") or () if s[0] == slot["files"][0]), None)
    if stack is None:
        if STACKED.search(first.stem):
            return [], "分段电影在 Plex 里只有这一段，先核对其余几段再认领"
        return [], ""
    parts = [first]
    for name in stack[1:]:
        path = _local(config, name, mounts) if name else None
        if path is None or path.is_symlink() or not path.is_file():
            return [], "分段电影有几段在本机找不到，补齐以后再认领"
        path = path.resolve() if path.drive else path
        if path.parent != first.parent:
            return [], "分段电影的几段不在同一个文件夹里"
        parts.append(path)
    return parts, ""


def _assess(unit, config, roots, existing, mounts=()):
    """这个单位现在能不能认领。能认领时带上本机路径、媒体库目录和片单类型。"""
    result = {**unit, "status": "blocked", "reason": "", "root": "", "collection_kind": ""}
    slots = unit["slots"]
    result["count"] = len(slots)
    tiers = [slot["tier"] for slot in slots.values()]
    result["tier"] = summarize_tier(tiers) or "unknown"
    if not unit["source_id"]:
        result["reason"] = "Plex 条目没有 TMDB 或 TVDB 编号"
        return result
    ref = (unit["provider"], unit["kind"], unit["source_id"])
    already = "片库里已经有这一季" if unit["season"] else "片库里已经有这部电影"
    if _taken(existing, ref, None).intersection(slots):
        result.update(status="exists", reason=already)
        return result
    if any(len(slot["files"]) != 1 for slot in slots.values()):
        multiple = any(len(slot["files"]) > 1 for slot in slots.values())
        result["reason"] = (
            "同一集在 Plex 里有多个版本，先留下一个再认领"
            if multiple
            else "Plex 没有给出文件路径，等下一次同步后再试"
        )
        return result
    paths, homes = {}, set()
    for key, slot in slots.items():
        path = _local(config, slot["files"][0], mounts)
        if path.is_symlink() or not path.is_file():
            result["reason"] = "星轨在本机找不到 Plex 里的文件：这个目录没有挂载进星轨，或者文件已经移走"
            return result
        # Plex 用折叠大小写的 Windows 路径去重。认领时恢复磁盘上的实际拼写，
        # 否则发行组、同名字幕和后续替换用的文件名会与原件不同。
        paths[key] = path.resolve() if path.drive else path
        homes.add(_home(roots, unit["kind"], path))
    if None in homes or len(homes) != 1:
        result["reason"] = f"文件不在星轨的媒体库目录里，请核对{settings_path('tv_root')}中的目录"
        return result
    if unit["kind"] == "movie":
        parts, reason = _movie_parts(config, slots["movie"], paths["movie"], mounts)
        if reason:
            result["reason"] = reason
            return result
        result["parts"] = parts
    if len(set(paths.values())) != len(paths):
        result["reason"] = "有的文件一个包含多集，暂不支持认领"
        return result
    if unit["kind"] == "tv" and any(
        _LEGACY_SEASON.fullmatch(part)
        for path in paths.values()
        for part in path.parts[-3:-1]
    ):
        result["reason"] = "文件在旧版的「Season 01」目录里，认领后会被命名整理改名"
        return result
    root, collection_kind = homes.pop()
    # 对到另一段集号上认领的季，片单里的集号和 Plex 的不一样，要看文件本身是不是已经登记过。
    held = {name for other in existing.get(ref, ()) for name in other["files"]}
    if _taken(existing, ref, root).intersection(slots) or held.intersection(
        str(path) for path in paths.values()
    ):
        result.update(status="exists", reason=already)
        return result
    result.update(
        status="ready", root=root, collection_kind=collection_kind, paths=paths
    )
    return result


def _public(unit):
    return {
        key: unit[key]
        for key in (
            "id",
            "section_key",
            "section_title",
            "kind",
            "provider",
            "source_id",
            "title",
            "year",
            "season",
            "order",
            "count",
            "tier",
            "status",
            "reason",
            "root",
        )
    }


def _entry_tier(slot_tier, path, roots):
    tier = _TIER_LABELS.get(slot_tier)
    if tier:
        return tier
    return _TIER_LABELS.get(classify_source_text(str(path), roots=roots), "unknown")


def _duplicates(data_dir, collection, root, season, paths):
    """季目录（或电影自己的文件夹）里不在认领之列、文件名却指向同一集的视频：
    ``{集: [文件名]}``。登记为 BD 后它们会被当成旧版本清掉。"""
    adopted = {_path_key(path) for path in paths.values()}
    listings, seen, extra = {}, set(), {}
    with database(data_dir) as db:
        for path in paths.values():
            for folder in version_folders(path, season, Path(root).resolve()):
                if _path_key(folder) in seen:
                    continue
                seen.add(_path_key(folder))
                for video, covered in _outside_videos(db, folder, collection, listings).items():
                    if _path_key(video) not in adopted:
                        for key in set(paths).intersection(covered):
                            extra.setdefault(key, []).append(video.name)
    return {key: sorted(names) for key, names in extra.items()}


def _named(names):
    names = sorted(set(names))
    return "、".join(names[:3]) + ("…" if len(names) > 3 else "")


def _span(keys):
    """「S01E01–S01E23（23 集）」：日志里说清是哪几集，中间缺的集由集数看得出来。"""
    keys = sorted(keys)
    return keys[0] if len(keys) == 1 else f"{keys[0]}–{keys[-1]}（{len(keys)} 集）"


def _plex_items(status, works, work):
    """Plex 里编号和这部作品相同的条目。"""
    kind = "movie" if work.get("kind") == "movie" else "tv"
    by_id = _build_or_get_index(status, works)[0]
    found = {}
    for identity in sorted(_identities(work)):
        for item in by_id.get((kind, identity), ()):
            found[id(item)] = item
    return list(found.values())


def _plex_files(items, slot, section_tiers):
    """这几个条目里某一集（或电影）的文件：``[(Plex 路径, 片源, 依据)]``。"""
    files = []
    for item in items:
        obs = [o for o in _work_slot_observations(item, slot, section_tiers) if o["canon_file"]]
        files.extend(_resolve_slot_observations(obs)[2] if obs else ())
    return files


def _one_per_folder(items):
    """剧集各个文件夹里各取一个文件：只用来找作品在哪，不必逐集查磁盘。"""
    found = {}
    for item in items:
        for episodes in (item.get("season_ep_parts") or {}).values():
            for parts in (episodes or {}).values():
                for part in parts or ():
                    name = str(part[0] or "") if part else ""
                    if name:
                        found.setdefault(re.split(r"[\\/][^\\/]*$", name)[0], name)
    return list(found.values())


def work_files(library, collection):
    """Plex 认作这部作品的文件在本机上的位置：电影是全部文件，剧集每个文件夹一个。

    新文件放进作品现有的文件夹、电影的 BD 找到旧版本，都靠它。删旧版本时它只是线索，
    文件名、章节和片长还要再核对。"""
    config = {**library.config(), "data_dir": library.folder}
    if not config.get("plex_url"):
        return []
    status, works = plex.snapshot(
        library.folder, config, with_works=True, activity=library.record_activity
    )
    if status.get("state") != "ready":
        return []
    work = collection.get("work") or {}
    items = _plex_items(status, works, work)
    if work.get("kind") == "movie":
        tiers = config.get("plex_section_tiers") or {}
        files = [name for name, _, _ in _plex_files(items, "movie", tiers)]
    else:
        files = _one_per_folder(items)
    mounts = plex.library_mounts(config, works) if files else ()
    paths = (_local(config, name, mounts) for name in files)
    return sorted({str(p.resolve() if p.drive else p) for p in paths if p.is_file()})


def recorded_durations(library, collection):
    """Plex 给片单里各集记录的片长：``{集: {seconds, path}}``。

    只认和本机文件同名、并且 Plex 里只有这一个文件的条目，免得把别的版本的片长当成它的。"""
    config = {**library.config(), "data_dir": library.folder}
    rows = (collection.get("report") or {}).get("rows") or ()
    if not config.get("plex_url") or not rows:
        return {}
    status, works = plex.snapshot(
        library.folder, config, with_works=True, activity=library.record_activity
    )
    if status.get("state") != "ready":
        return {}
    items = _plex_items(status, works, collection.get("work") or {})
    lengths = plex.item_durations(library.folder, config) if items else {}
    tiers = config.get("plex_section_tiers") or {}
    found = {}
    for row in rows:
        name = Path(row.get("destination") or row.get("source") or "").name.casefold()
        number = re.fullmatch(r"S(\d+)E(\d+)", row.get("key") or "")
        slot = (int(number[1]), int(number[2])) if number else row.get("key")
        for item in items:
            seconds = lengths.get((item.get("rating_key"), slot))
            files = {f for f, _, _ in _plex_files([item], slot, tiers)} if seconds else ()
            if len(files) == 1 and re.split(r"[\\/]", path := next(iter(files)))[-1].casefold() == name:
                found[row["key"]] = {"seconds": seconds, "path": path}
                break
    return found


def fill(library, collection, keys):
    """片单里这几集还没有文件、Plex 里已经有时，把 Plex 的文件原样登记进这张片单。

    整季下载时常有这种情况：Plex 里早就有前半季（不是本应用下的，也没认领过），这次只下了
    后半季。不登记的话，前半季在片单里一直算「未下载」：片库把作品排在「未就绪」里，片单
    收不了尾，下载的源文件也一直等着清理。

    和认领一样只写台账，不移动、不改名、不删除文件，所以规矩也一样：文件要在本机找得到、
    在片单的媒体库目录里，一集只有一个文件，季目录里没有同一集的别的文件，也没有别的片单
    已经登记它。特别篇（S00）不登记。Plex 的集号直接对片单的集号。

    返回 ``(登记的集, 没登记的原因)``。别的目录里的文件（比如追番目录里的 WEB）、别的片单
    管着的集不算原因：那本来就不归这张片单。
    """
    config = {**library.config(), "data_dir": library.folder}
    status, works = plex.snapshot(
        library.folder, config, with_works=True, activity=library.record_activity
    )
    if not keys or status.get("state") != "ready":
        return [], ""
    work = collection.get("work") or {}
    kind = "movie" if work.get("kind") == "movie" else "tv"
    found = _plex_items(status, works, work)
    if not found:
        return [], ""
    targets = {t.get("key"): t for t in collection.get("targets") or () if isinstance(t, dict)}
    section_tiers = config.get("plex_section_tiers") or {}
    observed = {}
    for key in keys:
        target = targets.get(key) or {}
        if kind == "movie":
            slot = "movie"
        else:
            season, episode = target.get("season"), target.get("episode")
            if not isinstance(season, int) or not isinstance(episode, int) or season < 1:
                continue
            slot = (season, episode)
        files = _plex_files(found, slot, section_tiers)
        if files:
            observed[key] = files
    if not observed:
        return [], ""

    root = Path(collection["library_root"]).resolve()
    ref = (str(work.get("provider") or ""), kind, str(work.get("source_id") or ""))
    others = {
        ref: [
            other
            for other in _collections(library).get(ref, ())
            if other["id"] != str(collection["id"])
        ]
    }
    # 别的片单已经有文件、或者同一目录下别的片单要管的集；这张片单自己登记过的集
    # （文件后来不见了的也算）交给入库流程，不在这里重新登记。
    owned = _taken(others, ref, str(root))
    cid = str(collection["id"])
    with database(library.folder) as db:
        owned |= {
            r["target"]
            for r in db.execute(
                "SELECT target FROM published WHERE collection=? UNION "
                "SELECT target FROM episode_versions WHERE collection=? AND state='installed'",
                (cid, cid),
            )
        }
    held = {name for other in others[ref] for name in other["files"]}
    mounts = plex.library_mounts(config, works)
    paths, tiers, problems = {}, {}, {}
    def problem(message, key):
        problems.setdefault(message, []).append(key)

    for key, files in sorted(observed.items()):
        if key in owned:
            continue
        local, seen = {}, False
        for plex_file, tier, _ in files:
            path = _local(config, plex_file, mounts)
            if path.is_symlink() or not path.is_file():
                continue
            seen = True
            path = path.resolve() if path.drive else path
            if not path.resolve().is_relative_to(root) or str(path) in held:
                continue
            local.setdefault(_path_key(path), (path, tier))
        if not seen:
            problem("星轨在本机找不到 Plex 里的文件：这个目录没有挂载进星轨，或者文件已经移走", key)
        elif kind == "movie" and any(STACKED.search(p.stem) for p, _ in local.values()):
            problem("分段电影要从「从 Plex 认领」整部登记，也可以在「字幕」页直接给各段配字幕", key)
        elif len(local) > 1:
            problem("同一集在 Plex 里有多个版本，先在 Plex 里留下一个", key)
        elif local:
            [(path, tier)] = local.values()
            if kind == "tv" and any(
                _LEGACY_SEASON.fullmatch(part) for part in path.parts[-3:-1]
            ):
                problem("文件在旧版的「Season 01」目录里，登记后会被命名整理改名", key)
            else:
                paths[key], tiers[key] = path, tier
    shared = Counter(_path_key(path) for path in paths.values())
    for key in [k for k, path in paths.items() if shared[_path_key(path)] > 1]:
        problem("有的文件一个包含多集", key)
        del paths[key]
    for season in sorted({targets[key].get("season") for key in paths}, key=str):
        batch = {k: p for k, p in paths.items() if targets[k].get("season") == season}
        # 登记之后，入库流程会把这些文件当成旧版本清掉。
        for key, names in _duplicates(library.folder, collection, root, season, batch).items():
            where = "文件夹里还有这部电影的别的文件：" if kind == "movie" else "季目录里同一集还有别的文件："
            problem(where + _named(names), key)
            del paths[key]
    reason = "；".join(
        f"{_span(blocked)}：{message}" for message, blocked in problems.items()
    )
    if not paths:
        return [], reason
    source_roots = [r for r, _, _ in _roots(config)]
    entries = [
        {
            "key": key,
            "path": path,
            "tier": _entry_tier(tiers[key], path, source_roots),
            "release_group": next(iter(credited_groups(path.name)), ""),
        }
        for key, path in sorted(paths.items())
    ]
    return sorted(adopt(library.folder, config, collection, entries)), reason


class PlexImporter:
    """扫描 Plex 快照、在后台线程里逐个认领。一次只跑一批。"""

    def __init__(self, library, scanner=None):
        self.library = library
        self.scanner = scanner  # 自动洗版：认领时可以先把片单标成「这部不洗」
        self.lock = threading.Lock()
        self.thread = None
        self.job = {"state": "idle"}

    # ---- 清单 ----

    def config(self):
        return {**self.library.config(), "data_dir": self.library.folder}

    def _plex(self, config):
        status, works = plex.snapshot(
            self.library.folder,
            config,
            with_works=True,
            activity=self.library.record_activity,
        )
        if status.get("state") != "ready":
            return status, [], []
        return status, _plex_units(config, works), plex.library_mounts(config, works)

    def scan(self, config=None):
        """``(Plex 状态, 认领单位, Plex 与本机的路径对照)``。"""
        config = config or self.config()
        status, found, mounts = self._plex(config)
        roots = _roots(config)
        existing = _collections(self.library)
        units = [_assess(u, config, roots, existing, mounts) for u in found]
        units.sort(
            key=lambda u: (u["section_title"], u["title"], u["season"] or 0, u["id"])
        )
        return status, units, mounts

    def overview(self):
        config = self.config()
        status, units, _ = self.scan(config)
        summary = {k: status.get(k) for k in ("state", "message", "syncing", "updated")}
        if "settings" in status:
            summary["settings"] = status["settings"]
        return {
            "plex": summary,
            "upgrade_enabled": upgrade_rules.enabled(config),
            "units": [_public(u) for u in units],
            "job": self.status(),
        }

    def status(self):
        with self.lock:
            return {**self.job, "skipped": list(self.job.get("skipped", ()))}

    # ---- 认领 ----

    def start(self, ids, hold_upgrade=False):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise HTTPException(422, "请先选择要认领的作品")
        if hold_upgrade not in (None, True, False):
            raise HTTPException(422, "hold_upgrade 需要布尔值")
        config = self.config()
        status, units, mounts = self.scan(config)
        if status.get("state") != "ready":
            message = status.get("message") or "Plex 媒体库还没有同步好"
            if status.get("state") in {"unconfigured", "error"}:
                raise SettingsError(message, "plex_url", status_code=409)
            raise HTTPException(409, message)
        by_id = {u["id"]: u for u in units}
        unknown = [i for i in ids if i not in by_id]
        if unknown:
            raise HTTPException(409, "Plex 媒体库已经变化，请刷新清单后重新选择")
        chosen = [by_id[i] for i in dict.fromkeys(ids)]
        with self.lock:
            if self.job.get("state") == "running":
                raise HTTPException(409, "上一批认领还在进行")
            self.job = {
                "state": "running",
                "total": len(chosen),
                "done": 0,
                "imported": 0,
                "episodes": 0,
                "skipped": [],
                "started": time.time(),
                "finished": 0,
            }
            self.thread = threading.Thread(
                target=self._run,
                args=(chosen, bool(hold_upgrade), mounts),
                daemon=True,
                name="plex-import",
            )
            self.thread.start()
        return self.status()

    def _note(self, unit, reason=None, episodes=0):
        with self.lock:
            self.job["done"] += 1
            if reason:
                self.job["skipped"].append(
                    {
                        "id": unit["id"],
                        "title": unit["title"],
                        "season": unit["season"],
                        "reason": reason,
                    }
                )
            else:
                self.job["imported"] += 1
                self.job["episodes"] += episodes

    def _run(self, chosen, hold_upgrade=False, mounts=()):
        # BD 先认领：同一季在两个库里各有一份时，留下 BD 那一份。
        chosen = sorted(chosen, key=lambda u: u["tier"] != "bd")
        try:
            for unit in chosen:
                try:
                    episodes = self._adopt_unit(unit, hold_upgrade, mounts)
                    self._note(unit, episodes=episodes)
                except (MediaError, CatalogError, HTTPException) as exc:
                    reason = (
                        getattr(exc, "message", None)
                        or getattr(exc, "detail", None)
                        or str(exc)
                    )
                    self._note(unit, reason=str(reason))
                except Exception as exc:  # 一个条目出错不影响其余条目
                    log.exception("认领 Plex 条目失败：%s", type(exc).__name__)
                    self._note(unit, reason="认领时出错，详见服务日志")
        finally:
            with self.lock:
                job = self.job
                job.update(state="done", finished=time.time())
                imported, episodes, skipped = (
                    job["imported"],
                    job["episodes"],
                    len(job["skipped"]),
                )
            if imported or skipped:
                self.library.record_activity(
                    "adopted",
                    f"从 Plex 认领了 {imported} 张片单、{episodes} 集"
                    + (f"，跳过 {skipped} 个" if skipped else ""),
                )
            self.library.changed.set()

    def _adopt_unit(self, found, hold_upgrade=False, mounts=()):
        """认领一个单位，返回登记的集数。不能认领时抛出说明原因的异常。"""
        library = self.library
        config = self.config()
        # 每个单位都重新判断一遍：前面认领的片单、这期间手动建的片单都要算进去。
        unit = _assess(found, config, _roots(config), _collections(library), mounts)
        if unit["status"] != "ready":
            raise MediaError("ADOPT_BLOCKED", unit["reason"])
        provider, kind, source_id = unit["provider"], unit["kind"], unit["source_id"]
        work = get_work(config, provider, kind, source_id)
        order = unit.get("order") or "aired"
        available = get_episodes(config, provider, kind, source_id, order)
        if kind == "movie":
            targets = available
        else:
            targets = [t for t in available if t.get("season") == unit["season"]]
        known = {t["key"] for t in targets}
        # 片单里的集 → Plex 里的集；一般就是同一个集号。
        origin = {key: key for key in unit["paths"] if key in known}
        if not origin and kind == "tv" and order == "aired":
            split = _remap(unit["season"], unit["paths"], available)
            if split:
                targets, origin = split
        if not origin:
            raise MediaError(
                "ADOPT_UNMATCHED",
                f"{provider.upper()} 里没有 Plex 这一季的集号，先在 Plex 里核对匹配",
            )
        paths = {key: unit["paths"][plex_key] for key, plex_key in origin.items()}
        root = unit["root"]
        if _taken(_collections(library), (provider, kind, source_id), root).intersection(paths):
            raise MediaError("ADOPT_TAKEN", "片库里已经有这几集")
        tracking = unit["collection_kind"] == "tracking"
        policy = {**POLICY, "season_pack": kind == "tv"}
        draft = {
            "id": "",
            "work": work,
            "order": order,
            "targets": targets,
            "library_root": root,
        }
        parts = unit.get("parts") or []
        extra = _duplicates(library.folder, draft, root, unit["season"], paths)
        # 同一部电影的其余几段不是另一份文件。
        siblings = {path.name for path in parts}
        extra = {k: names for k, found in extra.items() if (names := [n for n in found if n not in siblings])}
        if extra:
            raise MediaError(
                "ADOPT_DUPLICATE",
                ("文件夹里还有这部电影的别的文件：" if kind == "movie" else "季目录里同一集还有别的文件：")
                + _named(n for names in extra.values() for n in names),
            )
        ensure_root(library.folder, root, demo=config.get("mode") == "demo", register=True)
        source_roots = [r for r, _, _ in _roots(config)]
        entries = [
            {
                "key": key,
                "path": path,
                "tier": _entry_tier(unit["slots"][origin[key]]["tier"], path, source_roots),
                "release_group": next(iter(credited_groups(path.name)), ""),
                "parts": parts[1:],
            }
            for key, path in sorted(paths.items())
        ]
        with library.guard:
            identity = compute_collection_identity(root, work, order, targets, policy)
            if library.store.one("SELECT 1 FROM collections WHERE identity=?", (identity,)):
                raise MediaError("ADOPT_TAKEN", "片库里已经有这张片单")
            collection = library.create(
                work,
                order,
                targets,
                policy,
                kind="tracking" if tracking else "archive",
                # 追番目录里的旧番没有订阅，可以洗成 BD。也从没追更过，不能算「追更结束」（aired）。
                lifecycle="collecting",
                target_mode="frozen",
                root=root,
            )
            cid = collection["id"]
            try:
                versions = adopt(library.folder, self.config(), collection, entries)
            except Exception:
                # 文件没登记上，空片单不留在片库里。
                with library.store.tx() as run:
                    run("DELETE FROM audit WHERE collection_id=?", (cid,))
                    run("DELETE FROM collections WHERE id=?", (cid,))
                raise
            # 认领的作品和这里下载的一样补字幕：缺中文对白字幕的集会自动去找整季字幕包和
            # OpenSubtitles（见 subtitle_autofill.py），也可以在「字幕」页手动补。
            stamp = library.utcnow()
            with library.store.tx() as run:
                if parts:
                    decisions = {**collection["decisions"], "movie_parts": [p.name for p in parts]}
                    run("UPDATE collections SET decisions=? WHERE id=?", (dump(decisions), cid))
                run("UPDATE collections SET next_run=0,media_revision=media_revision+1,updated=? WHERE id=?", (stamp, cid))
                library.log(
                    run,
                    cid,
                    "adopted",
                    f"从 Plex 认领 {len(versions)} 集，文件保持原样",
                    now=stamp,
                )
            if hold_upgrade and self.scanner is not None:
                # 还在片库锁里：洗版扫描看到这张片单之前就标好「这部不洗」。
                self.scanner.set_disabled(cid, True)
        library.changed.set()
        return len(versions)


def _importer(request):
    return request.app.state.plex_importer


@router.get("/plex/import", responses=returns(rs.PlexImportOverview))
def overview(request: Request):
    """Plex 里可以认领的作品清单，以及上一批认领的进度。"""
    return _importer(request).overview()


@router.get("/plex/import/job", responses=returns(rs.PlexImportJob))
def job(request: Request):
    """只看这一批认领的进度，不重新读清单。"""
    return _importer(request).status()


@router.post(
    "/plex/import",
    status_code=202,
    responses={202: {"model": rs.PlexImportJob, "description": "已开始认领"}},
)
def start(request: Request, payload: rq.PlexImportStart):
    body = payload.raw()
    return _importer(request).start(body.get("ids"), body.get("hold_upgrade"))
