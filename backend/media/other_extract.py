"""跨库认领与提取 Other 目录中的独立电影/独立剧集（H69、H70）。

只读扫描未被 Plex 正篇引用的视频与同名字幕，排除多语言片尾、被正片有序章节引用的关联片段
以及解说版/预告/菜单等附加内容；支持预览并确认后将选中原件与外挂字幕安全移动到电影库或
剧集库，同时提示并规范 `.chs` / `.cht` 等 Plex 可能识别为未知语言的字幕后缀，全部变更
均支持一键撤销还原。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import plex
from ..bd_structure import bonus_kind
from ..catalog.metadata import get_episodes, get_work
from . import inventory_reorg, matroska
from .core import VIDEO_SUFFIXES, MediaError, confined, probe, stamp, token
from .naming import configured_naming, episode_stem, movie_stem, show_folder
from .publish import _path_key
from .subtitles import language as detect_language

logger = logging.getLogger(__name__)

#: 同时读几个文件的轨道；网络盘上逐个等很慢，太多又会拖住正在播放的 Plex。
READERS = 4
#: 同时扫描几部作品。
MAX_SCANS = 2
#: 扫描多久还没完就先返回进度。
SCAN_WAIT = 3
#: 读完以后没人来取的结果留多久，过期就重新扫描。
KEEP_RESULT = 30

_EXTRA_DIR_NAMES = frozenset({"other", "others", "extras", "featurettes", "bonus", "特典", "花絮"})
_ENDING_RE = re.compile(
    r"(?<![a-z0-9])(?:nced|ed\d*|ending|end[ ._-]*roll|credits?)(?![a-z0-9])|片尾|演职员表|スタッフロール",
    re.IGNORECASE,
)
_COMMENTARY_RE = re.compile(
    r"(?<![a-z0-9])(?:commentary|audio[ ._-]*commentary|staff[ ._-]*commentary)(?![a-z0-9])|解说|评论音轨|評論音軌|コメンタリー",
    re.IGNORECASE,
)
_NON_ISO_SUB_TAG_RE = re.compile(
    r"\.(chs|cht|sc|tc|gb|big5|chsjp|chtjp|scjp|tcjp|gbk|jpsc|jptc|zh-hans|zh-hant)(?=\.[^.]+$)",
    re.IGNORECASE,
)
_ISO_FOR_LANG = {
    "zh-Hans": "zh",
    "zh-Hant": "chi",
    "zh": "zh",
    "ja": "ja",
    "en": "en",
}
_KEY_RE = re.compile(r"^S(\d{2})E(\d{2,3})$")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_any_unit(importer, unit_id: str) -> tuple[dict, dict]:
    """查找任意 Plex 认领单位（剧集或电影），不限于 TV。"""
    config = importer.config()
    unit = importer.unit(config, unit_id)
    if not unit:
        raise MediaError("UNIT_NOT_FOUND", "找不到要查看的 Plex 作品条目，请刷新认领清单")
    if not unit.get("paths") or not unit.get("root"):
        raise MediaError("UNIT_NO_LOCAL_FILES", "该条目在本机媒体目录中没有可定位的文件")
    return config, unit


def _main_video_paths(unit: dict) -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    for p in (unit.get("paths") or {}).values():
        path = Path(p)
        if path.is_file() and not path.is_symlink():
            pk = _path_key(path)
            if pk not in seen:
                seen.add(pk)
                paths.append(path)
    for p in unit.get("parts") or ():
        path = Path(p)
        if path.is_file() and not path.is_symlink():
            pk = _path_key(path)
            if pk not in seen:
                seen.add(pk)
                paths.append(path)
    return paths


def _feature_linked_uids(main_videos: list[Path]) -> set[str]:
    uids: set[str] = set()
    for video in main_videos:
        if video.suffix.lower() != ".mkv":
            continue
        try:
            sig = tuple(stamp(video))
            uids.update(matroska.external_segments(str(video), sig))
        except (MediaError, OSError):
            continue
    return uids


def _probe_details(path: Path, config: dict) -> tuple[float | None, list[dict]]:
    try:
        probed = probe(path, config)
    except (MediaError, OSError):
        return None, []
    duration = None
    raw_dur = (probed.get("format") or {}).get("duration")
    if raw_dur is not None:
        try:
            val = float(raw_dur)
            if val >= 0:
                duration = round(val, 3)
        except (TypeError, ValueError):
            pass
    audio_tracks = []
    for stream in probed.get("streams") or ():
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags") or {}
        audio_tracks.append(
            {
                "codec": str(stream.get("codec_name") or ""),
                "channels": int(stream.get("channels") or 0),
                "language": str(tags.get("language") or "und"),
                "title": str(tags.get("title") or ""),
            }
        )
    return duration, audio_tracks


def _classify_other_video(
    video: Path,
    rel_name: str,
    audio_tracks: list[dict],
    linked_uids: set[str],
) -> tuple[bool, str, str]:
    """返回 ``(eligible, category, exclude_reason)``。"""
    # 1. 有序章节关联片段（MKV SegmentUID 被正片引用，或本身引用外部片段）必须保留原位。
    if video.suffix.lower() == ".mkv":
        try:
            sig = tuple(stamp(video))
            uid = matroska.segment_uid(str(video), sig)
            if uid and uid in linked_uids:
                return False, "chapter_linked", "被正片有序章节引用的关联片段，必须保留原位"
        except (MediaError, OSError):
            pass
    # 2. 多语言片尾 / 无字幕片尾（如圣子降临的日/英两个片尾）保留原位。
    if _ENDING_RE.search(rel_name):
        return False, "ending", "多语言片尾或无字幕片尾，建议保留原位"
    # 3. 解说版（文件名或全部音轨标题为解说/评论）保留原位。
    if _COMMENTARY_RE.search(rel_name):
        return False, "commentary", "解说版或评论音轨版本，建议保留原位"
    if audio_tracks and all(_COMMENTARY_RE.search(t.get("title") or "") for t in audio_tracks):
        return False, "commentary", "音轨仅含评论/解说，建议保留原位"
    # 4. 菜单、预告、访谈、观影礼仪、舞台问候等常规附加花絮。
    kind = bonus_kind(rel_name)
    if kind in {"menu", "preview", "interview", "credits", "manner", "greeting"}:
        labels = {
            "menu": "碟片菜单",
            "preview": "预告/宣传片",
            "interview": "访谈/花絮",
            "credits": "无字幕片头片尾",
            "manner": "观影礼仪短片",
            "greeting": "舞台问候",
        }
        return False, kind, f"识别为{labels.get(kind, '附加花絮')}，建议保留原位"
    return True, "standalone", ""


def _subtitle_entry(sub: Path) -> dict:
    summary = inventory_reorg._subtitle_summary(sub)
    lang = summary["language"]
    non_iso = _NON_ISO_SUB_TAG_RE.search(sub.name)
    raw_tag = non_iso.group(1) if non_iso else ""
    warning = ""
    suggested_code = _ISO_FOR_LANG.get(lang, "")
    if raw_tag:
        target_code = suggested_code or "zh"
        warning = (
            f"后缀 .{raw_tag} 在 Plex 中可能被识别为未知语言，建议移动时规范为 .{target_code}{sub.suffix.lower()}"
        )
    return {
        **summary,
        "sha256": _sha256(sub),
        "raw_tag": raw_tag,
        "suggested_code": suggested_code,
        "plex_language_warning": warning,
    }


def _scan_dirs_for_unit(unit: dict, main_videos: list[Path], root: Path) -> tuple[Path, list[Path]]:
    """收集需要扫描的 Other/附加子目录及所属主目录。"""
    source_dir = main_videos[0].parent
    scan_dirs: list[Path] = []
    seen: set[str] = set()

    def add_dir(d: Path):
        if d.is_dir() and not d.is_symlink():
            try:
                confined(d, [root])
            except MediaError:
                return
            dk = _path_key(d)
            if dk not in seen:
                seen.add(dk)
                scan_dirs.append(d)

    # 季目录或电影目录自身下的 Other / Extras / Featurettes 子目录
    candidate_bases = [source_dir]
    if unit.get("kind") == "tv" and source_dir.parent != root:
        candidate_bases.append(source_dir.parent)
    for base in candidate_bases:
        try:
            for entry in sorted(os.scandir(base), key=lambda e: e.name):
                if entry.is_dir(follow_symlinks=False) and entry.name.casefold() in _EXTRA_DIR_NAMES:
                    add_dir(Path(entry.path))
        except OSError:
            continue
    return source_dir, scan_dirs


def _other_files(scan_dirs: list[Path], skip: set[str]) -> tuple[int, list[Path]]:
    """附加目录里的 ``(文件总数, 视频)``；``skip`` 是 Plex 正篇已经引用的视频。"""
    total, videos, seen = 0, [], set(skip)
    for folder in scan_dirs:
        for base, dirs, names in os.walk(folder, followlinks=False):
            base_path = Path(base)
            dirs[:] = sorted(d for d in dirs if not (base_path / d).is_symlink())
            for name in sorted(names):
                p = base_path / name
                if p.is_symlink() or not p.is_file():
                    continue
                total += 1
                pk = _path_key(p)
                if p.suffix.lower() in VIDEO_SUFFIXES and pk not in seen:
                    seen.add(pk)
                    videos.append(p)
    return total, videos


def _inspect_video(p: Path, rel: str, config: dict, linked_uids: set[str]) -> dict:
    eligible, category, reason = _classify_other_video(p, rel, [], linked_uids)
    duration, audio_tracks = None, []
    if eligible:
        # 按文件名和章节引用就能定为保留的，不再读轨道：NAS 上每读一个都要等一会儿。
        duration, audio_tracks = _probe_details(p, config)
        eligible, category, reason = _classify_other_video(p, rel, audio_tracks, linked_uids)
    return {
        "path": str(p),
        "name": p.name,
        "relative": rel,
        "size": int(p.stat(follow_symlinks=False).st_size),
        "stamp": stamp(p),
        "duration": duration,
        "audio_tracks": audio_tracks,
        "subtitles": [_subtitle_entry(s) for s in inventory_reorg._companion_subtitles_for(p)],
        "eligible": eligible,
        "category": category,
        "exclude_reason": reason,
    }


def inspect_other_videos(importer, unit_id: str, *, only=None, progress=None) -> dict:
    """扫描 TV 或电影条目 Other/附加目录中未被 Plex 正篇引用的视频与同名字幕。

    ``only`` 是要看的视频，生成预览时不必把整个目录重读一遍。``progress(阶段, 已完成, 总数)``
    在每个文件之后调用，抛出异常即停止。
    """
    report = progress or (lambda *_: None)
    report("plex", 0, 0)
    config, unit = _find_any_unit(importer, unit_id)
    root = Path(unit["root"]).resolve()
    report("chapters", 0, 0)
    main_videos = _main_video_paths(unit)
    if not main_videos:
        raise MediaError("UNIT_NO_LOCAL_FILES", "这部作品的正片文件现在读不到，请检查媒体目录是否已挂载")
    linked_uids = _feature_linked_uids(main_videos)
    source_dir, scan_dirs = _scan_dirs_for_unit(unit, main_videos, root)
    report("listing", 0, 0)
    total, videos = _other_files(scan_dirs, {_path_key(p) for p in main_videos})
    if only is not None:
        wanted = {_path_key(Path(p)) for p in only}
        videos = [p for p in videos if _path_key(p) in wanted]
    report("videos", 0, len(videos))

    def look(p):
        base = source_dir if p.is_relative_to(source_dir) else source_dir.parent
        return _inspect_video(p, p.relative_to(base).as_posix(), config, linked_uids)

    entries = []
    readers = ThreadPoolExecutor(max_workers=READERS, thread_name_prefix="other-scan")
    try:
        for entry in readers.map(look, videos):
            entries.append(entry)
            report("videos", len(entries), len(videos))
    finally:
        # 取消时不等排队的文件，手上正在读的几个读完即止。
        readers.shutdown(wait=False, cancel_futures=True)

    return {
        "unit_id": unit_id,
        "kind": unit["kind"],
        "title": unit["title"],
        "season": unit.get("season"),
        "source_dir": str(source_dir),
        "total_other_files": total,
        "candidates": [e for e in entries if e["eligible"]],
        "excluded": [e for e in entries if not e["eligible"]],
    }


class _Cancelled(Exception):
    pass


class _Scan:
    def __init__(self):
        self.started = time.monotonic()
        self.finished, self.cancelled = threading.Event(), threading.Event()
        self.stage, self.done, self.total = "plex", 0, 0
        self.ended = 0.0
        self.result = self.error = None

    def progress(self, stage, done, total):
        if self.cancelled.is_set():
            raise _Cancelled
        self.stage, self.done, self.total = stage, done, total


class OtherScans:
    """按作品各自扫描附加目录。目录大或在网络盘上时要读很久，请求不能一直占着连接等：
    很快能读完的当场给出结果，否则返回进度，页面过一会儿再来取，也可以取消。"""

    def __init__(self, importer):
        self.importer = importer
        self._lock = threading.Lock()
        self._scans: dict[str, _Scan] = {}

    def read(self, unit_id: str, wait: float = SCAN_WAIT) -> dict:
        with self._lock:
            scan = self._scans.get(unit_id)
            if scan and scan.finished.is_set() and time.monotonic() - scan.ended > KEEP_RESULT:
                scan = None  # 页面早就关了，没人来取的旧结果。
            if scan is None:
                running = sum(not s.finished.is_set() for s in self._scans.values())
                if running >= MAX_SCANS:
                    raise MediaError("SCAN_BUSY", "正在扫描其他作品的附加目录，请等它读完或取消后再试")
                scan = self._scans[unit_id] = _Scan()
                threading.Thread(
                    target=self._run, args=(unit_id, scan), name="other-scan", daemon=True
                ).start()
        if not scan.finished.wait(wait):
            return {
                "state": "running", "stage": scan.stage, "done": scan.done, "total": scan.total,
                "elapsed": round(time.monotonic() - scan.started, 1),
            }
        with self._lock:
            # 结果取走以后再打开就重新扫描，看到的总是现在的文件。
            if self._scans.get(unit_id) is scan:
                del self._scans[unit_id]
        if scan.error is not None:
            raise scan.error
        return scan.result

    def cancel(self, unit_id: str) -> dict:
        with self._lock:
            scan = self._scans.pop(unit_id, None)
        if scan:
            scan.cancelled.set()
        return {"cancelled": bool(scan and not scan.finished.is_set())}

    def _run(self, unit_id, scan):
        try:
            scan.result = inspect_other_videos(self.importer, unit_id, progress=scan.progress)
        except _Cancelled:
            scan.error = MediaError("SCAN_CANCELLED", "已取消扫描")
        except MediaError as exc:
            scan.error = exc
        except Exception:
            logger.exception("扫描附加目录失败")
            scan.error = MediaError("SCAN_FAILED", "扫描附加目录时出错，请稍后重试")
        finally:
            scan.ended = time.monotonic()
            scan.finished.set()


def _target_root(config: dict, target_kind: str) -> Path:
    raw = config.get("movie_root") if target_kind == "movie" else config.get("tv_root")
    if not raw:
        label = "电影库目录（movie_root）" if target_kind == "movie" else "剧集库目录（tv_root）"
        raise MediaError("ROOT_UNSET", f"未配置{label}，请先在设置中指定")
    return Path(raw).resolve()


def _existing_in_plex(importer, config: dict, target_kind: str, provider: str, source_id: str, target_key: str) -> list[str]:
    status, works = plex.snapshot(
        importer.library.folder, config, with_works=True, cached_only=True
    )
    if status.get("state") != "ready":
        return []
    identity = f"{provider}:{source_id}"
    found: list[str] = []
    for w in works:
        if w.get("kind") != target_kind:
            continue
        if identity not in (w.get("ids") or ()):
            continue
        if target_kind == "movie":
            for p in w.get("movie_parts") or ():
                fp = p[0] if isinstance(p, (list, tuple)) and p else str(p)
                if fp and fp not in found:
                    found.append(fp)
        else:
            m = _KEY_RE.fullmatch(target_key)
            if m:
                s_str, e_str = str(int(m[1])), str(int(m[2]))
                for p in ((w.get("season_ep_parts") or {}).get(s_str) or {}).get(e_str) or ():
                    fp = p[0] if isinstance(p, (list, tuple)) and p else str(p)
                    if fp and fp not in found:
                        found.append(fp)
    return found


def _subtitle_dest(
    sub: Path,
    old_video: Path,
    new_video: Path,
    *,
    normalize_lang: bool,
    used_codes: set[str],
) -> tuple[Path, str, str]:
    """计算字幕目标路径、规范化后的语言码及警告说明，绝不修改字幕正文。"""
    lang = detect_language(sub.name)
    non_iso = _NON_ISO_SUB_TAG_RE.search(sub.name)
    ext = sub.suffix.lower()
    warning = ""
    if non_iso and not normalize_lang:
        warning = f"保留后缀 .{non_iso.group(1)}，Plex 可能将其识别为未知语言"
    if normalize_lang and (non_iso or lang in _ISO_FOR_LANG):
        code = _ISO_FOR_LANG.get(lang, "")
        if not code and non_iso:
            raw = non_iso.group(1).lower()
            code = "chi" if raw in {"cht", "tc", "big5", "chtjp", "tcjp", "jptc", "zh-hant"} else "zh"
        if code:
            # 同一视频若同时有两份中文（如简繁各一），确保不撞文件名：zh 优先给简体，chi 给繁体。
            if code in used_codes:
                if code == "zh" and "chi" not in used_codes:
                    code = "chi"
                elif code == "chi" and "zh" not in used_codes:
                    code = "zh"
                elif code in {"zh", "chi"} and "zho" not in used_codes:
                    code = "zho"
            used_codes.add(code)
            return new_video.parent / f"{new_video.stem}.{code}{ext}", code, warning
    dest = inventory_reorg._rename_subtitle_for_video(sub, old_video, new_video)
    return new_video.parent / dest.name, lang, warning


def preview_other_extract(importer, payload: dict) -> dict:
    """只读预览将 Other 中的独立视频与同名字幕转入电影库或剧集库的完整计划。"""
    unit_id = str(payload.get("unit_id") or "")
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise MediaError("EXTRACT_EMPTY", "请至少选择一个要转入目标库的视频文件")

    config, unit = _find_any_unit(importer, unit_id)
    source_root = Path(unit["root"]).resolve()
    overview = inspect_other_videos(importer, unit_id, only=[
        str(e.get("source_path") or "") for e in raw_items if isinstance(e, dict)
    ])
    by_path = {_path_key(Path(c["path"])): c for c in overview["candidates"]}
    excluded_by_path = {_path_key(Path(c["path"])): c for c in overview["excluded"]}
    naming = configured_naming(config)
    allow_excluded = payload.get("allow_excluded") is True

    planned_items: list[dict] = []
    all_moves: list[tuple[Path, Path]] = []
    conflicts: list[dict] = []
    dest_seen: dict[str, str] = {}
    moved_keys: set[str] = set()
    allowed_roots: list[Path] = [source_root]

    for entry in raw_items:
        if not isinstance(entry, dict):
            raise MediaError("EXTRACT_INVALID", "转移项格式无效")
        src = Path(str(entry.get("source_path") or ""))
        sk = _path_key(src)
        if sk in excluded_by_path:
            ex = excluded_by_path[sk]
            if ex["category"] == "chapter_linked" or not allow_excluded:
                raise MediaError(
                    "EXTRACT_EXCLUDED",
                    f"「{src.name}」{ex['exclude_reason']}，已阻止移出",
                )
            info = ex
        elif sk in by_path:
            info = by_path[sk]
        else:
            raise MediaError("EXTRACT_NOT_FOUND", f"在当前条目的 Other 目录中找不到文件：{src.name}")
        if sk in moved_keys:
            raise MediaError("EXTRACT_DUPLICATE", f"重复选择了同一个视频文件：{src.name}")
        moved_keys.add(sk)

        target_kind = str(entry.get("target_kind") or "").strip().lower()
        if target_kind not in {"movie", "tv"}:
            raise MediaError("EXTRACT_TARGET_KIND", "目标库类型必须为 movie 或 tv")
        provider = str(entry.get("provider") or "tmdb").strip().lower()
        source_id = str(entry.get("source_id") or "").strip()
        if not source_id:
            raise MediaError("EXTRACT_SOURCE_ID", f"请为「{src.name}」指定目标作品编号（如 TMDB ID）")
        target_key = str(entry.get("target_key") or ("movie" if target_kind == "movie" else "")).strip()
        normalize_lang = entry.get("normalize_subtitle_lang", True) is not False

        work = get_work(config, provider, target_kind, source_id)
        dest_root = _target_root(config, target_kind)
        if all(_path_key(dest_root) != _path_key(r) for r in allowed_roots):
            allowed_roots.append(dest_root)

        episode_meta = None
        if target_kind == "movie":
            target_key = "movie"
            folder_name = show_folder(work, naming.movie_folder_format)
            file_name = movie_stem(work, naming.movie_template) + src.suffix.lower()
            dest_video = dest_root / folder_name / file_name
            release_date = str(work.get("date") or work.get("year") or "")
        else:
            m = _KEY_RE.fullmatch(target_key)
            if not m:
                raise MediaError(
                    "EXTRACT_TARGET_KEY",
                    f"剧集目标必须指定有效集号（如 S01E01 或 S00E02），收到：{target_key or '空'}",
                )
            episodes = get_episodes(config, provider, "tv", source_id, "aired")
            episode_meta = next((e for e in episodes if e.get("key") == target_key), None)
            if not episode_meta:
                raise MediaError(
                    "EXTRACT_EPISODE_MISSING",
                    f"{provider.upper()} {source_id} 中不存在目标集 {target_key}",
                )
            season_num = int(m[1])
            folder_name = show_folder(work, naming.folder_format)
            season_dir = f"S{season_num:02d}"
            file_name = episode_stem(work, [episode_meta], naming.episode_template) + src.suffix.lower()
            dest_video = dest_root / folder_name / season_dir / file_name
            release_date = str(episode_meta.get("date") or work.get("date") or "")

        confined(src, [source_root])
        confined(dest_video, [dest_root])
        existing_copies = _existing_in_plex(
            importer, config, target_kind, provider, source_id, target_key
        )

        dk = _path_key(dest_video)
        if dk in dest_seen:
            conflicts.append(
                {"path": str(dest_video), "reason": f"与另一选择项目标路径重复（{dest_seen[dk]}）"}
            )
        elif dest_video.exists() or dest_video.is_symlink():
            conflicts.append(
                {"path": str(dest_video), "reason": "目标库已存在同名文件，保留原件"}
            )
        else:
            dest_seen[dk] = src.name
        all_moves.append((src, dest_video))

        sub_plans: list[dict] = []
        used_codes: set[str] = set()
        for sub_info in info["subtitles"]:
            sub_path = Path(sub_info["path"])
            moved_keys.add(_path_key(sub_path))
            dest_sub, final_code, warn = _subtitle_dest(
                sub_path,
                src,
                dest_video,
                normalize_lang=normalize_lang,
                used_codes=used_codes,
            )
            confined(dest_sub, [dest_root])
            sdk = _path_key(dest_sub)
            if sdk in dest_seen:
                conflicts.append(
                    {"path": str(dest_sub), "reason": f"多个外挂字幕目标名冲突：{dest_sub.name}"}
                )
            elif dest_sub.exists() or dest_sub.is_symlink():
                conflicts.append(
                    {"path": str(dest_sub), "reason": f"目标路径已有同名字幕：{dest_sub.name}"}
                )
            else:
                dest_seen[sdk] = sub_path.name
            all_moves.append((sub_path, dest_sub))
            sub_plans.append(
                {
                    "from_path": str(sub_path),
                    "to_path": str(dest_sub),
                    "name": sub_path.name,
                    "new_name": dest_sub.name,
                    "language": sub_info["language"],
                    "final_code": final_code,
                    "sha256": sub_info["sha256"],
                    "plex_language_warning": warn or ("" if normalize_lang else sub_info["plex_language_warning"]),
                }
            )

        planned_items.append(
            {
                "source_path": str(src),
                "source_name": src.name,
                "source_stamp": info["stamp"],
                "target_kind": target_kind,
                "provider": provider,
                "source_id": source_id,
                "target_key": target_key,
                "target_title": str(work.get("title") or ""),
                "episode_title": str((episode_meta or {}).get("title") or ""),
                "release_date": release_date,
                "to_path": str(dest_video),
                "existing_copies": existing_copies,
                "subtitles": sub_plans,
            }
        )

    # 统计源目录中保留不动的文件数（含正篇与未选中的其他文件）
    source_dir = Path(overview["source_dir"])
    kept_files: list[str] = []
    if source_dir.is_dir():
        for base, dirs, names in os.walk(source_dir, followlinks=False):
            base_path = Path(base)
            dirs[:] = sorted(d for d in dirs if not (base_path / d).is_symlink())
            for name in sorted(names):
                p = base_path / name
                if p.is_symlink() or not p.is_file():
                    continue
                if _path_key(p) not in moved_keys:
                    kept_files.append(p.relative_to(source_dir).as_posix())

    return {
        "unit_id": unit_id,
        "items": planned_items,
        "moves": [{"from_path": str(o), "to_path": str(n)} for o, n in all_moves],
        "conflicts": conflicts,
        "kept_count": len(kept_files),
        "kept_files": kept_files[:100],
        "can_apply": not conflicts and bool(all_moves),
        "can_restore": True,
        "preview_token": token(
            ["other_extract", unit_id, [(str(o), str(n), stamp(o)) for o, n in all_moves]]
        ),
    }


def apply_other_extract(importer, payload: dict) -> dict:
    """确认预览后执行跨库移动，保留原目录其余文件并支持整组撤销。"""
    if payload.get("confirm") is not True:
        raise MediaError("EXTRACT_UNCONFIRMED", "请先核对跨库转移预览并明确确认后再执行")
    expected_token = str(payload.get("preview_token") or "")
    if not expected_token:
        raise MediaError("EXTRACT_TOKEN_REQUIRED", "缺少预览令牌，请先生成预览")
    preview = preview_other_extract(importer, payload)
    if preview["preview_token"] != expected_token:
        raise MediaError("EXTRACT_STALE", "源文件自预览后已变化，请重新预览后再确认")
    if not preview["can_apply"]:
        raise MediaError("EXTRACT_CONFLICT", "存在目标文件冲突，已停止移动并保留全部原件")

    config, unit = _find_any_unit(importer, preview["unit_id"])
    source_root = Path(unit["root"]).resolve()
    allowed_roots = [source_root]
    for kind in ("movie", "tv"):
        raw = config.get("movie_root" if kind == "movie" else "tv_root")
        if raw:
            r = Path(raw).resolve()
            if all(_path_key(r) != _path_key(x) for x in allowed_roots):
                allowed_roots.append(r)

    moves = [(Path(m["from_path"]), Path(m["to_path"])) for m in preview["moves"]]
    result = inventory_reorg._execute_two_phase_moves(
        importer.library.folder,
        source_root,
        moves,
        kind="other_extract",
        unit_id=preview["unit_id"],
        metadata={"items": preview["items"]},
        allowed_roots=allowed_roots,
    )

    # 校验移动后的字幕摘要与原始一致（绝未改动字幕正文）。
    moved_subtitles = 0
    for item in preview["items"]:
        for sub in item["subtitles"]:
            moved_subtitles += 1
            dest_sub = Path(sub["to_path"])
            if _sha256(dest_sub) != sub["sha256"]:
                raise MediaError("EXTRACT_SUBTITLE_MISMATCH", f"字幕移动后摘要变化：{dest_sub.name}")

    importer.invalidate_snapshot()
    return {
        **result,
        "moved_videos": len(preview["items"]),
        "moved_subtitles": moved_subtitles,
        "items": preview["items"],
        "kept_count": preview["kept_count"],
        "can_restore": True,
        "message": (
            f"已将 {len(preview['items'])} 个视频和 {moved_subtitles} 份外挂字幕移入目标库，"
            f"原目录其余 {preview['kept_count']} 个文件保持不变"
        ),
    }
