"""Relocate registered legacy TV library entries and recover interrupted renames."""

import errno
import json
import os
import re
import sqlite3
import unicodedata
from pathlib import Path

from ..bd_structure import seasons_in
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    same_stamp,
    stamp,
    stamp_tokens,
    token,
    work_stem,
)
from .naming import episode_stem, show_naming
from .publish import (
    _path_key,
    _validate_destination,
    library_root,
    same_content,
    source_roots,
)
from .release_assets import SIDECARS, colliding_extra_path, extra_season
from .subtitles import database


def _conflict(path, message):
    raise MediaError("LAYOUT_CONFLICT", f"媒体库命名迁移遇到冲突，{message}：{path}")


def _lexical_key(path):
    # Keep a substituted symlink from hiding entries that were recorded before it existed.
    return unicodedata.normalize("NFC", str(path)).casefold()


def _real_path(base, folded, cached):
    # Older writes keys are NFC/case-folded even on a case-sensitive NAS.
    for key in Path(folded).relative_to(_lexical_key(base)).parts:
        if base not in cached:
            names = {}
            if base.is_dir() and not base.is_symlink():
                for child in base.iterdir():
                    name = unicodedata.normalize("NFC", child.name).casefold()
                    if name in names:
                        names[name] = None
                    else:
                        names[name] = child
            cached[base] = names
        found = cached[base].get(key)
        if found is None or found.is_symlink():
            _conflict(base / key, "旧路径已丢失、重名或为符号链接")
        base = found
    return base


def _shared_season(db, data_dir, root, collection, season, old_season):
    """Ancillary writes in older databases did not store the collection ID."""
    cid = str(collection["id"])
    prefix = str(old_season) + os.sep
    if db.execute(
        "SELECT 1 FROM published WHERE collection<>? AND dest>=? AND dest<? LIMIT 1",
        (cid, prefix, prefix + "\U0010ffff"),
    ).fetchone():
        return True
    path = Path(data_dir) / "library.sqlite3"
    if path.is_file():
        core_db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            orders = core_db.execute(
                "SELECT work,targets FROM collections WHERE library_root=? AND id<>?",
                (str(collection.get("library_root") or root), cid),
            )
            work = collection["work"]
            for item, targets in orders:
                other = json.loads(item)
                if all(
                    other.get(k) == work.get(k)
                    for k in ("provider", "kind", "source_id")
                ) and any(t.get("season") == season for t in json.loads(targets)):
                    return True
        finally:
            core_db.close()
    return False


def _companion(dest, video):
    return (
        dest.suffix in SIDECARS
        and (
            dest.parent == video.parent
            or dest.parent in (video.parent / "subs", video.parent / "subtitles")
        )
        and dest.name.startswith(video.stem + ".")
    )


def _related_orders(data_dir, root, collection):
    """Read other owners' claims only when the show still has root-level extras."""
    orders = [collection]
    path = Path(data_dir) / "library.sqlite3"
    if path.is_file():
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            work = collection["work"]
            for cid, targets, report in db.execute(
                "SELECT id,targets,report FROM collections WHERE library_root=? AND id<>? "
                "AND json_extract(work,'$.kind')=? AND json_extract(work,'$.provider')=? "
                "AND CAST(json_extract(work,'$.source_id') AS TEXT)=?",
                (
                    str(collection.get("library_root") or root),
                    str(collection["id"]),
                    work["kind"],
                    work["provider"],
                    str(work["source_id"]),
                ),
            ):
                orders.append(
                    {
                        "id": cid,
                        "work": work,
                        "targets": json.loads(targets),
                        "report": json.loads(report or "{}"),
                    }
                )
        finally:
            db.close()
    return orders


def _report_seasons(order, prefix):
    report = order.get("report") or {}
    releases = {
        t["id"]: t.get("title", "") for t in report.get("transfers", ()) if t.get("id")
    }
    transfer_seasons = {}
    for row in report.get("rows", ()):
        for transfer in row.get("covering_transfers", ()):
            transfer_seasons.setdefault(transfer, set()).update(
                seasons_in(row.get("relative") or "")
            )
    seasons = {}
    for entry in report.get("extras", ()):
        path = _lexical_key(entry.get("destination") or "")
        if entry.get("published") and path.startswith(prefix):
            if "extra_season" in entry:
                season = entry["extra_season"]
            else:
                transfer = entry.get("transfer_id")
                season = extra_season(
                    order,
                    entry.get("relative", ""),
                    releases.get(transfer, ""),
                    transfer_seasons.get(transfer),
                )
            seasons.setdefault(path, set()).add(season)
    return seasons


def _show_extras(
    db,
    data_dir,
    config,
    root,
    collection,
    show,
    journals,
    extra_videos,
    other_files,
):
    """Move known show-level extras only when the collection and season are established."""
    other = show / "Other"
    prefix = _lexical_key(other) + os.sep
    rows = db.execute(
        "SELECT dest,source,identity,phase FROM writes WHERE dest>=? AND dest<? ORDER BY dest",
        (prefix, prefix + "\U0010ffff"),
    ).fetchall()
    if not rows:
        return {}
    history = {}
    if "layout_moves" in journals:
        retired = (
            {
                _lexical_key(row[0])
                for row in db.execute(
                    "SELECT old FROM season_layout_moves WHERE show_root=? AND done=1",
                    (_lexical_key(show),),
                )
            }
            if "season_layout_moves" in journals
            else set()
        )
        for prior in db.execute(
            "SELECT collection,old,new,signature FROM layout_moves WHERE show_root=? AND done=1",
            (_lexical_key(show),),
        ):
            if _lexical_key(prior["new"]) in retired:
                continue  # A later release can occupy a vacated show-level name.
            rel = Path(prior["old"]).relative_to(show).parts
            if (
                len(rel) >= 3
                and rel[1] == "Other"
                and (m := re.fullmatch(r"Season (\d+)", rel[0]))
            ):
                history[_lexical_key(prior["new"])] = (
                    prior["collection"],
                    int(m[1]),
                    json.loads(prior["signature"]),
                )

    orders = _related_orders(data_dir, root, collection)
    claims = [_report_seasons(order, prefix) for order in orders]
    selected = {t["season"] for t in collection["targets"]}
    # A detached order may remain only in the publication ledger.
    show_prefix = str(show) + os.sep
    sole = (
        len(orders) == 1
        and not db.execute(
            "SELECT 1 FROM published WHERE collection<>? AND dest>=? AND dest<? LIMIT 1",
            (str(collection["id"]), show_prefix, show_prefix + "\U0010ffff"),
        ).fetchone()
    )
    rel_roots = [Path(r) for r in source_roots(data_dir, config) if r]

    def season_for(row):
        key = row["dest"]
        if key in history:
            owner, season, _ = history[key]
            return (
                season
                if owner == str(collection["id"]) and season in selected
                else None
            )
        own = claims[0].get(key)
        if own:
            all_seasons = set.union(own, *(c.get(key, set()) for c in claims[1:]))
            return next(iter(all_seasons)) if len(all_seasons) == 1 else None
        # On retirement a worker may have discarded the cached report. Only an
        # exclusive show can assign an otherwise uncredited write to this order.
        if sole:
            src = Path(row["source"])
            relative = next(
                (src.relative_to(r) for r in rel_roots if src.is_relative_to(r)),
                src.name,
            )
            return extra_season(collection, relative)
        return None

    cached, signatures, video_seasons = {}, {}, {}
    for row in sorted(rows, key=lambda r: Path(r["dest"]).suffix in SIDECARS):
        folded = Path(row["dest"])
        season = season_for(row)
        if folded.suffix in VIDEO_SUFFIXES:
            video_seasons[folded] = season
        elif folded.suffix in SIDECARS:
            matches = [v for v in video_seasons if _companion(folded, v)]
            if matches:
                # The entire package may include other seasons: a sidecar
                # inherits its specific video's assignment, including None.
                longest = max(len(v.stem) for v in matches)
                associated = {
                    video_seasons[v] for v in matches if len(v.stem) == longest
                }
                season = next(iter(associated)) if len(associated) == 1 else None
                if row["dest"] in history and season_for(row) != season:
                    _conflict(folded, "历史字幕记录与其特典归属不一致")
        else:
            continue
        if season not in selected:
            continue
        old = _real_path(other, row["dest"], cached)
        _validate_destination(old, root)
        if row["phase"] != "done":
            _conflict(old, "旧写入尚未完成")
        if row["dest"] in history:
            signatures[old] = history[row["dest"]][2]
        new = show / f"S{season:02d}" / "Other" / old.relative_to(other)
        if folded.suffix in VIDEO_SUFFIXES:
            extra_videos[old] = (new, season, row)
        else:
            other_files.append((old, new, season, row))
    return signatures


def _renamed_stem(collection, key, naming):
    """The current episode name for a legacy "S01E01" or "S01E01-E02" key."""
    found = re.fullmatch(r"S(\d+)E(\d+)(?:-E(\d+))?", key)
    season, first = int(found[1]), int(found[2])
    last = int(found[3] or first)
    known = {(int(t["season"]), int(t["episode"])): t for t in collection["targets"]}
    episodes = [
        known.get((season, n), {"season": season, "episode": n})
        for n in range(first, last + 1)
    ]
    return episode_stem(collection["work"], episodes, naming.episode_template)


def _legacy_files(
    db, data_dir, root, collection, show, naming, extra_videos, other_files
):
    """Read only indexed paths in the saved show's selected legacy seasons."""
    targets = collection["targets"]
    # Legacy names were "Title (Year) - S01E01", whatever the current settings say.
    title = work_stem(collection["work"])
    episodes = {}
    cached = {}
    published = {
        _lexical_key(row["dest"])
        for row in db.execute(
            "SELECT dest FROM published WHERE collection=?", (str(collection["id"]),)
        )
    }
    report = {
        _lexical_key(row["destination"])
        for row in (collection.get("report") or {}).get("extras", ())
        if row.get("destination") and row.get("published")
    }
    for season in sorted({int(t["season"]) for t in targets}):
        old_season = show / f"Season {season:02d}"
        prefix = _lexical_key(old_season) + os.sep
        missing = {dest for dest in published if dest.startswith(prefix)}
        rows = db.execute(
            "SELECT dest,source,identity,phase FROM writes WHERE dest>=? AND dest<? ORDER BY dest",
            (prefix, prefix + "\U0010ffff"),
        ).fetchall()
        if not rows and not missing:
            continue
        owned_videos = [Path(key) for key in missing]
        shared = None
        reported_videos = [
            Path(key)
            for key in report
            if key.startswith(prefix) and Path(key).suffix in VIDEO_SUFFIXES
        ]
        for row in rows:
            dest = Path(row["dest"])
            in_other = dest.is_relative_to(Path(prefix) / "other")
            if in_other:
                if row["dest"] not in report and not any(
                    _companion(dest, video) for video in reported_videos
                ):
                    if shared is None:
                        shared = _shared_season(
                            db, data_dir, root, collection, season, old_season
                        )
                    if shared:
                        continue
            elif row["dest"] not in published and not any(
                _companion(dest, video) for video in owned_videos
            ):
                continue
            missing.discard(row["dest"])
            old = _real_path(old_season, row["dest"], cached)
            _validate_destination(old, root)
            if row["phase"] != "done":
                _conflict(old, "旧写入尚未完成")
            parts = old.relative_to(old_season).parts
            if parts[0] == "Other":
                new = show.joinpath(f"S{season:02d}", *parts)
                if old.suffix.lower() in SIDECARS:
                    other_files.append((old, new, season, row))
                elif old.suffix.lower() in VIDEO_SUFFIXES:
                    extra_videos[old] = (new, season, row)
                else:
                    _conflict(old, "特典目录含无法确认用途的已登记文件")
                continue
            episode = re.fullmatch(
                re.escape(title) + rf" - (S{season:02d}E\d+(?:-E\d+)?)(\..+)", old.name
            )
            if episode:
                stem = _renamed_stem(collection, episode[1], naming)
                new = show.joinpath(f"S{season:02d}", *parts[:-1], stem + episode[2])
                episodes[old] = (new, row)
            else:
                _conflict(old, "无法确认旧命名对应的新路径")
        if missing:
            _conflict(sorted(missing)[0], "旧入库记录缺少文件写入凭据")
    return episodes


def _extra_targets(extra_videos, other_files):
    # Videos in separate seasons may keep the same stem. Within a single
    # season even different video extensions would compete for the same sidecar.
    moves = {}
    reserved = {}
    chosen = {}
    for old, (new, season, row) in extra_videos.items():
        folder = new.parent
        if folder not in reserved:
            reserved[folder] = (
                {
                    _lexical_key(p.stem)
                    for p in folder.iterdir()
                    if p.suffix.lower() in VIDEO_SUFFIXES
                }
                if folder.is_dir() and not folder.is_symlink()
                else set()
            )
        stems = reserved[folder]
        if _lexical_key(new.stem) in stems:
            new = colliding_extra_path(new, season, Path(row["source"]))
            if _lexical_key(new.stem) in stems:
                _conflict(new, "特典的备用名已被占用")
        stems.add(_lexical_key(new.stem))
        moves[old] = (new, row)
        chosen[old] = new
    taken = set()
    for old, new, season, row in other_files:
        # Extra sidecars can live alongside their video or under Subs/Subtitles.
        for parent in (old.parent, old.parent.parent):
            matches = [
                v
                for v in chosen
                if v.parent == parent and old.name.startswith(v.stem + ".")
            ]
            if matches:
                video = max(matches, key=lambda v: len(v.stem))
                new = new.with_name(chosen[video].stem + old.name[len(video.stem) :])
                break
        else:
            if new.exists() or _lexical_key(new) in taken:
                variant = token(str(Path(row["source"]).with_suffix("")))[:10]
                new = new.with_name(f"{new.stem}-{variant}{new.suffix}")
        taken.add(_lexical_key(new))
        moves[old] = (new, row)
    return moves


def _proof_matches(db, cid, old, signature):
    for (raw,) in db.execute(
        "SELECT result FROM requests WHERE collection=? AND id LIKE 'source-proof:%'",
        (cid,),
    ):
        try:
            proof = json.loads(raw)
        except ValueError:
            continue
        if isinstance(proof, dict):
            expected = (proof.get("outputs") or {}).get(str(old))
            if expected and same_stamp(signature, expected):
                return True
    return False


def _verify_old(old, row, historical=None, *, db=None, cid=None):
    if not old.is_file() or old.is_symlink():
        _conflict(old, "已登记文件不存在或已被替换")
    signature = stamp(old)
    if historical is not None and not same_stamp(signature, historical):
        _conflict(old, "特典已与上次迁移记录的文件身份不同")
    if historical is None and row["identity"] not in stamp_tokens(old):
        src = Path(row["source"])
        if not (db is not None and cid and _proof_matches(db, cid, old, signature)) and (
            not src.is_file()
            or row["identity"] not in stamp_tokens(src)
            or not same_content(src, old)
        ):
            _conflict(old, "无法用记录的源文件指纹核实旧文件")
    return signature


def _checked(root, origin, target, signature, *, resume):
    for path in (origin, target):
        _validate_destination(path, root)
        if path.exists() and (
            not path.is_file() or not same_stamp(stamp(path), signature)
        ):
            _conflict(path, "目标已有其他内容或文件身份已变化")
    if not origin.exists() and not target.exists():
        _conflict(origin, "两个位置都缺少已登记文件")
    if target.exists() and not resume:
        _conflict(target, "新路径已被占用")
    if origin.exists() and target.exists() and not origin.samefile(target):
        _conflict(target, "两个位置不是同一文件")


def _new_name(origin, target):
    try:
        os.link(origin, target)
        return
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EACCES, errno.EOPNOTSUPP, errno.ENOSYS):
            raise
        if os.name == "nt":
            os.rename(origin, target)  # Windows rename fails if target exists.
            return
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if hasattr(libc, "renameat2"):
            rc = libc.renameat2(
                -100, os.fsencode(origin), -100, os.fsencode(target), 1
            )  # Linux RENAME_NOREPLACE
        elif hasattr(libc, "renamex_np"):
            rc = libc.renamex_np(
                os.fsencode(origin), os.fsencode(target), 4
            )  # Darwin RENAME_EXCL
        else:
            raise
        if rc:
            err = ctypes.get_errno()
            if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                # Fallback for filesystems without hard links or renameat2 (e.g. SMB/exFAT).
                if target.exists() or target.is_symlink():
                    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
                os.rename(origin, target)
                return
            raise OSError(err, os.strerror(err), str(target)) from exc


def _relocate_proofs(db, mapping):
    if not mapping:
        return
    rows = db.execute(
        "SELECT collection,id,result FROM requests WHERE id LIKE 'source-proof:%'"
    ).fetchall()
    for row in rows:
        try:
            proof = json.loads(row["result"])
        except ValueError:
            continue
        if not isinstance(proof, dict):
            continue
        changed = False
        outputs = proof.get("outputs")
        if isinstance(outputs, dict):
            updated_outputs = {}
            for k, v in outputs.items():
                nk = mapping.get(k, k)
                if nk != k:
                    changed = True
                updated_outputs[nk] = v
            proof["outputs"] = updated_outputs
        dests = proof.get("destinations")
        if isinstance(dests, dict):
            for src_key, dst_list in list(dests.items()):
                if isinstance(dst_list, list):
                    updated_list = [mapping.get(d, d) for d in dst_list]
                    if updated_list != dst_list:
                        changed = True
                        dests[src_key] = updated_list
        extras = proof.get("extras")
        if isinstance(extras, list):
            for item in extras:
                if isinstance(item, dict) and item.get("destination") in mapping:
                    item["destination"] = mapping[item["destination"]]
                    changed = True
        if changed:
            db.execute(
                "UPDATE requests SET result=? WHERE collection=? AND id=?",
                (json.dumps(proof, ensure_ascii=False), row["collection"], row["id"]),
            )


def _move(db, root, rows, *, reverse):
    # Creating links across the whole plan first retains every original name if
    # even one new directory is unavailable. No replace-on-rename is used.
    moves = [
        (Path(new if reverse else old), Path(old if reverse else new), sig)
        for old, new, sig in rows
    ]
    for origin, target, sig in moves:
        _checked(root, origin, target, sig, resume=True)
    for origin, target, sig in moves:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            _checked(root, origin, target, sig, resume=True)
            _new_name(origin, target)
    relocated = {}
    for origin, target, sig in moves:
        _checked(root, origin, target, sig, resume=True)
        if not target.is_file():
            _conflict(target, "新名称未创建")
        if origin.exists():
            origin.unlink()
        relocated[str(origin)] = str(target)
        db.execute(
            "UPDATE writes SET dest=? WHERE dest=?",
            (_path_key(target), _path_key(origin)),
        )
        db.execute(
            "UPDATE episode_mux SET dest=? WHERE dest=?",
            (_path_key(target), _path_key(origin)),
        )
        db.execute(
            "UPDATE writes SET source=? WHERE source=?", (str(target), str(origin))
        )
        db.execute(
            "UPDATE published SET dest=? WHERE dest=?", (str(target), str(origin))
        )
        db.execute(
            "UPDATE published SET source=? WHERE source=?", (str(target), str(origin))
        )
        db.execute(
            "UPDATE episode_versions SET dest=? WHERE dest=?",
            (str(target), str(origin)),
        )
        db.execute(
            "UPDATE episode_versions SET source=? WHERE source=?",
            (str(target), str(origin)),
        )
    _relocate_proofs(db, relocated)
    for folder in sorted(
        {
            p
            for origin, _, _ in moves
            for p in origin.parents
            if p.is_relative_to(root) and len(p.relative_to(root).parts) >= 2
        },
        key=lambda p: -len(p.parts),
    ):
        try:
            folder.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                raise


def _run(data_dir, config, collection, apply, reverse):
    result = {"files": [], "count": 0}
    if (
        collection["work"]["kind"] != "tv"
        or not collection["targets"]
        or not (Path(data_dir) / "media/operations.sqlite3").is_file()
    ):
        return result
    root = library_root(config, collection)
    cid = str(collection["id"])
    naming = show_naming(data_dir, config, collection, root)
    show = root / naming.folder
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        tables = {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('layout_moves','season_layout_moves') AND type='table'"
            )
        }
        pending = []
        # A partially completed older upgrade keeps its own recovery boundary.
        # Its completed records are evidence, never rollback actions for this release.
        resume_previous = False
        for journal in ("layout_moves", "season_layout_moves"):
            if journal not in tables or (reverse and journal == "layout_moves"):
                continue
            if not reverse:
                other = db.execute(
                    f"SELECT old FROM {journal} WHERE show_root=? AND done=0 AND collection<>? LIMIT 1",
                    (_lexical_key(show), cid),
                ).fetchone()
                if other:
                    _conflict(other["old"], "这部作品的其他片单正在迁移")
            pending = [
                (Path(r["old"]), Path(r["new"]), json.loads(r["signature"]))
                for r in db.execute(
                    f"SELECT old,new,signature FROM {journal} WHERE collection=? AND (done=0 OR ?) ORDER BY old",
                    (cid, reverse),
                )
            ]
            if pending:
                resume_previous = journal == "layout_moves"
                break
        if reverse or pending:
            rows = pending
        else:
            rows = []
            occupied = set()
            videos, sidecars = {}, []
            files = _legacy_files(
                db, data_dir, root, collection, show, naming, videos, sidecars
            )
            signatures = _show_extras(
                db,
                data_dir,
                config,
                root,
                collection,
                show,
                tables,
                videos,
                sidecars,
            )
            files.update(_extra_targets(videos, sidecars))
            for old, (new, row) in files.items():
                sig = _verify_old(old, row, signatures.get(old), db=db, cid=cid)
                _checked(root, old, new, sig, resume=False)
                key = _path_key(new)
                if (
                    key in occupied
                    or db.execute(
                        "SELECT 1 FROM writes WHERE dest=?", (key,)
                    ).fetchone()
                ):
                    _conflict(new, "多个已登记文件使用同一目标")
                occupied.add(key)
                if (
                    "season_layout_moves" in tables
                    and db.execute(
                        "SELECT 1 FROM season_layout_moves WHERE old=? OR new=?",
                        (str(old), str(new)),
                    ).fetchone()
                ):
                    _conflict(old, "路径已被其他迁移记录占用")
                rows.append((old, new, sig))
        if not rows:
            return result
        for source in filter(None, source_roots(data_dir, config)):
            base = Path(source).resolve()
            if root.is_relative_to(base) or base.is_relative_to(root):
                _conflict(base, "媒体库与下载目录重叠")
        for old, new, sig in rows:
            _checked(
                root,
                new if reverse else old,
                old if reverse else new,
                sig,
                resume=bool(pending),
            )
        result = {
            "files": [{"old": str(old), "new": str(new)} for old, new, _ in rows],
            "count": len(rows),
        }
        if resume_previous:
            result["resumed_previous"] = True
        if not apply:
            return result
        if not pending:
            db.execute(
                "CREATE TABLE IF NOT EXISTS season_layout_moves(old TEXT PRIMARY KEY, new TEXT UNIQUE NOT NULL, "
                "collection TEXT NOT NULL, show_root TEXT NOT NULL, signature TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS season_layout_collection ON season_layout_moves(collection,done)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS season_layout_show ON season_layout_moves(show_root,done)"
            )
            db.executemany(
                "INSERT INTO season_layout_moves(old,new,collection,show_root,signature) VALUES(?,?,?,?,?)",
                [
                    (str(old), str(new), cid, _lexical_key(show), json.dumps(sig))
                    for old, new, sig in rows
                ],
            )
            db.commit()  # Recoverable evidence before the first filesystem change.
            db.execute("BEGIN IMMEDIATE")
        _move(db, root, rows, reverse=reverse)
        if reverse:
            db.executemany(
                "DELETE FROM season_layout_moves WHERE old=?",
                [(str(old),) for old, _, _ in rows],
            )
        else:
            journal = "layout_moves" if resume_previous else "season_layout_moves"
            db.executemany(
                f"UPDATE {journal} SET done=1 WHERE old=?",
                [(str(old),) for old, _, _ in rows],
            )
        return result


def migrate_layout(data_dir, config, collection, *, apply=False):
    """Preview or perform the entire registered old TV layout for a collection."""
    try:
        return _run(data_dir, config, collection, apply, False)
    except OSError as exc:
        _conflict(
            exc.filename or collection["id"], f"文件操作未完成（{exc.errno}），可重试"
        )


def rollback_layout(data_dir, config, collection, *, apply=False):
    """Restore exactly the journalled names before rolling back an application version."""
    try:
        return _run(data_dir, config, collection, apply, True)
    except OSError as exc:
        _conflict(
            exc.filename or collection["id"], f"旧名称恢复未完成（{exc.errno}），可重试"
        )
