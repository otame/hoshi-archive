"""库存错季改号预览/执行与特别篇/剧集视频-字幕分开配对、改名及整组撤销。

所有预览接口严格只读，不修改磁盘上的任何文件；执行接口必须携带确认标记与当次预览令牌，
采用两阶段临时改名以支持互换（如 E01 <-> E02），遇到目标冲突立即中止并保留全部原件，
绝不改动字幕正文内容，且将整组逆向映射保存在媒体库请求表中支持一键撤销。
"""

import errno
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .. import plex
from ..catalog.metadata import get_episodes
from . import pairing_ledger
from .core import MediaError, confined, digest, probe, rename_new, stamp, token
from .publish import _path_key
from .release_assets import SIDECARS
from .subtitle_only import request_scan
from .subtitles import LIMIT_FILE, _decode_subtitle_bytes, database, language, parse_cues

_UNDO_COLLECTION = "_inventory_reorg"
# 挪动中的一组文件。动第一个文件之前写下，全部就位并保存撤销记录后删除（见 _swap_files）。
_MOVING = "_inventory_reorg_moving"
_SEASON_EP_RE = re.compile(r"S(\d{1,2})E(\d{1,3})", re.IGNORECASE)
_KEY_RE = re.compile(r"^S(\d{2})E(\d{2,3})$")
_WATCH_POLICIES = {
    "keep_on_old_season": (
        "保留原季播放记录（仅移动文件；Plex 按单集条目保存观看状态，改号重扫后原季保留历史记录，新季按未看或 Plex 元数据重算）"
    ),
    "manual_in_plex": (
        "改号并在 Plex 刷新后，由用户在 Plex 中手动核对原季与新季的已看标记（星轨不自动改写 Plex 播放记录）"
    ),
    "recheck_after_scan": (
        "改号后请 Plex 重新扫描剧集目录，并核对原季缺集补齐后的观看进度（不静默清除原播放记录）"
    ),
}


def _video_duration(path: Path, config: dict) -> float | None:
    try:
        probed = probe(path, config)
    except (MediaError, OSError):
        return None
    raw = (probed.get("format") or {}).get("duration")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val, 3) if val >= 0 else None


def _subtitle_summary(path: Path) -> dict:
    """只读解析字幕的结束时间、示例对白和语言，不修改文件。"""
    end_seconds = None
    sample_lines: list[dict] = []
    size = 0
    try:
        st = path.stat(follow_symlinks=False)
        size = int(st.st_size)
        if size <= LIMIT_FILE:
            raw = path.read_bytes()
            text = _decode_subtitle_bytes(path.name, raw)
            if text:
                cues = parse_cues(path.suffix.lower(), text)
                if cues:
                    end_seconds = round(max(c.end for c in cues), 3)
                    for cue in cues[:5]:
                        cleaned = re.sub(r"\{[^}]*\}", "", cue.text).replace("\\N", " ").strip()
                        if cleaned:
                            sample_lines.append(
                                {
                                    "start": round(cue.start, 2),
                                    "end": round(cue.end, 2),
                                    "text": cleaned[:120],
                                }
                            )
    except OSError:
        pass
    return {
        "path": str(path),
        "name": path.name,
        "size": size,
        "language": language(path.name),
        "end_seconds": end_seconds,
        "sample_lines": sample_lines,
    }


def _companion_subtitles_for(video: Path) -> list[Path]:
    """与该视频同干名的外挂字幕文件（同目录及 Subs/Subtitles 子目录）。"""
    stem = video.stem.casefold()
    found: list[Path] = []
    seen: set[str] = set()
    for folder in (video.parent, video.parent / "Subs", video.parent / "Subtitles"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            p = Path(entry.path)
            if p.suffix.lower() not in SIDECARS:
                continue
            name_cf = p.name.casefold()
            if name_cf == stem + p.suffix.lower() or name_cf.startswith(stem + "."):
                pk = _path_key(p)
                if pk not in seen:
                    seen.add(pk)
                    found.append(p)
    return sorted(found, key=lambda p: p.name)


def _replace_key_in_name(name: str, new_key: str) -> str:
    """将文件名里的 SxxExx 替换为 new_key；没有标记时在扩展名前补上。"""
    if _SEASON_EP_RE.search(name):
        return _SEASON_EP_RE.sub(new_key, name, count=1)
    p = Path(name)
    return f"{p.stem} - {new_key}{p.suffix}"


def _rename_subtitle_for_video(sub: Path, old_video: Path, new_video: Path) -> Path:
    """保持字幕后缀与语言标签（如 .zh.ass）不变，只随新视频名改名。"""
    old_stem = old_video.stem
    if sub.name.casefold().startswith(old_stem.casefold()):
        tail = sub.name[len(old_stem) :]
        new_name = new_video.stem + tail
    else:
        new_name = _replace_key_in_name(sub.name, _extract_key(new_video.name) or new_video.stem)
    if sub.parent == old_video.parent:
        return new_video.parent / new_name
    rel_sub_dir = sub.parent.name
    return new_video.parent / rel_sub_dir / new_name


def _extract_key(name: str) -> str | None:
    m = _SEASON_EP_RE.search(name)
    if not m:
        return None
    return f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"


def _season_dir_name(source_dir: Path, target_season: int) -> str:
    if re.fullmatch(r"Season\s+\d+", source_dir.name, re.IGNORECASE):
        return f"Season {target_season:02d}"
    return f"S{target_season:02d}"


def _collect_other_files(
    source_dir: Path,
    video_keys: set[str],
    subtitle_keys: set[str],
) -> list[dict]:
    """原季目录里的 Other 子目录与非目标附加文件：全部原样保留，绝不动。"""
    kept: list[dict] = []
    if not source_dir.is_dir() or source_dir.is_symlink():
        return kept
    for base, dirs, names in os.walk(source_dir, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(d for d in dirs if not (base_path / d).is_symlink())
        for name in sorted(names):
            p = base_path / name
            if p.is_symlink() or not p.is_file():
                continue
            pk = _path_key(p)
            if pk in video_keys or pk in subtitle_keys:
                continue
            rel = p.relative_to(source_dir).as_posix()
            kept.append(
                {
                    "path": str(p),
                    "name": rel,
                    "reason": "原季 Other / 附加文件，保持不动",
                }
            )
    return kept


def _preview_token(kind: str, unit_id: str, moves: list[tuple[Path, Path]]) -> str:
    payload = [
        kind,
        unit_id,
        [(str(old), str(new), stamp(old)) for old, new in moves],
    ]
    return token(payload)


def _move_file_safe(src: Path, dst: Path, part: Path | None = None) -> None:
    """改名到目标位置，目标已有文件时报 FileExistsError，绝不覆盖。

    跨分区（EXDEV）时先复制到目标旁的临时文件 ``part``、核对摘要，再改成目标名并删除源。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        rename_new(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    part = part or dst.with_name(f".hoshi-xdev-{uuid.uuid4().hex[:8]}{dst.suffix}")
    try:
        src_hash = digest(src)
        shutil.copy2(src, part)
        if digest(part) != src_hash:
            raise MediaError("REORG_VERIFY_FAILED", f"跨盘移动校验不一致，已保留原件：{src.name}")
        rename_new(part, dst)
        src.unlink()
    except Exception:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        raise


# 同一时刻只挪一组文件；启动恢复也拿这把锁，不会把正在挪的一组当成上次留下的。
_moving = threading.Lock()


def _planned(moves: list[tuple[Path, Path]], label: str) -> list[dict]:
    """每个文件的原路径、暂存名、目标路径和挪动前的身份。暂存名带批次编号，只属于这一组。"""
    planned = []
    for idx, (old, new) in enumerate(moves):
        tmp = old.with_name(f".hoshi-{label}-{idx}{old.suffix}")
        part = new.with_name(f".hoshi-{label}-{idx}.part{new.suffix}")
        for name in (tmp, part):
            if name.exists() or name.is_symlink():
                raise MediaError("REORG_CONFLICT", f"暂存名冲突，保留原件：{name.name}")
        planned.append(
            {
                "from_path": str(old),
                "temp_path": str(tmp),
                "to_path": str(new),
                "part_path": str(part),
                "stamp": stamp(old),
            }
        )
    return planned


def _is_ours(path: Path, entry: dict, *, copied=False) -> bool:
    """这个位置上是不是记录里的那个文件。改名不改变文件身份；跨盘复制出来的只有大小和时间相同。"""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        now = stamp(path)
    except OSError:
        return False
    return now[2:] == entry["stamp"][2:] if copied else now == entry["stamp"]


def _other_volume(a: Path, b: Path) -> bool:
    """两个位置是否在不同的卷上；只有那时挪动才是复制而不是改名。"""
    try:
        return a.parent.stat().st_dev != b.parent.stat().st_dev
    except OSError:
        return False


def _put_back(planned: list[dict]) -> list[str]:
    """把一组挪到一半的文件放回原路径，返回放不回去的原因（空表示全部在原处）。

    只动认得出来的文件：暂存名是这一组自己的，其余位置按挪动前记下的身份核对。
    """
    problems: list[str] = []
    rows = [
        (e, Path(e["from_path"]), Path(e["temp_path"]), Path(e["to_path"]), Path(e["part_path"]))
        for e in planned
    ]
    # 已经就位的先退回暂存名：互换时原路径可能正被另一个文件占着。
    for e, old, tmp, new, part in reversed(rows):
        try:
            if part.is_file() and not part.is_symlink():
                part.unlink()  # 跨盘复制到一半的临时文件。
            if _is_ours(old, e):
                continue
            # 跨盘挪动是复制：目标上那份只有大小和时间对得上，不在别的卷上就不这样认。
            copied = _other_volume(tmp, new) and _is_ours(new, e, copied=True)
            if tmp.is_file() and not tmp.is_symlink():
                # 目标已复制好、源还没删：撤掉这次写的副本。
                if copied and digest(new) == digest(tmp):
                    new.unlink()
            elif _is_ours(new, e) or (copied and not old.exists()):
                _move_file_safe(new, tmp)
        except OSError as exc:
            problems.append(f"{new.name}：{exc.strerror or type(exc).__name__}")
    for e, old, tmp, _new, _part in reversed(rows):
        try:
            if _is_ours(old, e):
                continue
            if tmp.is_file() and not tmp.is_symlink():
                _move_file_safe(tmp, old)
            elif not _is_ours(old, e, copied=True):
                problems.append(f"{old.name}：找不到这个文件")
        except FileExistsError:
            problems.append(f"{old.name}：原路径已有其他文件，暂存为 {tmp.name}")
        except OSError as exc:
            problems.append(f"{old.name}：{exc.strerror or type(exc).__name__}")
    return problems


def _swap_files(data_dir, moves: list[tuple[Path, Path]], label: str, finish) -> None:
    """先记下要挪的文件，再全部改成暂存名、各就各位，最后由 ``finish(db)`` 保存记录。

    ``finish`` 和删除「进行中」记录在同一次事务里，提交了才算完成。任何一步出错都放回原路径；
    进程中途退出时「进行中」记录还在，下次启动由 ``recover`` 按它放回原路径。
    """
    with _moving:
        planned = _planned(moves, label)
        with database(data_dir) as db:
            db.execute(
                "INSERT INTO requests(collection, id, state, result, updated) VALUES(?,?,'moving',?,?)",
                (
                    _MOVING,
                    label,
                    json.dumps({"moves": planned}, ensure_ascii=False, separators=(",", ":")),
                    time.time(),
                ),
            )
        try:
            for e in planned:
                rename_new(e["from_path"], e["temp_path"])
            for e in planned:
                _move_file_safe(Path(e["temp_path"]), Path(e["to_path"]), Path(e["part_path"]))
            with database(data_dir) as db:
                finish(db)
                db.execute("DELETE FROM requests WHERE collection=? AND id=?", (_MOVING, label))
        except BaseException:
            # 放回去了才删记录；放不回去的留给下次启动再试。
            if not _put_back(planned):
                with database(data_dir) as db:
                    db.execute("DELETE FROM requests WHERE collection=? AND id=?", (_MOVING, label))
            raise


def recover(data_dir) -> tuple[int, list[str]]:
    """把上次进程退出时挪到一半的文件放回原路径：``(放回了几组, 仍放不回去的原因)``。

    启动时调用一次；每次改名、撤销之前也先调用（见 ``_settled``）。
    """
    with _moving:
        with database(data_dir) as db:
            pending = db.execute(
                "SELECT id, result FROM requests WHERE collection=? AND state='moving'", (_MOVING,)
            ).fetchall()
        restored, left = 0, []
        for row in pending:
            problems = _put_back(json.loads(row["result"])["moves"])
            if problems:
                left.extend(problems)
                continue
            with database(data_dir) as db:
                db.execute("DELETE FROM requests WHERE collection=? AND id=?", (_MOVING, row["id"]))
            restored += 1
        return restored, left


def _settled(data_dir) -> None:
    """上次没挪完的先放回去；还有放不回去的，就不再动别的文件。"""
    _, left = recover(data_dir)
    if left:
        raise MediaError(
            "REORG_PENDING", "上次没挪完的文件还没放回原处，请先处理：" + "；".join(left[:5])
        )


def _execute_two_phase_moves(
    data_dir,
    root: Path,
    moves: list[tuple[Path, Path]],
    *,
    kind: str,
    unit_id: str,
    metadata: dict,
    allowed_roots: list[Path] | None = None,
    record=None,
) -> dict:
    """两阶段临时改名：支持循环互换与跨媒体库安全移动，遇到外部冲突先整体中止并保留所有原件。

    ``record(db)`` 在保存撤销记录的同一次事务里改写台账；它失败时文件也放回原处。
    """
    if not moves:
        return {"batch_id": "", "moved": 0, "moves": []}
    _settled(data_dir)
    roots = [Path(r).resolve() for r in (allowed_roots or [root])]
    source_keys = {_path_key(old) for old, _ in moves}
    dest_keys: set[str] = set()
    for old, new in moves:
        if old.is_symlink() or not old.is_file():
            raise MediaError("REORG_MISSING", f"原文件不存在或不是普通文件：{old.name}")
        confined(old, roots)
        confined(new, roots)
        dk = _path_key(new)
        if dk in dest_keys:
            raise MediaError("REORG_CONFLICT", f"多个文件指向同一目标路径：{new.name}")
        dest_keys.add(dk)
        if new.is_symlink():
            raise MediaError("REORG_CONFLICT", f"目标路径存在符号链接，保留原件：{new.name}")
        if new.exists() and dk not in source_keys:
            raise MediaError("REORG_CONFLICT", f"目标路径已有其他文件，保留原件：{new.name}")

    # 只记录实际需要移动/改名的项。
    effective = [(old, new) for old, new in moves if _path_key(old) != _path_key(new)]
    if not effective:
        return {"batch_id": "", "moved": 0, "moves": []}

    batch_id = "reorg-" + uuid.uuid4().hex[:12]

    def finish(db):
        saved = {
            "batch_id": batch_id,
            "kind": kind,
            "unit_id": unit_id,
            "root": str(root),
            "roots": [str(r) for r in roots],
            "created": time.time(),
            "undone": False,
            "metadata": metadata,
            "moves": [
                {
                    "from_path": str(old),
                    "to_path": str(new),
                    "after_stamp": stamp(new),
                }
                for old, new in effective
            ],
        }
        if record:
            record(db)
        db.execute(
            "INSERT OR REPLACE INTO requests(collection, id, state, result, updated) "
            "VALUES(?, ?, 'done', ?, ?)",
            (
                _UNDO_COLLECTION,
                batch_id,
                json.dumps(saved, ensure_ascii=False, separators=(",", ":")),
                time.time(),
            ),
        )

    _swap_files(data_dir, effective, batch_id, finish)
    return {
        "batch_id": batch_id,
        "moved": len(effective),
        "moves": [{"from_path": str(old), "to_path": str(new)} for old, new in effective],
    }


def undo_batch(library, batch_id: str) -> dict:
    """撤销整组改名/配对变更，还原全部视频与字幕原路径；文件已被外部改动时拒绝覆盖。

    文件现在登记在片单里时，片单的集号、台账和字幕选择一起改回去。
    """
    data_dir = library.folder
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise MediaError("UNDO_INVALID", "缺少批次编号 batch_id")
    _settled(data_dir)
    with database(data_dir) as db:
        row = db.execute(
            "SELECT result FROM requests WHERE collection=? AND id=?",
            (_UNDO_COLLECTION, batch_id.strip()),
        ).fetchone()
    if not row:
        raise MediaError("UNDO_NOT_FOUND", "找不到要撤销的改号/配对记录")
    record = json.loads(row["result"])
    if record.get("undone"):
        raise MediaError("UNDO_ALREADY", "这组变更已经撤销过")
    roots = [Path(r).resolve() for r in (record.get("roots") or [record["root"]])]
    reverse_moves: list[tuple[Path, Path]] = []
    for item in record.get("moves") or ():
        cur = Path(item["to_path"])
        orig = Path(item["from_path"])
        if cur.is_symlink() or not cur.is_file():
            raise MediaError("UNDO_MISSING", f"文件已不在改名后的位置，无法撤销：{cur.name}")
        if stamp(cur) != item.get("after_stamp"):
            raise MediaError("UNDO_CHANGED", f"文件在改名后已被改动，为保护数据停止撤销：{cur.name}")
        reverse_moves.append((cur, orig))

    source_keys = {_path_key(cur) for cur, _ in reverse_moves}
    for _, orig in reverse_moves:
        confined(orig, roots)
        if orig.is_symlink() or (orig.exists() and _path_key(orig) not in source_keys):
            raise MediaError("UNDO_CONFLICT", f"原路径已有其他文件占用，保留现状：{orig.name}")

    undone_moves = [
        pairing_ledger.Move(
            Path(m["from_path"]), Path(m["to_path"]), m["from_key"], m["to_key"], m["video"]
        ).reversed()
        for m in (record.get("metadata") or {}).get("files") or ()
    ]
    cid = pairing_ledger.owner(
        data_dir, [cur for cur, _ in reverse_moves] + [m.old for m in undone_moves if m.video]
    )
    if cid and not undone_moves:
        raise MediaError(
            "UNDO_CONFLICT", "这些文件后来登记到了片单里，不能再整组撤销，已保持现状"
        )

    def finish(db):
        record["undone"] = True
        record["undone_at"] = time.time()
        if cid:
            pairing_ledger.rewrite(library, db, cid, undone_moves)
        db.execute(
            "UPDATE requests SET result=?, updated=? WHERE collection=? AND id=?",
            (
                json.dumps(record, ensure_ascii=False, separators=(",", ":")),
                time.time(),
                _UNDO_COLLECTION,
                batch_id.strip(),
            ),
        )

    with _holding(library, cid, undone_moves):
        _swap_files(data_dir, reverse_moves, "undo-" + uuid.uuid4().hex[:10], finish)
    if undone_moves:
        request_scan(library, roots[0], reverse_moves[0][1])
    return {
        "batch_id": batch_id.strip(),
        "restored": len(reverse_moves),
        "moves": [
            {"from_path": str(cur), "to_path": str(orig)} for cur, orig in reverse_moves
        ],
        "message": f"已撤销整组变更，还原 {len(reverse_moves)} 个文件到原路径",
    }


# ---- 错季改号预览与执行 ----


@contextmanager
def _holding(library, cid, moves):
    """改登记过的文件时占住后台整理，并在占住之后再核对一遍；没登记的文件不需要。"""
    if not cid:
        yield
        return
    title = library.collection(cid)["work"].get("title", "")
    with library.working(cid=cid, action="pairing", title=title), library.guard:
        if found := pairing_ledger.problems(library, cid, moves):
            raise MediaError("PAIRING_CONFLICT", "没有改动文件：" + "；".join(found))
        for m in moves:
            m.before = stamp(m.old)
        yield


def _find_unit(importer, unit_id: str, *, registered=False) -> tuple[dict, dict]:
    """``registered``：片库里已经登记过的季也可以，由调用方核对并同步登记。"""
    config = importer.config()
    unit = importer.unit(config, unit_id, registered=registered)
    if unit is None:
        raise MediaError("UNIT_NOT_FOUND", "在当前 Plex 清单里找不到该条目，请先刷新清单")
    if unit["kind"] != "tv" or unit["season"] is None:
        raise MediaError("UNIT_NOT_TV", "只有剧集季度支持错季改号或视频字幕配对")
    if not unit.get("paths"):
        raise MediaError("UNIT_NO_FILES", unit.get("reason") or "无法在本机定位该季的视频文件")
    return config, unit


def _watched_count_for_season(data_dir, config: dict, unit: dict) -> int:
    try:
        watch = plex.watch_index(data_dir, config)
    except Exception:
        return 0
    rating_key = str(unit.get("rating_key") or "")
    if not rating_key or rating_key not in watch:
        return 0
    season = unit["season"]
    return sum(
        1
        for slot, state in (watch.get(rating_key) or {}).items()
        if isinstance(slot, tuple) and slot[0] == season and state.get("watched")
    )


def _season_targets(source_keys, target_eps, episodes, target_season, first_episode):
    """``({原集号: 目标季的分集}, 说明)``：集号整体平移，中间缺的集保持空缺。

    指定了目标首集就从那一集排起；没指定时先看 Plex 是不是把一季拆成了几季（按放送日期
    对到其中一段），再看原集号在目标季里有没有，都对不上才从目标季第一集排起。
    """
    by_number = {int(e["episode"]): e for e in target_eps if e.get("episode") is not None}
    numbers = {key: int(key.partition("E")[2]) for key in source_keys}
    start = min(numbers.values())
    if first_episode is not None:
        if first_episode not in by_number:
            raise MediaError(
                "REMAP_FIRST_EPISODE", f"第 {target_season} 季没有第 {first_episode} 集，请重新填写目标首集"
            )
        offset, note = first_episode - start, ""
    else:
        from ..plex_import import _remap

        season = int(source_keys[0][1:3])
        cour = None
        if not any(e.get("season") == season for e in episodes):
            cour = _remap(season, set(source_keys), episodes)
        if cour:
            by_source = {plex_key: key for key, plex_key in cour[1].items()}
            by_key = {str(e["key"]): e for e in target_eps}
            found = {key: by_key[by_source[key]] for key in source_keys if by_source[key] in by_key}
            if len(found) == len(source_keys):
                return found, f"按放送日期，原第 {season} 季对应第 {target_season} 季的后一段集号"
        if all(n in by_number for n in numbers.values()):
            offset, note = 0, ""
        else:
            offset = min(by_number) - start
            note = (
                f"原集号从 {start} 开始，目标季对不上，暂从第 {min(by_number)} 集排起；"
                "请核对片名，不对就填写目标首集"
            )
    return {key: by_number[n + offset] for key, n in numbers.items() if n + offset in by_number}, note


def _held_elsewhere(importer, unit, keys) -> dict[str, str]:
    """这部作品的这些集在别处已有的文件：``{集号: 文件名}``，别的媒体库和片单登记的都算。"""
    from ..plex_import import _collections

    order = unit.get("order") or "aired"
    ref = (unit["provider"], unit["kind"], unit["source_id"])
    found = {}
    for other in importer.plex_units(importer.config()):
        if (other["provider"], other["kind"], other["source_id"]) != ref:
            continue
        if (other.get("order") or "aired") != order:
            continue
        for key in keys & set(other["slots"]):
            for name in other["slots"][key]["files"]:
                where = other.get("section_title") or "媒体库"
                found.setdefault(key, f"{where}：{re.split(r'[\\/]', name)[-1]}")
    for other in _collections(importer.library).get(ref, ()):
        for key in keys & other["published"]:
            found.setdefault(key, "已登记在片库的片单里")
    return found


def preview_season_remap(
    importer,
    unit_id: str,
    target_season: int,
    *,
    watch_policy: str = "keep_on_old_season",
    first_episode: int | None = None,
) -> dict:
    """错季改号只读预览（视频、同名字幕、原季保留的 Other、缺集与原播放记录说明）。"""
    if not isinstance(target_season, int) or target_season < 0:
        raise MediaError("INVALID_SEASON", "目标季号无效")
    if first_episode is not None and (type(first_episode) is not int or first_episode < 1):
        raise MediaError("REMAP_FIRST_EPISODE", "目标首集要填正整数")
    if watch_policy not in _WATCH_POLICIES:
        watch_policy = "keep_on_old_season"
    config, unit = _find_unit(importer, unit_id)
    source_season = int(unit["season"])
    if target_season == source_season:
        raise MediaError("SAME_SEASON", "目标季号与当前 Plex 季号相同，无需错季改号")

    episodes = get_episodes(
        config, unit["provider"], "tv", unit["source_id"], unit.get("order") or "aired"
    )
    source_eps = sorted(
        (e for e in episodes if e.get("season") == source_season),
        key=lambda e: int(e.get("episode") or 0),
    )
    target_eps = sorted(
        (e for e in episodes if e.get("season") == target_season),
        key=lambda e: int(e.get("episode") or 0),
    )
    if not target_eps:
        raise MediaError("TARGET_SEASON_EMPTY", f"元数据里没有第 {target_season} 季的分集信息")

    root = Path(unit["root"]).resolve()
    source_videos = sorted(unit["paths"].items(), key=lambda kv: kv[0])
    source_dir = source_videos[0][1].parent
    show_dir = source_dir.parent
    target_dir = show_dir / _season_dir_name(source_dir, target_season)

    videos_plan: list[dict] = []
    subtitles_plan: list[dict] = []
    all_moves: list[tuple[Path, Path]] = []
    video_pks: set[str] = set()
    subtitle_pks: set[str] = set()
    paired_target_keys: set[str] = set()
    conflicts: list[str] = []

    targets, numbering_note = _season_targets(
        [key for key, _ in source_videos], target_eps, episodes, target_season, first_episode
    )
    held = _held_elsewhere(importer, unit, {str(ep["key"]) for ep in targets.values()})
    if held:
        shown = "、".join(f"{key}（{where}）" for key, where in sorted(held.items())[:3])
        conflicts.append(
            f"有 {len(held)} 个目标集在别处已有文件：{shown}{'…' if len(held) > 3 else ''}。"
            "请核对目标季和目标首集，确实是同一集时先留下一份"
        )

    for from_key, old_video in source_videos:
        video_pks.add(_path_key(old_video))
        if ep := targets.get(from_key):
            to_key = str(ep["key"])
            paired_target_keys.add(to_key)
            new_name = _replace_key_in_name(old_video.name, to_key)
            new_video = target_dir / new_name
            conflict = ""
            if new_video.exists() and _path_key(new_video) != _path_key(old_video):
                conflict = f"目标位置已存在文件：{new_video.name}"
                conflicts.append(conflict)
            videos_plan.append(
                {
                    "from_key": from_key,
                    "to_key": to_key,
                    "from_path": str(old_video),
                    "to_path": str(new_video),
                    "title": str(ep.get("title") or ""),
                    "date": str(ep.get("date") or ""),
                    "conflict": conflict,
                }
            )
            all_moves.append((old_video, new_video))
            for sub in _companion_subtitles_for(old_video):
                subtitle_pks.add(_path_key(sub))
                new_sub = _rename_subtitle_for_video(sub, old_video, new_video)
                sub_conflict = ""
                if new_sub.exists() and _path_key(new_sub) != _path_key(sub):
                    sub_conflict = f"目标位置已存在字幕：{new_sub.name}"
                    conflicts.append(sub_conflict)
                subtitles_plan.append(
                    {
                        "from_key": from_key,
                        "to_key": to_key,
                        "from_path": str(sub),
                        "to_path": str(new_sub),
                        "video_name": old_video.name,
                        "language": language(sub.name),
                        "conflict": sub_conflict,
                    }
                )
                all_moves.append((sub, new_sub))
        else:
            conflicts.append(f"{from_key}（{old_video.name}）超出第 {target_season} 季的集数范围")

    kept_others = _collect_other_files(source_dir, video_pks, subtitle_pks)
    target_missing = [str(e["key"]) for e in target_eps if str(e["key"]) not in paired_target_keys]
    source_missing = [str(e["key"]) for e in source_eps]
    watched = _watched_count_for_season(importer.library.folder, config, unit)
    target_first_date = next((str(e.get("date") or "") for e in target_eps if e.get("date")), "")
    source_first_date = next((str(e.get("date") or "") for e in source_eps if e.get("date")), "")

    # 验证所有目标都在允许的媒体库目录下。
    for _, new_path in all_moves:
        confined(new_path, [root])

    return {
        "unit_id": unit_id,
        "title": unit["title"],
        "plex_season": source_season,
        "target_season": target_season,
        "source_season_date": source_first_date,
        "target_season_date": target_first_date,
        "target_season_title": str(target_eps[0].get("title") or ""),
        "sample_filenames": [p.name for _, p in source_videos[:5]],
        "videos": videos_plan,
        "subtitles": subtitles_plan,
        "kept_others": kept_others,
        "target_missing": target_missing,
        "source_missing": source_missing,
        "watch_history": {
            "policy": watch_policy,
            "watched_count": watched,
            "summary": _WATCH_POLICIES[watch_policy],
            "note": (
                f"原第 {source_season} 季有 {watched} 集已看记录，改号不会静默清空 Plex 播放记录"
                if watched
                else f"原第 {source_season} 季暂无已看记录，改号后不会自动修改 Plex 播放状态"
            ),
        },
        "numbering_note": numbering_note,
        "conflicts": conflicts,
        "can_apply": not conflicts and bool(all_moves),
        "preview_token": _preview_token("season_remap", unit_id, all_moves),
    }


def apply_season_remap(importer, payload: dict) -> dict:
    """确认预览后执行错季改号：只移动/改名视频与同名字幕，原季 Other/附加文件全部不动。"""
    if payload.get("confirm") is not True:
        raise MediaError("REMAP_UNCONFIRMED", "请先查看错季改号预览并明确确认后再执行")
    unit_id = str(payload.get("unit_id") or "")
    target_season = payload.get("target_season")
    watch_policy = str(payload.get("watch_policy") or "keep_on_old_season")
    expected_token = str(payload.get("preview_token") or "")
    if not expected_token:
        raise MediaError("REMAP_TOKEN_REQUIRED", "缺少预览令牌，请先生成错季改号预览")
    preview = preview_season_remap(
        importer,
        unit_id,
        target_season,
        watch_policy=watch_policy,
        first_episode=payload.get("first_episode"),
    )
    if preview["preview_token"] != expected_token:
        raise MediaError("REMAP_STALE", "目录中的文件自预览后已变化，请重新预览后再确认")
    if not preview["can_apply"]:
        raise MediaError("REMAP_CONFLICT", "存在目标文件冲突，已停止改名并保留全部原件")

    _, unit = _find_unit(importer, unit_id)
    root = Path(unit["root"]).resolve()
    moves = [
        (Path(item["from_path"]), Path(item["to_path"]))
        for item in (*preview["videos"], *preview["subtitles"])
    ]
    result = _execute_two_phase_moves(
        importer.library.folder,
        root,
        moves,
        kind="season_remap",
        unit_id=unit_id,
        metadata={
            "plex_season": preview["plex_season"],
            "target_season": preview["target_season"],
            "watch_policy": watch_policy,
        },
    )
    importer.invalidate_snapshot()
    return {
        **result,
        "plex_season": preview["plex_season"],
        "target_season": preview["target_season"],
        "kept_others_count": len(preview["kept_others"]),
        "target_missing": preview["target_missing"],
        "source_missing": preview["source_missing"],
        "watch_history": preview["watch_history"],
        "message": (
            f"已将 {len(preview['videos'])} 个视频和 {len(preview['subtitles'])} 份同名字幕改号到第 {target_season} 季，"
            f"原第 {preview['plex_season']} 季的 {len(preview['kept_others'])} 个附加文件保持不动"
        ),
    }


# ---- 特别篇/剧集视频与字幕分开改名及重新配对 ----


def inspect_pairing(importer, unit_id: str) -> dict:
    """列出该季/特别篇里视频与外挂字幕各自的当前集号、片长、字幕尾秒与示例对白。"""
    return _inspect_pairing(importer, *_find_unit(importer, unit_id, registered=True))


def _inspect_pairing(importer, config, unit) -> dict:
    unit_id = unit["id"]
    plex_order = unit.get("order") or "aired"
    episodes = get_episodes(
        config, unit["provider"], "tv", unit["source_id"], plex_order
    )
    season = int(unit["season"])
    group_has_specials = True
    if season == 0 and str(plex_order).startswith("group:") and not any(
        int(e.get("season", -1)) == 0 for e in episodes
    ):
        group_has_specials = False
        episodes = get_episodes(config, unit["provider"], "tv", unit["source_id"], "aired")
    ep_meta = {
        str(e["key"]): e
        for e in episodes
        if e.get("season") == season and e.get("key")
    }
    videos: list[dict] = []
    subtitles: list[dict] = []
    seen_subs: set[str] = set()
    folders: set[Path] = set()

    for key, path in sorted(unit["paths"].items()):
        folders.add(path.parent)
        plex_files = (unit.get("slots") or {}).get(key, {}).get("files") or []
        videos.append(
            {
                "path": str(path),
                "name": path.name,
                "current_key": key,
                "plex_path": plex_files[0] if plex_files else str(path),
                "duration": _video_duration(path, config),
                "title": str((ep_meta.get(key) or {}).get("title") or ""),
            }
        )
        for sub in _companion_subtitles_for(path):
            pk = _path_key(sub)
            if pk not in seen_subs:
                seen_subs.add(pk)
                subtitles.append(
                    {
                        **_subtitle_summary(sub),
                        "current_key": key,
                        "video_name": path.name,
                    }
                )

    # 同时扫描季目录中已标出 SxxExx 但尚未跟当前视频配对的外挂字幕。
    for folder in sorted(folders):
        for sub_dir in (folder, folder / "Subs", folder / "Subtitles"):
            if not sub_dir.is_dir() or sub_dir.is_symlink():
                continue
            try:
                entries = sorted(os.scandir(sub_dir), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                p = Path(entry.path)
                if p.suffix.lower() not in SIDECARS:
                    continue
                pk = _path_key(p)
                if pk in seen_subs:
                    continue
                guessed = _extract_key(p.name)
                if guessed and (guessed in unit["paths"] or guessed in ep_meta):
                    seen_subs.add(pk)
                    subtitles.append(
                        {
                            **_subtitle_summary(p),
                            "current_key": guessed,
                            "video_name": "",
                        }
                    )

    available_keys = sorted(set(unit["paths"]) | set(ep_meta))
    return {
        "unit_id": unit_id,
        "collection_id": pairing_ledger.owner(importer.library.folder, unit["paths"].values()),
        "title": unit["title"],
        "season": season,
        "default_order": "aired",
        "plex_order": plex_order,
        "group_has_specials": group_has_specials,
        "ordering_note": (
            ""
            if group_has_specials
            else "Plex 当前所选剧集组不包含特别篇（S00）；已按默认集序列出分集，播放器片名可能缺失，不切换整剧排序"
        ),
        "available_keys": [
            {
                "key": k,
                "title": str((ep_meta.get(k) or {}).get("title") or ""),
                "date": str((ep_meta.get(k) or {}).get("date") or ""),
            }
            for k in available_keys
        ],
        "videos": videos,
        "subtitles": subtitles,
    }


def _shown(names, limit=3):
    names = list(names)
    return "、".join(names[:limit]) + (f" 等 {len(names)} 个" if len(names) > limit else "")


def _unpaired(video_moves, subtitle_moves, subtitles) -> list[str]:
    """改名后和视频脱开的字幕：原来跟着某个视频，改完以后不再和任何视频同名。"""
    paired = {s["path"] for s in subtitles if s["video_name"]}
    stems = [Path(m["to_path"]).stem.casefold() for m in video_moves]
    return [
        Path(m["from_path"]).name
        for m in subtitle_moves
        if m["from_path"] in paired
        and not any(Path(m["to_path"]).name.casefold().startswith(stem + ".") for stem in stems)
    ]


def _ledger_moves(video_moves, subtitle_moves):
    return [
        pairing_ledger.Move(
            Path(m["from_path"]), Path(m["to_path"]), m["from_key"], m["to_key"], video
        )
        for video, items in ((True, video_moves), (False, subtitle_moves))
        for m in items
    ]


def preview_pairing(importer, payload: dict) -> dict:
    """预览「只改名」或「视频与字幕分别重新配对」，提前展示双时间轴并检测路径冲突。"""
    unit_id = str(payload.get("unit_id") or "")
    mode = str(payload.get("mode") or "re_pair")
    if mode not in {"rename_only", "re_pair"}:
        raise MediaError("PAIRING_MODE", "模式仅支持 rename_only（只改名）或 re_pair（重新配对）")

    config, unit = _find_unit(importer, unit_id, registered=True)
    inspected = _inspect_pairing(importer, config, unit)
    cid = inspected["collection_id"]
    root = Path(unit["root"]).resolve()

    video_by_path = {_path_key(Path(v["path"])): v for v in inspected["videos"]}
    sub_by_path = {_path_key(Path(s["path"])): s for s in inspected["subtitles"]}
    ep_titles = {item["key"]: item["title"] for item in inspected["available_keys"]}

    raw_video_map = payload.get("video_assignments") or {}
    raw_sub_map = payload.get("subtitle_assignments") or {}
    if not isinstance(raw_video_map, dict) or not isinstance(raw_sub_map, dict):
        raise MediaError("PAIRING_INVALID", "视频或字幕的集号分配格式无效")

    video_targets: dict[str, str] = {}
    for v in inspected["videos"]:
        pk = _path_key(Path(v["path"]))
        assigned = raw_video_map.get(v["path"], raw_video_map.get(v["name"], v["current_key"]))
        if not isinstance(assigned, str) or not _KEY_RE.fullmatch(assigned):
            raise MediaError("PAIRING_KEY", f"视频目标集号无效：{assigned}")
        video_targets[pk] = assigned

    # 只改名时，没有单独指定的同名字幕跟着它的视频走，不会留在旧集号上。
    follows = (
        {v["name"]: video_targets[_path_key(Path(v["path"]))] for v in inspected["videos"]}
        if mode == "rename_only"
        else {}
    )
    sub_targets: dict[str, str] = {}
    for s in inspected["subtitles"]:
        pk = _path_key(Path(s["path"]))
        default = follows.get(s["video_name"], s["current_key"])
        assigned = raw_sub_map.get(s["path"], raw_sub_map.get(s["name"], default))
        if not isinstance(assigned, str) or not _KEY_RE.fullmatch(assigned):
            raise MediaError("PAIRING_KEY", f"字幕目标集号无效：{assigned}")
        sub_targets[pk] = assigned

    # 按目标集号计算新视频路径与新字幕路径。
    conflicts: list[str] = []
    season = inspected["season"]
    foreign = sorted(
        key
        for key in {*video_targets.values(), *sub_targets.values()} - set(ep_titles)
    )
    if foreign:
        conflicts.append(
            f"{_shown(foreign)} 不是第 {season} 季的集号。文件会留在第 {season} 季的目录里，"
            "要换到别的季请用「错季改号」"
        )
    video_moves: list[dict] = []
    subtitle_moves: list[dict] = []
    new_video_by_key: dict[str, tuple[dict, Path]] = {}
    all_moves: list[tuple[Path, Path]] = []

    used_video_keys: dict[str, str] = {}
    for pk, v in video_by_path.items():
        target_key = video_targets[pk]
        if target_key in used_video_keys:
            conflicts.append(
                f"多个视频同时指定到 {target_key}：{used_video_keys[target_key]} 与 {v['name']}"
            )
        used_video_keys[target_key] = v["name"]
        old_p = Path(v["path"])
        new_name = _replace_key_in_name(old_p.name, target_key)
        new_p = old_p.parent / new_name
        confined(new_p, [root])
        new_video_by_key[target_key] = (v, new_p)
        video_moves.append(
            {
                "from_key": v["current_key"],
                "to_key": target_key,
                "from_path": str(old_p),
                "to_path": str(new_p),
                "changed": _path_key(old_p) != _path_key(new_p),
            }
        )
        all_moves.append((old_p, new_p))

    for pk, s in sub_by_path.items():
        target_key = sub_targets[pk]
        old_sub = Path(s["path"])
        if mode == "re_pair" and target_key in new_video_by_key:
            _, target_video_path = new_video_by_key[target_key]
            # 保留字幕语言和扩展名（如 .zh.ass），主干跟随配对后的目标视频名。
            m = re.search(r"(\.[a-z]{2,3}(?:-[a-z0-9]+)?)*\.[a-z0-9]+$", old_sub.name, re.IGNORECASE)
            suffix_part = m.group(0) if m else old_sub.suffix
            new_sub = old_sub.parent / (target_video_path.stem + suffix_part)
        else:
            # rename_only：只替换字幕自身的集号标记，不强制套用视频主干名。
            new_sub = old_sub.parent / _replace_key_in_name(old_sub.name, target_key)
        confined(new_sub, [root])
        subtitle_moves.append(
            {
                "from_key": s["current_key"],
                "to_key": target_key,
                "from_path": str(old_sub),
                "to_path": str(new_sub),
                "language": s["language"],
                "changed": _path_key(old_sub) != _path_key(new_sub),
            }
        )
        all_moves.append((old_sub, new_sub))

    # 检测所有目标路径之间的冲突或与磁盘外部文件的冲突。
    source_pks = {_path_key(old) for old, _ in all_moves}
    seen_dests: dict[str, str] = {}
    for old, new in all_moves:
        dk = _path_key(new)
        if dk in seen_dests:
            conflicts.append(f"目标路径冲突：{seen_dests[dk]} 与 {old.name} 均指向 {new.name}")
        else:
            seen_dests[dk] = old.name
        if new.is_symlink() or (new.exists() and dk not in source_pks):
            conflicts.append(f"目标路径已存在无关文件，已保护原件：{new.name}")

    if cid:
        conflicts += [
            text for text in pairing_ledger.problems(importer.library, cid, _ledger_moves(
                video_moves, subtitle_moves
            ))
            if text not in conflicts
        ]

    # 组装双时间轴对照（每个目标集的视频时长 vs 配对字幕的结束时间与对白样本）。
    subs_by_target: dict[str, list[dict]] = {}
    for pk, s in sub_by_path.items():
        subs_by_target.setdefault(sub_targets[pk], []).append(s)
    timeline_keys = sorted(set(new_video_by_key) | set(subs_by_target))
    timelines: list[dict] = []
    for k in timeline_keys:
        v_pair = new_video_by_key.get(k)
        v_info = v_pair[0] if v_pair else None
        v_dest = v_pair[1] if v_pair else None
        s_list = subs_by_target.get(k) or []
        primary_sub = s_list[0] if s_list else None
        v_dur = v_info["duration"] if v_info else None
        s_end = primary_sub["end_seconds"] if primary_sub else None
        diff = round(v_dur - s_end, 3) if (v_dur is not None and s_end is not None) else None
        fits = bool(diff is not None and diff >= -5.0) if diff is not None else None
        timelines.append(
            {
                "key": k,
                "title": ep_titles.get(k) or "",
                "video_from_key": v_info["current_key"] if v_info else "",
                "video_name": v_info["name"] if v_info else "",
                "video_target_name": v_dest.name if v_dest else "",
                "video_duration": v_dur,
                "subtitle_from_key": primary_sub["current_key"] if primary_sub else "",
                "subtitle_name": primary_sub["name"] if primary_sub else "",
                "subtitle_end_seconds": s_end,
                "duration_diff": diff,
                "fits_video": fits,
                "sample_lines": primary_sub["sample_lines"] if primary_sub else [],
                "subtitles_count": len(s_list),
            }
        )

    effective_moves = [(o, n) for o, n in all_moves if _path_key(o) != _path_key(n)]
    unpaired = _unpaired(video_moves, subtitle_moves, inspected["subtitles"])
    watched = _watched_count_for_season(importer.library.folder, config, unit)
    return {
        "unit_id": unit_id,
        "collection_id": cid,
        "watch_note": (
            f"这一季在 Plex 里有 {watched} 集已看。Plex 按集号保存观看记录，视频换了集号以后，"
            "已看标记仍留在原来的集号上，星轨不会改写"
            if watched and any(v["from_key"] != v["to_key"] for v in video_moves)
            else ""
        ),
        "title": inspected["title"],
        "season": inspected["season"],
        "mode": mode,
        "video_moves": video_moves,
        "subtitle_moves": subtitle_moves,
        "timelines": timelines,
        "unpaired_subtitles": unpaired,
        "conflicts": conflicts,
        "can_apply": not conflicts and bool(effective_moves),
        "subtitle_content_untouched": True,
        "root": str(root),
        "preview_token": _preview_token("pairing:" + mode, unit_id, all_moves),
    }


def apply_pairing(importer, payload: dict) -> dict:
    """确认预览后执行视频与字幕的改名/重新配对，不改字幕正文，返回 batch_id 供整组撤销。"""
    if payload.get("confirm") is not True:
        raise MediaError("PAIRING_UNCONFIRMED", "请先核对两条时间轴预览并明确确认后再应用")
    expected_token = str(payload.get("preview_token") or "")
    if not expected_token:
        raise MediaError("PAIRING_TOKEN_REQUIRED", "缺少预览令牌，请先生成配对预览")
    preview = preview_pairing(importer, payload)
    if preview["preview_token"] != expected_token:
        raise MediaError("PAIRING_STALE", "文件自预览后已变化，请重新预览后再确认")
    if not preview["can_apply"]:
        raise MediaError("PAIRING_CONFLICT", "存在路径冲突或没有变更项，已保留全部原件")
    if preview["unpaired_subtitles"] and payload.get("confirm_unpaired") is not True:
        raise MediaError(
            "PAIRING_CONFLICT",
            f"{_shown(preview['unpaired_subtitles'])} 改名后不再和任何视频同名，播放器会找不到。"
            "请给字幕指定相同的集号，或确认就这样改",
        )

    library, cid = importer.library, preview["collection_id"]
    root = Path(preview["root"])
    files = _ledger_moves(preview["video_moves"], preview["subtitle_moves"])
    moves = [(m.old, m.new) for m in files]
    with _holding(library, cid, files):
        if _preview_token("pairing:" + preview["mode"], preview["unit_id"], moves) != expected_token:
            raise MediaError("PAIRING_STALE", "文件自预览后已变化，请重新预览后再确认")
        result = _execute_two_phase_moves(
            library.folder,
            root,
            moves,
            kind="pairing",
            unit_id=preview["unit_id"],
            metadata={
                "mode": preview["mode"],
                "season": preview["season"],
                "files": [
                    {
                        "from_path": str(m.old), "to_path": str(m.new),
                        "from_key": m.from_key, "to_key": m.to_key, "video": m.video,
                    }
                    for m in files
                ],
            },
            record=(lambda db: pairing_ledger.rewrite(library, db, cid, files)) if cid else None,
        )
    importer.invalidate_snapshot()
    library.changed.set()
    request_scan(library, root, files[0].new)
    return {
        **result,
        "mode": preview["mode"],
        "timelines": preview["timelines"],
        "subtitle_content_untouched": True,
        "message": (
            f"已完成 {result['moved']} 个文件的改名与配对（字幕正文未做任何改动，可随时撤销整组变更）"
            + ("，片单里的集号、入库记录和字幕选择已一起更新" if cid else "")
        ),
    }
