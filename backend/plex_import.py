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
- 主库文件还在旧版的「Season 01」目录里——入库前的命名整理会把登记过的文件搬进「S01」。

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
import uuid
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import plex
from .background import track_writer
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
from .media.movie_parts import STACKED, grouped, on_disk
from .media.other_extract import OtherScans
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
from .schemas.errors import CodedError, SettingsError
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
_TIER_LABELS = {"bd": "bdrip", "dvd": "dvd", "web": "web"}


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
    found.extend((root, "tv", "archive") for root in config.get("extra_tv_roots", []))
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


def _home(roots, kind, resolved):
    """``resolved`` 在哪个媒体库目录里。``roots`` 见 ``_resolved_roots``。"""
    for base, root, root_kind, collection_kind in roots:
        if root_kind == kind and resolved.is_relative_to(base):
            return root, collection_kind
    return None


def _resolved_roots(roots):
    return [(Path(root).resolve(), root, kind, collection) for root, kind, collection in roots]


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
            "rating_key": str(work.get("rating_key") or ""),
            # Plex 按剧集组排的剧，季集号是剧集组的：认领成同一个剧集组的片单。
            "order": _plex_order(work, provider, kind),
            "default_order": "aired",
            "plex_order": _plex_order(work, provider, kind),
            "plex_ep_meta": (work.get("season_ep_meta") or {}),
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
                if season >= 0:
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


def _whole_episode(paths):
    """一集的全部分段，按播放顺序列出；没有分段，或者还有别的版本时为空。Plex 只报第一段，
    其余几段从同一个文件夹里找。"""
    paths = list(paths)
    if not paths:
        return []
    parts = grouped(next((p for path in paths if (p := on_disk(None, path))), []))
    return parts if set(paths) <= set(parts) and not any(p.is_symlink() for p in parts) else []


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
    already = (
        "片库里已经有这一季特别篇"
        if unit["season"] == 0
        else ("片库里已经有这一季" if unit["season"] is not None else "片库里已经有这部电影")
    )
    if _taken(existing, ref, None).intersection(slots):
        result.update(status="exists", reason=already)
        return result
    whole = {}
    if unit["kind"] == "tv":
        # 一集分成 pt1、pt2 的，登记第一段，其余几段跟着它。
        for key, slot in slots.items():
            split = _whole_episode(_local(config, name, mounts) for name in slot["files"])
            if split:
                whole[key] = split
    if any(len(slot["files"]) != 1 and key not in whole for key, slot in slots.items()):
        multiple = any(len(slot["files"]) > 1 for slot in slots.values())
        result["reason"] = (
            "同一集在 Plex 里有多个版本，先留下一个再认领"
            if multiple
            else "Plex 没有给出文件路径，等下一次同步后再试"
        )
        return result
    paths, homes, bases = {}, set(), _resolved_roots(roots)
    for key, slot in slots.items():
        path = whole[key][0] if key in whole else _local(config, slot["files"][0], mounts)
        if path.is_symlink() or not path.is_file():
            result["reason"] = "星轨在本机找不到 Plex 里的文件：这个目录没有挂载进星轨，或者文件已经移走"
            return result
        # Plex 用折叠大小写的 Windows 路径去重。认领时恢复磁盘上的实际拼写，
        # 否则发行组、同名字幕和后续替换用的文件名会与原件不同。
        # 网络盘上每次解析路径都要来回，一个文件只解析一次。
        try:
            resolved = path.resolve()
        except OSError:
            resolved = None
        paths[key] = resolved if path.drive and resolved else path
        homes.add(resolved and _home(bases, unit["kind"], resolved))
    if None in homes or len(homes) != 1:
        result["reason"] = f"文件不在星轨的媒体库目录里，请核对{settings_path('tv_root')}中的目录"
        return result
    if unit["kind"] == "movie":
        parts, reason = _movie_parts(config, slots["movie"], paths["movie"], mounts)
        if reason:
            result["reason"] = reason
            return result
        result["parts"] = parts
    elif whole:
        result["episode_parts"] = whole
    if len(set(paths.values())) != len(paths):
        result["reason"] = "有的文件一个包含多集，暂不支持认领"
        return result
    root, collection_kind = homes.pop()
    if unit["kind"] == "tv" and root not in config.get("extra_tv_roots", []) and any(
        _LEGACY_SEASON.fullmatch(part)
        for path in paths.values()
        for part in path.parts[-3:-1]
    ):
        result["reason"] = "文件在旧版的「Season 01」目录里，认领后会被命名整理改名"
        return result
    # 对到另一段集号上认领的季，片单里的集号和 Plex 的不一样，要看文件本身是不是已经登记过。
    held = {name for other in existing.get(ref, ()) for name in other["files"]}
    if _taken(existing, ref, root).intersection(slots) or held.intersection(
        str(path) for path in paths.values()
    ):
        result.update(status="exists", reason=already)
        return result
    result["sample_files"] = [
        Path(slot["files"][0]).name
        for _, slot in sorted(slots.items())[:3]
        if slot.get("files")
    ]
    result.update(
        status="ready", root=root, collection_kind=collection_kind, paths=paths
    )
    return result


def _known_units(units, previous):
    """不查磁盘能给出的清单：上次核对过、文件没变的沿用结果，其余标成还在核对。"""
    checked = {u["id"]: u for u in previous}
    return [
        prev
        if (prev := checked.get(u["id"])) and prev["slots"] == u["slots"]
        else {
            **u,
            "status": "checking",
            "reason": "正在核对本机路径",
            "root": "",
            "collection_kind": "",
            "count": len(u["slots"]),
            "tier": summarize_tier([s["tier"] for s in u["slots"].values()]) or "unknown",
        }
        for u in units
    ]


def _public(unit):
    data = {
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
    if unit.get("sample_files"):
        data["sample_files"] = list(unit["sample_files"])
    if unit.get("kind") == "tv":
        data["default_order"] = unit.get("default_order") or "aired"
        data["plex_order"] = unit.get("plex_order") or unit.get("order") or "aired"
        if unit.get("season") == 0 and str(data["plex_order"]).startswith("group:"):
            s0_meta = (unit.get("plex_ep_meta") or {}).get("0") or {}
            generic = any(
                not (m.get("title") or "").strip()
                or re.fullmatch(r"Episode\s+\d+", str(m.get("title") or "").strip(), re.I)
                for m in s0_meta.values()
            ) if s0_meta else True
            data["specials_group_note"] = (
                "Plex 当前所选剧集组可能不包含特别篇（S00），将按默认集序识别分集，播放器片名可能缺失，不切换整剧排序"
                if generic
                else ""
            )
    return data


def _entry_tier(slot_tier, path, roots):
    tier = _TIER_LABELS.get(slot_tier)
    if tier:
        return tier
    return _TIER_LABELS.get(classify_source_text(str(path), roots=roots), "unknown")


def _duplicates(data_dir, collection, root, season, paths, segments=()):
    """季目录（或电影自己的文件夹）里不在认领之列、文件名却指向同一集的视频：
    ``{集: [文件名]}``。登记为 BD 后它们会被当成旧版本清掉。"""
    adopted = {_path_key(path) for path in (*paths.values(), *segments)}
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


def episode_plex_files(library, collection, key: str) -> list[str]:
    """Plex 报告的这部作品某一集（或电影）在本机上的路径，供更换容器后按集重新关联使用。"""
    config = {**library.config(), "data_dir": library.folder}
    if not config.get("plex_url"):
        return []
    status, works = plex.snapshot(
        library.folder,
        config,
        with_works=True,
        cached_only=True,
        activity=library.record_activity,
    )
    if status.get("state") != "ready":
        return []
    work = collection.get("work") or {}
    items = _plex_items(status, works, work)
    if not items:
        return []
    if work.get("kind") == "movie" or key == "movie":
        slot = "movie"
    else:
        m = re.fullmatch(r"S(\d+)E(\d+)", str(key))
        if not m:
            return []
        slot = (int(m[1]), int(m[2]))
    tiers = config.get("plex_section_tiers") or {}
    raw = [name for name, _, _ in _plex_files(items, slot, tiers)]
    if not raw:
        return []
    mounts = plex.library_mounts(config, works)
    paths = (_local(config, name, mounts) for name in raw)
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
    paths, tiers, problems, split = {}, {}, {}, {}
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
        if kind == "tv" and (whole := _whole_episode(p for p, _ in local.values())):
            split[key] = whole
            local = {_path_key(whole[0]): local[_path_key(whole[0])]}
        if not seen:
            problem("星轨在本机找不到 Plex 里的文件：这个目录没有挂载进星轨，或者文件已经移走", key)
        elif kind == "movie" and any(STACKED.search(p.stem) for p, _ in local.values()):
            problem("分段电影要从「从 Plex 认领」整部登记，也可以在「字幕」页直接给各段配字幕", key)
        elif len(local) > 1:
            problem("同一集在 Plex 里有多个版本，先在 Plex 里留下一个", key)
        elif local:
            [(path, tier)] = local.values()
            if kind == "tv" and not collection.get("decisions", {}).get("keep_layout") and any(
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
        for key, names in _duplicates(
            library.folder, collection, root, season, batch,
            [p for k in batch for p in split.get(k, ())],
        ).items():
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
            "parts": split.get(key, [])[1:],
        }
        for key, path in sorted(paths.items())
    ]
    return sorted(adopt(library.folder, config, collection, entries)), reason


_SYNC_ASSESS_LIMIT = 200
_DEFAULT_PAGE_SIZE = 50


def _work_group_key(unit: dict) -> tuple:
    """按作品分页的分组键：同一作品的不同季留在同一页。"""
    return (
        unit.get("section_key") or "",
        unit.get("provider") or "",
        unit.get("kind") or "",
        unit.get("source_id") or unit.get("title") or unit.get("id") or "",
    )


def _matches_query(unit: dict, q: str) -> bool:
    if not q:
        return True
    needle = q.strip().casefold()
    if not needle:
        return True
    return (
        needle in str(unit.get("title") or "").casefold()
        or needle in str(unit.get("source_id") or "").casefold()
        or needle in str(unit.get("section_title") or "").casefold()
        or needle in str(unit.get("id") or "").casefold()
    )


def _sort_units(units: list[dict]) -> list[dict]:
    return sorted(
        units,
        key=lambda u: (
            u.get("section_title") or "",
            u.get("title") or "",
            -1 if u.get("season") is None else u["season"],
            u.get("id") or "",
        ),
    )


class PlexImporter:
    """扫描 Plex 快照、按作品分页并缓存最近快照，在后台线程里逐个认领。一次只跑一批。"""

    def __init__(self, library, scanner=None):
        self.library = library
        self.scanner = scanner  # 自动洗版：认领时可以先把片单标成「这部不洗」
        self.lock = threading.Lock()
        self.thread = None
        self.job = {"state": "idle"}
        self.other_scans = OtherScans(self)
        self._snapshot: dict | None = None
        self._refresh_thread = None
        self._refresh_state: dict = {
            "state": "idle",
            "stage": "idle",
            "checked": 0,
            "total": 0,
            "started": 0.0,
            "finished": 0.0,
            "timings": {},
        }

    # ---- 清单与快照 ----

    def config(self):
        return {**self.library.config(), "data_dir": self.library.folder}

    def invalidate_snapshot(self):
        with self.lock:
            self._snapshot = None

    def _plex(self, config, *, cached_only=False):
        status, works = plex.snapshot(
            self.library.folder,
            config,
            with_works=True,
            cached_only=cached_only,
            activity=self.library.record_activity,
        )
        if status.get("state") != "ready":
            return status, [], []
        return status, _plex_units(config, works), plex.library_mounts(config, works)

    def _config_sig(self, config: dict) -> tuple:
        return (
            str(config.get("plex_url") or ""),
            str(config.get("tv_root") or ""),
            tuple(config.get("extra_tv_roots", [])),
            str(config.get("tracking_root") or ""),
            str(config.get("movie_root") or ""),
            str(config.get("plex_tracking_root") or ""),
            json.dumps(config.get("plex_section_tiers") or {}, sort_keys=True),
        )

    def scan(self, config=None, *, cached_only=False):
        """``(Plex 状态, 认领单位, Plex 与本机的路径对照)``。"""
        config = config or self.config()
        status, found, mounts = self._plex(config, cached_only=cached_only)
        roots = _roots(config)
        existing = _collections(self.library)
        units = _sort_units([_assess(u, config, roots, existing, mounts) for u in found])
        return status, units, mounts

    def plex_units(self, config):
        """Plex 清单里的全部单位，不查磁盘。"""
        return self._plex(config)[1]

    def unit(self, config, unit_id, *, registered=False):
        """只核对这一个单位，不为它把整个 Plex 清单的文件都查一遍；找不到时为 None。

        ``registered``：片库里登记过的也给出本机路径（状态仍是 exists）。
        """
        _, found, mounts = self._plex(config)
        raw = next((u for u in found if u["id"] == unit_id), None)
        if raw is None:
            return None
        roots = _roots(config)
        assessed = _assess(raw, config, roots, _collections(self.library), mounts)
        if registered and assessed["status"] == "exists":
            located = _assess(raw, config, roots, {}, mounts)
            if located.get("paths"):
                return {**located, "status": "exists", "reason": assessed["reason"]}
        return assessed

    def _store_snapshot(
        self,
        *,
        plex_status: dict,
        cfg_sig: tuple,
        units: list[dict],
        mounts,
        timings: dict,
        complete: bool,
        whole: bool = False,
    ) -> dict:
        snap = {
            "snapshot_id": "snap-" + uuid.uuid4().hex[:12],
            "updated": time.time(),
            "plex_updated": float(plex_status.get("updated") or 0),
            "plex": {
                k: plex_status.get(k)
                for k in ("state", "message", "syncing", "updated")
            },
            "cfg_sig": cfg_sig,
            "units": units,
            "mounts": mounts,
            "timings": timings,
            "complete": complete,
            "whole": whole,
        }
        if "settings" in plex_status:
            snap["plex"]["settings"] = plex_status["settings"]
        with self.lock:
            self._snapshot = snap
        return snap

    def _refresh_progress(self) -> dict:
        with self.lock:
            return self._refresh_progress_locked()

    def _refresh_progress_locked(self) -> dict:
        return {
            **self._refresh_state,
            "timings": dict(self._refresh_state.get("timings") or {}),
        }

    def start_refresh(self, config=None) -> dict:
        """在后台刷新完整认领快照，记录排队、Plex 查询、路径核对、结果组装四阶段耗时。"""
        config = config or self.config()
        queued_at = time.perf_counter()
        with self.lock:
            if self._refresh_state.get("state") == "running":
                return self._refresh_progress_locked()
            self._refresh_state = {
                "state": "running",
                "stage": "queue",
                "checked": 0,
                "total": 0,
                "started": time.time(),
                "finished": 0.0,
                "timings": {},
            }
            self._refresh_thread = threading.Thread(
                target=self._run_refresh,
                args=(config, queued_at),
                daemon=True,
                name="plex-import-refresh",
            )
            self._refresh_thread.start()
            track_writer(self.library.folder, self._refresh_thread)
            return self._refresh_progress_locked()

    def _run_refresh(self, config: dict, queued_at: float):
        started = time.perf_counter()
        queue_ms = round((started - queued_at) * 1000, 1)
        try:
            with self.lock:
                self._refresh_state["stage"] = "plex"
            t0 = time.perf_counter()
            status, found, mounts = self._plex(config, cached_only=True)
            if status.get("state") != "ready":
                status, found, mounts = self._plex(config, cached_only=False)
            plex_ms = round((time.perf_counter() - t0) * 1000, 1)
            if status.get("state") != "ready":
                # Plex 连不上或还没同步好时清单是空的，不能拿它换掉已有的快照。
                with self.lock:
                    self._refresh_state.update(state="error", stage="done", finished=time.time())
                return

            with self.lock:
                self._refresh_state["stage"] = "paths"
                self._refresh_state["total"] = len(found)
            t1 = time.perf_counter()
            roots = _roots(config)
            existing = _collections(self.library)
            assessed = []
            for idx, unit in enumerate(found, 1):
                assessed.append(_assess(unit, config, roots, existing, mounts))
                if idx % 25 == 0 or idx == len(found):
                    with self.lock:
                        self._refresh_state["checked"] = idx
            path_check_ms = round((time.perf_counter() - t1) * 1000, 1)

            with self.lock:
                self._refresh_state["stage"] = "assemble"
            t2 = time.perf_counter()
            units = _sort_units(assessed)
            assemble_ms = round((time.perf_counter() - t2) * 1000, 1)
            timings = {
                "queue_ms": queue_ms,
                "plex_ms": plex_ms,
                "path_check_ms": path_check_ms,
                "assemble_ms": assemble_ms,
                "total_ms": round(queue_ms + plex_ms + path_check_ms + assemble_ms, 1),
            }
            self._store_snapshot(
                plex_status=status,
                cfg_sig=self._config_sig(config),
                units=units,
                mounts=mounts,
                timings=timings,
                complete=True,
            )
            with self.lock:
                self._refresh_state.update(
                    state="ready",
                    stage="done",
                    checked=len(units),
                    total=len(units),
                    finished=time.time(),
                    timings=timings,
                )
        except Exception:
            log.exception("刷新 Plex 认领清单失败")
            with self.lock:
                self._refresh_state.update(
                    state="error",
                    stage="done",
                    finished=time.time(),
                )

    def _paginate_by_work(
        self, units: list[dict], page: int, page_size: int
    ) -> tuple[list[dict], dict]:
        groups: list[tuple[tuple, list[dict]]] = []
        by_key: dict[tuple, list[dict]] = {}
        for u in units:
            gk = _work_group_key(u)
            bucket = by_key.get(gk)
            if bucket is None:
                bucket = []
                by_key[gk] = bucket
                groups.append((gk, bucket))
            bucket.append(u)
        total_works = len(groups)
        total_units = len(units)
        if page_size <= 0:
            return units, {
                "page": 1,
                "page_size": total_works or _DEFAULT_PAGE_SIZE,
                "total_works": total_works,
                "total_units": total_units,
                "total_pages": 1,
                "has_more": False,
            }
        total_pages = max(1, (total_works + page_size - 1) // page_size)
        current_page = min(max(1, page), total_pages)
        start = (current_page - 1) * page_size
        page_groups = groups[start : start + page_size]
        page_units = [u for _, bucket in page_groups for u in bucket]
        return page_units, {
            "page": current_page,
            "page_size": page_size,
            "total_works": total_works,
            "total_units": total_units,
            "total_pages": total_pages,
            "has_more": current_page < total_pages,
        }

    def overview(
        self,
        *,
        page: int = 1,
        page_size: int = _DEFAULT_PAGE_SIZE,
        q: str = "",
        section: str = "",
        status_filter: str = "",
        refresh: bool = False,
        queue_started: float | None = None,
    ):
        t_enter = time.perf_counter()
        queue_ms = round((t_enter - queue_started) * 1000, 1) if queue_started else 0.0
        config = self.config()
        cfg_sig = self._config_sig(config)
        has_query = bool((q or "").strip())

        with self.lock:
            cached = self._snapshot

        # 优先返回最近快照：第二次打开、翻页或 Plex 慢时单项检索直接命中，不阻塞整表重扫。
        use_cached = (
            cached is not None
            and cached["cfg_sig"] == cfg_sig
            and not refresh
            and (
                cached["complete"]
                # 全量清单还在后台核对路径：先给已知的，核对完换成完整的快照。
                or cached["whole"] and page_size <= 0 and not has_query
                and self._refresh_progress()["state"] == "running"
            )
        )
        # 检查片库集合是否新增/删除或 Plex 快照版本更新（不触发慢网络同步）。
        if use_cached and not has_query:
            plex_peek, _ = plex.snapshot(
                self.library.folder, config, with_works=False, cached_only=True
            )
            if plex_peek.get("state") == "ready" and float(plex_peek.get("updated") or 0) != cached["plex_updated"]:
                use_cached = False
            elif len(cached["units"]) <= _SYNC_ASSESS_LIMIT:
                # 小型库每次直接轻查片单变化以保持实时性。
                use_cached = False

        if use_cached:
            t_asm = time.perf_counter()
            filtered = [
                u
                for u in cached["units"]
                if _matches_query(u, q)
                and (not section or u["section_key"] == section)
                and (not status_filter or u["status"] == status_filter)
            ]
            page_units, pagination = self._paginate_by_work(filtered, page, page_size)
            assemble_ms = round((time.perf_counter() - t_asm) * 1000, 1)
            timings = {
                **cached["timings"],
                "queue_ms": queue_ms,
                "assemble_ms": assemble_ms,
                "from_cache": True,
            }
            return {
                "plex": cached["plex"],
                "upgrade_enabled": upgrade_rules.enabled(config),
                "units": [_public(u) for u in page_units],
                "job": self.status(),
                "snapshot_id": cached["snapshot_id"],
                "snapshot_updated": cached["updated"],
                "from_cache": True,
                "pagination": pagination,
                "timings": timings,
                "refresh": self._refresh_progress(),
            }

        # 单项检索在 Plex 慢/同步中时仍直接读本地缓存快照，避免卡死。
        t_plex = time.perf_counter()
        status, raw_units, mounts = self._plex(config, cached_only=has_query)
        if not has_query and status.get("state") != "ready" and not status.get("syncing"):
            status, raw_units, mounts = self._plex(config, cached_only=False)
        plex_ms = round((time.perf_counter() - t_plex) * 1000, 1)
        summary = {k: status.get(k) for k in ("state", "message", "syncing", "updated")}
        if "settings" in status:
            summary["settings"] = status["settings"]

        if status.get("state") != "ready":
            # Plex 尚未就绪或较慢，若仍有旧快照且在单项检索，则返回旧快照（标记 stale）供浏览，提交时仍严格拦截。
            if cached is not None and cached["cfg_sig"] == cfg_sig:
                filtered = [
                    u
                    for u in cached["units"]
                    if _matches_query(u, q)
                    and (not section or u["section_key"] == section)
                    and (not status_filter or u["status"] == status_filter)
                ]
                page_units, pagination = self._paginate_by_work(filtered, page, page_size)
                return {
                    "plex": summary,
                    "upgrade_enabled": upgrade_rules.enabled(config),
                    "units": [_public(u) for u in page_units],
                    "job": self.status(),
                    "snapshot_id": cached["snapshot_id"],
                    "snapshot_updated": cached["updated"],
                    "from_cache": True,
                    "pagination": pagination,
                    "timings": {
                        "queue_ms": queue_ms,
                        "plex_ms": plex_ms,
                        "path_check_ms": 0.0,
                        "assemble_ms": 0.0,
                        "total_ms": round(queue_ms + plex_ms, 1),
                    },
                    "refresh": self._refresh_progress(),
                }
            return {
                "plex": summary,
                "upgrade_enabled": upgrade_rules.enabled(config),
                "units": [],
                "job": self.status(),
                "snapshot_id": "",
                "snapshot_updated": 0.0,
                "from_cache": False,
                "pagination": {
                    "page": 1,
                    "page_size": page_size,
                    "total_works": 0,
                    "total_units": 0,
                    "total_pages": 1,
                    "has_more": False,
                },
                "timings": {
                    "queue_ms": queue_ms,
                    "plex_ms": plex_ms,
                    "path_check_ms": 0.0,
                    "assemble_ms": 0.0,
                    "total_ms": round(queue_ms + plex_ms, 1),
                },
                "refresh": self._refresh_progress(),
            }

        raw_sorted = _sort_units(raw_units)
        roots = _roots(config)
        existing = _collections(self.library)

        # 大库首次打开或单项检索：先只对当前筛选/分页命中的作品做磁盘核对，毫秒级返回；
        # 非检索的大库同时在后台异步跑完整快照并单列进度。
        t_path = time.perf_counter()
        if has_query or len(raw_sorted) > _SYNC_ASSESS_LIMIT:
            matched_raw = [
                u
                for u in raw_sorted
                if _matches_query(u, q) and (not section or u["section_key"] == section)
            ]
            page_raw, pagination = self._paginate_by_work(matched_raw, page, page_size)
            # 一次要全部时不在请求里逐个查磁盘：几千个文件在网络盘上要等很久。
            whole = page_size <= 0 and not has_query
            if whole:
                same = cached is not None and cached["complete"] and cached["cfg_sig"] == cfg_sig
                assessed_page = _known_units(page_raw, cached["units"] if same else ())
            else:
                assessed_page = [_assess(u, config, roots, existing, mounts) for u in page_raw]
            if status_filter:
                assessed_page = [u for u in assessed_page if u["status"] == status_filter]
            path_check_ms = round((time.perf_counter() - t_path) * 1000, 1)
            t_asm = time.perf_counter()
            public_units = [_public(u) for u in assessed_page]
            assemble_ms = round((time.perf_counter() - t_asm) * 1000, 1)
            timings = {
                "queue_ms": queue_ms,
                "plex_ms": plex_ms,
                "path_check_ms": path_check_ms,
                "assemble_ms": assemble_ms,
                "total_ms": round(queue_ms + plex_ms + path_check_ms + assemble_ms, 1),
            }
            snap_id = cached["snapshot_id"] if (cached and cached["cfg_sig"] == cfg_sig) else ""
            snap_updated = cached["updated"] if (cached and cached["cfg_sig"] == cfg_sig) else 0.0
            if not has_query:
                # 首次大库打开：先存一个当前页的可用快照并立即启动后台全量刷新。
                partial = self._store_snapshot(
                    plex_status=status,
                    cfg_sig=cfg_sig,
                    units=assessed_page,
                    mounts=mounts,
                    timings=timings,
                    complete=False,
                    whole=whole and not section and not status_filter,
                )
                snap_id = partial["snapshot_id"]
                snap_updated = partial["updated"]
                if refresh or cached is None or cached["cfg_sig"] != cfg_sig or not cached["complete"]:
                    self.start_refresh(config)
            return {
                "plex": summary,
                "upgrade_enabled": upgrade_rules.enabled(config),
                "units": public_units,
                "job": self.status(),
                "snapshot_id": snap_id,
                "snapshot_updated": snap_updated,
                "from_cache": False,
                "pagination": pagination,
                "timings": timings,
                "refresh": self._refresh_progress(),
            }

        assessed_all = [_assess(u, config, roots, existing, mounts) for u in raw_sorted]
        path_check_ms = round((time.perf_counter() - t_path) * 1000, 1)
        t_asm = time.perf_counter()
        filtered = [
            u
            for u in assessed_all
            if _matches_query(u, q)
            and (not section or u["section_key"] == section)
            and (not status_filter or u["status"] == status_filter)
        ]
        page_units, pagination = self._paginate_by_work(filtered, page, page_size)
        public_units = [_public(u) for u in page_units]
        assemble_ms = round((time.perf_counter() - t_asm) * 1000, 1)
        timings = {
            "queue_ms": queue_ms,
            "plex_ms": plex_ms,
            "path_check_ms": path_check_ms,
            "assemble_ms": assemble_ms,
            "total_ms": round(queue_ms + plex_ms + path_check_ms + assemble_ms, 1),
        }
        snap = self._store_snapshot(
            plex_status=status,
            cfg_sig=cfg_sig,
            units=assessed_all,
            mounts=mounts,
            timings=timings,
            complete=True,
        )
        return {
            "plex": summary,
            "upgrade_enabled": upgrade_rules.enabled(config),
            "units": public_units,
            "job": self.status(),
            "snapshot_id": snap["snapshot_id"],
            "snapshot_updated": snap["updated"],
            "from_cache": False,
            "pagination": pagination,
            "timings": timings,
            "refresh": self._refresh_progress(),
        }

    def status(self):
        with self.lock:
            return {
                **self.job,
                "skipped": list(self.job.get("skipped", ())),
                "collections": list(self.job.get("collections", ())),
            }

    # ---- 认领 ----

    def start(self, ids, hold_upgrade=False, snapshot_id=None):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise HTTPException(422, "请先选择要认领的作品")
        if hold_upgrade not in (None, True, False):
            raise HTTPException(422, "hold_upgrade 需要布尔值")
        config = self.config()
        # 旧快照不得授权覆盖。如果带了 snapshot_id，先校验是否是当前有效快照，
        # 且无论是否带 snapshot_id，提交前都对所选条目重新核对磁盘文件与片库状态。
        if snapshot_id is not None:
            with self.lock:
                current_snap = self._snapshot
            if (
                current_snap is None
                or str(snapshot_id) != current_snap["snapshot_id"]
                or current_snap["cfg_sig"] != self._config_sig(config)
            ):
                raise HTTPException(
                    409, "清单快照已过期，请刷新清单重新核对文件后再认领"
                )
        status, raw_units, mounts = self._plex(config, cached_only=False)
        if status.get("state") != "ready":
            message = status.get("message") or "Plex 媒体库还没有同步好"
            if status.get("state") in {"unconfigured", "error"}:
                raise SettingsError(message, "plex_url", status_code=409)
            raise HTTPException(409, message)
        if snapshot_id is not None:
            with self.lock:
                current_snap = self._snapshot
            if current_snap is not None and float(status.get("updated") or 0) != current_snap["plex_updated"]:
                raise HTTPException(
                    409, "Plex 媒体库自上次快照后已更新，请刷新清单重新核对后再认领"
                )
        raw_by_id = {u["id"]: u for u in raw_units}
        unknown = [i for i in ids if i not in raw_by_id]
        if unknown:
            raise HTTPException(409, "Plex 媒体库已经变化，请刷新清单后重新选择")
        roots = _roots(config)
        existing = _collections(self.library)
        chosen = [
            _assess(raw_by_id[i], config, roots, existing, mounts)
            for i in dict.fromkeys(ids)
        ]
        # 如果带了 snapshot_id，核对所选条目的最新文件状态是否仍与快照一致，防止旧快照授权覆盖。
        if snapshot_id is not None:
            with self.lock:
                snap_by_id = {
                    u["id"]: u
                    for u in ((self._snapshot or {}).get("units") or ())
                }
            for unit in chosen:
                prev = snap_by_id.get(unit["id"])
                # 还没核对过路径的没有可比的旧状态，以刚才的核对为准。
                if prev is not None and prev.get("status") != "checking" and (
                    prev.get("status") != unit.get("status")
                    or prev.get("count") != unit.get("count")
                    or {k: str(v) for k, v in (prev.get("paths") or {}).items()}
                    != {k: str(v) for k, v in (unit.get("paths") or {}).items()}
                ):
                    raise HTTPException(
                        409, "所选作品的文件或片库状态自快照后已变化，请刷新清单重新核对后再认领"
                    )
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
                "collections": [],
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
            track_writer(self.library.folder, self.thread)
        return self.status()

    def _note(self, unit, reason=None, episodes=0, collection_id=None):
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
                if collection_id:
                    self.job["collections"].append(
                        {
                            "id": collection_id,
                            "unit_id": unit["id"],
                            "title": unit["title"],
                            "season": unit["season"],
                            "episodes": episodes,
                            "phase": "scanning",
                        }
                    )

    def _run(self, chosen, hold_upgrade=False, mounts=()):
        # BD 先认领：同一季在两个库里各有一份时，留下 BD 那一份。
        chosen = sorted(chosen, key=lambda u: u["tier"] != "bd")
        try:
            for unit in chosen:
                try:
                    episodes, cid = self._adopt_unit(unit, hold_upgrade, mounts)
                    self._note(unit, episodes=episodes, collection_id=cid)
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
            self.invalidate_snapshot()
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
        """认领一个单位，返回 ``(登记的集数, 新建片单 ID)``。不能认领时抛出说明原因的异常。"""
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
            # Plex 选用了不含 S00 的 TMDB 剧集组时，特别篇按默认 aired 集序认领，不改动整剧排序。
            if not targets and unit["season"] == 0 and str(order).startswith("group:"):
                order = "aired"
                available = get_episodes(config, provider, kind, source_id, "aired")
                targets = [t for t in available if t.get("season") == 0]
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
        # 同一部电影、同一集的其余几段不是另一份文件。
        split = {key: (unit.get("episode_parts") or {}).get(plex_key) or parts for key, plex_key in origin.items()}
        extra = _duplicates(
            library.folder, draft, root, unit["season"], paths, [p for ps in split.values() for p in ps]
        )
        if extra:
            raise MediaError(
                "ADOPT_DUPLICATE",
                ("文件夹里还有这部电影的别的文件：" if kind == "movie" else "季目录里同一集还有别的文件：")
                + _named(n for names in extra.values() for n in names),
            )
        ensure_root(library.folder, root, register=True)
        source_roots = [r for r, _, _ in _roots(config)]
        entries = [
            {
                "key": key,
                "path": path,
                "tier": _entry_tier(unit["slots"][origin[key]]["tier"], path, source_roots),
                "release_group": next(iter(credited_groups(path.name)), ""),
                "parts": split[key][1:],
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
                preserve_tv_layout=root in config.get("extra_tv_roots", []),
            )
            cid = collection["id"]
            try:
                versions = adopt(library.folder, self.config(), collection, entries)
            except Exception:
                # 文件没登记上，空片单不留在片库里。
                with library.store.tx() as run:
                    run("DELETE FROM upgrade_watches WHERE collection_id=?", (cid,))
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
        return len(versions), cid


def _importer(request):
    return request.app.state.plex_importer


@router.get("/plex/import", responses=returns(rs.PlexImportOverview))
def overview(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(_DEFAULT_PAGE_SIZE, ge=0, le=500),
    q: str = "",
    section: str = "",
    status: str = "",
    refresh: bool = False,
):
    """Plex 里可以认领的作品清单（按作品分页、优先返回带更新时间的最近快照），以及认领进度。"""
    t0 = time.perf_counter()
    received = getattr(request.state, "received", None)
    queue = max(0.0, t0 - received) if received is not None else 0.0
    result = _importer(request).overview(
        page=page,
        page_size=page_size,
        q=q,
        section=section,
        status_filter=status,
        refresh=refresh,
        queue_started=received,
    )
    dur = time.perf_counter() - t0
    response.headers["Server-Timing"] = (
        f"queue;dur={queue * 1000:.1f}, overview;dur={dur * 1000:.1f}"
    )
    return result


@router.post("/plex/import/refresh", status_code=202, responses={202: {"model": rs.PlexImportRefresh}})
def refresh_overview(request: Request):
    """在后台刷新完整认领快照，并单列进度与各阶段耗时。"""
    return _importer(request).start_refresh()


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
    return _importer(request).start(
        body.get("ids"),
        body.get("hold_upgrade"),
        snapshot_id=body.get("snapshot_id"),
    )


@router.post(
    "/plex/import/season-remap/preview",
    responses=returns(rs.SeasonRemapPreview),
)
def season_remap_preview(request: Request, payload: rq.SeasonRemapPreviewRequest):
    """错季改号只读预览（视频、同名字幕、原季保留的 Other、缺集与原播放记录说明）。"""
    from .media import inventory_reorg

    body = payload.raw()
    try:
        return inventory_reorg.preview_season_remap(
            _importer(request),
            str(body.get("unit_id") or ""),
            body.get("target_season"),
            watch_policy=str(body.get("watch_policy") or "keep_on_old_season"),
            first_episode=body.get("first_episode"),
        )
    except MediaError as exc:
        raise CodedError(422, exc.code, exc.message) from None


@router.post(
    "/plex/import/season-remap/apply",
    responses=returns(rs.SeasonRemapApplyResult),
)
def season_remap_apply(request: Request, payload: rq.SeasonRemapApplyRequest):
    """确认预览后执行错季改号，原季 Other / 附加文件保持不动。"""
    from .media import inventory_reorg

    try:
        return inventory_reorg.apply_season_remap(_importer(request), payload.raw())
    except MediaError as exc:
        status_code = 409 if exc.code in {"REMAP_STALE", "REMAP_CONFLICT", "REORG_CONFLICT"} else 422
        raise CodedError(status_code, exc.code, exc.message) from None


@router.get("/plex/import/pairing", responses=returns(rs.InventoryPairingOverview))
def pairing_overview(request: Request, unit_id: str = Query(..., min_length=1)):
    """分别列出该季/特别篇的视频与外挂字幕及其集号、片长和字幕时间轴摘要。"""
    from .media import inventory_reorg

    try:
        return inventory_reorg.inspect_pairing(_importer(request), unit_id)
    except MediaError as exc:
        raise CodedError(422, exc.code, exc.message) from None


@router.post(
    "/plex/import/pairing/preview",
    responses=returns(rs.InventoryPairingPreview),
)
def pairing_preview(request: Request, payload: rq.InventoryPairingPreviewRequest):
    """预览只改名或重新配对后的双时间轴与冲突情况，不改动任何文件。"""
    from .media import inventory_reorg

    try:
        return inventory_reorg.preview_pairing(_importer(request), payload.raw())
    except MediaError as exc:
        raise CodedError(422, exc.code, exc.message) from None


@router.post(
    "/plex/import/pairing/apply",
    responses=returns(rs.InventoryPairingApplyResult),
)
def pairing_apply(request: Request, payload: rq.InventoryPairingApplyRequest):
    """确认后执行视频与字幕的改名/重新配对，不改字幕正文，返回批次号供撤销。"""
    from .media import inventory_reorg

    try:
        return inventory_reorg.apply_pairing(_importer(request), payload.raw())
    except MediaError as exc:
        status_code = 409 if exc.code in {"PAIRING_STALE", "PAIRING_CONFLICT", "REORG_CONFLICT"} else 422
        raise CodedError(status_code, exc.code, exc.message) from None


@router.post(
    "/plex/import/pairing/undo",
    responses=returns(rs.InventoryReorgUndoResult),
)
def pairing_undo(request: Request, payload: rq.InventoryReorgUndoRequest):
    """撤销整组改名/配对变更，还原全部文件到原路径。"""
    from .media import inventory_reorg

    body = payload.raw()
    try:
        result = inventory_reorg.undo_batch(
            request.app.state.library, str(body.get("batch_id") or "")
        )
        _importer(request).invalidate_snapshot()
        return result
    except MediaError as exc:
        status_code = (
            409
            if exc.code in {"UNDO_CONFLICT", "UNDO_CHANGED", "UNDO_ALREADY", "PAIRING_CONFLICT"}
            else 422
        )
        raise CodedError(status_code, exc.code, exc.message) from None


@router.get("/plex/import/other-videos")
def other_videos_overview(request: Request, unit_id: str = Query(..., min_length=1)):
    """扫描剧集或电影 Other 目录中未被 Plex 正篇引用的视频与同名字幕。

    几秒内读不完时返回 ``state: running`` 和进度，过一会儿用同一个地址再取。
    """
    try:
        return _importer(request).other_scans.read(unit_id)
    except MediaError as exc:
        raise CodedError(409 if exc.code == "SCAN_BUSY" else 422, exc.code, exc.message) from None


@router.delete("/plex/import/other-videos")
def other_videos_cancel(request: Request, unit_id: str = Query(..., min_length=1)):
    """取消这部作品正在进行的附加目录扫描；只读操作，没有要还原的东西。"""
    return _importer(request).other_scans.cancel(unit_id)


@router.post("/plex/import/other-videos/preview")
def other_videos_preview(request: Request, payload: rq.OtherExtractPreviewRequest):
    """只读预览将 Other 中的独立电影或独立剧集移入目标库，含字幕后缀规范提示。"""
    from .media import other_extract

    try:
        return other_extract.preview_other_extract(_importer(request), payload.raw())
    except MediaError as exc:
        raise CodedError(422, exc.code, exc.message) from None


@router.post("/plex/import/other-videos/apply")
def other_videos_apply(request: Request, payload: rq.OtherExtractApplyRequest):
    """确认预览后将选中视频与外挂字幕移入目标库，原目录其余文件不变，支持撤销。"""
    from .media import other_extract

    try:
        return other_extract.apply_other_extract(_importer(request), payload.raw())
    except MediaError as exc:
        status_code = 409 if exc.code in {"EXTRACT_STALE", "EXTRACT_CONFLICT", "REORG_CONFLICT"} else 422
        raise CodedError(status_code, exc.code, exc.message) from None
