"""把媒体库里已有的正片登记进入库台账（「认领」），之后和本应用自己入库的一样对待。

认领只写数据库，不碰磁盘上的任何文件：

- ``writes``：这个文件算作本应用的文件。之后 BD 入库替换旧版本时，才会连它一起换掉；
- ``published``：这一集已经入库，入库计划直接沿用这个文件，不再要下载；
- ``episode_versions``：这一集现在的版本，带片源（BD / WEB）和压制组，自动洗版靠它判断。

外挂字幕、外挂音轨等其余文件不登记，洗版替换正片时也就不会动它们。
"""

import json
import os
import time
from pathlib import Path

from ..release_groups import credited_groups
from .core import VIDEO_SUFFIXES, MediaError, confined, probe, stamp, token
from .decisions import is_hardsub_confirmed, record_hardsub
from .ledger import classify_source_text, new_version_id, record_installed_version
from .plan_summary import describe_tracks
from .publish import _path_key, library_root
from .replace import external_keys, season_of, version_folders
from .subtitles import database


def _owned(db, path):
    row = db.execute(
        "SELECT phase FROM writes WHERE dest=?", (_path_key(path),)
    ).fetchone()
    return bool(row and row["phase"] == "done")


def _probe_video_summary(path: Path, config: dict) -> dict:
    """读取单个视频文件的容器、片长、分辨率、音轨与内封字幕摘要，不修改文件。"""
    exists = path.is_file() and not path.is_symlink()
    size = 0
    if exists:
        try:
            size = int(path.stat().st_size)
        except OSError:
            exists = False
    info = {
        "path": str(path),
        "name": path.name,
        "container": path.suffix.lower().lstrip("."),
        "exists": exists,
        "size": size,
        "duration": None,
        "resolution": "",
        "video": "",
        "audio": [],
        "subtitles": [],
        "subtitle_languages": [],
        "probe_error": None,
    }
    if not exists:
        return info
    try:
        probed = probe(path, config)
        streams = probed.get("streams") or []
        fmt = probed.get("format") or {}
        raw_dur = fmt.get("duration")
        if raw_dur is not None:
            try:
                info["duration"] = round(float(raw_dur), 3)
            except (TypeError, ValueError):
                pass
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video:
            w, h = video.get("width"), video.get("height")
            if w and h:
                info["resolution"] = f"{w}x{h}"
            elif h:
                info["resolution"] = f"{h}p"
            codec = str(video.get("codec_name") or "").upper()
            info["video"] = " ".join(p for p in (info["resolution"], codec) if p)
        tracks = describe_tracks(streams, path)
        info["audio"] = list(tracks["audio"])
        info["subtitles"] = list(tracks["subtitles"])
        info["subtitle_languages"] = list(tracks["subtitle_languages"])
    except (MediaError, OSError) as exc:
        info["probe_error"] = exc.message if isinstance(exc, MediaError) else "无法读取媒体轨道"
    return info


def _current_episode_record(db, cid: str, key: str):
    pub = db.execute(
        "SELECT source, dest FROM published WHERE collection=? AND target=?",
        (cid, key),
    ).fetchone()
    ver = db.execute(
        """SELECT id, source, dest, tier, release_group, source_stamp
           FROM episode_versions
           WHERE collection=? AND target=? AND state='installed'
           ORDER BY updated DESC LIMIT 1""",
        (cid, key),
    ).fetchone()
    return pub, ver


def _other_owned_paths(db, cid: str, key: str) -> set[str]:
    """其他集或其他片单已经登记的成品路径，不能被重新关联抢占。"""
    owned = set()
    for row in db.execute(
        "SELECT collection, target, dest FROM published WHERE dest IS NOT NULL"
    ):
        if (str(row["collection"]), str(row["target"])) != (cid, key) and row["dest"]:
            owned.add(_path_key(Path(row["dest"])))
    for row in db.execute(
        "SELECT collection, target, dest FROM episode_versions WHERE state='installed' AND dest IS NOT NULL"
    ):
        if (str(row["collection"]), str(row["target"])) != (cid, key) and row["dest"]:
            owned.add(_path_key(Path(row["dest"])))
    return owned


def relink_candidates(
    data_dir,
    config: dict,
    collection: dict,
    key: str,
    *,
    plex_files=(),
) -> dict:
    """按集检查更换容器/成品后的候选文件，展示原路径与新候选的片长、分辨率、音轨和字幕差异。"""
    cid = str(collection["id"])
    targets = {
        str(t["key"]): t
        for t in collection.get("targets") or ()
        if isinstance(t, dict) and t.get("key")
    }
    if key not in targets:
        raise MediaError("RELINK_UNKNOWN_KEY", f"这张片单里没有集号 {key}")
    root = library_root(config, collection)
    work = collection.get("work") or {}
    is_movie = work.get("kind") == "movie"
    season = None if is_movie else season_of(key)

    with database(data_dir) as db:
        pub, ver = _current_episode_record(db, cid, key)
        other_owned = _other_owned_paths(db, cid, key)

    old_path_str = (
        (ver["dest"] if ver and ver["dest"] else "")
        or (pub["dest"] if pub and pub["dest"] else "")
    )
    old_path = Path(old_path_str) if old_path_str else None
    current_info = (
        _probe_video_summary(old_path, config)
        if old_path is not None
        else {
            "path": "",
            "name": "",
            "container": "",
            "exists": False,
            "size": 0,
            "duration": None,
            "resolution": "",
            "video": "",
            "audio": [],
            "subtitles": [],
            "subtitle_languages": [],
            "probe_error": None,
        }
    )
    old_version_id = str(ver["id"]) if ver and ver["id"] else None
    old_tier = str(ver["tier"] or "unknown") if ver else "unknown"
    old_row = next(
        (
            r
            for r in (collection.get("report") or {}).get("rows") or ()
            if isinstance(r, dict) and r.get("key") == key
        ),
        None,
    )
    old_hardsub = bool(old_row and old_row.get("hardsub_confirmed"))
    if not old_hardsub and old_version_id:
        old_identities = {
            x
            for x in (
                ver["source_stamp"] if ver else None,
                old_row.get("source_identity") if old_row else None,
            )
            if x
        }
        old_hardsub = is_hardsub_confirmed(
            collection.get("decisions") or {},
            key,
            old_identities,
            version_id=old_version_id,
        )

    # 收集同作品/同季目录下同集号的候选视频（以及 Plex 报告的该集文件）。
    folders: list[Path] = []
    seen_folders: set[str] = set()

    def add_folder(folder: Path):
        if not folder.is_dir() or folder.is_symlink():
            return
        try:
            resolved = folder.resolve()
            confined(resolved, [root])
        except (MediaError, OSError):
            return
        fk = _path_key(resolved)
        if fk not in seen_folders:
            seen_folders.add(fk)
            folders.append(resolved)

    if old_path is not None:
        for folder in version_folders(old_path, season, root):
            add_folder(folder)
        add_folder(old_path.parent)
    for raw in plex_files or ():
        p = Path(raw)
        if p.is_file() and not p.is_symlink():
            add_folder(p.parent)
    for row in (collection.get("report") or {}).get("rows") or ():
        dest = row.get("destination") if isinstance(row, dict) else None
        if dest:
            p = Path(dest)
            if p.parent.is_dir():
                add_folder(p.parent)

    candidates_map: dict[str, tuple[Path, bool]] = {}

    def register_candidate(path: Path, *, via_plex: bool):
        if path.is_symlink() or not path.is_file():
            return
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            return
        try:
            resolved = path.resolve()
            confined(resolved, [root])
        except (MediaError, OSError):
            return
        pk = _path_key(resolved)
        if pk in other_owned:
            return
        if old_path is not None and pk == _path_key(old_path) and old_path.is_file():
            return
        prev = candidates_map.get(pk)
        candidates_map[pk] = (resolved, bool(via_plex or (prev and prev[1])))

    for raw in plex_files or ():
        register_candidate(Path(raw), via_plex=True)

    for folder in folders:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            p = Path(entry.path)
            if p.suffix.lower() not in VIDEO_SUFFIXES:
                continue
            if is_movie or key in external_keys(p.name, collection, folder.name):
                register_candidate(p, via_plex=False)

    candidates = []
    for _, (cand_path, via_plex) in sorted(candidates_map.items(), key=lambda kv: str(kv[1][0])):
        summary = _probe_video_summary(cand_path, config)
        tier = classify_source_text(str(cand_path), roots=[str(root)])
        tier_label = {"bd": "bdrip", "dvd": "dvd", "web": "web"}.get(tier, old_tier or "unknown")
        has_embedded_zh = any(
            lang.startswith("zh") for lang in summary["subtitle_languages"]
        )
        candidates.append(
            {
                **summary,
                "via_plex": via_plex,
                "tier": tier_label,
                "release_group": next(iter(credited_groups(cand_path.name)), ""),
                "container_changed": bool(
                    current_info["container"]
                    and summary["container"] != current_info["container"]
                ),
                "needs_hardsub_confirm": bool(old_hardsub or not has_embedded_zh),
            }
        )

    return {
        "collection_id": cid,
        "key": key,
        "title": str(targets[key].get("title") or ""),
        "current": {
            **current_info,
            "version_id": old_version_id,
            "tier": old_tier,
            "hardsub_confirmed": old_hardsub,
        },
        "candidates": candidates,
        "multiple_candidates": len(candidates) > 1,
        "message": (
            f"发现 {len(candidates)} 个同集候选文件，两个文件均会保留，请明确选择要关联的那一个"
            if len(candidates) > 1
            else (
                "找到 1 个同集候选文件，请核对片长、分辨率、音轨与字幕变化并确认内容一致后再更新登记"
                if len(candidates) == 1
                else "在媒体库同作品目录里没有找到可重新关联的新成品"
            )
        ),
    }


def relink_episode(
    data_dir,
    config: dict,
    collection: dict,
    key: str,
    new_path: str,
    *,
    confirm_same_content: bool = False,
    confirm_hardsub: bool = False,
    plex_files=(),
    now=None,
) -> dict:
    """确认同作品、同集号与内容一致后，将单集登记更新到新成品，不删除任何已有候选文件。"""
    if confirm_same_content is not True:
        raise MediaError(
            "RELINK_UNCONFIRMED",
            "请先核对片长、分辨率、音轨和字幕变化，并确认与本集内容一致后再重新关联",
        )
    if not isinstance(new_path, str) or not new_path.strip():
        raise MediaError("RELINK_PATH_REQUIRED", "请选择要关联的新成品文件路径")
    overview = relink_candidates(
        data_dir, config, collection, key, plex_files=plex_files
    )
    chosen_path = Path(new_path.strip())
    root = library_root(config, collection)
    if chosen_path.is_symlink() or not chosen_path.is_file():
        raise MediaError("RELINK_MISSING", f"文件不存在或不是普通文件：{chosen_path.name}")
    try:
        resolved = chosen_path.resolve()
        confined(resolved, [root])
    except (MediaError, OSError):
        raise MediaError(
            "RELINK_OUTSIDE", f"文件不在片单的媒体库目录里：{chosen_path.name}"
        ) from None
    chosen_key = _path_key(resolved)
    matched = next(
        (c for c in overview["candidates"] if _path_key(Path(c["path"])) == chosen_key),
        None,
    )
    if matched is None:
        raise MediaError(
            "RELINK_MISMATCH",
            f"所选文件不属于本作品的 {key} 候选，或已被其他集占用：{resolved.name}",
        )

    cid = str(collection["id"])
    stamp_now = float(time.time() if now is None else now)
    file_sig = token(stamp(resolved))
    new_version = new_version_id()
    old_dest = overview["current"]["path"]

    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        other_owned = _other_owned_paths(db, cid, key)
        if chosen_key in other_owned:
            raise MediaError("RELINK_TAKEN", f"文件已被其他集或其他片单登记：{resolved.name}")
        if not _owned(db, resolved):
            db.execute(
                "INSERT OR REPLACE INTO writes(dest,source,identity,phase) VALUES(?,?,?,'done')",
                (chosen_key, str(resolved), file_sig),
            )
        db.execute(
            "INSERT OR REPLACE INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
            (cid, key, str(resolved), str(resolved)),
        )
        record_installed_version(
            db,
            cid,
            key,
            source=str(resolved),
            dest=str(resolved),
            tier=matched.get("tier") or overview["current"]["tier"] or "unknown",
            release_group=matched.get("release_group") or "",
            source_stamp=file_sig,
            sidecars=[],
            version_id=new_version,
            now=stamp_now,
        )

    updated_decisions = json.loads(json.dumps(collection.get("decisions") or {}))
    if confirm_hardsub:
        record_hardsub(
            updated_decisions,
            key,
            file_sig,
            version_id=new_version,
            file=file_sig,
        )

    kept_others = [
        c["path"] for c in overview["candidates"] if _path_key(Path(c["path"])) != chosen_key
    ]
    if kept_others:
        existing_preserved = [
            str(p) for p in (updated_decisions.get("preserved_files") or ()) if p
        ]
        updated_decisions["preserved_files"] = sorted(set(existing_preserved) | set(kept_others))
    return {
        "collection_id": cid,
        "key": key,
        "old_path": old_dest,
        "new_path": str(resolved),
        "version_id": new_version,
        "hardsub_confirmed": bool(confirm_hardsub),
        "kept_candidates": kept_others,
        "decisions": updated_decisions,
        "message": (
            f"已将 {key} 重新关联到 {resolved.name}"
            + (f"（其余 {len(kept_others)} 个候选文件已保留在原处）" if kept_others else "")
        ),
    }


def adoption_state(data_dir, collection: dict) -> dict | None:
    """区分「已建立片单」和「库存文件已识别」，供刚认领完查看详情时展示进度与下一步。"""
    cid = str(collection["id"])
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT target, dest FROM published WHERE collection=?",
            (cid,),
        ).fetchall()
    if not rows:
        return None
    report = collection.get("report") or {}
    report_rows = report.get("rows") or []
    recognized = sum(
        1 for r in report_rows if isinstance(r, dict) and r.get("published") and r.get("destination")
    )
    adopted_count = len(rows)
    inventory_recognized = bool(report_rows) and recognized >= adopted_count
    if inventory_recognized:
        return {
            "phase": "ready",
            "collection_created": True,
            "inventory_recognized": True,
            "adopted_files": adopted_count,
            "recognized_files": recognized,
            "message": f"库存文件已识别（{recognized}/{adopted_count}），可核对原路径、片长与字幕状态",
            "next_step": "查看逐集路径与字幕状态，按需补齐缺失字幕",
        }
    return {
        "phase": "scanning",
        "collection_created": True,
        "inventory_recognized": False,
        "adopted_files": adopted_count,
        "recognized_files": recognized,
        "message": (
            f"已建立片单，正在识别 {adopted_count} 个库存文件的路径、片长与字幕状态；"
            "请勿重复发起认领"
        ),
        "next_step": "等待后台扫描完成，或点击「仅刷新当前条目」立即核对",
    }


def adopt(data_dir, config, collection, entries, *, now=None):
    """登记 ``entries`` 里的文件为这张片单已入库的集；返回 ``{集: 版本 ID}``。

    ``entries``：``[{"key", "path", "tier", "release_group", "parts"}]``，``parts`` 是分段电影
    其余几段，和第一段算同一个版本。任何一个文件不在片单的
    媒体库目录里、不是普通文件，或者这一集已经有入库记录，整批都不登记。
    """
    cid = str(collection["id"])
    root = library_root(config, collection)
    stamp_now = float(time.time() if now is None else now)
    checked = []
    for entry in entries:
        path = Path(entry["path"])
        for file in (path, *map(Path, entry.get("parts") or ())):
            if file.is_symlink() or not file.is_file():
                raise MediaError("ADOPT_MISSING", f"文件不存在或不是普通文件：{file.name}")
            try:
                confined(file, [root])
            except MediaError:
                raise MediaError(
                    "ADOPT_OUTSIDE", f"文件不在片单的媒体库目录里：{file.name}"
                ) from None
        checked.append((str(entry["key"]), path, entry))
    versions = {}
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        taken = {
            r["target"]
            for r in db.execute(
                "SELECT target FROM published WHERE collection=?", (cid,)
            )
        } | {
            r["target"]
            for r in db.execute(
                "SELECT target FROM episode_versions WHERE collection=? AND state='installed'",
                (cid,),
            )
        }
        if taken.intersection(key for key, _, _ in checked):
            raise MediaError("ADOPT_TAKEN", "这张片单已经有入库记录")
        for key, path, entry in checked:
            signature = token(stamp(path))
            parts = [Path(p) for p in entry.get("parts") or ()]
            for file in (path, *parts):
                if not _owned(db, file):
                    # 没有入库回执的文件才补一条；本应用自己写入的文件保留原有回执。
                    db.execute(
                        "INSERT OR REPLACE INTO writes(dest,source,identity,phase) VALUES(?,?,?,'done')",
                        (_path_key(file), str(file), token(stamp(file))),
                    )
            db.execute(
                "INSERT INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
                (cid, key, str(path), str(path)),
            )
            version_id = new_version_id()
            record_installed_version(
                db,
                cid,
                key,
                source=str(path),
                dest=str(path),
                tier=entry.get("tier") or "unknown",
                release_group=entry.get("release_group") or "",
                source_stamp=signature,
                sidecars=[str(p) for p in parts],
                version_id=version_id,
                now=stamp_now,
            )
            versions[key] = version_id
    return versions
