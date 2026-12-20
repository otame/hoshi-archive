"""Retire a completed torrent only after its library outputs are independently usable."""

import logging
import zipfile
from functools import lru_cache
from pathlib import Path, PurePosixPath

from ..transfers import cloud_jobs, controls
from ..transfers.client import QBittorrent, actual_files, lookup, map_path, pure_path
from ..transfers.service import client_key, list_transfers
from ..transfers.store import db as transfer_db
from ..transfers.store import load
from ..transfers.torrents import TransferError
from . import rar
from .cleanup import _receipt, _unlink_recorded, prune
from .core import (
    AUDIO_SUFFIXES,
    FONT_SUFFIXES,
    VIDEO_SUFFIXES,
    MediaError,
    same_stamp,
    stable_stamp,
    stamp,
    token,
)
from .episode_audio import collectible_audio
from .library_roots import ensure_root
from .publish import _path_key, same_content
from .release_assets import SIDECARS
from .subtitles import bundle_key, database

log = logging.getLogger(__name__)

ARCHIVES = {".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz"}
# Only these may be deleted without a copy in the library: scans, booklets and the text
# files that accompany a release. Album audio is recognized by its folder. Anything else
# that we cannot identify keeps the whole download in place.
DISPOSABLE = frozenset(
    ".png .jpg .jpeg .webp .bmp .tif .tiff .avif .gif .jxl .heic .psd "
    ".pdf .txt .nfo .md .url .htm .html .rtf .doc .docx .xml .ini "
    ".log .cue .md5 .sfv .sha1 .sha256 .crc .ffp .accurip .m3u .m3u8 .torrent".split()
)
DISPOSABLE_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})


def archive_part(name):
    """An archive, or a later volume of a RAR set ("Show.r00")."""
    return Path(name).suffix.lower() in ARCHIVES or rar.is_volume(name)


def disposable(relative):
    path = PurePosixPath(str(relative).replace("\\", "/"))
    name = path.name.casefold()
    return (
        path.suffix.lower() in DISPOSABLE
        or name in DISPOSABLE_NAMES
        or name.startswith("_____padding_file_")
        or ".pad" in path.parts[:-1]
        or collectible_audio(str(path))
    )


def include_existing(library, ids):
    """Opt explicitly named, already-published pre-upgrade orders into normal retirement."""
    with library.guard, library.store.tx() as run:
        for cid in ids:
            order = library.collection(cid)
            if not order["report"].get("complete"):
                raise MediaError("CLEANUP_PENDING", "旧片单尚未完成入库")
            run("DELETE FROM retained_downloads WHERE collection=?", (cid,))
            run("UPDATE collections SET next_run=0 WHERE id=?", (cid,))
    library.changed.set()


def _flag(message, code="CLEANUP_PROTECTED"):
    raise MediaError(code, message)


def _snapshot(path):
    if path.is_symlink() or path != path.resolve() or not path.is_file():
        _flag("已登记文件缺失、经链接重定向或不是普通文件")
    return stamp(path)


@lru_cache(maxsize=32)
def _archive_files(path, identity):
    """Read member names only, including large archives which the importer skipped."""
    from py7zr import SevenZipFile
    from py7zr.exceptions import ArchiveError

    try:
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as archive:
                return tuple(f.filename for f in archive.infolist() if not f.is_dir())
        if path.suffix.lower() == ".7z":
            with SevenZipFile(path) as archive:
                return tuple(f.filename for f in archive.list() if not f.is_directory)
        if path.suffix.lower() == ".rar":
            return rar.files(path)
    except (ArchiveError, OSError, ValueError, zipfile.BadZipFile, EOFError):
        pass
    _flag("尚未读取压缩包清单，已保留下载源：" + path.name)


def _stored(folder, cid, receipt_id):
    """Read a receipt, normalizing identities written with a device number."""
    _, value = _receipt(folder, cid, receipt_id)
    if isinstance(value, dict):
        for field in ("records", "outputs", "covered"):
            if field in value:
                value[field] = {k: stable_stamp(v) for k, v in value[field].items()}
    return value


def _later_volumes(path, members):
    """Identities of the volumes after a RAR's first one; all must be in this download."""
    if path.suffix.lower() != ".rar":
        return {}
    try:
        volumes = rar.volume_set(path)[1:]
    except (MediaError, OSError, ValueError):
        _flag("RAR 分卷不全或无法读取，已保留下载源：" + path.name)
    later = {}
    for volume in volumes:
        if str(volume) not in members:
            _flag("RAR 分卷不在同一个下载任务里，已保留下载源：" + path.name)
        later[str(volume)] = _snapshot(volume)
    return later


def _archive_covered(folder, collection, tid, asset, plan, fonts, later=None):
    """`later` holds the identities of a RAR's later volumes, read through this one."""
    path = Path(asset["path"])
    signature = _snapshot(path)
    later = later or {}
    names = _archive_files(path, tuple(map(tuple, [signature, *later.values()])))
    subtitles = []
    for name in names:
        suffix = PurePosixPath(name.replace("\\", "/")).suffix.lower()
        if suffix in SIDECARS:
            subtitles.append(name)
        if (
            archive_part(name)
            or suffix in VIDEO_SUFFIXES
            or (
                suffix in AUDIO_SUFFIXES
                and not collectible_audio(asset["relative"] + "/" + name)
            )
        ):
            _flag("压缩包含有未整理的影音或嵌套压缩包：" + path.name)
        if suffix in FONT_SUFFIXES:
            if not same_stamp(fonts["covered"].get(str(path)), signature):
                _flag("压缩包中的字体尚未全部收集：" + path.name)
        elif (
            suffix not in SIDECARS
            and suffix not in AUDIO_SUFFIXES
            and not disposable(asset["relative"] + "/" + name)
        ):
            _flag(f"压缩包 {path.name} 中有无法识别用途的文件：{name}")
    if subtitles:
        key = bundle_key(path, signature, tid, [Path(v) for v in later])
        status, result = _receipt(folder, collection["id"], key)
        operations = {f["source"] for f in plan["files"] if f["mode"] == "existing"}
        if (
            status != "done"
            or result["issues"]
            or len(result["items"]) != len(subtitles)
            or any(item["path"] not in operations for item in result["items"])
        ):
            _flag("压缩包中的字幕尚未全部核验入库：" + path.name)
    return signature


def _proof(folder, collection, plan, assets, tid, fonts=None, config=None):
    """Bind source identities to verified destinations while the download still exists."""
    members = {a["path"] for a in assets if a.get("transfer_id") == tid}
    if not members:
        return None
    ensure_root(folder, collection["library_root"])
    outputs, covered, destinations = {}, {}, {}
    fonts = fonts or {"covered": {}, "outputs": {}}
    for name, signature in fonts["covered"].items():
        if name in members:
            covered[name] = signature
    if any(name in members for name in fonts["covered"]):
        if config and config.get("font_root"):
            ensure_root(folder, config["font_root"], register=False)
        # A collected font that disappears again keeps its download in place.
        outputs.update(fonts["outputs"])
    with database(folder) as db:
        registered = {
            r["dest"]
            for r in db.execute(
                "SELECT dest FROM published WHERE collection=?", (collection["id"],)
            )
        }
        for op in plan["files"]:
            dst, src = Path(op["destination"]), Path(op["source"])
            if op.get("mode") != "existing" or not dst.is_relative_to(
                Path(collection["library_root"]).resolve()
            ):
                _flag("媒体库尚有文件待入库", "CLEANUP_PENDING")
            identity = _snapshot(dst)
            if op["kind"] == "video" and str(dst) not in registered:
                _flag("正片缺少本单入库回执", "CLEANUP_PENDING")
            # The plan has verified byte equality (or a completed FFmpeg remux receipt).
            if src != dst:
                writer = db.execute(
                    "SELECT phase FROM writes WHERE dest=?", (_path_key(dst),)
                ).fetchone()
                if (
                    not writer
                    or writer["phase"] != "done"
                    or _snapshot(src) != op["stamp"]
                ):
                    _flag("媒体库成品或下载源缺少有效回执")
            outputs[str(dst)] = identity
            if str(src) in members:
                covered[str(src)] = op["stamp"]
                destinations.setdefault(str(src), []).append(str(dst))
            for sound in op.get("audio", []):
                if sound["path"] in members:
                    covered[sound["path"]] = sound["stamp"]
                    destinations.setdefault(sound["path"], []).append(str(dst))
    for asset in assets:
        if (
            asset["path"] in members
            and Path(asset["path"]).suffix.lower() in ARCHIVES
            and not rar.continues(asset["path"])  # covered with its first volume
        ):
            later = _later_volumes(Path(asset["path"]), members)
            covered[asset["path"]] = _archive_covered(
                folder, collection, tid, asset, plan, fonts, later
            )
            covered.update(later)
    return {
        "outputs": outputs,
        "covered": covered,
        "destinations": destinations,
        "library": collection["library_root"],
        "extras": [
            x
            for x in plan["extras"]
            if x.get("published")
            and (
                x.get("transfer_id") == tid
                or (not x.get("transfer_id") and x.get("destination") in outputs)
            )
        ],
        "keys": [r["key"] for r in plan["rows"] if tid in r["covering_transfers"]],
    }


def _superseded_proof(folder, collection, assets, tid):
    """Build a retirement proof when every episode from `tid` has been superseded by a valid newer version."""
    members = {a["path"] for a in assets if a.get("transfer_id") == tid}
    if not members:
        return None
    cid = str(collection["id"])
    lib_root = Path(collection["library_root"]).resolve()
    with database(folder) as db:
        superseded = db.execute(
            """SELECT target, source, source_stamp, dest
               FROM episode_versions
               WHERE collection=? AND transfer_id=? AND state='superseded'""",
            (cid, tid),
        ).fetchall()
        if not superseded:
            return None
        still_active = db.execute(
            """SELECT 1 FROM episode_versions
               WHERE collection=? AND transfer_id=? AND state='installed' LIMIT 1""",
            (cid, tid),
        ).fetchone()
        if still_active:
            return None
        ensure_root(folder, collection["library_root"])
        outputs, covered, destinations, keys = {}, {}, {}, []
        for row in superseded:
            key = row["target"]
            replacement = db.execute(
                """SELECT dest FROM episode_versions
                   WHERE collection=? AND target=? AND state='installed'""",
                (cid, key),
            ).fetchone()
            if not replacement or not replacement["dest"]:
                return None
            dst = Path(replacement["dest"])
            if not dst.is_relative_to(lib_root):
                return None
            pub = db.execute(
                "SELECT dest FROM published WHERE collection=? AND target=?",
                (cid, key),
            ).fetchone()
            writer = db.execute(
                "SELECT phase FROM writes WHERE dest=?", (_path_key(dst),)
            ).fetchone()
            if (
                not pub
                or Path(pub["dest"]) != dst
                or not writer
                or writer["phase"] != "done"
            ):
                return None
            dst_identity = _snapshot(dst)
            outputs[str(dst)] = dst_identity
            src_path = row["source"]
            if src_path in members:
                src_sig = _snapshot(Path(src_path))
                if row["source_stamp"] and token(src_sig) != row["source_stamp"]:
                    _flag("被取代的下载源文件已变化，已保留源文件")
                covered[src_path] = src_sig
                destinations.setdefault(src_path, []).append(str(dst))
            keys.append(key)
        if not covered:
            return None
        return {
            "outputs": outputs,
            "covered": covered,
            "destinations": destinations,
            "library": collection["library_root"],
            "extras": [],
            "keys": sorted(set(keys)),
            "superseded": True,
        }


def _transfer_superseded(folder, collection, tid):
    cid = str(collection["id"])
    with database(folder) as db:
        superseded = db.execute(
            """SELECT target FROM episode_versions
               WHERE collection=? AND transfer_id=? AND state='superseded'""",
            (cid, tid),
        ).fetchall()
        if not superseded:
            return False
        still_active = db.execute(
            """SELECT 1 FROM episode_versions
               WHERE collection=? AND transfer_id=? AND state='installed' LIMIT 1""",
            (cid, tid),
        ).fetchone()
        if still_active:
            return False
        for row in superseded:
            rep = db.execute(
                """SELECT dest FROM episode_versions
                   WHERE collection=? AND target=? AND state='installed'""",
                (cid, row["target"]),
            ).fetchone()
            if not rep or not rep["dest"] or not Path(rep["dest"]).is_file():
                return False
        return True


def _check_outputs(proofs):
    for proof in proofs:
        for name, identity in proof["outputs"].items():
            if not same_stamp(_snapshot(Path(name)), identity):
                _flag("已入库成品发生变化，下载源文件已保留")


def _check_member_outputs(proofs, source):
    for proof in proofs:
        targets = proof["destinations"].get(source)
        if targets:
            for name in targets:
                if not same_stamp(_snapshot(Path(name)), proof["outputs"][name]):
                    _flag("对应的入库成品已变化，已保留下载源文件")
        elif Path(source).suffix.lower() in SIDECARS | FONT_SUFFIXES or archive_part(
            source
        ):
            _check_outputs([proof])


def _check_scope(config, content, remote_hash, torrents):
    base = Path(config["download_root"]).resolve()
    pack = map_path(str(content), config, lexical=True)
    if not pack.is_relative_to(base) or pack == base or pack.resolve() != pack:
        _flag("下载内容位于配置的下载目录之外，或与下载根目录重合")
    for remote in torrents:
        if remote.get("hash") == remote_hash:
            continue
        other = pure_path(
            str(remote.get("content_path") or remote.get("save_path") or "")
        )
        if (
            not other.is_absolute()
            or other.is_relative_to(content)
            or content.is_relative_to(other)
        ):
            _flag("另一下载任务也在使用此目录")
        try:
            local = map_path(str(other), config)
        except TransferError as exc:
            if exc.code != "PATH_UNMAPPED":
                raise
        else:
            if pack.is_relative_to(local) or local.is_relative_to(pack):
                _flag("另一下载任务映射到相同目录")
    return base, pack


def _manifest(config, row, remote, files, torrents, proofs):
    if not controls.owned_remote(row, [remote]) or row["client"] != client_key(config):
        _flag("种子由其他工具或下载器管理，已保留源文件")
    if (
        remote.get("progress", 0) < 1
        or remote.get("state") in {"moving", "error", "missingFiles", "unknown"}
        or str(remote.get("state", "")).startswith("checking")
    ):
        _flag("正在等待下载器完成校验", "CLEANUP_PENDING")
    content = pure_path(str(remote.get("content_path") or ""))
    base, pack = _check_scope(config, content, remote["hash"], torrents)
    selected = actual_files(remote, files, config, row)
    return _verified_members(config, content, base, pack, remote["hash"],
                             pure_path(str(remote["save_path"])), selected, files, proofs)


def _member_path(config, content, pack, save, name, single):
    """把种子成员映射到已核对的下载范围，保留原始路径供调用方检查链接。"""
    name = name.replace("\\", "/")
    rel = PurePosixPath(name)
    if (
        not rel.parts
        or rel.is_absolute()
        or ".." in rel.parts
        or any(":" in part for part in rel.parts)
    ):
        _flag("种子文件清单含有无效路径")
    place = save.joinpath(*rel.parts)
    if single and content.name == rel.name:
        place = content
    if not place.is_relative_to(content):
        _flag("种子文件清单超出对应的下载目录")
    path = map_path(str(place), config, lexical=True)
    if path != pack.joinpath(*place.relative_to(content).parts):
        _flag("清单路径与当前目录映射不符")
    return name, path


def _verified_members(config, content, base, pack, remote_hash, save, selected, files, proofs):
    for proof in proofs:
        library_root = Path(proof["library"]).resolve()
        if pack.is_relative_to(library_root) or library_root.is_relative_to(pack):
            _flag("下载包与媒体库重叠，已保留所有文件")
    covered = {p: sig for proof in proofs for p, sig in proof["covered"].items()}
    if not files or not covered:
        _flag("清单中缺少与入库成品对应的下载文件")
    selected_names = {a["relative"]: a["path"] for a in selected}
    records = {}
    for item in files:
        name, path = _member_path(config, content, pack, save, item["name"], len(files) == 1)
        if name not in selected_names:
            # Previous versions removed deselected collectibles. Never infer that
            # unrelated user data with the same filename is a torrent member.
            if path.exists() or path.is_symlink():
                _flag("有未选中但仍存在的下载文件，等待核对")
            continue
        identity = _snapshot(path)
        if (
            identity[2] != item["size"]
            or selected_names[name] != str(path)
            or str(path) in records
        ):
            _flag("下载器清单与磁盘文件不一致")
        suffix = path.suffix.lower()
        verified = same_stamp(covered.get(str(path)), identity)
        if suffix in FONT_SUFFIXES and not verified:
            _flag("字体尚未收集到字体目录：" + name)
        if not (
            verified
            or suffix in VIDEO_SUFFIXES
            or suffix in SIDECARS
            or archive_part(name)
            or suffix in AUDIO_SUFFIXES
            or disposable(name)
        ):
            _flag("下载内容中有无法识别用途的文件，已保留：" + name)
        if (
            suffix in VIDEO_SUFFIXES
            or suffix in SIDECARS
            or archive_part(name)
            or (suffix in AUDIO_SUFFIXES and not collectible_audio(name))
        ) and not verified:
            # Identical subtitle editions can be deduplicated by the publisher.
            equivalent = suffix in SIDECARS and any(
                Path(dst).suffix.lower() == suffix
                and info[2] == identity[2]
                and same_content(path, Path(dst))
                for proof in proofs
                for dst, info in proof["outputs"].items()
            )
            if not equivalent:
                _flag("下载内容中存在尚未核验入库的影音或字幕文件：" + name)
        records[str(path)] = identity
    return {
        "remote_hash": remote_hash,
        "content": str(content),
        "pack": str(pack),
        "base": str(base),
        "records": records,
    }


def _owners(folder, tid):
    with transfer_db(folder, "live") as db:
        return sorted(
            r[0]
            for r in db.execute(
                "SELECT collection FROM links WHERE transfer_id=?", (tid,)
            )
        )


def _remove(library, cfg, row, qb, torrents, proofs, journal):
    tid = row["id"]
    h = journal["remote_hash"]
    current = lookup(torrents, load(row["hashes"]), row["tag"])
    started = current is None
    try:
        if row["client"] != cloud_jobs.DIRECT and row["client"] != client_key(cfg):
            _flag("下载器连接已更改")
        base, pack = _check_scope(cfg, pure_path(journal["content"]), h, torrents)
        if str(base) != journal["base"] or str(pack) != journal["pack"]:
            _flag("下载目录映射发生变化")
        _check_outputs(proofs)
        # Reject a changed member before removing any files, including after retries.
        for name, sig in journal["records"].items():
            path = Path(name)
            if not path.is_relative_to(pack) or path.is_symlink() or path.resolve() != path:
                _flag("下载源路径发生变化")
            if path.exists() and not same_stamp(_snapshot(path), sig):
                _flag("下载文件在入库后被替换，已保留更改后的文件")
        if current:
            if not controls.owned_remote(row, [current]) or current["hash"] != h:
                _flag("下载器中的任务所有者已变化")
            if _manifest(cfg, row, current, qb.files(h), torrents, proofs) != journal:
                _flag("当前种子清单与入库核验时不一致")
            started = True
            # Remove the torrent only. Local unlink uses exactly the verified inode
            # list and cannot remove files the user placed beside their download.
            qb.control("delete", h)
            torrents = qb.torrents()
            if lookup(torrents, load(row["hashes"]), row["tag"]):
                _flag("正在等待下载器移除任务", "CLEANUP_PENDING")
            _check_scope(cfg, pure_path(journal["content"]), h, torrents)
        _check_outputs(proofs)
    except MediaError as exc:
        if (
            not started
            and exc.code in {"CLEANUP_PROTECTED", "LIBRARY_UNMOUNTED"}
            and all(Path(name).exists() for name in journal["records"])
        ):
            # Nothing has been deleted yet; release `retiring` so pause/delete are not deadlocked.
            with transfer_db(library.folder, "live") as db:
                db.execute(
                    "UPDATE transfers SET status='ready',message='文件已可读取' WHERE id=? AND status='retiring'",
                    (tid,),
                )
        raise
    for name, sig in journal["records"].items():
        _check_member_outputs(proofs, name)
        try:
            _unlink_recorded(base, Path(name), sig)
        except FileNotFoundError:
            pass
    # Folders with a user's own file stay; empty ones and system metadata go.
    prune(pack)
    with transfer_db(library.folder, "live") as db:
        db.execute(
            "UPDATE transfers SET status='retired',progress=1,message='已入库并清理下载源文件' WHERE id=?",
            (tid,),
        )
        db.execute("DELETE FROM identities WHERE transfer_id=?", (tid,))
    if row.get("cloud_kind") == "direct":
        cloud_jobs.cleanup_finished(library.folder, cfg, tid)


def _result(status, message="", records=None):
    records = records or {}
    return {
        "status": status,
        "message": message,
        "files": len(records),
        "bytes": sum(v[2] for v in records.values()),
    }


def _transfer_ready(collection, row, report, folder=None):
    if report.get("scope_candidates") or (
        not report.get("complete")
        and len({t.get("season") for t in collection.get("targets", [])}) > 1
    ):
        return False
    if folder is not None and _transfer_superseded(folder, collection, row["id"]):
        return True
    role = row.get("link_role") or ("episode" if collection.get("kind") == "tracking" else "pack")
    if role != "episode":
        return bool(report["complete"])
    try:
        link_keys = load(row.get("link_target_keys") or "[]")
    except (ValueError, TypeError):
        link_keys = []
    if not isinstance(link_keys, list) or not link_keys:
        link_keys = [
            r["key"]
            for r in report.get("rows", [])
            if row["id"] in r.get("covering_transfers", [])
        ]
    if not link_keys:
        return False
    rows_by_key = {r["key"]: r for r in report.get("rows", [])}
    blocking = {
        i.get("key")
        for i in report.get("issues", [])
        if i.get("code") not in {"SUBTITLE_REQUIRED", "SUBTITLE_AUTH", "SUBTITLE_QUOTA"}
    }
    if None in blocking:
        return False
    return all(
        (target := rows_by_key.get(key)) is not None
        and target.get("published")
        and key not in blocking
        for key in link_keys
    )


def _seeding_satisfied(row, remote):
    mode = row.get("retention_mode") or "retire_on_publish"
    if mode == "retire_on_publish":
        return True
    if mode == "keep_seeding":
        return False
    if mode == "seed_until":
        want_ratio = float(row.get("seed_ratio") or 0.0)
        want_hours = int(row.get("seed_hours") or 0)
        if want_ratio <= 0 and want_hours <= 0:
            return True
        cur_ratio = float(remote.get("ratio") or 0.0)
        cur_seconds = float(remote.get("seeding_time") or 0.0)
        if want_ratio > 0 and cur_ratio >= want_ratio:
            return True
        if want_hours > 0 and cur_seconds >= want_hours * 3600:
            return True
        return False
    return True


def _apply_share_limits(qb, row, remote):
    """Push qB share limits only after library outputs have been verified and recorded."""
    if not hasattr(qb, "set_share_limits"):
        return
    want_ratio = float(row.get("seed_ratio") or 0.0)
    want_hours = int(row.get("seed_hours") or 0)
    target_ratio = want_ratio if want_ratio > 0 else -1.0
    target_minutes = want_hours * 60 if want_hours > 0 else -1
    cur_ratio = remote.get("ratio_limit")
    cur_minutes = remote.get("seeding_time_limit")
    ratio_matches = (
        isinstance(cur_ratio, (int, float))
        and abs(float(cur_ratio) - target_ratio) < 1e-3
    )
    time_matches = isinstance(cur_minutes, int) and cur_minutes == target_minutes
    if ratio_matches and time_matches:
        return
    try:
        qb.set_share_limits(
            remote["hash"],
            ratio_limit=target_ratio,
            seeding_time_limit=target_minutes,
        )
    except TransferError as exc:
        log.warning("下发保种分享限制失败（%s）：%s", row["id"], exc.code)


def process(library, config, collection, assets, plan, report, fonts=None):
    if library.store.one(
        "SELECT 1 FROM retained_downloads WHERE collection=?", (collection["id"],)
    ):
        return _result("legacy", "已保留升级前完成的下载任务")
    results = []
    qb = None
    for row in list_transfers(library.folder, config, collection["id"]):
        tid = row["id"]
        try:
            if row["status"] == "retired":
                results.append(retired_result(library.folder, tid))
                continue
            journal = _stored(library.folder, "source-cleanup", tid)
            if row["status"] not in {"retiring", "ready"} or (
                row["status"] != "retiring"
                and not _transfer_ready(collection, row, report, library.folder)
            ):
                pending = len(report.get("scope_candidates") or [])
                message = f"还有 {pending} 个视频待核对，已保留下载源文件" if pending else "等待本单所有成品入库"
                results.append(_result("pending", message))
                continue
            retention_mode = row.get("retention_mode") or "retire_on_publish"
            if row["status"] != "retiring" and retention_mode == "keep_seeding":
                results.append(_result("seeding", "已入库，按保种设置保留下载器做种"))
                continue
            owners = _owners(library.folder, tid)
            if row["status"] != "retiring":
                proof = _superseded_proof(library.folder, collection, assets, tid)
                if not proof:
                    proof = _proof(
                        library.folder, collection, plan, assets, tid, fonts, config
                    )
                if not proof:
                    _flag("等待本单文件清单", "CLEANUP_PENDING")
                _receipt(
                    library.folder,
                    collection["id"],
                    "source-proof:" + tid,
                    proof,
                    "done",
                )
            proofs = [
                _stored(library.folder, cid, "source-proof:" + tid)
                for cid in owners
            ]
            if not all(proofs):
                _flag("等待共用种子的片单全部完成入库", "CLEANUP_PENDING")
            direct = row["client"] == cloud_jobs.DIRECT
            torrents = []
            if not direct:
                if qb is None:
                    qb = QBittorrent(config)
                torrents = qb.torrents()
            if row["status"] != "retiring" and direct:
                pack, files = cloud_jobs.direct_files(cloud_jobs.job_for(library.folder, tid), config)
                base, local = _check_scope(config, pack, "", [])
                if local != pack:
                    _flag("115 本地下载目录与路径映射冲突")
                selected = [{"relative": f["name"], "path": str(pack / f["name"])} for f in files]
                _check_outputs(proofs)
                journal = _verified_members(config, pack, base, pack, "", pack, selected, files, proofs)
            elif row["status"] != "retiring":
                remote = controls.owned_remote(row, torrents)
                if not remote:
                    _flag("此种子由其他工具管理或已手动移除")
                _check_outputs(proofs)
                if not _seeding_satisfied(row, remote):
                    if retention_mode == "seed_until":
                        _apply_share_limits(qb, row, remote)
                    results.append(_result("seeding", "正在保种，达标后自动清理"))
                    continue
                journal = _manifest(
                    config, row, remote, qb.files(remote["hash"]), torrents, proofs
                )
            if row["status"] != "retiring":
                with transfer_db(library.folder, "live") as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = sorted(
                        r[0]
                        for r in db.execute(
                            "SELECT collection FROM links WHERE transfer_id=?", (tid,)
                        )
                    )
                    if owners != current:
                        _flag("种子的关联片单发生变化", "CLEANUP_PENDING")
                    _receipt(library.folder, "source-cleanup", tid, journal)
                    db.execute(
                        "UPDATE transfers SET status='retiring',message='正在清理下载源文件' WHERE id=?",
                        (tid,),
                    )
            if not isinstance(journal, dict) or "records" not in journal:
                _flag("缺少下载源文件清理清单")
            _remove(library, config, row, qb, torrents, proofs, journal)
            for transfer in report["transfers"]:
                if transfer["id"] == tid:
                    transfer.update(status="retired", message="已入库并清理下载源文件")
            results.append(_result("completed", records=journal["records"]))
        except (OSError, TransferError, MediaError) as exc:
            status = (
                "protected"
                if getattr(exc, "code", "") in {"CLEANUP_PROTECTED", "LIBRARY_UNMOUNTED"}
                else "pending"
            )
            results.append(
                _result(
                    status, getattr(exc, "message", "请检查下载目录及文件的写入权限")
                )
            )
    if results:
        return summarize(results)


def retired_result(folder, tid):
    """The cleanup result of a download whose sources are already gone."""
    journal = _stored(folder, "source-cleanup", tid)
    records = journal["records"] if isinstance(journal, dict) else {}
    return _result("completed", records=records)


def summarize(results):
    summary = next(
        (r.copy() for r in results if r["status"] != "completed"),
        _result("completed", "已停止做种并清理下载源文件"),
    )
    counted = (
        [r for r in results if r["status"] == "completed"]
        if summary["status"] == "completed"
        else [r for r in results if r["status"] != "completed"]
    )
    summary["files"] = sum(r["files"] for r in counted)
    summary["bytes"] = sum(r["bytes"] for r in counted)
    return summary


def restore_report(folder, cid, report):
    from .replace import EXTRA_PREFIX, replaced_items

    # Extras that a BD release deleted stay gone and do not hold the order open. A
    # later pack's extra on the same path is told apart by its download source.
    gone = [
        row for item, row in replaced_items(folder, cid).items() if item.startswith(EXTRA_PREFIX)
    ]
    swept_sources = {row["source"] for row in gone if row["source"]}
    swept_dests = {row["dest"] for row in gone}

    def swept(extra):
        if extra.get("source"):
            return extra["source"] in swept_sources
        return extra["destination"] in swept_dests
    for transfer in report["transfers"]:
        if transfer["status"] not in {"retired", "retiring"}:
            continue
        _, proof = _receipt(folder, cid, "source-proof:" + transfer["id"])
        if not proof:
            continue
        transfer["verified_keys"] = proof["keys"]
        for key in proof["keys"]:
            row = next((row for row in report["rows"] if row["key"] == key), None)
            if row and transfer["id"] not in row["covering_transfers"]:
                row["covering_transfers"].append(transfer["id"])
        known = {item.get("destination") for item in report["extras"]}
        for extra in proof["extras"]:
            if swept(extra):
                continue
            if extra["destination"] not in known:
                report["extras"].append(
                    {**extra, "published": Path(extra["destination"]).is_file()}
                )
                if not report["extras"][-1]["published"]:
                    report["complete"] = False


def preview_existing(library, ids):
    """Read-only qBittorrent and source inspection. Use a copied SQLite state for a deployment dry run."""
    from .fonts import collect
    from .workflow import build_plan

    summaries = {}
    for cid in ids:
        c = library.collection(cid)
        cfg = library._config_for(c)
        qb = QBittorrent(cfg)
        torrents = qb.torrents()
        rows = list_transfers(library.folder, cfg, cid)
        assets, jobs = [], []
        for row in rows:
            remote = controls.owned_remote(row, torrents)
            if not remote or _owners(library.folder, row["id"]) != [cid]:
                _flag("这张旧单不是独占下载任务")
            files = qb.files(remote["hash"])
            assets.extend(actual_files(remote, files, cfg, row))
            jobs.append((row, remote, files))
        plan = build_plan(library.folder, cfg, c, assets, c["decisions"])
        _, complete = library._record(c, {"transfers": []}, plan, [])
        if not complete or not jobs:
            _flag("这张旧单缺少已入库的成品或下载器任务")
        records = {}
        fonts = collect(library.folder, cfg, c, assets, dry_run=True)
        for row, remote, files in jobs:
            proof = _proof(library.folder, c, plan, assets, row["id"], fonts, cfg)
            _check_outputs([proof])
            journal = _manifest(cfg, row, remote, files, torrents, [proof])
            records.update(journal["records"])
        summaries[cid] = _result("ready", records=records)
    return summaries
