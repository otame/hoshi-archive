"""Move a finished season from one library folder to another (追番目录 → 剧集库目录).

A collection keeps the library folder it was created in. Moving it means moving the
files of its season, and every ledger row that names them, to the same place under the
new folder, so the publish, replacement and cleanup code finds them there afterwards.

Only one season is moved, and only when nothing else is writing to it. When the work
folder holds nothing but this collection's season, the whole work folder goes (extras
included); otherwise only the season folder does. Files the app did not write but that
sit in that folder (a subtitle added by hand) go along with the episodes.

Each file is first written to the journal (``library_moves``). Then it gets its new
name: a hard link or rename on the same file system (instant, and a download that is
still seeding keeps its file), or a verified copy across file systems. Only then is the
old name removed and the ledger updated. An interrupted move is finished from the
journal the next time the collection is processed.
"""

import errno
import json
import os
import shutil
from pathlib import Path

from .cleanup import SYSTEM_DIRS, SYSTEM_FILES
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    confined,
    folded_path,
    rename_new,
    same_stamp,
    stamp,
    stamp_tokens,
    token,
)
from .layout_migration import _relocate_proofs
from .library_roots import ensure_root
from .naming import configured_naming, movie_stem, show_naming
from .publish import (
    _copy_lock,
    _path_key,
    _rename_new,
    _validate_destination,
    copy_to_staging,
    library_root,
    order_allowed,
    same_content,
    staging_directory,
)
from .release_assets import SIDECARS
from .subtitles import database

JOURNAL = "library_moves"
# The folders and caches a NAS or desktop OS adds (cleanup.SYSTEM_DIRS, SYSTEM_FILES) are
# rebuilt on demand. They neither move nor keep an otherwise empty folder in the old library.
# Copies to SMB or exFAT keep the modification time only to the nearest 2 seconds.
_MTIME_SLACK_NS = 2_000_000_000
# 这些问题过一会儿自己会好：片单留着订阅，下次再搬。其余的要人处理。
BUSY_CODES = frozenset({"RELOCATE_BUSY", "LIBRARY_UNMOUNTED", "COPY_BUSY", "NO_SPACE"})


def _busy(message):
    raise MediaError("RELOCATE_BUSY", message)


def _conflict(message):
    raise MediaError("RELOCATE_CONFLICT", message)


def _journal(db):
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {JOURNAL}(old TEXT PRIMARY KEY, new TEXT UNIQUE NOT NULL, "
        "collection TEXT NOT NULL, new_root TEXT NOT NULL, signature TEXT NOT NULL, "
        "done INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute(f"CREATE INDEX IF NOT EXISTS {JOURNAL}_collection ON {JOURNAL}(collection,done)")


def _has_table(db, name):
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    )


def pending(data_dir, cid):
    """The folder an interrupted move of this collection was going to, or None."""
    with database(data_dir) as db:
        if not _has_table(db, JOURNAL):
            return None
        row = db.execute(
            f"SELECT new_root FROM {JOURNAL} WHERE collection=? LIMIT 1", (str(cid),)
        ).fetchone()
    return row["new_root"] if row else None


def clear(data_dir, cid):
    """Forget a finished move once the collection points at its new folder."""
    with database(data_dir) as db:
        if _has_table(db, JOURNAL):
            db.execute(f"DELETE FROM {JOURNAL} WHERE collection=?", (str(cid),))


def _under(path, folder):
    """Whether the recorded `path` lies in the resolved `folder`.

    Ledger paths were written from resolved library folders, so comparing the text is
    enough; resolving each of a large library's paths would be slow on a network share.
    """
    return folded_path(path).startswith(folded_path(folder) + os.sep)


def _season(collection):
    seasons = {
        int(t["season"])
        for t in collection.get("targets") or ()
        if isinstance(t, dict) and t.get("season") is not None
    }
    if collection["work"].get("kind") != "tv" or len(seasons) != 1:
        _conflict("只能移动单季剧集片单")
    return next(iter(seasons))


def _show_folder(db, cid, old_root):
    """The work folder and the episodes that must be visible in a complete scan."""
    names, expected = set(), set()
    for row in db.execute(
        "SELECT dest FROM published WHERE collection=? "
        "UNION SELECT dest FROM episode_versions WHERE collection=? AND state='installed'",
        (cid, cid),
    ):
        if not row["dest"] or not _under(row["dest"], old_root):
            continue
        try:
            parts = Path(row["dest"]).resolve().relative_to(old_root).parts
        except ValueError:
            _conflict(f"片单的文件指向媒体库之外：{row['dest']}")
        if len(parts) >= 3:
            names.add(parts[0])
            expected.add(Path(row["dest"]))
    if len(names) > 1:
        _conflict("片单的文件分散在多个作品目录里")
    return (old_root / names.pop() if names else None), expected


def _shared(db, cid, folder):
    """Whether another collection has episodes in `folder`."""
    return any(
        row["dest"] and _under(row["dest"], folder)
        for row in db.execute("SELECT dest FROM published WHERE collection<>?", (cid,))
    )


def _files(scope):
    """Every file under `scope` except folder junk; symbolic links are refused."""
    def failed(exc):
        raise exc

    found = []
    for base, dirs, names in os.walk(scope, followlinks=False, onerror=failed):
        base = Path(base)
        for name in list(dirs):
            if (base / name).is_symlink():
                _conflict(f"目录里有符号链接：{base / name}")
            if name.casefold() in SYSTEM_DIRS:
                dirs.remove(name)
        for name in names:
            path = base / name
            if path.is_symlink():
                _conflict(f"目录里有符号链接：{path}")
            if name.casefold() not in SYSTEM_FILES:
                found.append(path)
    return sorted(found)


def _verify_registered(path, row):
    """A registered file must still be the one the app wrote."""
    if row["phase"] != "done":
        _busy(f"还有文件正在写入：{path}")
    if row["identity"] in stamp_tokens(path):
        return
    source = Path(row["source"] or "")
    if source.is_file() and row["identity"] in stamp_tokens(source) and same_content(source, path):
        return
    _conflict(f"文件在入库后被改动过，无法核实：{path}")


def _check_idle(db, cid, scope):
    if db.execute(
        "SELECT 1 FROM swaps WHERE collection=? AND phase IN ('planned','staged') LIMIT 1", (cid,)
    ).fetchone():
        _busy("修订集正在替换旧集")
    if db.execute(
        "SELECT 1 FROM replace_jobs WHERE collection=? AND phase IN ('moving','staged','deleting') LIMIT 1",
        (cid,),
    ).fetchone():
        _busy("BD 正在替换旧版本")
    for journal in ("layout_moves", "season_layout_moves"):
        if _has_table(db, journal) and db.execute(
            f"SELECT 1 FROM {journal} WHERE collection=? AND done=0 LIMIT 1", (cid,)
        ).fetchone():
            _busy("命名迁移还没完成")
    prefix = _path_key(scope) + os.sep
    if db.execute(
        "SELECT 1 FROM writes WHERE dest>=? AND dest<? AND phase<>'done' LIMIT 1",
        (prefix, prefix + "\U0010ffff"),
    ).fetchone():
        _busy("还有文件正在写入")


def plan(data_dir, config, collection, new_root, *, siblings=False, demo=False):
    """What moving `collection` into `new_root` would do; raises MediaError when it cannot.

    `siblings`: another collection of the same work uses the same library folder, so
    only this collection's season folder may move, never the whole work folder.
    """
    cid = str(collection["id"])
    season = _season(collection)
    old_root = library_root(config, collection)
    new_root = Path(new_root).resolve()
    empty = {"old_root": old_root, "new_root": new_root, "show": None, "moves": []}
    if old_root == new_root:
        return empty
    if old_root.is_relative_to(new_root) or new_root.is_relative_to(old_root):
        _conflict("新旧目录互相包含")
    # On an unmounted share every file looks gone; that must not read as "nothing to move".
    ensure_root(data_dir, old_root, demo=demo, register=False)
    with database(data_dir) as db:
        show, expected = _show_folder(db, cid, old_root)
        if show is None:
            return empty
        season_folder = show / f"S{season:02d}"
        scope = season_folder if siblings or _shared(db, cid, show) else show
        if _shared(db, cid, scope):
            _conflict("这一季的目录里还有其他片单的文件")
        _check_idle(db, cid, scope)
        files = _files(scope)
        if missing := expected.difference(files):
            _busy(f"尚未读到已入库的剧集，等待重新扫描：{min(missing)}")
        registered = {}
        for path in files:
            row = db.execute(
                "SELECT dest,source,identity,phase FROM writes WHERE dest=?", (_path_key(path),)
            ).fetchone()
            if row:
                registered[path] = row
        target = {**collection, "library_root": str(new_root)}
        new_show = new_root / show_naming(data_dir, config, target, new_root).folder
        moves, taken = [], set()
        for path in files:
            confined(path, [old_root])
            if path in registered:
                _verify_registered(path, registered[path])
            new = new_show / path.relative_to(show)
            _validate_destination(new, new_root)
            new_key = _path_key(new)
            if new.exists() or new.is_symlink() or db.execute(
                "SELECT 1 FROM writes WHERE dest=?", (new_key,)
            ).fetchone():
                _conflict(f"剧集库目录里已有同名文件：{new}")
            if new_key in taken:
                _conflict(f"多个文件会移到同一个位置：{new}")
            taken.add(new_key)
            moves.append((path, new, stamp(path)))
    order_allowed(data_dir, new_root, target)
    return {
        "old_root": old_root,
        "new_root": new_root,
        "show": show,
        "scope": scope,
        "new_show": new_show,
        "moves": moves,
        "registered": len(registered),
    }


def _copy(config, root, old, new):
    """Copy across file systems: verified in staging, then renamed into place."""
    staging = staging_directory(new, root, config, old.stat().st_size)
    with _copy_lock(staging):
        tmp = staging / (token(str(new)) + ".move")
        if tmp.is_symlink():
            _conflict("暂存路径含有符号链接")
        try:
            tmp.unlink(missing_ok=True)
            copy_to_staging(old, tmp)
            if not same_content(old, tmp, staged=True):
                raise MediaError("COPY_VERIFY", "复制后校验失败")
            st = old.stat()
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            _rename_new(tmp, new)
        finally:
            tmp.unlink(missing_ok=True)


def _place(config, root, old, new):
    """Give `old` its new name; True when that took a (verified) copy."""
    new.parent.mkdir(parents=True, exist_ok=True)
    _validate_destination(new, root)
    try:
        rename_new(old, new, keep=True)
        return False
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    _copy(config, root, old, new)
    return True


def _same_shape(current, signature):
    """Same size and (within the slack of coarse file systems) the same modification time."""
    return current[2] == signature[2] and abs(current[3] - signature[3]) <= _MTIME_SLACK_NS


def _settle(config, root, old, new, signature, twin=None):
    """Finish one journalled file: (stamp of the new file, whether it was copied)."""
    copied = False
    if old.is_symlink() or new.is_symlink():
        _conflict(f"移动路径中有符号链接：{old} → {new}")
    if old.exists() and not new.exists() and not twin:
        if not same_stamp(stamp(old), signature):
            _conflict(f"文件在移动前被改动过：{old}")
        copied = _place(config, root, old, new)
    if not new.is_file() or new.is_symlink():
        _conflict(f"文件不见了：{old}")
    current = stamp(new)
    if not (same_stamp(current, twin) if twin else _same_shape(current, signature)):
        _conflict(f"新位置的文件与移动前不同：{new}")
    if old.exists():
        if old.is_symlink() or not same_stamp(stamp(old), signature):
            _conflict(f"源文件在移动时被改动过：{old}")
        if not copied and not (old.samefile(new) or same_content(old, new, staged=True)):
            _conflict(f"新位置已有不同的文件：{new}")
        if _path_key(old) == _path_key(new) and old.samefile(new):
            _conflict(f"新旧路径可能指向同一文件：{old}")
        old.unlink()
    return current, copied


def _moved_paths(values, old_key, new):
    """`values` with every path naming the old file replaced; None when none does."""
    moved = [
        str(new) if isinstance(p, str) and p and _path_key(Path(p)) == old_key else p
        for p in values
    ]
    return moved if moved != values else None


def _rewrite_ledger(db, cid, old, new, signature, current, *, relocate_proofs=True):
    """Point every record of `old` at `new`."""
    old_key, new_key = _path_key(old), _path_key(new)
    before, after = token(list(signature)), token(current)
    db.execute("UPDATE writes SET dest=?, identity=? WHERE dest=?", (new_key, after, old_key))
    db.execute("UPDATE writes SET source=? WHERE source=?", (str(new), str(old)))
    db.execute(
        "UPDATE OR REPLACE episode_mux SET output=? WHERE dest=? AND output=?",
        (after, old_key, before),
    )
    db.execute("UPDATE episode_mux SET dest=? WHERE dest=?", (new_key, old_key))
    for row in db.execute(
        "SELECT target,dest,source FROM published WHERE collection=?", (cid,)
    ).fetchall():
        moved = _moved_paths([row["dest"], row["source"]], old_key, new)
        if moved:
            db.execute(
                "UPDATE published SET dest=?, source=? WHERE collection=? AND target=?",
                (*moved, cid, row["target"]),
            )
    for row in db.execute(
        "SELECT id,dest,source,sidecars FROM episode_versions WHERE collection=?", (cid,)
    ).fetchall():
        paths = _moved_paths([row["dest"], row["source"]], old_key, new)
        try:
            sidecars = json.loads(row["sidecars"] or "[]")
        except ValueError:
            sidecars = None
        sidecars = _moved_paths(sidecars, old_key, new) if isinstance(sidecars, list) else None
        if paths:
            db.execute(
                "UPDATE episode_versions SET dest=?, source=? WHERE id=?", (*paths, row["id"])
            )
        if sidecars:
            db.execute(
                "UPDATE episode_versions SET sidecars=? WHERE id=?",
                (json.dumps(sidecars, ensure_ascii=False, separators=(",", ":")), row["id"]),
            )
    db.execute(
        "UPDATE replaced SET dest=? WHERE collection=? AND dest=?", (str(new), cid, str(old))
    )
    if relocate_proofs:
        _relocate_proofs(db, {str(old): str(new)})


def _tidy(folder, stop):
    """Remove `folder` and then its parents below `stop` once nothing but junk is left."""
    folder, stop = Path(folder), Path(stop)
    if not folder.is_dir() or folder == stop or not folder.is_relative_to(stop):
        return
    for base, dirs, names in os.walk(folder, topdown=False):
        base = Path(base)
        for name in names:
            if name.casefold() in SYSTEM_FILES:
                (base / name).unlink(missing_ok=True)
        for name in dirs:
            if name.casefold() in SYSTEM_DIRS:
                shutil.rmtree(base / name, ignore_errors=True)
        if base.name.casefold() in SYSTEM_DIRS:
            continue
        try:
            base.rmdir()
        except OSError:
            return  # Something that is not junk is still there.
    parent = folder.parent
    while parent != stop and parent.is_relative_to(stop):
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _run(data_dir, config, cid, moves, new_root):
    """Settle every journalled file not yet done; returns how many took a copy."""
    copied = 0
    moved_map = {}
    for old, new, signature in moves:
        # done 只表示单文件台账已提交。中断后需用完整日志重放最后的批量凭据更新。
        moved_map[str(old)] = str(new)
        with database(data_dir) as db:
            row = db.execute(f"SELECT done FROM {JOURNAL} WHERE old=?", (str(old),)).fetchone()
        if row and row["done"]:
            continue
        # Legacy and newly created destinations use the original stamp. An
        # identical pre-existing movie has its own inode and timestamp.
        twin = None
        if isinstance(signature, dict):
            signature, twin = signature["original"], signature["twin"]
        current, was_copied = _settle(config, new_root, old, new, signature, twin)
        copied += was_copied
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _rewrite_ledger(db, cid, old, new, signature, current, relocate_proofs=False)
            db.execute(f"UPDATE {JOURNAL} SET done=1 WHERE old=?", (str(old),))
    if moved_map:
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _relocate_proofs(db, moved_map)
    return copied


def _summary(old_root, new_root, old_show, new_show, files, copied, **extra):
    return {
        "old_root": str(old_root),
        "new_root": str(new_root),
        "old_show": str(old_show or ""),
        "new_show": str(new_show or ""),
        "files": files,
        "copied": copied,
        **extra,
    }


def relocate(data_dir, config, collection, new_root, *, siblings=False, demo=False):
    """Move the collection's files into `new_root` and return what was done.

    The caller holds the library's work lock, points the collection at `new_root`
    afterwards and then calls ``clear``. Errors with a code in BUSY_CODES pass by
    themselves; the others need someone to look.
    """
    resumed = resume(data_dir, config, collection, demo=demo)
    if resumed is not None:
        return resumed
    found = plan(data_dir, config, collection, new_root, siblings=siblings, demo=demo)
    moves = found["moves"]
    if not moves:
        return _summary(found["old_root"], found["new_root"], found["show"], "", 0, 0)
    ensure_root(data_dir, found["new_root"], demo=demo)
    order_allowed(
        data_dir,
        found["new_root"],
        {**collection, "library_root": str(found["new_root"])},
        claim=True,
    )
    cid = str(collection["id"])
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _journal(db)
        db.executemany(
            f"INSERT INTO {JOURNAL}(old,new,collection,new_root,signature) VALUES(?,?,?,?,?)",
            [
                (str(old), str(new), cid, str(found["new_root"]), json.dumps(sig))
                for old, new, sig in moves
            ],
        )
    copied = _run(data_dir, config, cid, moves, found["new_root"])
    _tidy(found["scope"], found["old_root"])
    return _summary(
        found["old_root"],
        found["new_root"],
        found["show"],
        found["new_show"],
        len(moves),
        copied,
        registered=found["registered"],
    )


def former_folder(data_dir, collection):
    """The folder a movie's old version was in, when its BD was published into a new one.

    Plex keeps one folder per movie, so the files belong back in the old folder. Only a
    folder that is still there counts; None when nothing has to move.
    """
    if collection["work"].get("kind") != "movie":
        return None
    film = _film(data_dir, collection)
    if film is None or not film.is_file():
        return None
    return _old_folder(data_dir, collection, film)


def _old_folder(data_dir, collection, film):
    cid, root = str(collection["id"]), Path(collection["library_root"]).resolve()
    home = film.parent
    with database(data_dir) as db:
        if home == root or _shared(db, cid, home):
            return None
        plans = [
            json.loads(r["plan"] or "{}")
            for r in db.execute(
                """SELECT plan FROM replace_jobs WHERE collection=? AND target='movie'
                   AND phase='done' ORDER BY created DESC""",
                (cid,),
            )
        ]
    for plan_ in plans:
        if Path(plan_.get("video") or "").parent != home:
            continue
        for group in plan_.get("groups") or ():
            old = Path(group["dest"]).parent
            if (
                group.get("outside")
                and not group.get("subtitle")
                and not old.is_relative_to(home)
                and not home.is_relative_to(old)
                and old.is_relative_to(root)
                and old.is_dir()
                and not old.is_symlink()
            ):
                return old
    return None


def follow(data_dir, config, collection, *, demo=False):
    """Catch up with a movie that was moved to another folder by hand.

    When the registered film is gone, the folder its old version was in and the folders
    Plex has the movie in are looked at. The very same file there (its identity survives
    a move within the library) is the film: the records of it, its subtitles and extras
    are pointed at the new place. No file is touched. Returns the new folder, or None.
    """
    if collection["work"].get("kind") != "movie":
        return None
    cid, root = str(collection["id"]), Path(collection["library_root"]).resolve()
    film = _film(data_dir, collection)
    if film is None or film.exists() or film.is_symlink():
        return None
    ensure_root(data_dir, root, demo=demo, register=False)
    places = [_old_folder(data_dir, collection, film)]
    places += [Path(p).parent for p in collection.get("plex_files") or ()]
    for folder in dict.fromkeys(p for p in places if p):
        if folder == root or not folder.is_relative_to(root) or not folder.is_dir():
            continue
        with database(data_dir) as db:
            found = {}
            for new in _files(folder):
                old = film.parent / new.relative_to(folder)
                row = db.execute(
                    "SELECT identity,phase FROM writes WHERE dest=?", (_path_key(old),)
                ).fetchone()
                if (
                    row
                    and row["phase"] == "done"
                    and not old.exists()
                    and row["identity"] in stamp_tokens(new)
                ):
                    found[old] = new
            if film not in found:
                continue
            db.execute("BEGIN IMMEDIATE")
            for old, new in found.items():
                _rewrite_ledger(db, cid, old, new, stamp(new), stamp(new))
        return folder
    return None


def refolder(data_dir, config, collection, folder, *, demo=False):
    """Move a movie's files, extras included, into another folder of the same library.

    Journalled like ``relocate``: an interrupted move is finished by ``resume``.
    """
    scope = _film(data_dir, collection).parent
    _move_film(
        data_dir,
        config,
        collection,
        scope,
        {old: Path(folder) / old.relative_to(scope) for old in _files(scope)},
        demo=demo,
    )
    _tidy(scope, Path(collection["library_root"]).resolve())
    return scope


def _film(data_dir, collection):
    """The published file of a movie collection, or None."""
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT dest FROM published WHERE collection=?", (str(collection["id"]),)
        ).fetchall()
    return Path(rows[0]["dest"]) if len(rows) == 1 else None


def inherited_name(data_dir, config, collection):
    """``(film, new name)`` when a movie's BD still goes by the file name of the version
    it replaced, such as "... [Web-DL].mkv"; None when nothing has to be renamed.

    A film that was only registered, or published under an earlier naming setting, keeps
    its name: only a replacement hands one down.
    """
    if collection["work"].get("kind") != "movie":
        return None
    film = _film(data_dir, collection)
    if film is None or not film.is_file():
        return None
    stem = movie_stem(collection["work"], configured_naming(config).movie_template)
    if film.stem == stem:
        return None
    with database(data_dir) as db:
        plans = [
            json.loads(r["plan"] or "{}")
            for r in db.execute(
                "SELECT plan FROM replace_jobs WHERE collection=? AND target='movie' AND phase='done'",
                (str(collection["id"]),),
            )
        ]
    handed_down = any(
        Path(plan_.get("video") or "") == film
        and not group.get("subtitle")
        and Path(group["dest"]).with_suffix("") == film.with_suffix("")
        for plan_ in plans
        for group in plan_.get("groups") or ()
    )
    return (film, stem) if handed_down else None


def rename_film(data_dir, config, collection, film, stem, *, demo=False):
    """Give a movie its own file name, along with the subtitles named after it."""
    videos = [
        folded_path(p.stem) for p in film.parent.iterdir() if p.suffix.lower() in VIDEO_SUFFIXES
    ]
    own = folded_path(film.stem)
    names = {film: film.with_name(stem + film.suffix)}
    for folder in (film.parent, film.parent / "Subs", film.parent / "Subtitles"):
        for path in sorted(folder.iterdir()) if folder.is_dir() else ():
            name = folded_path(path.name)
            if path.suffix.lower() in SIDECARS and path.is_file() and not path.is_symlink():
                # "Film 2.zh.ass" belongs to "Film 2", not to "Film".
                owner = max((v for v in videos if name.startswith(v + ".")), key=len, default="")
                if owner == own:
                    names[path] = path.with_name(stem + path.name[len(film.stem) :])
    _move_film(data_dir, config, collection, film.parent, names, demo=demo)
    return names[film]


def _move_film(data_dir, config, collection, scope, names, *, demo=False):
    """Move files of one movie within its library: ``names`` maps each to its new path."""
    cid, root = str(collection["id"]), Path(collection["library_root"]).resolve()
    ensure_root(data_dir, root, demo=demo, register=False)
    with database(data_dir) as db:
        _check_idle(db, cid, scope)
        moves = []
        for old, new in names.items():
            written = db.execute(
                "SELECT source,identity,phase FROM writes WHERE dest=?", (_path_key(old),)
            ).fetchone()
            if written:
                _verify_registered(old, written)
            signature = stamp(old)
            if new.is_symlink() or old.is_symlink():
                _conflict(f"移动路径中有符号链接：{old} → {new}")
            if new.exists():
                twin = stamp(new)
                if (_path_key(old) == _path_key(new) and old.samefile(new)
                        or not same_content(old, new, staged=True)):
                    _conflict(f"要用的名字已经是另一个文件：{new}")
                signature = {"original": signature, "twin": twin}
            moves.append((old, new, signature))
        db.execute("BEGIN IMMEDIATE")
        _journal(db)
        db.executemany(
            f"INSERT INTO {JOURNAL}(old,new,collection,new_root,signature) VALUES(?,?,?,?,?)",
            [(str(old), str(new), cid, str(root), json.dumps(sig)) for old, new, sig in moves],
        )
    _run(data_dir, config, cid, moves, root)
    clear(data_dir, cid)


def resume(data_dir, config, collection, *, demo=False):
    """Finish a move that was interrupted; None when this collection has none."""
    cid = str(collection["id"])
    with database(data_dir) as db:
        if not _has_table(db, JOURNAL):
            return None
        rows = db.execute(
            f"SELECT old,new,new_root,signature FROM {JOURNAL} WHERE collection=? ORDER BY old",
            (cid,),
        ).fetchall()
    if not rows:
        return None
    new_root = Path(rows[0]["new_root"]).resolve()
    ensure_root(data_dir, new_root, demo=demo, register=False)
    moves = [(Path(r["old"]), Path(r["new"]), json.loads(r["signature"])) for r in rows]
    copied = _run(data_dir, config, cid, moves, new_root)
    # Still the old folder, unless the collection was repointed just before the restart.
    old_root = library_root(config, collection)
    shows = {_top(old, old_root) for old, _, _ in moves} - {None}
    for folder in sorted({old.parent for old, _, _ in moves}, key=lambda p: -len(p.parts)):
        if folder.is_relative_to(old_root):
            _tidy(folder, old_root)
    new_shows = {_top(new, new_root) for _, new, _ in moves} - {None}
    return _summary(
        old_root,
        new_root,
        next(iter(shows)) if len(shows) == 1 else "",
        next(iter(new_shows)) if len(new_shows) == 1 else "",
        len(moves),
        copied,
        resumed=True,
    )


def _top(path, root):
    """The work folder of `path` under `root`, or None when it is not under it."""
    path, root = Path(path), Path(root)
    return root / path.relative_to(root).parts[0] if path.is_relative_to(root) else None
