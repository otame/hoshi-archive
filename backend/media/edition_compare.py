"""片源版本特征与发行清单只读比对。

将每集的四类证据完全分开展示：
1. 文件名标注（filename_tags）：仅从文件名解析出的片源（WEB/BD）、音轨与字幕标记；
2. 容器实际轨道（container_tracks）：通过 ffprobe 读取的视频/音轨/内封字幕及外部同名字幕；
3. 历史来源（ledger_history）：入库台账中记录过的片源、压制组和关联下载任务；
4. 发行清单比对（manifest_comparison）：支持跨季度编号偏移（如发行 01–25 对应库内 26–50），
   先按标题与集号定位，再逐个核对视频与外部字幕的字节大小，提示可能已有同版。

严格只读：大小与音轨相符只用于提示，绝不据此自动覆盖、改名或删除任何文件。
"""

import json
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

from ..db import transfer_path
from ..release_groups import credited_groups
from ..transfers.store import db as transfer_db
from .core import VIDEO_SUFFIXES, MediaError, probe
from .duplicates import _companion_subtitles
from .ledger import classify_source_text
from .plan_summary import describe_tracks
from .publish import _path_key
from .release_assets import SIDECARS
from .subtitles import database, language

_AUDIO_TAG_RE = re.compile(
    r"(?<![a-z0-9])(FLAC|AAC|AC3|EAC3|DDP?(?:\s*5\.1)?|DTS(?:-HD)?|Opus|PCM|LPCM|ALAC|TrueHD)(?![a-z0-9])",
    re.IGNORECASE,
)
_SUB_TAG_RE = re.compile(
    r"(?<![a-z0-9])((?:\d+\s*x\s*)?(?:SRT|ASS|SSA|PGS|SUP|SUB|CHS|CHT|简繁|双语|简日|繁日))(?![a-z0-9])",
    re.IGNORECASE,
)
_MANIFEST_EP_PATTERNS = (
    re.compile(r"(?<![a-z0-9])S\d{1,2}E(\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?:^|[\s\[\(\-_第])E(?:P)?(\d{1,3})(?:[\s\]\)\-_话話集.]|$)", re.IGNORECASE),
    re.compile(r"(?:^|[\s\[\(\-_])(\d{2,3})(?:v\d)?(?:[\s\]\)\-_.]|$)", re.IGNORECASE),
)
_RESOLUTION_TOKENS = frozenset({480, 576, 720, 1080, 2160, 264, 265})


def _filename_tags(name: str) -> dict:
    tier = classify_source_text(name)
    audio_tags = list(dict.fromkeys(m.group(1).upper() for m in _AUDIO_TAG_RE.finditer(name)))
    subtitle_tags = list(dict.fromkeys(m.group(1) for m in _SUB_TAG_RE.finditer(name)))
    groups = list(credited_groups(name))
    return {
        "source_tier": tier or "unknown",
        "audio_tags": audio_tags,
        "subtitle_tags": subtitle_tags,
        "release_group": groups[0] if groups else "",
    }


def _extract_manifest_episode(name: str) -> int | None:
    stem = Path(name).stem
    # 去掉常见分辨率、年份、编码数字（如 1080p、2024、x265、10bit、2xSRT）。
    cleaned = re.sub(
        r"(?<![a-z0-9])(?:19|20)\d{2}(?![a-z0-9])|\d+p|\d+\s*x\s*(?:srt|ass|ssa)|[xh]\.?26[45]|10bit|8bit|5\.1|2\.0",
        " ",
        stem,
        flags=re.IGNORECASE,
    )
    for pat in _MANIFEST_EP_PATTERNS:
        matches = [int(m.group(1)) for m in pat.finditer(cleaned)]
        filtered = [n for n in matches if 1 <= n <= 999 and n not in _RESOLUTION_TOKENS]
        if filtered:
            return filtered[-1]
    return None


def _probe_container(path: Path, config: dict) -> dict:
    if not path.is_file() or path.is_symlink():
        return {
            "exists": False,
            "size": 0,
            "video": "",
            "audio": [],
            "audio_codecs": [],
            "embedded_subtitles": [],
            "probe_error": "文件不存在",
        }
    size = int(path.stat().st_size)
    try:
        streams = probe(path, config)["streams"]
        tracks = describe_tracks(streams, path)
        audio_codecs = list(
            dict.fromkeys(
                str(s.get("codec_name") or "").upper()
                for s in streams
                if s.get("codec_type") == "audio" and s.get("codec_name")
            )
        )
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        v_parts = []
        if video and video.get("height"):
            v_parts.append(f"{video['height']}p")
        if video and video.get("codec_name"):
            v_parts.append(str(video["codec_name"]).upper())
        return {
            "exists": True,
            "size": size,
            "video": " ".join(v_parts),
            "audio": list(tracks["audio"]),
            "audio_codecs": audio_codecs,
            "embedded_subtitles": list(tracks["subtitles"]),
            "probe_error": None,
        }
    except (MediaError, OSError) as exc:
        return {
            "exists": True,
            "size": size,
            "video": "",
            "audio": [],
            "audio_codecs": [],
            "embedded_subtitles": [],
            "probe_error": exc.message if isinstance(exc, MediaError) else "无法读取媒体轨道",
        }


def _load_ledger_history(data_dir, cid: str) -> tuple[dict[str, list[dict]], dict[str, str]]:
    """按集号读取历史入库版本与当前已登记成品路径。"""
    history: dict[str, list[dict]] = defaultdict(list)
    current_dests: dict[str, str] = {}
    with database(data_dir) as db:
        for row in db.execute(
            "SELECT target, dest FROM published WHERE collection=?", (cid,)
        ):
            if row["dest"]:
                current_dests[str(row["target"])] = str(row["dest"])
        for row in db.execute(
            """SELECT target, tier, release_group, transfer_id, source, dest, state, updated, sidecars
               FROM episode_versions WHERE collection=? ORDER BY updated DESC""",
            (cid,),
        ):
            try:
                sidecars = json.loads(row["sidecars"] or "[]")
            except (TypeError, ValueError):
                sidecars = []
            history[str(row["target"])].append(
                {
                    "tier": str(row["tier"] or "unknown"),
                    "release_group": str(row["release_group"] or ""),
                    "transfer_id": str(row["transfer_id"] or ""),
                    "source": str(row["source"] or ""),
                    "dest": str(row["dest"] or ""),
                    "state": str(row["state"] or ""),
                    "installed_at": float(row["updated"] or 0),
                    "sidecars": [str(s) for s in sidecars if s],
                }
            )
            if row["state"] == "installed" and row["dest"]:
                current_dests.setdefault(str(row["target"]), str(row["dest"]))
    return history, current_dests


def _load_transfer_manifests(data_dir, mode: str, cid: str) -> list[dict]:
    """读取这张片单关联下载任务的清单与标题，供自动对照。"""
    tpath = transfer_path(Path(data_dir), mode)
    if not tpath.is_file():
        return []
    found: list[dict] = []
    try:
        with transfer_db(data_dir, mode) as conn:
            rows = conn.execute(
                """SELECT t.id, t.title, t.tier, o.manifest
                   FROM links l
                   JOIN transfers t ON t.id = l.transfer_id
                   LEFT JOIN transfer_observations o ON o.transfer_id = t.id
                   WHERE l.collection=?
                   ORDER BY t.id DESC""",
                (cid,),
            ).fetchall()
            for r in rows:
                raw = r["manifest"]
                files = []
                if raw:
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, list):
                            files = [
                                {
                                    "name": str(item.get("name") or ""),
                                    "size": int(item.get("size") or 0),
                                }
                                for item in parsed
                                if isinstance(item, dict) and item.get("name")
                            ]
                    except (TypeError, ValueError):
                        files = []
                found.append(
                    {
                        "transfer_id": str(r["id"]),
                        "title": str(r["title"] or ""),
                        "tier": str(r["tier"] or ""),
                        "files": files,
                    }
                )
    except sqlite3.Error:
        return []
    return found


def _normalize_manifest(raw_manifest) -> list[dict]:
    items = []
    for entry in raw_manifest or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("path") or "").strip()
        try:
            size = int(entry.get("size"))
        except (TypeError, ValueError):
            continue
        if name and size >= 0:
            items.append({"name": name, "size": size})
    return items


def _detect_offset(manifest_eps: list[int], library_eps: list[int], explicit_offset: int | None) -> int:
    if explicit_offset is not None:
        return int(explicit_offset)
    if not manifest_eps or not library_eps:
        return 0
    m_set = set(manifest_eps)
    l_set = set(library_eps)
    if m_set & l_set and len(m_set & l_set) >= len(m_set) // 2 + 1:
        return 0
    candidate = min(library_eps) - min(manifest_eps)
    if candidate > 0 and {n + candidate for n in m_set} <= l_set:
        return candidate
    return 0


def _match_subtitles_by_size(
    local_subs: list[dict], manifest_subs: list[dict]
) -> tuple[list[dict], int, int]:
    """按字节大小（优先兼顾语言标签）1 对 1 核对外部字幕，仅标出不一致的具体文件。"""
    remaining = list(manifest_subs)
    comparisons: list[dict] = []
    matched_count = 0
    mismatched_count = 0

    for sub in local_subs:
        loc_size = int(sub["size"])
        loc_lang = str(sub.get("language") or "und")
        # 优先找大小与语言都吻合的，再找大小吻合的。
        exact_idx = next(
            (
                i
                for i, ms in enumerate(remaining)
                if ms["size"] == loc_size and language(ms["name"]) == loc_lang
            ),
            None,
        )
        if exact_idx is None:
            exact_idx = next(
                (i for i, ms in enumerate(remaining) if ms["size"] == loc_size), None
            )
        if exact_idx is not None:
            ms = remaining.pop(exact_idx)
            matched_count += 1
            comparisons.append(
                {
                    "kind": "subtitle",
                    "local_name": sub["name"],
                    "local_path": sub["path"],
                    "local_size": loc_size,
                    "manifest_name": Path(ms["name"]).name,
                    "manifest_size": ms["size"],
                    "matched": True,
                    "reason": "字节大小吻合",
                }
            )
        else:
            # 找同语言或剩余的第一个发行字幕做对照，只标出这一个不一致文件。
            near_idx = next(
                (
                    i
                    for i, ms in enumerate(remaining)
                    if language(ms["name"]) == loc_lang
                ),
                0 if remaining else None,
            )
            ms = remaining.pop(near_idx) if near_idx is not None else None
            mismatched_count += 1
            comparisons.append(
                {
                    "kind": "subtitle",
                    "local_name": sub["name"],
                    "local_path": sub["path"],
                    "local_size": loc_size,
                    "manifest_name": Path(ms["name"]).name if ms else "",
                    "manifest_size": ms["size"] if ms else None,
                    "matched": False,
                    "reason": (
                        f"字幕大小不符（本地 {loc_size} 字节，发行清单 {ms['size']} 字节）"
                        if ms
                        else "发行清单中没有对应的外部字幕"
                    ),
                }
            )

    for ms in remaining:
        mismatched_count += 1
        comparisons.append(
            {
                "kind": "subtitle",
                "local_name": "",
                "local_path": "",
                "local_size": None,
                "manifest_name": Path(ms["name"]).name,
                "manifest_size": ms["size"],
                "matched": False,
                "reason": f"本地缺少发行清单中的字幕：{Path(ms['name']).name}",
            }
        )
    return comparisons, matched_count, mismatched_count


def _not_installed() -> dict:
    """还没入库的集：字段和 _probe_container 的结果一致。"""
    return {
        "exists": False,
        "size": 0,
        "video": "",
        "audio": [],
        "audio_codecs": [],
        "embedded_subtitles": [],
        "probe_error": "尚未入库",
    }


def _select_manifest(manifest, transfers, transfer_id, release_title):
    """要核对的发行清单和它的标题：优先用传入的清单，没有就取指定的（或第一个有文件列表的）下载。"""
    title = release_title or ""
    items = _normalize_manifest(manifest)
    if items:
        return items, title
    if transfer_id:
        chosen = next((t for t in transfers if t["transfer_id"] == transfer_id), None)
    else:
        chosen = next((t for t in transfers if t["files"]), None)
    if chosen:
        items = _normalize_manifest(chosen["files"])
        title = title or chosen["title"]
    return items, title


def _manifest_by_episode(items):
    """按集号整理发行清单里的视频与外部字幕。"""
    videos: dict[int, list[dict]] = defaultdict(list)
    subtitles: dict[int, list[dict]] = defaultdict(list)
    for item in items:
        suffix = Path(item["name"]).suffix.lower()
        ep_num = _extract_manifest_episode(item["name"])
        if ep_num is None:
            continue
        if suffix in VIDEO_SUFFIXES:
            videos[ep_num].append(item)
        elif suffix in SIDECARS:
            subtitles[ep_num].append(item)
    return videos, subtitles


def _tag_conflicts(fn_tags, container, ep_hist) -> list[str]:
    """文件名标注与容器实际音轨、入库来源冲突的地方（例如文件名写 WebRip/AAC，实际容器是 FLAC）。"""
    reasons: list[str] = []
    actual_codecs = set(container["audio_codecs"])
    if fn_tags["audio_tags"] and actual_codecs:
        declared_codecs = set(fn_tags["audio_tags"])
        if not (declared_codecs & actual_codecs):
            reasons.append(
                f"文件名标注音轨 {'/'.join(fn_tags['audio_tags'])}，容器实际为 {'/'.join(container['audio_codecs'])}"
            )
    if fn_tags["source_tier"] == "web" and "FLAC" in actual_codecs:
        reasons.append("文件名标注为 WEB，但容器实际包含无损 FLAC 音轨")
    if fn_tags["source_tier"] == "web" and any(
        h["tier"] in ("bd", "bdrip", "remux") for h in ep_hist
    ):
        reasons.append("文件名仍保留 WEB 标注，但历史入库来源已记录 BD 版本")
    return reasons


def _local_subtitles(dest_path, ep_hist, folder_videos_cache) -> list[dict]:
    """视频旁边的外部字幕。同一文件夹的视频列表只读一次，存在 ``folder_videos_cache`` 里。"""
    parent_key = _path_key(dest_path.parent)
    if parent_key not in folder_videos_cache:
        try:
            folder_videos_cache[parent_key] = [
                e.name
                for e in os.scandir(dest_path.parent)
                if e.is_file(follow_symlinks=False)
                and Path(e.name).suffix.lower() in VIDEO_SUFFIXES
            ]
        except OSError:
            folder_videos_cache[parent_key] = [dest_path.name]
    recorded_sidecars = ep_hist[0]["sidecars"] if ep_hist else []
    return [
        {
            "path": s["path"],
            "name": s["name"],
            "language": s["language"],
            "size": s["size"],
        }
        for s in _companion_subtitles(
            dest_path, folder_videos_cache[parent_key], recorded_sidecars
        )
    ]


def _compare_video(dest_path, container, item) -> dict:
    v_matched = bool(container["exists"] and container["size"] == item["size"])
    return {
        "kind": "video",
        "local_name": dest_path.name if dest_path else "",
        "local_path": str(dest_path) if dest_path else "",
        "local_size": container["size"] if container["exists"] else None,
        "manifest_name": Path(item["name"]).name,
        "manifest_size": item["size"],
        "matched": v_matched,
        "reason": (
            "视频字节大小吻合"
            if v_matched
            else f"视频大小不符（本地 {container['size']} 字节，发行清单 {item['size']} 字节）"
        ),
    }


def _advisory(compared: int, matched: int, mismatched: int) -> str:
    return (
        f"共核对 {compared} 个文件，{matched} 处字节大小吻合"
        + (
            f"（另有 {mismatched} 个文件大小不一致，已单独标出）"
            if mismatched
            else ""
        )
        + "。大小与音轨相符仅用于提示可能已有同版，绝不据此自动覆盖或删除任何文件。"
        if compared
        else "已分开列出文件名标注、容器实际轨道与历史来源；提供发行清单后可按跨季偏移逐个核对视频与字幕大小。绝不自动覆盖或删除任何文件。"
    )


def compare_collection(
    library,
    cid: str,
    *,
    manifest=None,
    transfer_id: str | None = None,
    episode_offset: int | None = None,
    release_title: str | None = None,
) -> dict:
    """对片单执行只读的版本特征与发行清单核对。绝不修改、覆盖或删除任何文件。"""
    c = library.collection(cid)
    config = library._config_for(c)
    mode = config.get("mode", "live")
    history, current_dests = _load_ledger_history(library.folder, cid)
    stored_transfers = _load_transfer_manifests(library.folder, mode, cid)
    transfer_titles = {t["transfer_id"]: t["title"] for t in stored_transfers}

    manifest_items, selected_title = _select_manifest(
        manifest, stored_transfers, transfer_id, release_title
    )
    manifest_videos, manifest_subs = _manifest_by_episode(manifest_items)

    targets = [t for t in c.get("targets") or () if isinstance(t, dict) and t.get("key")]
    report_dests = {
        str(r["key"]): str(r["destination"])
        for r in (c.get("report") or {}).get("rows") or ()
        if isinstance(r, dict) and r.get("key") and r.get("destination")
    }
    library_eps = [
        int(t["episode"])
        for t in targets
        if isinstance(t.get("episode"), int)
    ]
    manifest_ep_nums = sorted(set(manifest_videos) | set(manifest_subs))
    offset_applied = _detect_offset(manifest_ep_nums, library_eps, episode_offset)

    folder_videos_cache: dict[str, list[str]] = {}
    episodes_out: list[dict] = []
    matched_videos = 0
    matched_subtitles = 0
    total_compared = 0
    mismatched_files: list[dict] = []
    filename_vs_container_mismatches = 0

    for target in targets:
        key = str(target["key"])
        ep_num = target.get("episode")
        dest_str = current_dests.get(key) or report_dests.get(key) or ""
        dest_path = Path(dest_str) if dest_str else None

        fn_tags = _filename_tags(dest_path.name) if dest_path else _filename_tags("")
        container = (
            _probe_container(dest_path, config)
            if dest_path
            else _not_installed()
        )
        ep_hist = history.get(key, [])
        hist_entries = [
            {
                "tier": h["tier"],
                "release_group": h["release_group"],
                "transfer_id": h["transfer_id"],
                "transfer_title": transfer_titles.get(h["transfer_id"], ""),
                "source": h["source"],
                "state": h["state"],
            }
            for h in ep_hist
        ]
        tag_mismatch_reasons = _tag_conflicts(fn_tags, container, ep_hist)
        if tag_mismatch_reasons:
            filename_vs_container_mismatches += 1

        local_subs = (
            _local_subtitles(dest_path, ep_hist, folder_videos_cache)
            if dest_path and container["exists"]
            else []
        )

        manifest_ep = (
            ep_num - offset_applied
            if isinstance(ep_num, int) and (ep_num - offset_applied) in (set(manifest_videos) | set(manifest_subs))
            else None
        )
        file_comparisons: list[dict] = []
        if manifest_ep is not None:
            m_vids = manifest_videos.get(manifest_ep) or []
            if m_vids:
                total_compared += 1
                comp = _compare_video(dest_path, container, m_vids[0])
                matched_videos += comp["matched"]
                file_comparisons.append(comp)
                if not comp["matched"]:
                    mismatched_files.append({"key": key, "manifest_episode": manifest_ep, **comp})

            m_subs = manifest_subs.get(manifest_ep) or []
            if m_subs or local_subs:
                sub_comps, s_ok, s_bad = _match_subtitles_by_size(local_subs, m_subs)
                total_compared += s_ok + s_bad
                matched_subtitles += s_ok
                file_comparisons.extend(sub_comps)
                for sc in sub_comps:
                    if not sc["matched"]:
                        mismatched_files.append({"key": key, "manifest_episode": manifest_ep, **sc})

        episodes_out.append(
            {
                "key": key,
                "episode": ep_num,
                "manifest_episode": manifest_ep,
                "path": str(dest_path) if dest_path else "",
                "filename_tags": fn_tags,
                "container_tracks": {
                    **container,
                    "external_subtitles": local_subs,
                },
                "ledger_history": hist_entries,
                "tag_mismatch_reasons": tag_mismatch_reasons,
                "manifest_files": file_comparisons,
            }
        )

    matched_files = matched_videos + matched_subtitles
    likely_same_edition = bool(
        total_compared > 0
        and matched_files == total_compared
        and matched_videos > 0
    )
    return {
        "collection_id": cid,
        "read_only": True,
        "advisory_only": True,
        "auto_action": "none",
        "release_title": selected_title,
        "offset_applied": offset_applied,
        "available_transfers": [
            {
                "transfer_id": t["transfer_id"],
                "title": t["title"],
                "tier": t["tier"],
                "file_count": len(t["files"]),
            }
            for t in stored_transfers
        ],
        "summary": {
            "total_episodes": len(episodes_out),
            "filename_vs_container_mismatches": filename_vs_container_mismatches,
            "total_compared_files": total_compared,
            "matched_files": matched_files,
            "matched_videos": matched_videos,
            "matched_subtitles": matched_subtitles,
            "mismatched_count": len(mismatched_files),
            "likely_same_edition": likely_same_edition,
        },
        "mismatched_files": mismatched_files,
        "episodes": episodes_out,
        "advisory": _advisory(total_compared, matched_files, len(mismatched_files)),
    }
