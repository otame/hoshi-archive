"""只补字幕入口：为媒体库里已有正片（含未进入 Plex 认领快照的 S00 特别篇或单集）单独补写外挂字幕。

不重新下载视频，也不移动、改名或修改任何视频文件；只在视频同目录按 Plex 外挂字幕规范
原子写入字幕并登记入库回执。
"""

import hashlib
import logging
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from .. import catalog, plex
from ..catalog.plex_matches import _build_or_get_index
from ..logging_setup import log_swallowed
from ..readiness import _identities
from ..schemas.errors import inactive
from ..storage import dump
from . import movie_parts, pack_review
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    confined,
    episode_key,
    infer_keys,
    probe,
    source_keys,
    stamp,
    token,
)
from .decisions import record_subtitle
from .ledger import active_version, legacy_version_id
from .library_subtitles import beside, spoken_language, superseded
from .naming import show_naming
from .publish import (
    _path_key,
    _rename_new,
    _validate_destination,
    drop_superseded,
    library_root,
    owns_file,
)
from .release_assets import SIDECARS, same_video_name, written_suffix
from .subtitles import (
    LIMIT_FILE,
    TEXT,
    as_playable,
    database,
    extract_track,
    inspect_text,
    language,
    overrun,
    pool,
    purpose,
)

log = logging.getLogger(__name__)

_VALID_LANGUAGES = {"zh-Hans", "zh-Hant", "zh"}


def _suffix(name, lang):
    """写进媒体库时文件名的结尾，和字幕包预览里的 ``written_as`` 同一套规则。"""
    return written_suffix({"language": lang, "label": name, "path": name}, chosen=True)


def _work_folders(library, config, c, root):
    """这部作品在当前媒体库根目录下的文件夹列表（按可信度排序，均严格限制在 root 内）。"""
    folders = []
    seen = set()

    def add(folder):
        try:
            resolved = confined(folder, [root])
        except (MediaError, OSError):
            return
        if resolved == root or not resolved.is_dir() or resolved.is_symlink():
            return
        key = _path_key(resolved)
        if key not in seen:
            seen.add(key)
            folders.append(resolved)

    # 1. 本片单或同作品已入库文件所在的作品根目录
    with database(library.folder) as db:
        rows = db.execute(
            "SELECT dest FROM published WHERE collection=?", (str(c["id"]),)
        ).fetchall()
    for row in rows:
        dest = Path(row["dest"])
        try:
            rel = dest.resolve().relative_to(root)
        except (ValueError, OSError):
            continue
        if len(rel.parts) >= 2:
            add(root / rel.parts[0])

    # 2. 按命名规则找到的作品目录（含已有同名/ID 目录）
    try:
        naming = show_naming(library.folder, config, c, root)
        if naming.folder:
            add(root / naming.folder)
    except MediaError:
        pass

    # 3. Plex 认作这部作品的文件所在的作品目录（如果有）
    if config.get("plex_url"):
        from ..plex_import import work_files

        try:
            for item in work_files(library, c):
                try:
                    rel = Path(item).resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
                if len(rel.parts) >= 2:
                    add(root / rel.parts[0])
        except Exception:
            log_swallowed(log, "读取 Plex 里的作品文件失败")
    return folders


def _plex_snapshot_keys(library, config, work):
    """Plex 快照里这部作品已有的集号集合（含 S00，若快照里有的话）。"""
    if not config.get("plex_url"):
        return set()
    try:
        status, works = plex.snapshot(
            library.folder, config, with_works=True, activity=library.record_activity
        )
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return set()
    if status.get("state") != "ready":
        return set()
    kind = "movie" if work.get("kind") == "movie" else "tv"
    by_id = _build_or_get_index(status, works)[0]
    found = set()
    for identity in _identities(work):
        for item in by_id.get((kind, identity), ()):
            if kind == "movie":
                found.add("movie")
            else:
                for raw_s, eps in (item.get("seasons") or {}).items():
                    try:
                        s = int(raw_s)
                    except (TypeError, ValueError):
                        continue
                    for ep in eps or ():
                        found.add(episode_key(s, int(ep)))
    return found


def _existing_sidecars(video):
    found = []
    for folder in (video.parent, video.parent / "Subs", video.parent / "Subtitles"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for entry in entries:
            if (
                entry.is_file()
                and not entry.is_symlink()
                and entry.suffix.lower() in SIDECARS
                and same_video_name(entry.name, video)
            ):
                found.append(entry.name if folder == video.parent else f"{folder.name}/{entry.name}")
    return found


@lru_cache(maxsize=4096)
def _needs_mending(path, signature):
    path = Path(path)
    return signature[2] <= LIMIT_FILE and bool(as_playable(path.name, path.read_bytes())[1])


def _unplayable_sidecars(video):
    """视频旁边播放器打不开、但能照原文修好的字幕：文件头损坏，或 Plex 认不出的 UTF-16。"""
    found = []
    for path in beside(video):
        try:
            if _needs_mending(str(path), tuple(stamp(path))):
                found.append(path.relative_to(video.parent).as_posix())
        except OSError:
            continue
    return found


def _scan_videos(folders, root, c, available):
    """扫描作品文件夹内的正片视频（跳过 Other 花絮目录和符号链接）。"""
    virtual = {**c, "targets": available}
    videos = []
    seen = set()
    for folder in folders:
        for current, dirs, files in os.walk(folder):
            cur = Path(current)
            # 跳过 Other 花絮目录、隐藏目录与符号链接目录
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and d.casefold() != "other"
                and not (cur / d).is_symlink()
            )
            for name in sorted(files):
                path = cur / name
                if path.suffix.lower() not in VIDEO_SUFFIXES or path.is_symlink() or not path.is_file():
                    continue
                try:
                    resolved = confined(path, [root])
                except MediaError:
                    continue
                pk = _path_key(resolved)
                if pk in seen:
                    continue
                seen.add(pk)
                rel = resolved.relative_to(root).as_posix()
                rel_in_work = resolved.relative_to(folder).as_posix()
                matched = None
                if c["work"].get("kind") == "movie":
                    matched = "movie"
                else:
                    named, _ = infer_keys(rel_in_work)
                    if len(named) == 1:
                        matched = named[0]
                    else:
                        keys, _ = source_keys(rel_in_work, virtual)
                        if len(keys) == 1:
                            matched = keys[0]
                videos.append(
                    {
                        "path": str(resolved),
                        "relative": rel,
                        "matched_key": matched,
                        "existing_subtitles": _existing_sidecars(resolved),
                        "unplayable_subtitles": _unplayable_sidecars(resolved),
                    }
                )
    return videos


def inspect_subtitle_only(library, cid):
    """列出这部作品可只补字幕的集（含 S00 特别篇与未入片单的季）及媒体库里现有的视频。"""
    c = library.collection(cid)
    config = library._config_for(c)
    root = library_root(config, c)
    work = c["work"]
    available = catalog.get_episodes(
        {**library.config(), "data_dir": library.folder},
        work["provider"],
        work["kind"],
        str(work["source_id"]),
        c["order"],
    )
    if (
        work["kind"] == "tv"
        and str(c.get("order") or "").startswith("group:")
        and not any(e.get("season") == 0 for e in available)
    ):
        aired = catalog.get_episodes(
            {**library.config(), "data_dir": library.folder},
            work["provider"],
            work["kind"],
            str(work["source_id"]),
            "aired",
        )
        available = [*[e for e in aired if e.get("season") == 0], *available]
    folders = _work_folders(library, config, c, root)
    videos = _scan_videos(folders, root, c, available)

    # 已入库记录的视频路径优先作为该集的匹配视频
    published = {}
    with database(library.folder) as db:
        for row in db.execute(
            "SELECT target, dest FROM published WHERE collection=?", (str(c["id"]),)
        ):
            p = Path(row["dest"])
            if p.is_file() and not p.is_symlink():
                try:
                    resolved = confined(p, [root])
                    published[row["target"]] = resolved
                except MediaError:
                    pass

    by_key_videos = {}
    for v in videos:
        if v["matched_key"]:
            by_key_videos.setdefault(v["matched_key"], []).append(v)

    in_collection = {t["key"] for t in c["targets"]}
    in_plex = _plex_snapshot_keys(library, config, work)

    episodes = []
    for target in available:
        key = target["key"]
        video_path = None
        video_relative = None
        existing = []
        if key in published:
            p = published[key]
            video_path = str(p)
            video_relative = p.relative_to(root).as_posix()
            existing = _existing_sidecars(p)
        elif len(by_key_videos.get(key, ())) == 1:
            v = by_key_videos[key][0]
            video_path = v["path"]
            video_relative = v["relative"]
            existing = v["existing_subtitles"]
        episodes.append(
            {
                "key": key,
                "season": target.get("season"),
                "episode": target.get("episode"),
                "title": target.get("title", ""),
                "date": target.get("date", ""),
                "runtime": target.get("runtime"),
                "in_collection": key in in_collection,
                "in_plex_snapshot": key in in_plex,
                "video_path": video_path,
                "video_relative": video_relative,
                "existing_subtitles": existing,
            }
        )

    draft = pack_review.latest(library.folder, cid)
    draft_items = [
        {
            "id": item["id"],
            "label": item["label"],
            "language": item.get("language", "und"),
            "preview": item.get("preview") or [],
            "hint": item.get("hint"),
        }
        for item in (draft or {}).get("items") or ()
        if not item.get("unavailable") and item.get("path")
    ]
    parts = None
    if work.get("kind") == "movie":
        parts = movie_parts.overview(
            [v["path"] for v in videos],
            published.get("movie"),
            c["decisions"],
            [
                item for item in (draft or {}).get("items") or ()
                if not item.get("unavailable") and not item.get("invalid")
            ],
            config,
        )
    return {
        "root": str(root),
        "work_folder": folders[0].relative_to(root).as_posix() if folders else "",
        "movie_parts": parts,
        "episodes": episodes,
        "videos": videos,
        "has_draft": bool(draft_items),
        "draft_items": draft_items,
    }


def _resolve_video(library, config, c, root, key, explicit_path, overview):
    folders = _work_folders(library, config, c, root)
    allowed_paths = {v["path"] for v in overview["videos"]}
    for ep in overview["episodes"]:
        if ep["video_path"]:
            allowed_paths.add(ep["video_path"])
    if explicit_path:
        try:
            resolved = confined(Path(explicit_path), [root])
        except MediaError as exc:
            raise HTTPException(422, exc.message) from None
        if resolved.is_symlink() or not resolved.is_file():
            raise HTTPException(422, "找不到指定的媒体库视频文件")
        if resolved.suffix.lower() not in VIDEO_SUFFIXES:
            raise HTTPException(422, "只能给视频文件补写字幕")
        in_work = str(resolved) in allowed_paths or any(
            resolved.is_relative_to(folder) for folder in folders
        )
        if not in_work:
            raise HTTPException(422, "指定的视频文件不属于当前作品的媒体库目录")
        return resolved
    matched = next((ep["video_path"] for ep in overview["episodes"] if ep["key"] == key), None)
    if not matched:
        raise HTTPException(422, "未自动找到该集对应的媒体库视频，请手动选择视频文件")
    resolved = confined(Path(matched), [root])
    if resolved.is_symlink() or not resolved.is_file():
        raise HTTPException(422, "媒体库里的视频文件已不存在")
    return resolved


def _load_subtitle_source(library, cid, c, *, upload=None, draft_item_id=None, candidate_id=None):
    """返回 ``(写入用的字节, 文件名, 检查结果 dict)``；播放器打不开的已照原文修好。"""
    raw, name, meta = _read_subtitle_source(
        library, cid, c, upload=upload, draft_item_id=draft_item_id, candidate_id=candidate_id
    )
    raw, changes = as_playable(name, raw)
    return raw, name, {**meta, **changes}


def _read_subtitle_source(library, cid, c, *, upload=None, draft_item_id=None, candidate_id=None):
    if upload is not None:
        name = Path(upload.filename).name
        ext = Path(name).suffix.lower()
        if ext not in TEXT:
            raise HTTPException(422, "只补单集字幕仅支持单份 ASS、SSA 或 SRT 字幕文件")
        if upload.too_large or len(upload.data) > LIMIT_FILE:
            raise HTTPException(413, "单份字幕文件超出大小限制")
        try:
            meta = inspect_text(name, upload.data, [c["work"].get("title", "")])
        except MediaError as exc:
            raise HTTPException(422, exc.message) from None
        if meta.get("invalid"):
            raise HTTPException(422, meta["invalid"])
        if meta.get("purpose") == "partial":
            raise HTTPException(422, "该字幕仅为特效或局部字幕，请提供完整对白字幕")
        return upload.data, name, meta

    item = None
    if draft_item_id:
        draft = pack_review.latest(library.folder, cid)
        item = next(
            (i for i in (draft or {}).get("items") or () if i.get("id") == draft_item_id),
            None,
        )
        if not item:
            raise HTTPException(409, "字幕包预览已更换，请重新选择字幕")
    elif candidate_id:
        item = next((i for i in pool(library.folder, c) if i.get("id") == candidate_id), None)
        if not item:
            raise HTTPException(404, "找不到指定的字幕候选")
    else:
        raise HTTPException(422, "请上传单份字幕文件，或从当前字幕包预览里选择一份字幕")

    if item.get("unavailable") or item.get("invalid"):
        raise HTTPException(422, item.get("unavailable") or item.get("invalid"))
    if item.get("purpose") == "partial":
        raise HTTPException(422, "该字幕仅为特效或局部字幕，请提供完整对白字幕")
    src = Path(str(item.get("path") or ""))
    if not src.is_file():
        raise HTTPException(409, "字幕源文件已不可用，请重新上传或预览")
    raw = src.read_bytes()
    name = Path(str(item.get("label") or src.name)).name
    meta = {
        "language": item.get("language") or language(name),
        "purpose": item.get("purpose") or purpose(name),
        "end": item.get("end") or 0.0,
        "tail": item.get("tail") or [],
        "cues": item.get("cues") or 0,
        "closing": item.get("closing"),
        "path": item.get("path"),
        "converted_from": item.get("converted_from"),
        "repaired_head": item.get("repaired_head"),
    }
    return raw, name, meta


def _write_sidecar(data_dir, root, dest, raw, *, replace=False, record=True):
    _validate_destination(dest, root)
    if dest.exists():
        if dest.is_symlink() or not dest.is_file():
            raise HTTPException(409, "目标字幕位置不是普通文件，无法写入")
        if dest.read_bytes() == raw:
            return False, True  # replaced=False, already_present=True
        if not replace:
            raise HTTPException(
                409,
                {
                    "code": "SUBTITLE_EXISTS",
                    "message": f"媒体库已有其他版本的同名字幕 {dest.name}，勾选「覆盖已有同名字幕」后可替换",
                },
            )
    fd, tmp_name = tempfile.mkstemp(prefix=".sub-", suffix=".tmp", dir=str(dest.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        if replace and dest.exists():
            os.replace(tmp, dest)
            replaced = True
        else:
            _rename_new(tmp, dest)
            replaced = False
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    signature = token(stamp(dest))
    if not record:  # 用户自己的文件原位修好以后仍然是用户的，不登记成片库写的。
        return replaced, False
    with database(data_dir) as db:
        db.execute(
            "INSERT OR REPLACE INTO writes(dest,source,identity,phase) VALUES(?,?,?,'done')",
            (_path_key(dest), str(dest), signature),
        )
    return replaced, False


def _remember_choice(library, c, root, key, video, dest, raw, lang, candidate_id=None):
    """把这次选定的字幕记到这一集上：对白太短的字幕认不出用途，重新扫描后仍要算数。

    片单里内容相同的候选跟着记成这种语言，复扫才不会按旧的「未标语言」再写一份。
    选定哪一份只在这个视频就是片单登记的成品、报告也按成品核对时才记；下载源还在时，候选里
    没有媒体库旁边的这份文件。返回更新后的决定，不用记时为 None。
    """
    if not str(lang).startswith("zh") or not any(t["key"] == key for t in c["targets"]):
        return None
    content = hashlib.sha256(raw).hexdigest()
    same = {
        i["id"]: lang for i in pool(library.folder, c)
        if i["id"] == candidate_id or i.get("sha256") == content
    }
    languages = {**(c["decisions"].get("subtitle_languages") or {}), **same}
    relabelled = {**c["decisions"], "subtitle_languages": languages} if same else None
    with database(library.folder) as db:
        published = db.execute(
            "SELECT dest FROM published WHERE collection=? AND target=?", (str(c["id"]), key)
        ).fetchone()
        installed = active_version(db, str(c["id"]), key)
    if not published or _path_key(Path(published["dest"])) != _path_key(video):
        return relabelled
    row = next((r for r in c["report"].get("rows") or () if r.get("key") == key), None) or {}
    if row.get("source") and _path_key(Path(row["source"])) != _path_key(video):
        return relabelled
    chosen = "sidecar:" + token(str(confined(dest, [root])))[:20]
    decisions = {
        **c["decisions"],
        "subtitle_languages": {**languages, chosen: lang},
    }
    version = installed["id"] if installed else legacy_version_id(c["id"], key)
    return record_subtitle(decisions, key, chosen, version_id=version)


def request_scan(library, root, video):
    """若开启了 Plex 入库扫描，通知 Plex 扫描作品目录，不阻塞响应。"""
    try:
        settings = library.config()
        if settings.get("plex_url") and settings.get("plex_scan", True):
            rel = video.relative_to(root)
            scan_dir = str(root / rel.parts[0]) if len(rel.parts) > 1 else str(root)
            plex.request_scan(library.folder, settings, [scan_dir], library.record_activity)
    except Exception:
        log_swallowed(log, "请求 Plex 扫描失败")


def apply_subtitle_only(
    library,
    cid,
    *,
    key,
    video_path=None,
    upload=None,
    draft_item_id=None,
    candidate_id=None,
    chosen_language=None,
    replace=False,
):
    """直接为已有媒体库视频补写外挂字幕（不重新下载或改动视频）。"""
    if not isinstance(key, str) or not key:
        raise HTTPException(422, "请先选择要补字幕的目标集")
    if chosen_language and chosen_language not in _VALID_LANGUAGES:
        raise HTTPException(422, "请选择简体、繁体或中文")

    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise inactive()
        config = library._config_for(c)
        root = library_root(config, c)
        overview = inspect_subtitle_only(library, cid)
        if not any(ep["key"] == key for ep in overview["episodes"]):
            raise HTTPException(422, "所选集号不在当前作品的剧集列表中")
        video = _resolve_video(library, config, c, root, key, video_path, overview)
        raw, name, meta = _load_subtitle_source(
            library,
            cid,
            c,
            upload=upload,
            draft_item_id=draft_item_id,
            candidate_id=candidate_id,
        )
        # 如果本机可用 ffprobe，核对字幕对白时长是否明显超出视频时长。
        try:
            probed = probe(video, config)
            duration = float((probed.get("format") or {}).get("duration") or 0)
        except (MediaError, OSError, TypeError, ValueError):
            duration = 0.0
        if duration > 0 and overrun(meta, duration) == "body":
            raise HTTPException(422, "字幕对白时间轴明显超出视频时长，请核对是否为同一集")

        lang = chosen_language or meta.get("language") or "und"
        if lang in ("en", "ja"):
            raise HTTPException(422, "字幕语言与片单中文要求不符")
        dest = video.with_name(video.stem + _suffix(name, lang))

        replaced, already_present = _write_sidecar(
            library.folder, root, dest, raw, replace=bool(replace)
        )
        removed = []
        if replace:
            # 新字幕写好以后，片库以前写的同语言旧字幕一起收走；用户自己的文件不动。
            with database(library.folder) as db:
                old = superseded(db, video, lang, [dest])
            removed = [p.name for p in drop_superseded(library.folder, root, dest, old)]
        # 旁边同语言、但不是片库写的字幕不动，如实列出来。
        kept = [
            p.relative_to(video.parent).as_posix() for p in beside(video)
            if _path_key(p) != _path_key(dest)
            and ((found := spoken_language(p)) == lang or {found, lang} & {"zh"} and str(found).startswith("zh"))
        ]
        # 确认目标视频完好无损，写审计日志。
        in_targets = any(t["key"] == key for t in c["targets"])
        decisions = _remember_choice(
            library, c, root, key, video, dest, raw, lang, candidate_id
        )
        stamp_now = library.utcnow()
        with library.store.tx() as run:
            library.log(
                run,
                cid,
                "subtitle_only",
                f"已为 {key} 单独补写字幕 {dest.name}（未改动视频）"
                + (f"，换下 {'、'.join(removed)}" if removed else ""),
                now=stamp_now,
            )
            if decisions is not None:
                run("UPDATE collections SET decisions=? WHERE id=?", (dump(decisions), cid))
            if in_targets:
                run(
                    "UPDATE collections SET media_revision=media_revision+1,next_run=0,updated=? WHERE id=?",
                    (stamp_now, cid),
                )
        library.changed.set()

    request_scan(library, root, video)
    return {
        "key": key,
        "video_path": str(video),
        "video_relative": video.relative_to(root).as_posix(),
        "subtitle_path": str(dest),
        "subtitle_relative": dest.relative_to(root).as_posix(),
        "language": lang,
        "replaced": replaced,
        "removed": removed,
        "kept": kept,
        "already_present": already_present,
        "converted_from": meta.get("converted_from"),
        "repaired_head": bool(meta.get("repaired_head")),
    }


def labelled_copy(source, candidate, video, config):
    """把一条内封文本轨写成带语言标记的外挂：``(位置, 内容)``。视频本身不动，做种不受影响。"""
    if (
        candidate.get("source") != "embedded" or candidate.get("bitmap")
        or not str(candidate.get("language") or "").startswith("zh")
    ):
        raise HTTPException(422, "只能导出内封的中文文本字幕")
    try:
        ext, raw = extract_track(
            source, int(str(candidate["id"]).removeprefix("track:")), candidate.get("format"), config
        )
        inspect_text("track" + ext, raw)
    except (MediaError, ValueError) as exc:
        raise HTTPException(422, getattr(exc, "message", "读不出这条内封字幕")) from exc
    return video.with_name(video.stem + _suffix("track" + ext, candidate["language"])), raw


def export_track(library, cid, key, candidate_id):
    """内封轨没写语言时，在视频旁边写一份带中文标记的同一字幕，Plex 就能认出来。"""
    c = library.collection(cid)
    if c["cancelled"] or c.get("state") != "active":
        raise inactive()
    row = next((r for r in c["report"].get("rows") or () if r["key"] == key), {})
    item = next((o for o in row.get("candidates") or () if o["id"] == candidate_id), None)
    if item is None:
        raise HTTPException(409, "这条字幕已经变化，请刷新后再看")
    if not row.get("published"):
        raise HTTPException(409, "这一集还没有入库，入库以后才能导出")
    config = library._config_for(c)
    root = library_root(config, c)
    # 候选里的轨道号是核对时那个文件的：源文件还在就从源文件读，清理以后就是成品本身。
    video, source = confined(row["destination"], [root]), Path(row["source"])
    if not video.is_file() or not source.is_file():
        raise HTTPException(409, "视频文件已经变化，请刷新后再看")
    dest, raw = labelled_copy(source, item, video, config)
    with library.guard:
        now_row = next((r for r in library.collection(cid)["report"].get("rows") or () if r["key"] == key), {})
        if any(now_row.get(k) != row.get(k) for k in ("destination", "source_identity")):
            raise HTTPException(409, "片单刚刚有变化，请刷新后再导出")
        _write_sidecar(library.folder, root, dest, raw)
        now = library.utcnow()
        with library.store.tx() as run:
            library.log(
                run, cid, "subtitle_only",
                f"已把 {key} 的内封字幕导出为 {dest.name}（未改动视频）", now=now,
            )
            run(
                "UPDATE collections SET media_revision=media_revision+1,next_run=0,updated=? WHERE id=?",
                (now, cid),
            )
        library.changed.set()
    request_scan(library, root, video)
    return {"subtitle_relative": dest.relative_to(root).as_posix()}


def repair_sidecar(library, cid, *, video_path, name):
    """把视频旁边一份播放器打不开的字幕原位修好：只改文件头或编码，对白和时间不变。
    原件先按内容存进片库的数据目录。"""
    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise inactive()
        config = library._config_for(c)
        root = library_root(config, c)
        overview = inspect_subtitle_only(library, cid)
        video = _resolve_video(library, config, c, root, "", video_path, overview)
        path = next(
            (p for p in beside(video) if p.relative_to(video.parent).as_posix() == name), None
        )
        if path is None or name not in _unplayable_sidecars(video):
            raise HTTPException(409, "这份字幕已经变化或不需要修复，请刷新后再看")
        original = path.read_bytes()
        fixed, changes = as_playable(path.name, original)
        backup = Path(library.folder) / "media" / "subtitles" / (
            hashlib.sha256(original).hexdigest() + path.suffix.lower()
        )
        backup.parent.mkdir(parents=True, exist_ok=True)
        if not backup.exists():
            fd, partial = tempfile.mkstemp(dir=backup.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(original)
            os.replace(partial, backup)
        with database(library.folder) as db:
            managed = owns_file(db, path)
        _write_sidecar(library.folder, root, path, fixed, replace=True, record=managed)
        now = library.utcnow()
        with library.store.tx() as run:
            library.log(
                run, cid, "subtitle_only",
                f"已修复 {path.name}：只改文件头或编码，对白和时间不变。原件存为 {backup.name}", now=now,
            )
            run(
                "UPDATE collections SET media_revision=media_revision+1,next_run=0,updated=? WHERE id=?",
                (now, cid),
            )
        library.changed.set()
    request_scan(library, root, video)
    return {
        "subtitle_relative": path.relative_to(root).as_posix(),
        "backup": str(backup),
        "converted_from": changes.get("converted_from"),
        "repaired_head": bool(changes.get("repaired_head")),
    }
