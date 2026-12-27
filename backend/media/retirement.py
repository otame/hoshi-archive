"""Retire a completed torrent only after its library outputs are independently usable."""

import logging
import os
import zipfile
from functools import lru_cache
from pathlib import Path, PurePosixPath
from uuid import uuid4

from ..storage import media_choices
from ..transfers import cloud_jobs, controls, review, service
from ..transfers.client import (
    QBittorrent,
    actual_files,
    awaiting_metadata,
    lookup,
    map_path,
    pure_path,
)
from ..transfers.service import client_key, list_transfers
from ..transfers.store import db as transfer_db
from ..transfers.store import dumps, load
from ..transfers.torrents import TransferError
from . import rar
from .cleanup import SYSTEM_FILES, _receipt, _unlink_recorded, own_folder, prune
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
from .decisions import effective_keys
from .episode_audio import collectible_audio
from .library_roots import ensure_root
from .publish import _path_key, matches_product, same_content
from .release_assets import SIDECARS
from .subtitles import bundle_key, database

log = logging.getLogger(__name__)

ARCHIVES = {".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz"}
# Only these may be deleted without a copy in the library: scans, booklets and the text
# files that accompany a release. Album audio is recognized by its folder. A file we cannot
# identify, or an archive with something that was not published, stays behind on its own.
DISPOSABLE = frozenset(
    ".png .jpg .jpeg .webp .bmp .tif .tiff .avif .gif .jxl .heic .psd "
    ".pdf .txt .nfo .md .url .htm .html .rtf .doc .docx .xml .ini "
    ".log .cue .md5 .sfv .sha1 .sha256 .crc .ffp .accurip .m3u .m3u8 .torrent".split()
)
# Subtitles and video that publishing does not read. Like any other video or subtitle without
# a verified copy, they may belong to an episode and keep the whole download.
UNREAD_MEDIA = frozenset({".mks", ".vob"})
MANUAL_REVIEW = service.CLEANUP_STOPPED


def archive_part(name):
    """An archive, or a later volume of a RAR set ("Show.r00")."""
    return Path(name).suffix.lower() in ARCHIVES or rar.is_volume(name)


def disposable(relative):
    path = PurePosixPath(str(relative).replace("\\", "/"))
    name = path.name.casefold()
    return (
        path.suffix.lower() in DISPOSABLE
        or name in SYSTEM_FILES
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
            run("UPDATE collections SET media_revision=media_revision+1,next_run=0 WHERE id=?", (cid,))
    library.changed.set()


class _Unpublished(MediaError):
    """An archive that holds something the library did not take. It is kept by itself."""

    def __init__(self, message):
        super().__init__("CLEANUP_PROTECTED", message)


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
        for field in ("records", "outputs", "covered", "kept"):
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
    subtitles, unpublished = [], ""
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
            unpublished = "压缩包含有未整理的影音或嵌套压缩包：" + path.name
        elif suffix in FONT_SUFFIXES:
            if not same_stamp(fonts["covered"].get(str(path)), signature):
                _flag("压缩包中的字体尚未全部收集：" + asset["relative"])
        elif (
            suffix not in SIDECARS
            and suffix not in AUDIO_SUFFIXES
            and not disposable(asset["relative"] + "/" + name)
        ):
            unpublished = f"压缩包 {path.name} 中有无法识别用途的文件：{name}"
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
    if unpublished:
        raise _Unpublished(unpublished)
    return signature


def _proof(folder, collection, plan, assets, tid, fonts=None, config=None):
    """Bind source identities to verified destinations while the download still exists."""
    members = {a["path"] for a in assets if a.get("transfer_id") == tid}
    if not members:
        return None
    ensure_root(folder, collection["library_root"])
    outputs, covered, destinations, kept = {}, {}, {}, {}
    fonts = fonts or {"covered": {}, "outputs": {}}
    for name, signature in fonts["covered"].items():
        if name in members:
            covered[name] = signature
            if collected := fonts.get("loose", {}).get(name):
                destinations[name] = [collected]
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
            try:
                covered[asset["path"]] = _archive_covered(
                    folder, collection, tid, asset, plan, fonts, later
                )
                covered.update(later)
            except _Unpublished:
                covered.pop(asset["path"], None)  # Its fonts may have been collected.
                kept.update({asset["path"]: _snapshot(Path(asset["path"])), **later})
    return {
        **({"kept": kept} if kept else {}),
        "outputs": outputs,
        "covered": covered,
        "destinations": destinations,
        "change_times": {
            src: _change_times(src, targets) for src, targets in destinations.items()
        },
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


def _check_outputs(proofs, db=None):
    for proof in proofs:
        for name, identity in proof["outputs"].items():
            if not same_stamp(_snapshot(Path(name)), identity):
                _flag("已入库成品发生变化，下载源文件已保留", "CLEANUP_CHANGED")
        if db is not None:
            for source, targets in proof["destinations"].items():
                _check_copies(db, proof, source, targets)


def _change_times(source, targets):
    return {p: Path(p).stat().st_ctime_ns for p in (source, *targets)}


def verified_products(db, source, targets, previous):
    """Detect equal-size edits with a restored mtime, including between checks.
    Only an uncommon ctime change or an old receipt calls for a full read."""
    try:
        current = _change_times(source, targets)
        for dest in targets:
            changed = any(current[p] != previous.get(p) for p in (source, dest))
            if not matches_product(db, source, dest, full=changed or os.name == "nt"):
                return None
        if current == _change_times(source, targets):
            return current
    except OSError:
        pass
    return None


def _check_copies(db, proof, source, targets):
    # An older version retired by a different release is not a byte copy.
    # After an interrupted deletion some source paths no longer exist.
    if not proof.get("superseded") and Path(source).exists():
        previous = proof.get("change_times", {}).get(source, {})
        if not verified_products(db, source, targets, previous):
            _flag("入库成品与下载源内容不一致，已保留源文件", "CLEANUP_CHANGED")


def _check_member_outputs(folder, proofs, source):
    # 其他程序仍可在清理期间移动成品。逐项核验直接对应的成品，压缩包和旧回执
    # 可能没有完整的逐项映射，此时按整份回执复核，避免删掉最后一份源文件。
    for proof in proofs:
        targets = proof["destinations"].get(source)
        if targets:
            for name in targets:
                if not same_stamp(_snapshot(Path(name)), proof["outputs"][name]):
                    _flag("对应的入库成品已变化，已保留下载源文件", "CLEANUP_CHANGED")
            with database(folder) as db:
                _check_copies(db, proof, source, targets)
        elif Path(source).suffix.lower() in SIDECARS | FONT_SUFFIXES or archive_part(source):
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
        if not other.is_absolute():
            _flag("无法确认另一下载任务的目录")
        # 保存目录通常就是共用的下载根目录。磁力还没有文件时，只看它会不会存进本任务的目录。
        placeholder = awaiting_metadata(remote)
        if other.is_relative_to(content) or (
            not placeholder and content.is_relative_to(other)
        ):
            _flag("另一下载任务也在使用此目录", "CLEANUP_OVERLAP")
        try:
            local = map_path(str(other), config)
        except TransferError as exc:
            if exc.code != "PATH_UNMAPPED":
                raise
        else:
            if local.is_relative_to(pack) or (
                not placeholder and pack.is_relative_to(local)
            ):
                _flag("另一下载任务映射到相同目录", "CLEANUP_OVERLAP")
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


def _partial_files(config, row):
    """Only record qB temporary files already present at publication, never a plain
    filename from a deselected member. This evidence must not change on refresh."""
    skipped = review.skipped_names(row["manifest"])
    if not skipped:
        return {}
    info = load(row["info"] or "{}")
    if not isinstance(info, dict) or not info.get("content_path") or not info.get("save_path"):
        return {}
    content, save = pure_path(info["content_path"]), pure_path(info["save_path"])
    _, pack = _check_scope(config, content, row["remote_hash"], [])
    found = {}
    for name in skipped:
        _, path = _member_path(config, content, pack, save, name, False)
        part = path.with_name(path.name + ".!qB")
        if part.is_file():
            found[str(part)] = _snapshot(part)
    return found


def _verified_members(config, content, base, pack, remote_hash, save, selected, files, proofs):
    for proof in proofs:
        library_root = Path(proof["library"]).resolve()
        if pack.is_relative_to(library_root) or library_root.is_relative_to(pack):
            _flag("下载包与媒体库重叠，已保留所有文件")
    covered = {p: sig for proof in proofs for p, sig in proof["covered"].items()}
    unpublished = {p: sig for proof in proofs for p, sig in proof.get("kept", {}).items()}
    if not files or not covered:
        _flag("清单中缺少与入库成品对应的下载文件")
    selected_names = {a["relative"]: a["path"] for a in selected}
    records, leftovers, kept, folder = {}, [], {}, None
    for item in files:
        name, path = _member_path(config, content, pack, save, item["name"], len(files) == 1)
        if path == pack:
            folder = own_folder(base, path, name)
        if item.get("skipped") and item.get("progress", 0) < 1:
            part = path.with_name(path.name + ".!qB")
            if part.exists() or part.is_symlink():
                sig = _snapshot(part)
                if not item.get("progress") or sig[2] > item["size"] or not all(
                    same_stamp(proof.get("partials", {}).get(str(part)), sig) for proof in proofs
                ):
                    _flag("无法确认未选中的下载残片，已保留源文件")
                records[str(part)] = sig
                leftovers.append(str(part))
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
            or str(path) in kept
        ):
            _flag("下载器清单与磁盘文件不一致")
        if same_stamp(unpublished.get(str(path)), identity):
            kept[str(path)] = identity
            continue
        suffix = path.suffix.lower()
        verified = same_stamp(covered.get(str(path)), identity)
        if suffix in FONT_SUFFIXES and not verified:
            _flag("字体尚未收集到字体目录：" + name)
        if not (
            verified
            or suffix in UNREAD_MEDIA
            or suffix in VIDEO_SUFFIXES
            or suffix in SIDECARS
            or archive_part(name)
            or suffix in AUDIO_SUFFIXES
            or disposable(name)
        ):
            kept[str(path)] = identity
            continue
        if (
            suffix in UNREAD_MEDIA
            or suffix in VIDEO_SUFFIXES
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
        # 残片不在入库时核验的文件里，单独记下来，对照清单时排除。
        **({"leftovers": leftovers} if leftovers else {}),
        # 没有入库、又说不准能不能丢的文件留在原处，不连累其余文件。
        **({"kept": kept} if kept else {}),
        **({"folder": folder} if folder else {}),
    }


def _compared(journal):
    """What must not change between two attempts. Journals of earlier versions have no
    `folder`, which follows from the other fields anyway."""
    return {k: v for k, v in journal.items() if k not in {"proofs", "folder"}}


def _owners(folder, tid):
    with transfer_db(folder, "live") as db:
        return sorted(
            r[0]
            for r in db.execute(
                "SELECT collection FROM links WHERE transfer_id=?", (tid,)
            )
        )


def _member_version(records):
    return token({name: stable_stamp(sig) for name, sig in records.items()})


def _check_sources(cfg, torrents, journal, proofs):
    """Also called after remote removal and on restart, before the first local unlink."""
    base, pack = _check_scope(cfg, pure_path(journal["content"]), journal["remote_hash"], torrents)
    if str(base) != journal["base"] or str(pack) != journal["pack"]:
        _flag("下载目录映射发生变化")
    leftovers = journal.get("leftovers") or ()
    members = _member_version({
        **{p: s for p, s in journal["records"].items() if p not in leftovers},
        **journal.get("kept", {}),
    })
    for proof in proofs:
        for path in leftovers:
            if not same_stamp(proof.get("partials", {}).get(path), journal["records"][path]):
                _flag("下载残片缺少入库时的记录，已保留源文件", "CLEANUP_CHANGED")
        root = Path(proof["library"]).resolve()
        if root.is_relative_to(pack) or pack.is_relative_to(root):
            _flag("下载包与媒体库重叠，已保留所有文件")
        if proof.get("members") and proof["members"] != members:
            _flag("下载文件与入库清单不一致，已保留下载源文件", "CLEANUP_CHANGED")
    for name, sig in journal["records"].items():
        path = Path(name)
        if not path.is_relative_to(pack) or path.is_symlink() or path.resolve() != path:
            _flag("下载源路径发生变化", "CLEANUP_CHANGED")
        if path.exists() and not same_stamp(_snapshot(path), sig):
            _flag("下载文件在入库后被替换，已保留更改后的文件", "CLEANUP_CHANGED")
    return base, pack


def _remove(library, cfg, row, torrents, proofs, journal, version):
    """Only under the media writer lock. No downloader calls in this section."""
    tid = row["id"]
    base, pack = _check_sources(cfg, torrents, journal, proofs)
    _check_mounts(library, proofs)
    owners = _owners(library.folder, tid)
    checked = None
    for name, sig in journal["records"].items():
        _check_member_outputs(library.folder, proofs, name)
        # Decisions take guard, not work. Recheck after the slow filesystem checks,
        # and again on edits between unlinks. A retiring notification may itself
        # advance the revision without changing any of the bound inputs.
        with library.guard:
            revisions = tuple(library.store.one(
                "SELECT media_revision FROM collections WHERE id=?", (cid,)
            ) for cid in owners)
            if checked != revisions:
                if _current(library, cfg, tid, "retiring")[2] != version:
                    _flag("入库凭据发生变化，已保留源文件", "CLEANUP_CHANGED")
                checked = revisions
            try:
                _unlink_recorded(base, Path(name), sig)
            except FileNotFoundError:
                pass
    prune(journal.get("folder") or pack)
    with transfer_db(library.folder, "live") as db:
        changed = db.execute(
            """UPDATE transfers SET status='retired',progress=1,message=?
               WHERE id=? AND status='retiring'""",
            ("已入库并清理下载源文件" + _kept_note(journal), tid),
        )
        if not changed.rowcount:
            _flag("下载任务状态已变化")
        for table in ("identities", "controlled_stops", "season_metadata_holds"):
            db.execute(f"DELETE FROM {table} WHERE transfer_id=?", (tid,))
    if row.get("cloud_kind") == "direct":
        cloud_jobs.cleanup_finished(library.folder, cfg, tid)


def _kept_note(journal):
    names = sorted(Path(p).name for p in (journal or {}).get("kept") or ())
    if not names:
        return ""
    more = f" 等 {len(names)} 个文件" if len(names) > 1 else ""
    return f"。{names[0]}{more}没有入库，留在下载目录里，不需要时可以自行删除"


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
        link_keys = effective_keys(row, {**collection, "report": report})
    except (ValueError, TypeError):
        link_keys = []
    if not link_keys:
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


def finished_assets(folder, collection, assets, plan, report):
    """已经可以清理下载源的那几个下载里的文件。还有东西等着写入的下载不算。"""
    with transfer_db(folder, "live") as db:
        rows = service.linked_rows(db, cid=collection["id"], snapshot=True)
    waiting = {f["source"] for f in plan["files"] if f["mode"] != "existing"}
    held = {a.get("transfer_id") for a in assets if a["path"] in waiting}
    ready = {
        r["id"]
        for r in rows
        if r["status"] == "ready" and r["id"] not in held
        and _transfer_ready(collection, r, report, folder)
    }
    return [a for a in assets if a.get("transfer_id") in ready]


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


def _needs_share_limits(qb, row, remote):
    if row.get("source") == "u2" or not hasattr(qb, "set_share_limits"):
        return False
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
    return not (ratio_matches and time_matches)


def _seeding_delay(row, remote, *, pushed_limits=False):
    """估算保种状态下的下次复核间隔：需要确认分享限制时 60s，稳态保种按剩余时长自适应拉长。"""
    if pushed_limits:
        return 60
    want_ratio = float(row.get("seed_ratio") or 0.0)
    want_hours = int(row.get("seed_hours") or 0)
    if want_ratio > 0:
        return 300
    if want_hours > 0:
        remaining = max(0.0, want_hours * 3600.0 - float(remote.get("seeding_time") or 0.0))
        return min(600, max(60, int(remaining / 4)))
    return 60


def _apply_share_limits(qb, row, remote):
    """Push qB share limits only after library outputs have been verified and recorded."""
    # U2 由 retire 直接核对 qB 的实际分享率或做种时间，避免触发下载器的自动删源动作。
    if not _needs_share_limits(qb, row, remote):
        return False
    want_ratio = float(row.get("seed_ratio") or 0.0)
    want_hours = int(row.get("seed_hours") or 0)
    target_ratio = want_ratio if want_ratio > 0 else -1.0
    target_minutes = want_hours * 60 if want_hours > 0 else -1
    try:
        qb.set_share_limits(
            remote["hash"],
            ratio_limit=target_ratio,
            seeding_time_limit=target_minutes,
        )
    except TransferError as exc:
        log.warning("下发保种分享限制失败（%s）：%s", row["id"], exc.code)
    return True


def failure_result(exc):
    protected = getattr(exc, "code", "") in {
        "CLEANUP_PROTECTED", "CLEANUP_CHANGED", "CLEANUP_OVERLAP", "LIBRARY_UNMOUNTED",
    }
    return _result(
        "protected" if protected else "pending",
        getattr(exc, "message", "请检查下载目录及文件的写入权限"),
    )


def _binding(config, row, collection):
    # A retiring task keeps its last ready review. Its own status event can
    # advance media_revision but must not change this input fingerprint.
    current = service.review_fingerprint(config, {**row, "status": "ready"}, collection)
    if row["review_issue"] or not row["version"] or row["fingerprint"] != current:
        # The review worker cannot replace an invalidated fingerprint while retiring.
        if row["status"] == "retiring":
            _flag("清理期间下载清单或选集已变化", "CLEANUP_CHANGED")
        _flag("等待重新核对下载文件清单", "CLEANUP_PENDING")
    return token([
        current, row["info"], row["hashes"], row["tag"], row["retention_mode"],
        row["seed_hours"], row["seed_ratio"], collection["order"], collection["policy"],
        media_choices(collection["decisions"]), collection["kind"], collection["library_root"],
    ])


def _save_proof(library, cid, tid, proof, lease):
    # The queue holds only the task id, a generation and retry information.
    # A concurrent completion cannot postpone a newer wake.
    key = "source-proof:" + tid
    if lease:
        lease.check()
    with database(library.folder) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM requests WHERE collection='source-schedule' AND id=? AND state='manual'",
            (tid,),
        ).fetchone():
            _flag(MANUAL_REVIEW)
        previous = db.execute(
            "SELECT result FROM requests WHERE collection=? AND id=?", (cid, key)
        ).fetchone()
        changed = False
        if previous:
            old = load(previous[0])
            # Retain the identities of temporarily deselected files too. Changing
            # priority, order or selection cannot establish ownership of a replacement.
            known = old.get("member_stamps", old.get("covered", {}))
            current = proof["member_stamps"]
            common = known.keys() & current.keys()
            changed = any(not same_stamp(known[p], current[p]) for p in common)
            # A matching manifest must still point at the same local files.
            # When the whole directory moves, or an older receipt lacks individual
            # stamps, the aggregate is the only available evidence of ownership.
            if not old.get("members"):
                changed |= not current.keys() <= known.keys()
            elif not common or "member_stamps" not in old or old.get("manifest") == proof["manifest"]:
                changed |= old["members"] != proof["members"]
            proof["member_stamps"] = {**known, **current}
            if old == proof:
                return
        now = library.now()
        if not changed:
            db.execute("INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?)",
                       (cid, key, "done", dumps(proof), now))
        db.execute("INSERT OR REPLACE INTO requests VALUES('source-schedule',?,?,?,?)",
                   (tid, "manual" if changed else uuid4().hex, "{}", now))
    if changed:
        _flag(MANUAL_REVIEW)


def prepare(library, config, collection, assets, plan, report, fonts=None, lease=None):
    """Publication records evidence only. No remote calls or source removal here."""
    cid = collection["id"]
    if library.store.one("SELECT 1 FROM retained_downloads WHERE collection=?", (cid,)):
        return _result("legacy", "已保留升级前完成的下载任务")
    with transfer_db(library.folder, "live") as db:
        rows = service.linked_rows(db, cid=cid, snapshot=True)
    if not rows:
        return None
    with database(library.folder) as db:
        schedules = {
            r["id"]: (r["state"], load(r["result"]))
            for r in db.execute(
                "SELECT id,state,result FROM requests WHERE collection='source-schedule'"
            )
        }
    manual = {tid for tid, (state, _) in schedules.items() if state == "manual"}
    results, counted = [], set()
    for row in rows:
        tid = row["id"]
        if tid in counted:
            continue
        counted.add(tid)
        try:
            if row["status"] == "retired":
                results.append(retired_result(library.folder, tid))
                continue
            if tid in manual:
                results.insert(0, _result("protected", MANUAL_REVIEW))
                continue
            if row["status"] != "retiring":
                if row["status"] != "ready" or not _transfer_ready(
                    collection, row, report, library.folder
                ):
                    pending = len(report.get("scope_candidates") or [])
                    message = f"还有 {pending} 个视频待核对，已保留下载源文件" if pending else "等待本单所有成品入库"
                    results.append(_result("pending", message))
                    continue
                if row["retention_mode"] == "keep_seeding":
                    results.append(_result("seeding", "已入库，按保种设置保留下载器做种"))
                    continue
                binding = _binding(config, row, collection)
                members = {
                    a["path"]: _snapshot(Path(a["path"]))
                    for a in assets if a.get("transfer_id") == tid
                }
                revision = lease.revision if lease else library.store.one(
                    "SELECT media_revision FROM collections WHERE id=?", (cid,)
                )["media_revision"]
                expected_font_root = (
                    config.get("font_root")
                    if fonts and any(name in members for name in fonts["covered"])
                    else None
                )
                member_ver = _member_version(members)
                old = _stored(library.folder, cid, "source-proof:" + tid)
                up_to_date = (
                    bool(members)
                    and tid in schedules
                    and isinstance(old, dict)
                    and old.get("binding") == binding
                    and old.get("plan") == report["plan_version"]
                    and old.get("manifest") == row["version"]
                    and old.get("revision") == revision
                    and old.get("library") == collection["library_root"]
                    and old.get("font_root") == expected_font_root
                    and old.get("members") == member_ver
                    and all(
                        same_stamp(old.get("member_stamps", {}).get(p), sig)
                        for p, sig in members.items()
                    )
                    and (
                        not expected_font_root
                        or all(
                            same_stamp(old.get("outputs", {}).get(k), v)
                            for k, v in (fonts or {}).get("outputs", {}).items()
                        )
                    )
                )
                if not up_to_date:
                    proof = _superseded_proof(library.folder, collection, assets, tid)
                    if not proof:
                        proof = _proof(library.folder, collection, plan, assets, tid, fonts, config)
                    if not proof:
                        _flag("等待本单文件清单", "CLEANUP_PENDING")
                    proof.update(binding=binding, revision=revision, plan=report["plan_version"],
                                 manifest=row["version"], members=member_ver,
                                 member_stamps=members)
                    partials = old.get("partials", {}) if old else _partial_files(config, row)
                    if partials:
                        proof["partials"] = partials
                    if expected_font_root is not None:
                        proof["font_root"] = expected_font_root
                    _save_proof(library, cid, tid, proof, lease)
            sched = schedules.get(tid)
            if sched is None:
                _, last = _receipt(library.folder, "source-schedule", tid)
            else:
                last = sched[1]
            results.append((last or {}).get("result") or _result("pending", "等待核对下载源文件"))
        except (OSError, TransferError, MediaError) as exc:
            results.append(failure_result(exc))
    if results:
        return summarize(results)


def _check_roots(library, proofs):
    for proof in proofs:
        ensure_root(library.folder, proof["library"], register=False)
        if proof.get("font_root"):
            ensure_root(library.folder, proof["font_root"], register=False)


def _check_mounts(library, proofs):
    _check_roots(library, proofs)
    try:
        with database(library.folder) as db:
            _check_outputs(proofs, db)
    except (MediaError, FileNotFoundError):
        # A share may have disappeared between checking its marker and the output.
        # Keep retrying in that case. A missing output on a mounted volume invalidates the proof.
        _check_roots(library, proofs)
        _flag("已入库成品缺失或发生变化，已保留下载源文件", "CLEANUP_CHANGED")


def _current(library, cfg, tid, status):
    """Re-read every link, including inactive orders. Never infer ownership from a report."""
    with transfer_db(library.folder, "live") as db:
        rows = service.linked_rows(db, tid=tid, snapshot=True)
        owners = {r[0] for r in db.execute("SELECT collection FROM links WHERE transfer_id=?", (tid,))}
    if not rows or owners != {r["collection"] for r in rows} or rows[0]["status"] != status:
        _flag("种子的关联片单或状态发生变化", "CLEANUP_PENDING")
    row = rows[0]
    if row["client"] != cloud_jobs.DIRECT and row["client"] != client_key(cfg):
        _flag("下载器连接已更改", "CLEANUP_CHANGED")
    if row["cloud_phase"] in cloud_jobs.LOCKED or row["sync_error"]:
        _flag("等待下载器同步和文件交接", "CLEANUP_PENDING")
    if row["retention_mode"] == "keep_seeding":
        _flag("已按保种设置保留下载任务")
    proofs = {}
    for link in rows:
        cid = link["collection"]
        saved = library.store.one(
            """SELECT * FROM collections WHERE id=? AND state='active' AND cancelled=0
               AND NOT EXISTS (SELECT 1 FROM retained_downloads WHERE collection=?)""",
            (cid, cid),
        )
        proof = _stored(library.folder, cid, "source-proof:" + tid)
        if not proof and status == "retiring":
            _flag("清理期间入库凭据已丢失", "CLEANUP_CHANGED")
        if not saved or not proof:
            _flag("等待共用种子的片单全部完成入库", "CLEANUP_PENDING")
        collection = library.from_row(saved)
        if proof["library"] != collection["library_root"] or (
            proof.get("font_root") and proof["font_root"] != cfg.get("font_root")
        ):
            _flag("成品或字体目录发生变化", "CLEANUP_CHANGED")
        if status == "ready":
            report = collection["report"]
            if (proof.get("revision") != saved["media_revision"] or saved["lease"]
                    or proof.get("plan") != report.get("plan_version")
                    or not _transfer_ready(collection, link, report, library.folder)):
                _flag("等待片单重新核验入库", "CLEANUP_PENDING")
        # Only in-progress journals from earlier versions lack the new binding.
        if status == "ready" or "binding" in proof:
            if proof.get("binding") != _binding(cfg, link, collection):
                _flag("片单或选集已变化，请重新核对", "CLEANUP_CHANGED")
        proofs[cid] = proof
    if cfg != library.config():
        _flag("下载器或目录设置发生变化", "CLEANUP_PENDING")
    return row, list(proofs.values()), token(proofs)


def _direct_manifest(library, cfg, row, proofs):
    pack, files = cloud_jobs.direct_files(cloud_jobs.job_for(library.folder, row["id"]), cfg)
    base, local = _check_scope(cfg, pack, "", [])
    if local != pack:
        _flag("115 本地下载目录与路径映射冲突")
    selected = [{"relative": f["name"], "path": str(pack / f["name"])} for f in files]
    return _verified_members(cfg, pack, base, pack, "", pack, selected, files, proofs)


def _start(library, cfg, tid, journal, version):
    """The durable journal must precede the conditional claim in the transfer DB."""
    with library.guard:
        row, _, check = _current(library, cfg, tid, "ready")
        if check != version:
            _flag("入库凭据发生变化", "CLEANUP_PENDING")
        _receipt(library.folder, "source-cleanup", tid, {**journal, "proofs": version})
        with transfer_db(library.folder, "live") as db:
            changed = db.execute(
                """UPDATE transfers SET status='retiring',message='正在清理下载源文件'
                   WHERE id=? AND status='ready' AND client=? AND remote_hash IS ?
                     AND EXISTS (SELECT 1 FROM transfer_observations WHERE transfer_id=?
                                 AND sync_error IS NULL AND version=? AND info=?)""",
                (tid, row["client"], row["remote_hash"], tid, row["version"], row["info"]),
            )
            if not changed.rowcount:
                _flag("下载任务发生变化", "CLEANUP_PENDING")


def stopped(folder):
    """Downloads whose cleanup removed the qB task and was then stopped for a manual check."""
    with database(folder) as db:
        return {r[0] for r in db.execute(
            """SELECT s.id FROM requests s JOIN requests j ON j.id=s.id AND j.collection='source-cleanup'
               WHERE s.collection='source-schedule' AND s.state='manual'"""
        )}


def stopped_journal(folder, tid):
    """The journal of a stopped cleanup, for the user to finish it."""
    return _stored(folder, "source-cleanup", tid) if tid in stopped(folder) else None


def protect_remaining(library, tid):
    """Keep the journal and the files. Persist the stop before unlocking user controls."""
    # The command lock excludes another retirement. A ready download can still
    # receive a fresh proof, so only freeze a cleanup that has already started.
    with transfer_db(library.folder, "live") as db:
        if not db.execute(
            "SELECT 1 FROM transfers WHERE id=? AND status='retiring'", (tid,)
        ).fetchone():
            return False
    _receipt(library.folder, "source-schedule", tid, {}, "manual")
    with transfer_db(library.folder, "live") as db:
        changed = db.execute(
            "UPDATE transfers SET status='blocked',message=? WHERE id=? AND status='retiring'",
            (MANUAL_REVIEW, tid),
        )
        if changed.rowcount:
            db.execute(
                "UPDATE transfer_observations SET action=NULL,review_due=0 WHERE transfer_id=?", (tid,)
            )
            db.execute(
                """INSERT INTO transfer_events(collection,transfer_id,kind,media)
                   SELECT collection,transfer_id,'input',1 FROM links WHERE transfer_id=?""", (tid,)
            )
    library.downloads.wake()
    return True


def retire(library, tid, status, *, next_delay=None):
    """One attempt under the task command lock, including a fresh remote inspection."""
    cfg = library.config()
    row, proofs, version = _current(library, cfg, tid, status)
    recovering = status == "retiring"
    journal = _stored(library.folder, "source-cleanup", tid) if recovering else None
    if recovering and (not isinstance(journal, dict) or not journal.get("records")
                       or journal.get("proofs", version) != version):
        _flag("清理日志缺失或入库凭据已变化", "CLEANUP_CHANGED")
    direct = row["client"] == cloud_jobs.DIRECT
    qb, torrents = None, []
    if not direct:
        with library.downloads.login.watch(cfg):
            qb = QBittorrent(cfg)
            torrents = qb.torrents()
    current = lookup(torrents, load(row["hashes"]), row["tag"])
    try:
        if not direct and current:
            if not controls.owned_remote(row, [current]) or current["hash"] != row["remote_hash"]:
                _flag("下载器中的任务所有者已变化")
            if not _seeding_satisfied(row, current):
                pushed = False
                if _needs_share_limits(qb, row, current):
                    _check_mounts(library, proofs)
                    if _current(library, cfg, tid, status)[2] != version:
                        _flag("入库凭据发生变化", "CLEANUP_PENDING")
                    pushed = _apply_share_limits(qb, row, current)
                if next_delay is not None:
                    next_delay.append(_seeding_delay(row, current, pushed_limits=pushed))
                return _result("seeding", "正在保种，达标后自动清理")
        _check_mounts(library, proofs)
        if direct:
            if not recovering:
                journal = _direct_manifest(library, cfg, row, proofs)
        elif current:
            files = qb.files(current["hash"])
            skipped = review.skipped_names(row["manifest"])
            if row["manifest"] and review._manifest(
                files, ready=True, skipped=skipped
            ) != load(row["manifest"]):
                _flag("当前种子清单与入库核验时不一致")
            for item in files:
                item["skipped"] = item["name"] in skipped and not item.get("priority", 1)
            torrents = qb.torrents()
            remote = controls.owned_remote(row, torrents)
            if not remote or remote["hash"] != current["hash"] or not _seeding_satisfied(row, remote):
                _flag("下载器中的任务或保种条件已变化")
            manifest = _manifest(cfg, row, remote, files, torrents, proofs)
            if recovering and _compared(manifest) != _compared(journal):
                _flag("当前种子清单与清理日志不一致")
            journal = manifest
        elif not recovering:
            _flag("此种子由其他工具管理或已手动移除")
        _check_sources(cfg, torrents, journal, proofs)
        _check_mounts(library, proofs)
        if recovering:
            if _current(library, cfg, tid, status)[2] != version:
                _flag("入库凭据发生变化")
        else:
            _start(library, cfg, tid, journal, version)
    except MediaError as exc:
        if (recovering and current
                and exc.code in {"CLEANUP_PROTECTED", "CLEANUP_OVERLAP", "LIBRARY_UNMOUNTED"}
                and all(Path(name).exists() for name in journal["records"])):
            # Remote still exists and no unlink has started. Allow user controls again.
            with transfer_db(library.folder, "live") as db:
                db.execute(
                    """UPDATE transfers SET status='ready',message='文件已可读取'
                       WHERE id=? AND status='retiring'""", (tid,),
                )
        raise
    if current:
        # Never ask qB to delete files, even for an exclusive download.
        qb.control("delete", current["hash"])
        # 移除期间其他任务可能已接管同一目录，必须用最新的全量列表复核目录归属。
        torrents = qb.torrents()
        if lookup(torrents, load(row["hashes"]), row["tag"]):
            _flag("正在等待下载器移除任务", "CLEANUP_PENDING")
    # A long publication must not leave us relying on a stale directory listing
    # or holding a command lock while waiting. Retry with a fresh qB list.
    if not library.work.acquire(blocking=False):
        _flag("等待媒体文件操作完成", "CLEANUP_BUSY")
    try:
        _remove(library, cfg, row, torrents, proofs, journal, version)
    finally:
        library.work.release()
    return _result("completed", _kept_note(journal), journal["records"])


def retired_result(folder, tid):
    """The cleanup result of a download whose sources are already gone."""
    journal = _stored(folder, "source-cleanup", tid)
    journal = journal if isinstance(journal, dict) else {}
    return _result("completed", _kept_note(journal), journal.get("records"))


def summarize(results):
    summary = next(
        (r.copy() for r in results if r["status"] != "completed"), _result("completed")
    )
    counted = (
        [r for r in results if r["status"] == "completed"]
        if summary["status"] == "completed"
        else [r for r in results if r["status"] != "completed"]
    )
    if summary["status"] == "completed":
        notes = dict.fromkeys(r["message"] for r in results if r["message"])
        summary["message"] = "已停止做种并清理下载源文件" + "".join(notes)
    summary["files"] = sum(r["files"] for r in counted)
    summary["bytes"] = sum(r["bytes"] for r in counted)
    done = [r for r in results if r["status"] == "completed"]
    if done and len(done) < len(results):
        # 分批入库时，先清理完的那几个下载单独列出来，不和还在等的混成一个 0。
        summary["cleaned"] = {
            "transfers": len(done),
            "files": sum(r["files"] for r in done),
            "bytes": sum(r["bytes"] for r in done),
        }
        summary["waiting"] = len(results) - len(done)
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

    fonts = set()
    for transfer in report["transfers"]:
        if transfer["status"] not in {"retired", "retiring"} and not (
            transfer["status"] == "blocked" and transfer.get("message") == MANUAL_REVIEW
        ):
            continue
        _, proof = _receipt(folder, cid, "source-proof:" + transfer["id"])
        if not proof:
            continue
        if proof.get("font_root"):
            fonts.update(
                name for name in proof["outputs"]
                if Path(name).is_relative_to(proof["font_root"]) and Path(name).is_file()
            )
        transfer["verified_keys"] = proof["keys"]
        for key in proof["keys"]:
            row = next((row for row in report["rows"] if row["key"] == key), None)
            if row and transfer["id"] not in row["covering_transfers"]:
                row["covering_transfers"].append(transfer["id"])
            # Once the source is gone the planner sees a library file only. Recover
            # the actual publisher only for the same, still-installed output.
            if row and row.get("published") and not row.get("transfer_id") and not proof.get("superseded"):
                target = row.get("destination")
                if target and any(target in values for values in proof["destinations"].values()):
                    try:
                        if same_stamp(stamp(target), proof["outputs"].get(target)):
                            row["transfer_id"] = transfer["id"]
                    except OSError:
                        pass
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
    if fonts:
        report["fonts"] = {"files": len(fonts), "problems": []}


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
