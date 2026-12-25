"""合并视频按章节预排与特别篇待核：基于 ffprobe 章节与片长/日期交叉核对，供人工确认。

两条原则：
1. 一卷多集：只根据本卷自己的章节和片长给出候选，绝不跨卷外推；缺章节或起始集接不上的卷
   保持 ``pending`` / ``position`` 状态，交由用户手动选定。
2. 特别篇待核：交叉核对标题、播出日期与片长后才给 ``S00`` 候选；未确认的特别篇显式停在
   ``pending``（待核）状态，绝不自动占用正片（``S01+``）集号。
"""

import re
import unicodedata
from pathlib import Path, PurePosixPath

from fastapi import HTTPException

from .. import catalog
from ..bd_structure import (
    bonus_material,
    episode_evidence,
    fold_title,
    in_specials_directory,
    mask_titles,
    seasons_in,
    titles_of,
)
from ..orders import follows_broadcast
from ..schemas.errors import inactive
from ..storage import dump
from ..transfers.service import load_assets
from . import volumes
from .core import (
    _FILE_DATE,
    MediaError,
    classify_in,
    confined,
    extract_air_date,
    probe,
    runtime_matches,
    token,
)
from .decisions import MAX_SEQUENCE, record_mappings
from .publish import source_roots
from .source_files import file_not_ready

_GENERIC_SPECIAL_TITLES = frozenset(
    {"ova", "oad", "special", "specials", "bonus", "extra", "特别篇", "特別篇"}
)


def _special_title_matches(relative, specials, work):
    """只按完整标题找候选特别篇，不先过滤日期和片长，以便后续说明冲突原因。"""
    path = PurePosixPath(str(relative).replace("\\", "/"))
    scoped = in_specials_directory(relative)
    parts = (path.name,) if scoped else path.parts
    if bonus_material(str(path), 0, work) or any(
        hints and 0 not in hints for hints in map(seasons_in, parts)
    ):
        return []
    norm = _FILE_DATE.sub(
        " ", mask_titles(unicodedata.normalize("NFKC", path.stem), titles_of(work))
    )
    tags = re.findall(r"[\[【(（]([^\]】)）]+)[\]】)）]", norm)
    plain = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", norm)
    plain = re.sub(r"(?i)(?:^|[\W_])(?:OVA|OAD|SP|special|S00)(?=$|[\W_])", " ", plain)
    names = {fold_title(plain)} if fold_title(plain) else {fold_title(v) for v in tags}
    if scoped:
        for value in [plain, *tags]:
            match = re.search(
                r"(?i)(?:\bbreak[ ._-]+time\b|小[剧劇][场場]|ミニアニメ|迷你[动動][画畫])"
                r"[\W_]+(.+)$",
                value,
            )
            if match:
                names.add(fold_title(match[1]))
    found = []
    for target in specials:
        if target.get("season") != 0:
            continue
        title = fold_title(target.get("title") or "")
        if len(title) < 3 or title.isdecimal() or title in _GENERIC_SPECIAL_TITLES:
            continue
        if title in names:
            found.append(target)
    return found


def _check_target(target, file_date, duration, *, title_matched=False):
    target_date = str(target.get("date") or "")[:10]
    date_state = "none"
    if file_date and target_date:
        date_state = "match" if file_date == target_date else "mismatch"
    rt = runtime_matches(duration, target.get("runtime"))
    runtime_state = "none" if rt is None else ("match" if rt else "mismatch")
    return {
        "title": "match" if title_matched else "none",
        "date": date_state,
        "runtime": runtime_state,
    }


def _mismatch_text(target, checks, file_date, duration):
    key = target["key"]
    parts = []
    if checks["date"] == "mismatch":
        target_date = str(target.get("date") or "")[:10]
        parts.append(f"文件名日期（{file_date}）与 {key} 播出日期（{target_date}）不符")
    if checks["runtime"] == "mismatch":
        expected = volumes.runtime_of(target)
        parts.append(
            f"视频时长（{volumes.clock(duration)}）与 {key} 片长（{volumes.clock(expected)}）不符"
        )
    return "；".join(parts)


def _basis_text(checks, *, label_hint=False):
    matched = []
    if label_hint:
        matched.append("集号标注")
    if checks["title"] == "match":
        matched.append("标题")
    if checks["date"] == "match":
        matched.append("播出日期")
    if checks["runtime"] == "match":
        matched.append("片长")
    if not matched:
        return ""
    if len(matched) == 1:
        return matched[0] + "一致"
    return "、".join(matched) + "相符"


def match_special(relative, specials, work, *, duration=None, tentative_key=None):
    """交叉核对标题、播出日期和片长，为特别篇生成待核候选。

    即使给出了 ``suggested_key``，也只是供人工核对的建议；任何一项证据冲突时清空建议并写明原因。
    """
    s00 = [t for t in specials if t.get("season") == 0]
    by_key = {t["key"]: t for t in s00}
    file_date = extract_air_date(PurePosixPath(str(relative).replace("\\", "/")).stem)
    title_hits = _special_title_matches(relative, s00, work)
    title_keys = {t["key"] for t in title_hits}

    if tentative_key and tentative_key in by_key:
        target = by_key[tentative_key]
        checks = _check_target(
            target, file_date, duration, title_matched=tentative_key in title_keys
        )
        if "mismatch" in checks.values():
            return {
                "suggested_key": None,
                "checks": checks,
                "basis": "",
                "reason": _mismatch_text(target, checks, file_date, duration),
                "detected_date": file_date,
            }
        return {
            "suggested_key": tentative_key,
            "checks": checks,
            "basis": _basis_text(checks, label_hint=True),
            "reason": "",
            "detected_date": file_date,
        }

    if title_hits:
        evaluated = [
            (t, _check_target(t, file_date, duration, title_matched=True)) for t in title_hits
        ]
        compatible = [(t, c) for t, c in evaluated if "mismatch" not in c.values()]
        if len(compatible) == 1:
            target, checks = compatible[0]
            return {
                "suggested_key": target["key"],
                "checks": checks,
                "basis": _basis_text(checks),
                "reason": "",
                "detected_date": file_date,
            }
        if not compatible:
            target, checks = evaluated[0]
            return {
                "suggested_key": None,
                "checks": checks,
                "basis": "",
                "reason": _mismatch_text(target, checks, file_date, duration),
                "detected_date": file_date,
            }
        return {
            "suggested_key": None,
            "checks": {"title": "match", "date": "none", "runtime": "none"},
            "basis": "",
            "reason": "有多个同名特别篇，请结合播出日期和片长手动核对",
            "detected_date": file_date,
        }

    if file_date:
        date_hits = [t for t in s00 if str(t.get("date") or "")[:10] == file_date]
        if len(date_hits) == 1:
            target = date_hits[0]
            checks = _check_target(target, file_date, duration, title_matched=False)
            if checks["runtime"] == "mismatch":
                return {
                    "suggested_key": None,
                    "checks": checks,
                    "basis": "",
                    "reason": _mismatch_text(target, checks, file_date, duration),
                    "detected_date": file_date,
                }
            return {
                "suggested_key": target["key"],
                "checks": checks,
                "basis": _basis_text(checks),
                "reason": "",
                "detected_date": file_date,
            }
        if len(date_hits) > 1:
            if duration:
                rt_hits = [
                    t for t in date_hits if runtime_matches(duration, t.get("runtime")) is True
                ]
                if len(rt_hits) == 1:
                    checks = {"title": "none", "date": "match", "runtime": "match"}
                    return {
                        "suggested_key": rt_hits[0]["key"],
                        "checks": checks,
                        "basis": _basis_text(checks),
                        "reason": "",
                        "detected_date": file_date,
                    }
            return {
                "suggested_key": None,
                "checks": {"title": "none", "date": "match", "runtime": "none"},
                "basis": "",
                "reason": "同一天播出的特别篇不止一集，请手动核对",
                "detected_date": file_date,
            }

    return {
        "suggested_key": None,
        "checks": {"title": "none", "date": "none", "runtime": "none"},
        "basis": "",
        "reason": "无法按标题、播出日期和片长唯一匹配，请手动核对",
        "detected_date": file_date,
    }


def _probe_optional(path, config):
    try:
        return probe(path, config), ""
    except (MediaError, OSError) as exc:
        message = exc.message if isinstance(exc, MediaError) else "无法读取媒体文件"
        return None, message


def _asset_lookup(assets, roots):
    """Map ``transfer_id:relative`` -> (asset, local_path | None)."""
    found = {}
    for asset in assets:
        rel = str(asset.get("relative") or Path(asset["path"]).name)
        tid = str(asset.get("transfer_id") or "")
        asset_id = f"{tid}:{rel}"
        path = None
        try:
            candidate = confined(asset["path"], roots)
            if not file_not_ready(candidate, asset):
                path = candidate
        except (MediaError, OSError, KeyError):
            path = None
        found[asset_id] = (asset, path)
    return found


def _is_special_file(rel, work):
    if in_specials_directory(rel) or bonus_material(rel, None, work):
        return True
    ev = episode_evidence(rel, "", work=work, use_release_season=False)
    return bool(ev.special or ev.season == 0)


def volume_candidates(data_dir, config, collection, assets, available_targets=None):
    """按下载任务分组，为合并视频（一卷多集）计算章节预排候选。

    仅在每个文件自身章节有效时给出集数与候选范围，绝不跨卷外推。
    """
    if collection["work"].get("kind") != "tv":
        return []
    targets = list(available_targets if available_targets is not None else collection["targets"])
    regular_targets = [t for t in targets if t.get("season")]
    if not regular_targets:
        return []
    seasons = {t["season"] for t in regular_targets}
    roots = source_roots(data_dir, config)
    by_id = _asset_lookup(assets, roots)
    work = collection["work"]
    report = collection.get("report") or {}
    videos = report.get("videos") or []
    transfers = {t["id"]: t for t in report.get("transfers") or () if isinstance(t, dict)}
    if not videos:
        # 尚未生成报告时，从就绪资产中筛出正片候选。
        manual_map = (collection.get("decisions") or {}).get("mappings") or {}
        videos = []
        for asset_id, (asset, _) in by_id.items():
            rel = str(asset.get("relative") or Path(asset["path"]).name)
            if classify_in(collection, rel) != "video":
                continue
            fixed = manual_map.get(asset_id, manual_map.get(rel))
            videos.append(
                {
                    "asset_id": asset_id,
                    "relative": rel,
                    "transfer_id": str(asset.get("transfer_id") or ""),
                    "keys": list(fixed) if isinstance(fixed, list) else [],
                    "mapping": "manual" if fixed is not None else None,
                }
            )

    grouped = {}
    for video in videos:
        if video.get("extra") or video.get("mapping") == "film":
            continue
        if video.get("mapping") == "manual" and not video.get("keys"):
            continue  # 已手动忽略
        keys = list(video.get("keys") or ())
        if keys and all(k.startswith("S00") for k in keys):
            continue
        rel = video["relative"]
        if not keys and _is_special_file(rel, work):
            continue
        tid = str(video.get("transfer_id") or "")
        grouped.setdefault(tid, []).append(video)

    results = []
    for tid, group_videos in grouped.items():
        # 只有包含未匹配视频、多集映射或卷号文件的下载任务才进入章节预排。
        interesting = any(
            not v.get("keys")
            or len(v.get("keys") or ()) > 1
            or volumes.volume_number(v["relative"]) is not None
            for v in group_videos
        )
        if not interesting:
            continue
        entries = []
        for video in group_videos:
            asset_id = video["asset_id"]
            rel = video["relative"]
            fixed = list(video.get("keys") or ())
            vol_num = volumes.volume_number(rel)
            season = volumes.season_of_volume(rel, seasons)
            season_targets = [
                t for t in regular_targets if season is None or t["season"] == season
            ]
            split = None
            reason = ""
            chapters = []
            duration = 0.0
            _, path = by_id.get(asset_id, (None, None))
            if path is not None:
                media, probe_error = _probe_optional(path, config)
                if media is not None:
                    duration = volumes.seconds((media.get("format") or {}).get("duration"))
                    chapters = volumes.chapter_previews(media)
                    if not fixed:
                        split, reason = volumes.split(media, season_targets)
                elif not fixed:
                    reason = probe_error
            elif not fixed:
                reason = "下载文件尚未就绪，暂不能读取章节"
            entries.append(
                {
                    "asset_id": asset_id,
                    "relative": rel,
                    "transfer_id": tid,
                    "number": vol_num,
                    "season": season,
                    "split": split,
                    "reason": reason,
                    "fixed": fixed,
                    "duration_seconds": duration,
                    "duration_clock": volumes.clock(duration) if duration else "",
                    "chapters": chapters,
                }
            )
        volumes.place(entries, regular_targets)
        items = []
        for entry in sorted(
            entries,
            key=lambda e: (e["number"] is None, e["number"] or 0, e["relative"]),
        ):
            sp = entry["split"]
            items.append(
                {
                    "asset_id": entry["asset_id"],
                    "relative": entry["relative"],
                    "transfer_id": tid,
                    "volume_number": entry["number"],
                    "season": entry["season"],
                    "duration_seconds": entry["duration_seconds"],
                    "duration_clock": entry["duration_clock"],
                    "chapters": entry["chapters"],
                    "episode_count": sp.count if sp else None,
                    "starts": list(sp.starts) if sp else [],
                    "basis": sp.basis if sp else "",
                    "sure": bool(sp.sure) if sp else False,
                    "status": entry["status"],
                    "keys": list(entry["keys"]),
                    "reason": entry["reason"],
                }
            )
        if not any(i["status"] in ("ready", "position", "pending") or len(i["keys"]) > 1 for i in items):
            continue
        results.append(
            {
                "transfer_id": tid,
                "title": (transfers.get(tid) or {}).get("title") or (tid or "下载任务"),
                "ready_count": sum(1 for i in items if i["status"] == "ready"),
                "items": items,
            }
        )
    return results


def special_candidates(data_dir, config, collection, assets, available_targets):
    """列出所有待核对（``pending``）的特别篇/短片，按标题、播出日期和片长交叉核对 S00 候选。"""
    if collection["work"].get("kind") != "tv":
        return []
    work = collection["work"]
    roots = source_roots(data_dir, config)
    by_id = _asset_lookup(assets, roots)
    report = collection.get("report") or {}
    specials = [t for t in available_targets if t.get("season") == 0]
    selected_keys = {t["key"] for t in collection["targets"]}
    broadcast = follows_broadcast(collection)

    raw = []
    seen = set()
    for item in report.get("scope_candidates") or ():
        if item.get("season") == 0 and item["asset_id"] not in seen:
            seen.add(item["asset_id"])
            raw.append(
                {
                    "asset_id": item["asset_id"],
                    "relative": item["relative"],
                    "transfer_id": item["asset_id"].partition(":")[0],
                    "tentative": item["keys"][0] if len(item.get("keys") or ()) == 1 else None,
                }
            )
    for video in report.get("videos") or ():
        aid = video["asset_id"]
        if aid in seen or video.get("keys") or video.get("extra") or video.get("mapping") == "manual":
            continue
        if _is_special_file(video["relative"], work):
            seen.add(aid)
            raw.append(
                {
                    "asset_id": aid,
                    "relative": video["relative"],
                    "transfer_id": str(video.get("transfer_id") or aid.partition(":")[0]),
                    "tentative": None,
                }
            )

    out = []
    for entry in raw:
        _, path = by_id.get(entry["asset_id"], (None, None))
        duration = 0.0
        if path is not None:
            media, _ = _probe_optional(path, config)
            if media is not None:
                duration = volumes.seconds((media.get("format") or {}).get("duration"))
        verdict = (
            match_special(
                entry["relative"],
                specials,
                work,
                duration=duration or None,
                tentative_key=entry["tentative"],
            )
            if broadcast
            else {
                "suggested_key": None,
                "checks": {"title": "none", "date": "none", "runtime": "none"},
                "basis": "",
                "reason": "当前片单使用非播出集序，请手动核对特别篇集号",
                "detected_date": extract_air_date(PurePosixPath(entry["relative"]).stem),
            }
        )
        suggested = verdict["suggested_key"]
        out.append(
            {
                "asset_id": entry["asset_id"],
                "relative": entry["relative"],
                "transfer_id": entry["transfer_id"],
                "status": "pending",
                "duration_seconds": duration,
                "duration_clock": volumes.clock(duration) if duration else "",
                "detected_date": verdict["detected_date"],
                "suggested_key": suggested,
                "checks": verdict["checks"],
                "basis": verdict["basis"],
                "reason": verdict["reason"],
                "in_scope": bool(suggested and suggested in selected_keys),
            }
        )
    return sorted(out, key=lambda x: x["relative"])


def _occupied(c):
    occupied = {
        r["key"]
        for r in (c.get("report") or {}).get("rows") or ()
        if r.get("source") or r.get("published") or r.get("downloaded")
    }
    for keys in (c.get("decisions") or {}).get("mappings", {}).values():
        occupied.update([keys] if isinstance(keys, str) else keys)
    return sorted(occupied)


def review_overview(library, cid):
    """合并视频章节预排 + 特别篇待核汇总（GET /api/collections/{cid}/media-review）。"""
    c = library.collection(cid)
    config = library._config_for(c)
    work = c["work"]
    if work.get("kind") != "tv":
        return {
            "volumes": [],
            "specials": [],
            "s00_targets": [],
            "occupied": _occupied(c),
            "token": token([cid, c["targets"], c["decisions"].get("mappings", {})]),
        }
    available = catalog.get_episodes(
        {**library.config(), "data_dir": library.folder},
        work["provider"],
        "tv",
        str(work["source_id"]),
        c["order"],
    )
    batch = load_assets(library.folder, config, c)
    assets = batch.get("assets", [])
    # 片单目标可能比刚取回的目录少 runtime 字段，按集号补全以便章节和特别篇核对片长。
    by_key = {t["key"]: t for t in available}
    scoped_targets = [
        {**by_key.get(t["key"], {}), **t, **({"runtime": by_key[t["key"]]["runtime"]} if t["key"] in by_key and by_key[t["key"]].get("runtime") and not t.get("runtime") else {})}
        for t in c["targets"]
    ]
    vol_groups = volume_candidates(library.folder, config, c, assets, scoped_targets)
    sp_items = special_candidates(library.folder, config, c, assets, available)
    occupied = set(_occupied(c))
    s00_targets = [
        {
            "key": t["key"],
            "season": t["season"],
            "episode": t["episode"],
            "title": t.get("title", ""),
            "date": t.get("date", ""),
            "runtime": t.get("runtime"),
            "occupied": t["key"] in occupied,
        }
        for t in available
        if t.get("season") == 0
    ]
    return {
        "volumes": vol_groups,
        "specials": sp_items,
        "s00_targets": s00_targets,
        "occupied": sorted(occupied),
        "token": token([cid, c["targets"], c["decisions"].get("mappings", {}), vol_groups, sp_items]),
    }


def validate_consecutive_range(ks, targets_by_key):
    """合并视频多集映射时，所有集必须属于同一季且连续。"""
    if len(ks) <= 1:
        return
    parsed = []
    for k in ks:
        t = targets_by_key.get(k)
        if not t or t.get("season") is None or t.get("episode") is None:
            raise HTTPException(422, "合并视频只能对应同一季内连续的剧集")
        parsed.append((int(t["season"]), int(t["episode"])))
    ordered = sorted(parsed)
    season, first = ordered[0]
    if ordered != [(season, first + i) for i in range(len(ordered))]:
        raise HTTPException(422, "合并视频只能对应同一季内连续的剧集")


def confirm_volumes(library, cid, body):
    """批量确认合并视频的集号范围，写入片单的手动映射。"""
    chosen = body.get("mappings")
    if (
        not isinstance(chosen, dict)
        or not 0 < len(chosen) <= MAX_SEQUENCE
        or not all(
            isinstance(asset_id, str)
            and asset_id
            and isinstance(ks, list)
            and bool(ks)
            and all(isinstance(k, str) for k in ks)
            for asset_id, ks in chosen.items()
        )
    ):
        raise HTTPException(422, "请至少选择一卷合并视频及其对应的集号范围")

    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise inactive()
        listed = {v["asset_id"] for v in (c.get("report") or {}).get("videos") or ()}
        if not set(chosen) <= listed:
            raise HTTPException(409, "下载文件已变化，请刷新后重新核对")
        targets_by_key = {t["key"]: t for t in c["targets"]}
        wanted = []
        normalized = {}
        for asset_id, ks in chosen.items():
            if not set(ks) <= targets_by_key.keys():
                raise HTTPException(422, "所选集号超出当前片单范围")
            validate_consecutive_range(ks, targets_by_key)
            ordered_keys = sorted(
                ks, key=lambda k: (int(targets_by_key[k]["season"]), int(targets_by_key[k]["episode"]))
            )
            normalized[asset_id] = ordered_keys
            wanted.extend(ordered_keys)
        if len(set(wanted)) != len(wanted):
            raise HTTPException(422, "有多个文件指定了同一集，请重新核对")
        record_mappings(c["decisions"], normalized)
        stamp_now = library.utcnow()
        with library.store.tx() as run:
            run(
                "UPDATE collections SET decisions=?,next_run=0,updated=? WHERE id=?",
                (dump(c["decisions"]), stamp_now, cid),
            )
            library.log(
                run,
                cid,
                "map",
                f"已确认 {len(normalized)} 卷合并视频映射（共 {len(wanted)} 集）",
                now=stamp_now,
            )
        library.changed.set()
    library.invalidate_reviews(cid)
    return {"confirmed": len(normalized), "episodes": len(wanted)}
