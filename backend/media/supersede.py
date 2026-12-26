"""Phase 1 restricted same-suffix v2 atomic supersede engine with WAL crash recovery."""

import errno
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import NamedTuple

from ..release_groups import preferred_name
from .core import MediaError, confined, same_stamp, stamp, token
from .ledger import record_installed_version
from .library_roots import ensure_root
from .publish import (
    _copy_lock,
    _digest,
    _follow_rename,
    _identity,
    _link,
    _path_key,
    _validate_destination,
    copy_to_staging,
    library_root,
    owns_file,
    same_content,
    source_roots,
    staging_directory,
)
from .staging import claim, consumed
from .subtitles import database

_POSIX_BUSY_ERRNOS = frozenset(
    {errno.EBUSY, getattr(errno, "ETXTBSY", errno.EBUSY)}
)
_WINDOWS_BUSY_WINERRORS = frozenset({32, 33})
_SIDECAR_SUFFIXES = frozenset({".ass", ".ssa", ".srt", ".sub", ".idx", ".sup", ".vtt"})


def _is_transient_busy(exc: OSError) -> bool:
    if os.name == "nt":
        return getattr(exc, "winerror", None) in _WINDOWS_BUSY_WINERRORS
    return exc.errno in _POSIX_BUSY_ERRNOS


def has_published_sidecars(db, dst: Path, from_version: str | None = None) -> bool:
    """Return True if the installed episode has any external subtitle sidecars on disk."""
    if from_version:
        row = db.execute(
            "SELECT sidecars FROM episode_versions WHERE id=?", (from_version,)
        ).fetchone()
        if row and row["sidecars"]:
            try:
                recorded = json.loads(row["sidecars"])
            except (ValueError, TypeError):
                recorded = []
            for p in recorded:
                if p and Path(p).is_file():
                    return True
    parent = dst.parent
    if parent.is_dir():
        stem_prefix = dst.stem.casefold() + "."
        try:
            for entry in parent.iterdir():
                if (
                    entry.is_file()
                    and entry.suffix.lower() in _SIDECAR_SUFFIXES
                    and entry.name.casefold().startswith(stem_prefix)
                ):
                    return True
        except OSError:
            pass
    return False


def _now(clock=None) -> float:
    return float(clock.now() if clock is not None else time.time())


def _ensure_plexignore(staging: Path) -> None:
    ignore = staging / ".plexignore"
    if not ignore.exists() and not ignore.is_symlink():
        try:
            ignore.write_text("*\n", encoding="utf-8")
        except OSError:
            pass


def _atomic_replace_retry(staged: Path, dst: Path, *, attempts: int = 6, delay: float = 0.08) -> None:
    last_exc = None
    for i in range(max(1, attempts)):
        try:
            os.replace(staged, dst)
            return
        except OSError as exc:
            last_exc = exc
            if _is_transient_busy(exc):
                if i + 1 < attempts:
                    time.sleep(delay)
                    continue
                raise MediaError(
                    "FILE_BUSY", "目标视频文件正在被占用，稍后将自动重试"
                ) from exc
            raise
    if last_exc is not None:
        raise last_exc


def _commit_swap_tx(db, *, swap_id: str, cid: str, key: str, plan: dict, dst: Path, now: float) -> None:
    actual_identity = token(stamp(dst))
    db.execute(
        "INSERT OR REPLACE INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
        (_path_key(dst), plan["source"], actual_identity),
    )
    db.execute(
        "INSERT OR REPLACE INTO published(collection, target, source, dest) VALUES(?,?,?,?)",
        (cid, key, plan["source"], str(dst)),
    )
    if plan.get("from_version"):
        db.execute(
            "UPDATE episode_versions SET state='superseded', updated=? WHERE id=? AND state='installed'",
            (now, plan["from_version"]),
        )
    record_installed_version(
        db,
        cid,
        key,
        source=plan["source"],
        dest=str(dst),
        tier=plan.get("new_tier") or "web",
        revision=int(plan.get("new_revision") or 2),
        release_group=plan.get("new_group") or "",
        transfer_id=plan.get("transfer_id") or "",
        source_stamp=plan.get("source_stamp") or "",
        sidecars=plan.get("sidecars") or (),
        subtitle_snapshot=plan.get("subtitle_snapshot") or {},
        version_id=plan["to_version"],
        now=now,
    )
    db.execute(
        "UPDATE swaps SET phase='committed', updated=? WHERE id=?",
        (now, swap_id),
    )


class _SwapVersions(NamedTuple):
    old_tier: str
    new_tier: str
    old_revision: int
    new_revision: int
    old_group: str
    new_group: str


class _StagedFile(NamedTuple):
    stamp: list
    identity: str
    sha256: str


def _supported_versions(swap_op: dict) -> _SwapVersions:
    """Only a same-group, same-WEB-tier, higher-revision replacement is supported for now."""
    old_tier = str(swap_op.get("old_tier") or "").lower()
    new_tier = str(swap_op.get("new_tier") or "").lower()
    if old_tier != "web" or new_tier != "web":
        raise MediaError("SUPERSEDE_UNSUPPORTED", "当前阶段仅支持 WEB 追更同档位 v2 修订替换")

    old_rev = int(swap_op.get("old_revision") or 1)
    new_rev = int(swap_op.get("new_revision") or 1)
    if new_rev <= old_rev:
        raise MediaError("SUPERSEDE_REVISION_INVALID", "新版本修订号必须高于已入库版本")

    old_group = str(swap_op.get("old_group") or "").strip()
    new_group = str(swap_op.get("new_group") or "").strip()
    if not old_group or not new_group or preferred_name(old_group) != preferred_name(new_group):
        raise MediaError("SUPERSEDE_GROUP_MISMATCH", "同组 v2 洗集要求字幕组完全一致")
    return _SwapVersions(old_tier, new_tier, old_rev, new_rev, old_group, new_group)


def _swap_paths(data_dir, config: dict, collection: dict, swap_op: dict) -> tuple[Path, Path, Path]:
    """The library root, the confined new source and the validated destination."""
    root = library_root(config, collection)
    roots = source_roots(data_dir, config)
    ensure_root(data_dir, root, demo=config.get("mode") == "demo")

    src = confined(swap_op["source"], roots)
    dst = Path(swap_op["destination"])
    _validate_destination(dst, root)
    if src.suffix.lower() != dst.suffix.lower():
        raise MediaError("SUPERSEDE_SUFFIX_MISMATCH", "受限版 v2 洗集仅支持同扩展名原地替换")
    return root, src, dst


def _planned_source_stamp(src: Path, expected) -> list:
    if not src.is_file() or (expected and stamp(src) != expected):
        raise MediaError("STALE_PLAN", "新版本源文件已变化或不存在，请重新预览")
    return stamp(src)


def _ensure_replaceable(db, dst: Path, from_version) -> None:
    """The installed video must be ours and unmodified, with no published sidecars."""
    if not owns_file(db, dst):
        raise MediaError(
            "SUPERSEDE_UNOWNED", "目标视频非本应用写入或已被外部修改，拒绝覆盖"
        )
    if has_published_sidecars(db, dst, from_version):
        raise MediaError(
            "SUPERSEDE_SIDECAR_UNSUPPORTED",
            "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
        )


def write_new_file(
    src: Path, staged_file: Path, dst: Path, root: Path, config: dict, *, copy=False
) -> str:
    """Link or copy the new version into the staging folder with O(1) verification."""
    mode = config.get("publish_mode", "auto")
    linked = not copy and mode != "copy" and _link(src, staged_file, mode)
    if not linked:
        copy_to_staging(src, staged_file)
    if not same_content(src, staged_file, staged=True):
        raise MediaError("COPY_VERIFY", "洗集暂存文件校验失败")
    # 硬链接与 O(1) 校验后的副本不再触发全文件 SHA-256 回读；恢复阶段优先核对 inode/size/mtime。
    return ""


def _swap_plan(
    swap_op: dict,
    versions: _SwapVersions,
    *,
    key: str,
    from_version,
    to_version: str,
    src: Path,
    expected_stamp,
    dst: Path,
    staged_file: Path,
    swap_dir: Path | None,
    staged: _StagedFile,
) -> dict:
    """The WAL plan that recover_pending_swaps rolls forward or back from."""
    return {
        "key": key,
        "from_version": from_version,
        "to_version": to_version,
        "old_tier": versions.old_tier,
        "new_tier": versions.new_tier,
        "old_revision": versions.old_revision,
        "new_revision": versions.new_revision,
        "old_group": versions.old_group,
        "new_group": versions.new_group,
        "source": str(src),
        "source_stamp": token(expected_stamp),
        "dest": str(dst),
        "staged_path": str(staged_file),
        "swap_dir": str(swap_dir or ""),
        "expected_new_stamp": staged.stamp,
        "expected_new_identity": staged.identity,
        "expected_new_sha256": staged.sha256,
        "transfer_id": str(swap_op.get("transfer_id") or ""),
        "sidecars": list(swap_op.get("sidecars") or ()),
        "subtitle_snapshot": swap_op.get("subtitle_snapshot") or {},
    }


def _record_staged_swap(
    data_dir,
    *,
    swap_id: str,
    cid: str,
    key: str,
    from_version,
    to_version: str,
    plan: dict,
    dst: Path,
    now: float,
) -> dict:
    """Step 2: Persist WAL record (phase='staged') after re-verifying ownership.

    Returns the plan as stored, which adds the identity of the old file."""
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _ensure_replaceable(db, dst, from_version)
        plan = {**plan, "old_identity": token(stamp(dst))}
        db.execute(
            """INSERT INTO swaps(
                   id, collection, target, from_version, to_version, phase,
                   plan, quarantine_dir, purge_after, created, updated
               ) VALUES(?,?,?,?,?,'staged',?,'',0,?,?)""",
            (
                swap_id,
                cid,
                key,
                from_version,
                to_version,
                json.dumps(plan, ensure_ascii=False, separators=(",", ":")),
                now,
                now,
            ),
        )
    return plan


def _replace_under_lock(
    data_dir,
    *,
    staging_root: Path,
    src: Path,
    expected_stamp,
    root: Path,
    dst: Path,
    staged_file: Path,
    plan: dict,
    prepared=None,
) -> None:
    """Step 3: Atomic os.replace under library copy lock with second ownership check."""
    with _copy_lock(staging_root):
        if stamp(src) != expected_stamp:
            raise MediaError("STALE_PLAN", "新版本源文件已变化，请重新预览")
        _validate_destination(dst, root)
        with database(data_dir) as db:
            if not owns_file(db, dst) or token(stamp(dst)) != plan["old_identity"]:
                raise MediaError(
                    "SUPERSEDE_UNOWNED",
                    "目标视频在替换前已被外部修改，拒绝覆盖",
                )
            if prepared is not None:
                claim(db, prepared)
        before = _identity(staged_file)
        _atomic_replace_retry(staged_file, dst)
        _follow_rename(before, dst)


def _abort_staged_swap(data_dir, swap_id: str, swap_dir: Path | None, clock) -> None:
    """Mark the WAL row aborted and purge staging so no hardlink leaks. A file from the
    staging thread stays: its job keeps it for the next attempt."""
    abort_now = _now(clock)
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE swaps SET phase='aborted', updated=? WHERE id=? AND phase='staged'",
            (abort_now, swap_id),
        )
    if swap_dir is not None:
        shutil.rmtree(swap_dir, ignore_errors=True)


def _commit_swap(
    data_dir, *, swap_id: str, cid: str, key: str, plan: dict, dst: Path, clock, prepared=None
) -> None:
    """Step 4: Single BEGIN IMMEDIATE transaction committing all 4 ledger tables."""
    commit_now = _now(clock)
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _commit_swap_tx(
            db,
            swap_id=swap_id,
            cid=cid,
            key=key,
            plan=plan,
            dst=dst,
            now=commit_now,
        )
        if prepared is not None:
            consumed(db, prepared)


def _check_swap(data_dir, config: dict, collection: dict, swap_op: dict) -> tuple:
    """Refuse an unsupported or outdated swap, or a target that is not ours, before
    touching disk or staging."""
    versions = _supported_versions(swap_op)
    root, src, dst = _swap_paths(data_dir, config, collection, swap_op)
    expected_stamp = _planned_source_stamp(src, swap_op.get("stamp"))
    from_version = swap_op.get("from_version") or swap_op.get("old_version_id")
    with database(data_dir) as db:
        _ensure_replaceable(db, dst, from_version)
    return versions, root, src, dst, expected_stamp, from_version


def prepare_v2_swap(data_dir, config: dict, collection: dict, swap_op: dict, stager):
    """The new version from the staging thread, or None while it is being written."""
    _, root, _, _, expected_stamp, _ = _check_swap(data_dir, config, collection, swap_op)
    return stager.file(swap_op["key"], {**swap_op, "stamp": expected_stamp}, root, "swap")


def execute_v2_swap(
    data_dir,
    config: dict,
    collection: dict,
    swap_op: dict,
    *,
    clock=None,
    on_phase=None,
    prepared=None,
) -> dict:
    """Execute a restricted same-group, same-WEB-tier, same-suffix v2 atomic replacement.
    `prepared` comes from `prepare_v2_swap`; without it the new version is written here."""
    cid = str(collection["id"])
    key = str(swap_op["key"])
    versions, root, src, dst, expected_stamp, from_version = _check_swap(
        data_dir, config, collection, swap_op
    )

    swap_id = uuid.uuid4().hex
    now = _now(clock)
    swap_dir = None
    if prepared is not None:
        staging_root, staged_file = prepared.path.parent, prepared.path
    else:
        staging_root = staging_directory(dst, root, config, 0)
        _ensure_plexignore(staging_root)
        swap_dir = staging_root / f"swap-{swap_id}"
        staged_file = swap_dir / dst.name
        if swap_dir.is_symlink():
            raise MediaError("PATH_ESCAPE", "暂存目录包含符号链接")
        swap_dir.mkdir(parents=True, exist_ok=True)

    staged_ready = False
    try:
        # Step 1: a verified copy of the new version on the volume of the library.
        if prepared is not None:
            sha256 = prepared.detail["sha256"]
        else:
            sha256 = write_new_file(
                src, staged_file, dst, root, config, copy=swap_op.get("mode") == "copy"
            )
        staged_stamp = stamp(staged_file)
        staged = _StagedFile(staged_stamp, token(staged_stamp), sha256)
        to_version = str(swap_op.get("to_version") or ("ver:" + uuid.uuid4().hex))
        plan_payload = _swap_plan(
            swap_op,
            versions,
            key=key,
            from_version=from_version,
            to_version=to_version,
            src=src,
            expected_stamp=expected_stamp,
            dst=dst,
            staged_file=staged_file,
            swap_dir=swap_dir,
            staged=staged,
        )
        plan_payload = _record_staged_swap(
            data_dir,
            swap_id=swap_id,
            cid=cid,
            key=key,
            from_version=from_version,
            to_version=to_version,
            plan=plan_payload,
            dst=dst,
            now=now,
        )
        staged_ready = True
        if on_phase is not None:
            on_phase("staged", swap_id, plan_payload)

        # If replace fails cleanly (e.g. FILE_BUSY/STALE_PLAN/SUPERSEDE_UNOWNED) BEFORE moving
        # the file, immediately abort the WAL row and purge staging so no hardlink leaks.
        try:
            _replace_under_lock(
                data_dir,
                staging_root=staging_root,
                src=src,
                expected_stamp=expected_stamp,
                root=root,
                dst=dst,
                staged_file=staged_file,
                plan=plan_payload,
                prepared=prepared,
            )
        except (MediaError, OSError):
            _abort_staged_swap(data_dir, swap_id, swap_dir, clock)
            raise

        if on_phase is not None:
            on_phase("replaced", swap_id, plan_payload)

        _commit_swap(
            data_dir, swap_id=swap_id, cid=cid, key=key, plan=plan_payload, dst=dst,
            clock=clock, prepared=prepared,
        )

        # Step 5: Immediate 0h cleanup for same-group same-tier v2 swaps.
        if swap_dir is not None:
            shutil.rmtree(swap_dir, ignore_errors=True)
        else:  # A rename onto another link of the same file leaves both names.
            staged_file.unlink(missing_ok=True)
        return {
            "swap_id": swap_id,
            "key": key,
            "from_version": swap_op.get("from_version"),
            "to_version": to_version,
            "revision": versions.new_revision,
            "destination": str(dst),
        }
    except Exception:
        if not staged_ready and swap_dir is not None:
            shutil.rmtree(swap_dir, ignore_errors=True)
        raise


def recover_pending_swaps(data_dir, *, clock=None) -> dict:
    """Reconcile any interrupted WAL swap rows on startup (roll forward or roll back cleanly)."""
    rolled_forward = []
    rolled_back = []
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT * FROM swaps WHERE phase IN ('planned', 'staged') ORDER BY created ASC"
        ).fetchall()
    for row in rows:
        swap_id = row["id"]
        cid = row["collection"]
        key = row["target"]
        try:
            plan = json.loads(row["plan"] or "{}")
        except (ValueError, TypeError):
            plan = {}
        dst_raw = plan.get("dest")
        swap_dir_raw = plan.get("swap_dir")
        dst = Path(dst_raw) if dst_raw else None
        matches_new = False
        if dst is not None and dst.is_file() and not dst.is_symlink():
            try:
                cur_stamp = stamp(dst)
                cur_ident = token(cur_stamp)
                old_ident = plan.get("old_identity")
                exp_stamp = plan.get("expected_new_stamp")
                exp_ident = plan.get("expected_new_identity")
                exp_sha = plan.get("expected_new_sha256")
                if exp_stamp and same_stamp(cur_stamp, exp_stamp):
                    matches_new = True
                elif exp_ident and cur_ident == exp_ident:
                    matches_new = True
                elif old_ident and cur_ident == old_ident:
                    # Still the exact untouched old v1 file -> roll back in O(1) without hashing.
                    matches_new = False
                elif exp_stamp and len(exp_stamp) >= 3 and cur_stamp[2] != exp_stamp[2]:
                    # Size mismatch cannot match the new file -> skip full SHA256.
                    matches_new = False
                elif exp_sha and _digest(dst) == exp_sha:
                    matches_new = True
            except OSError:
                matches_new = False

        now = _now(clock)
        if matches_new and dst is not None:
            with database(data_dir) as db:
                db.execute("BEGIN IMMEDIATE")
                _commit_swap_tx(
                    db,
                    swap_id=swap_id,
                    cid=cid,
                    key=key,
                    plan=plan,
                    dst=dst,
                    now=now,
                )
            rolled_forward.append(swap_id)
        else:
            with database(data_dir) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE swaps SET phase='aborted', updated=? WHERE id=?",
                    (now, swap_id),
                )
            rolled_back.append(swap_id)

        if swap_dir_raw:
            shutil.rmtree(Path(swap_dir_raw), ignore_errors=True)
    return {"rolled_forward": rolled_forward, "rolled_back": rolled_back}
