"""下载 BD 入库时，清除同一部作品同一集的旧版本，再放入新版本。

旧版本可以是 WEB 追更，也可以是其他发行组的 BD，来自本片单或同一作品、同一集序的其他
片单（包括追番目录里的片单）。只删除本应用写入且未被外部修改的文件：

- 旧正片及其外挂字幕；
- 旧发行包在该季 ``Other`` 目录里的特典（OP/ED、花絮及其字幕），等这个发行包在该季的
  正片全部被 BD 替换后才删。

其他季、其他作品、剧集级 ``Other`` 目录和不是本应用放入的文件都不动。

每次替换先写一条 ``replace_jobs`` 记录，再动文件：与新文件同路径的旧文件先移到暂存目录，
新文件入库成功后才更新台账、删除旧文件；入库失败就把旧文件放回原处。进程中断后，下一次
入库开头按记录续做或回滚。被替换的条目记在 ``replaced`` 表里，旧片单据此不再重新入库
这些集和特典，也不再把它们算作自己的片源。
"""

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

from .core import VIDEO_SUFFIXES, stamp, token
from .ledger import tier_rank
from .publish import (
    _path_key,
    _subtitle_owned_db,
    library_root,
    same_content,
    staging_directory,
)
from .release_assets import SIDECARS
from .subtitles import database

EXTRA_PREFIX = "extra:"
# `<stem>.<lang>[.forced|.sdh]<ext>`, optionally with an 8-hex edition tag after the stem.
_SIDECAR_TAIL = re.compile(
    r"(?:[0-9a-f]{8}\.)?[a-z]{2,3}(?:-[a-z0-9]{2,8})?(?:\.(?:forced|sdh))?", re.IGNORECASE
)


def is_bd(tier) -> bool:
    return tier_rank(tier) >= tier_rank("bdrip")


def season_of(key):
    """Season number of an episode key; ``None`` for a movie."""
    match = re.fullmatch(r"S(\d+)E\d+", str(key or ""), re.IGNORECASE)
    return int(match[1]) if match else None


def _now(now=None):
    return float(time.time() if now is None else now)


def _identity(path):
    return token(stamp(path))


def _work_ref(work):
    return (
        str(work.get("provider") or ""),
        "movie" if work.get("kind") == "movie" else "tv",
        str(work.get("source_id") or ""),
    )


def _library_db(data_dir):
    path = Path(data_dir) / "library.sqlite3"
    if not path.is_file():
        return None
    return closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    )


def sibling_collections(data_dir, collection):
    """Collections (this one included) holding the same work in the same episode order."""
    own = str(collection["id"])
    found = {own}
    conn = _library_db(data_dir)
    if conn is None:
        return found
    wanted = _work_ref(collection["work"])
    order = str(collection.get("order") or "aired")
    with conn as db:
        rows = db.execute("SELECT id, work, ordering FROM collections").fetchall()
    for cid, work, ordering in rows:
        try:
            parsed = json.loads(work or "{}")
        except (TypeError, ValueError):
            continue
        if _work_ref(parsed) == wanted and str(ordering or "aired") == order:
            found.add(str(cid))
    return found


def _reports(data_dir, ids):
    conn = _library_db(data_dir)
    if not ids or conn is None:
        return {}
    marks = ",".join("?" for _ in ids)
    with conn as db:
        rows = db.execute(
            f"SELECT id, report FROM collections WHERE id IN ({marks})", list(ids)
        ).fetchall()
    reports = {}
    for cid, raw in rows:
        try:
            value = json.loads(raw or "{}")
        except (TypeError, ValueError):
            value = {}
        reports[str(cid)] = value if isinstance(value, dict) else {}
    return reports


def replaced_items(data_dir, cid):
    """Episodes and extras of collection ``cid`` that a BD release has replaced."""
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT * FROM replaced WHERE collection=?", (str(cid),)
        ).fetchall()
    return {r["item"]: dict(r) for r in rows}


def _listing(folder, listings):
    key = str(folder)
    if key not in listings:
        names = []
        if folder.is_dir() and not folder.is_symlink():
            names = [entry.name for entry in os.scandir(folder) if entry.is_file()]
        listings[key] = names
    return listings[key]


def is_sidecar_name(video_stem, name):
    """Whether ``name`` is one of the subtitle names written for a video with this stem."""
    suffix = Path(name).suffix
    if suffix.lower() not in SIDECARS:
        return False
    head = video_stem.casefold() + "."
    if not name.casefold().startswith(head):
        return False
    return bool(_SIDECAR_TAIL.fullmatch(name[len(head) : len(name) - len(suffix)]))


def _sidecars(db, video, recorded=(), listings=None):
    """Subtitles this app wrote for one video: next to it, in ``Subs`` or in ``Subtitles``."""
    listings = {} if listings is None else listings
    found = {Path(p) for p in recorded or () if p}
    for folder in (video.parent, video.parent / "Subs", video.parent / "Subtitles"):
        for name in _listing(folder, listings):
            if is_sidecar_name(video.stem, name):
                found.add(folder / name)
    return sorted(p for p in found if p != video and _subtitle_owned_db(db, p))


def plan_episode(data_dir, collection, key, new_source, new_dest, siblings, listings=None):
    """Old installed versions of ``key`` that the new BD file replaces.

    A version is skipped when it is the new file itself, when its file is gone, or when
    its file was changed outside this app. ``sharing`` lists every episode stored in the
    same old file; the caller drops the entry unless the plan brings all of them again.
    """
    cid = str(collection["id"])
    new_dest = Path(new_dest)
    marks = ",".join("?" for _ in siblings)
    old = []
    with database(data_dir) as db:
        rows = db.execute(
            f"""SELECT * FROM episode_versions
                WHERE state='installed' AND target=? AND collection IN ({marks})""",
            [str(key), *sorted(siblings)],
        ).fetchall()
        for row in rows:
            if not row["dest"]:
                continue
            dest = Path(row["dest"])
            if dest == new_dest and same_content(Path(new_source), dest):
                continue
            if not dest.is_file() or dest.is_symlink():
                continue  # Nothing left to clear; a lost file is simply published again.
            if not _subtitle_owned_db(db, dest):
                continue  # Changed by hand or by another tool: leave it alone.
            sharing = sorted(
                {str(row["target"])}
                | {
                    str(s["target"])
                    for s in db.execute(
                        """SELECT target FROM episode_versions
                           WHERE state='installed' AND collection=? AND dest=?""",
                        (row["collection"], row["dest"]),
                    )
                }
            )
            try:
                recorded = json.loads(row["sidecars"] or "[]")
            except (TypeError, ValueError):
                recorded = []
            old.append(
                {
                    "collection": str(row["collection"]),
                    "version": str(row["id"]),
                    "target": str(row["target"]),
                    "tier": str(row["tier"] or "unknown"),
                    "transfer_id": str(row["transfer_id"] or ""),
                    "dest": str(dest),
                    "source": str(row["source"] or ""),
                    "own": str(row["collection"]) == cid,
                    "sharing": sharing,
                    "files": [
                        str(dest),
                        *map(str, _sidecars(db, dest, recorded, listings)),
                    ],
                }
            )
    return old


# --- Replacement jobs ------------------------------------------------------------


def _writer(db, path):
    row = db.execute(
        "SELECT source, identity, phase FROM writes WHERE dest=?",
        (_path_key(Path(path)),),
    ).fetchone()
    return dict(row) if row else None


def _snapshot_file(db, path):
    """Identity of an owned library file, or None when it is missing or not ours."""
    path = Path(path)
    if not _subtitle_owned_db(db, path):
        return None
    writer = _writer(db, path) or {}
    return {
        "path": str(path),
        "identity": _identity(path),
        "writes_source": writer.get("source") or "",
        "writes_identity": writer.get("identity") or "",
    }


def _store(db, job, phase, now):
    job["phase"] = phase
    db.execute(
        """INSERT OR REPLACE INTO replace_jobs(
               id, collection, target, plan, phase, created, updated
           ) VALUES(?,?,?,?,?,?,?)""",
        (
            job["id"],
            job["collection"],
            job["target"],
            json.dumps(job["plan"], ensure_ascii=False, separators=(",", ":")),
            phase,
            job.get("created") or now,
            now,
        ),
    )


def _load(row):
    return {
        "id": row["id"],
        "collection": row["collection"],
        "target": row["target"],
        "plan": json.loads(row["plan"] or "{}"),
        "phase": row["phase"],
        "created": row["created"],
    }


def begin_episode(
    data_dir, config, collection, key, replaces, *, ops, tier, version_id, now=None
):
    """Record the replacement of one episode and move old files off the new paths.

    Old groups whose episode file is no longer the one this app wrote are dropped
    whole: neither their subtitles nor their ledger entries are touched.
    """
    cid = str(collection["id"])
    now = _now(now)
    video = next(f for f in ops if f["kind"] == "video")
    incoming = {_path_key(Path(f["destination"])): f["source"] for f in ops}
    groups = []
    with database(data_dir) as db:
        for old in replaces:
            row = db.execute(
                "SELECT state, dest FROM episode_versions WHERE id=?", (old["version"],)
            ).fetchone()
            if not row or row["state"] != "installed" or row["dest"] != old["dest"]:
                continue  # Already handled, or the version changed since the preview.
            head = _snapshot_file(db, old["dest"])
            if head is None:
                continue  # The old episode file was changed by someone else.
            files = [head]
            for name in old["files"][1:]:
                snap = _snapshot_file(db, name)
                if snap is not None:
                    files.append(snap)
            for snap in files:
                snap["incoming"] = incoming.get(_path_key(Path(snap["path"])), "")
            groups.append({**old, "files": files})
    if not groups:
        return None
    job = {
        "id": uuid.uuid4().hex,
        "collection": cid,
        "target": str(key),
        "created": now,
        "plan": {
            "groups": groups,
            "source": video["source"],
            "video": video["destination"],
            "tier": str(tier or ""),
            "version_id": str(version_id or ""),
            "jobdir": "",
        },
    }
    blocking = [s for g in groups for s in g["files"] if s["incoming"]]
    if blocking:
        root = library_root(config, collection)
        staging = staging_directory(Path(blocking[0]["path"]), root, config, 0)
        ignore = staging / ".plexignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        jobdir = staging / f"replace-{job['id']}"
        job["plan"]["jobdir"] = str(jobdir)
        for n, snap in enumerate(blocking):
            snap["moved"] = str(jobdir / f"{n}-{Path(snap['path']).name}")
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _store(db, job, "moving" if blocking else "staged", now)
    if blocking:
        Path(job["plan"]["jobdir"]).mkdir(parents=True, exist_ok=True)
        for snap in blocking:
            os.replace(snap["path"], snap["moved"])
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _store(db, job, "staged", now)
    return job


def _installed_new(db, plan):
    """Whether the new episode file is in place (its write receipt or its bytes)."""
    video = Path(plan["video"])
    if not video.is_file() or video.is_symlink():
        return False
    writer = _writer(db, video)
    if writer and writer["phase"] == "done" and writer["source"] == plan["source"]:
        return True
    try:
        return same_content(Path(plan["source"]), video)
    except OSError:
        return False


def _matches(path, snap):
    try:
        return Path(path).is_file() and _identity(path) == snap["identity"]
    except OSError:
        return False


def _remove(db, snap):
    """Delete one old file kept in the job, wherever it currently is."""
    where = snap.get("moved") or snap["path"]
    removed = False
    if _matches(where, snap):
        Path(where).unlink()
        removed = True
    # Drop the old receipt of an emptied path, unless a new file has taken the path.
    writer = _writer(db, snap["path"])
    if (
        writer
        and writer["source"] == snap["writes_source"]
        and writer["identity"] == snap["writes_identity"]
        and not Path(snap["path"]).exists()
    ):
        key = _path_key(Path(snap["path"]))
        db.execute("DELETE FROM writes WHERE dest=?", (key,))
        db.execute("DELETE FROM episode_mux WHERE dest=?", (key,))
    return removed


def _commit(db, job, now):
    """Point the ledger at the new version once its file is in place."""
    plan, cid, key = job["plan"], job["collection"], job["target"]
    for group in plan["groups"]:
        if group["own"]:
            db.execute(
                """UPDATE episode_versions SET state='superseded', updated=?
                   WHERE state='installed' AND collection=? AND dest=? AND id<>?""",
                (now, cid, group["dest"], plan["version_id"]),
            )
            continue
        targets = [
            str(r["target"])
            for r in db.execute(
                """SELECT target FROM episode_versions
                   WHERE state='installed' AND collection=? AND dest=?""",
                (group["collection"], group["dest"]),
            )
        ]
        for target in targets:
            db.execute(
                """UPDATE episode_versions SET state='replaced', updated=?
                   WHERE state='installed' AND collection=? AND target=?""",
                (now, group["collection"], target),
            )
            db.execute(
                "DELETE FROM published WHERE collection=? AND target=?",
                (group["collection"], target),
            )
            db.execute(
                """INSERT OR REPLACE INTO replaced(
                       collection, item, by_collection, by_version, transfer,
                       tier, dest, source, created
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    group["collection"],
                    target,
                    cid,
                    plan["version_id"],
                    group["transfer_id"],
                    plan["tier"],
                    group["dest"],
                    group["source"],
                    now,
                ),
            )
    db.execute("DELETE FROM replaced WHERE collection=? AND item=?", (cid, key))


def _restore(db, snap):
    """Put a moved old file back; a half-published new file on its path goes first."""
    moved, original = Path(snap["moved"]), Path(snap["path"])
    if not moved.is_file():
        return
    if original.exists():
        writer = _writer(db, original)
        if not (snap["incoming"] and writer and writer["source"] == snap["incoming"]):
            return  # Something else owns the path now; keep the old file aside.
        original.unlink()
    os.replace(moved, original)
    # The old file keeps its own receipt, so it can still be cleared later.
    db.execute(
        "INSERT OR REPLACE INTO writes VALUES(?,?,?,'done')",
        (_path_key(original), snap["writes_source"], snap["writes_identity"]),
    )


def finish_job(data_dir, job_id, now=None):
    """Complete or roll back one replacement job. Returns (outcome, removed paths)."""
    now = _now(now)
    with database(data_dir) as db:
        row = db.execute("SELECT * FROM replace_jobs WHERE id=?", (job_id,)).fetchone()
    if not row or row["phase"] in {"done", "restored"}:
        return (row["phase"] if row else "missing"), []
    job = _load(row)
    plan = job["plan"]
    snaps = [s for g in plan.get("groups", ()) for s in g.get("files", ())]
    if job["phase"] in {"moving", "staged"}:
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            if _installed_new(db, plan):
                _commit(db, job, now)
                _store(db, job, "deleting", now)
            else:
                for snap in snaps:
                    if snap.get("moved"):
                        _restore(db, snap)
                _store(db, job, "restored", now)
    removed = []
    if job["phase"] == "deleting":
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            for snap in snaps:
                if _remove(db, snap):
                    removed.append(snap["path"])
            _store(db, job, "done", now)
    if plan.get("jobdir"):
        leftovers = [
            s for s in snaps if s.get("moved") and Path(s["moved"]).exists()
        ]
        if not leftovers:
            shutil.rmtree(plan["jobdir"], ignore_errors=True)
    return job["phase"], removed


def recover_jobs(data_dir, cid, now=None):
    """Finish or roll back this collection's replacements that an interruption left
    half done. Only its own jobs: another collection may be publishing right now."""
    with database(data_dir) as db:
        ids = [
            r["id"]
            for r in db.execute(
                """SELECT id FROM replace_jobs
                   WHERE collection=? AND phase IN ('moving','staged','deleting')
                   ORDER BY created""",
                (str(cid),),
            )
        ]
    return [finish_job(data_dir, job_id, now) for job_id in ids]


# --- Extras of replaced releases --------------------------------------------------


def _remaining(db, owner, transfer, season, pending=frozenset()):
    """Whether the release still has an installed episode in this season."""
    return any(
        season_of(r["target"]) == season and r["id"] not in pending
        for r in db.execute(
            """SELECT id, target FROM episode_versions
               WHERE state='installed' AND collection=? AND transfer_id=?""",
            (owner, transfer),
        )
    )


def _release_extras(db, owner, report, transfer, season, listings=None):
    """Extras (with their subtitles) one release put in a season's Other folder.

    A report entry records the download it came from, so a later release's extra at
    the same path is never taken for it. Older entries without that fall back to
    skipping paths that were cleared once already.
    """
    cleared = db.execute(
        "SELECT source, dest FROM replaced WHERE collection=? AND item LIKE 'extra:%'",
        (owner,),
    ).fetchall()
    cleared_sources = {r["source"] for r in cleared if r["source"]}
    cleared_dests = {r["dest"] for r in cleared}
    found = []
    for extra in (report or {}).get("extras") or ():
        if (
            not isinstance(extra, dict)
            or extra.get("transfer_id") != transfer
            or extra.get("extra_season") != season
            or not extra.get("destination")
        ):
            continue
        dest = Path(extra["destination"])
        if "Other" not in (dest.parent.name, dest.parent.parent.name):
            continue  # Only the season's (or the movie's) Other folder.
        writer = _writer(db, dest)
        source = str(extra.get("source") or "")
        if source:
            if source in cleared_sources or not writer or writer["source"] != source:
                continue
        elif str(dest) in cleared_dests or not writer:
            continue
        files = [dest] if _subtitle_owned_db(db, dest) else []
        if files and dest.suffix.lower() in VIDEO_SUFFIXES:
            files += _sidecars(db, dest, (), listings)
        if files:
            found.append((dest, writer["source"], files))
    return found


def _releases_to_check(db, cid, releases):
    releases = {tuple(r) for r in releases}
    # Releases this collection replaced earlier, so an interrupted cleanup finishes later.
    for r in db.execute(
        "SELECT collection, item, transfer FROM replaced WHERE by_collection=?",
        (str(cid),),
    ):
        if not str(r["item"]).startswith(EXTRA_PREFIX):
            releases.add((r["collection"], r["transfer"], season_of(r["item"])))
    # Its own older packs, but only where a BD from another download took the episode
    # (a WEB v2 revision never removes extras).
    for r in db.execute(
        """SELECT old.target, old.transfer_id FROM episode_versions AS old
           JOIN episode_versions AS cur
             ON cur.collection=old.collection AND cur.target=old.target
            AND cur.state='installed'
           WHERE old.collection=? AND old.state='superseded'
             AND cur.transfer_id<>old.transfer_id
             AND cur.tier IN ('bdrip','remux')""",
        (str(cid),),
    ):
        releases.add((str(cid), r["transfer_id"], season_of(r["target"])))
    return sorted((r for r in releases if r[1]), key=str)


def doomed_extras(data_dir, cid, releases, pending=frozenset()):
    """Old extras that this plan deletes, and the releases they belong to.

    A release ``(collection, transfer, season)`` loses its extras for that season once
    none of its episodes there stay installed after the ``pending`` replacements.
    ``season`` is ``None`` for a movie.
    """
    with database(data_dir) as db:
        candidates = _releases_to_check(db, cid, releases)
    if not candidates:
        return set(), []
    reports = _reports(data_dir, {r[0] for r in candidates})
    paths, cleanup, listings = set(), [], {}
    with database(data_dir) as db:
        for owner, transfer, season in candidates:
            if _remaining(db, owner, transfer, season, pending):
                continue
            files = [
                str(p)
                for _, _, group in _release_extras(
                    db, owner, reports.get(owner), transfer, season, listings
                )
                for p in group
            ]
            if files:
                paths.update(files)
                cleanup.append((owner, transfer, season))
    return paths, cleanup


def cleanup_extras(data_dir, collection, releases, *, tier, now=None):
    """Delete the extras of releases whose episodes in that season were all replaced."""
    cid = str(collection["id"])
    now = _now(now)
    releases = [tuple(r) for r in releases or () if r[1]]
    if not releases:
        return []
    reports = _reports(data_dir, {r[0] for r in releases})
    job = {
        "id": uuid.uuid4().hex,
        "collection": cid,
        "target": "extras",
        "created": now,
        "plan": {"groups": [{"files": []}]},
    }
    snaps = job["plan"]["groups"][0]["files"]
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        for owner, transfer, season in releases:
            if _remaining(db, owner, transfer, season):
                continue  # Some of its episodes could not be replaced this time.
            for dest, source, files in _release_extras(
                db, owner, reports.get(owner), transfer, season
            ):
                snaps.extend(
                    snap for snap in (_snapshot_file(db, p) for p in files) if snap
                )
                db.execute(
                    """INSERT OR REPLACE INTO replaced(
                           collection, item, by_collection, by_version, transfer,
                           tier, dest, source, created
                       ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        owner,
                        EXTRA_PREFIX + (source or str(dest)),
                        cid,
                        "",
                        transfer,
                        str(tier or ""),
                        str(dest),
                        source,
                        now,
                    ),
                )
        if not snaps:
            return []
        # Recorded together with the ledger, so an interruption resumes the deletion.
        _store(db, job, "deleting", now)
    return finish_job(data_dir, job["id"], now)[1]
