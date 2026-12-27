"""下载 BD 入库时，清除同一部作品同一集的旧版本，再放入新版本。

旧版本可以是 WEB 追更，也可以是其他发行组的 BD，来自本片单或同一作品、同一集序的其他
片单（包括追番目录里的片单）：

- 本应用入库的旧正片及其外挂字幕（被外部修改过的整组保留）；
- 旧发行包在该季 ``Other`` 目录里的特典（OP/ED、花絮及其字幕），等这个发行包在该季的
  正片全部被 BD 替换后才删；
- 手动或其他工具放进新正片所在季目录、文件名标明同一集的旧正片及其字幕；该季目录里
  这类旧正片全部清除后，再清除该季 ``Other`` 目录和剧集根目录 ``Other`` 里标明该季
  （如 ``S01-NCOP``）的外部特典。

其他季、其他作品和剧集根目录里没有标明季的特典都不动。

电影入库 BD 后只留新的：片名、章节和片长都对得上的旧正片连同字幕、特典一起清掉，包括
Plex 认作同一部电影、放在媒体库另一个文件夹里的。文件夹里还有认不出的别的正片（另一个
剪辑版本、分段文件、另一部电影）时，说不清特典是谁的，特典就都留着。登记过的旧正片旁边
别的工具放的字幕，新版自己有可用字幕时才一起清：它可能是唯一的中文字幕。

每次替换先写一条 ``replace_jobs`` 记录，再动文件：与新文件同路径的旧文件先移到暂存目录，
新文件入库成功后才更新台账、删除旧文件；入库失败就把旧文件放回原处。进程中断后，下一次
入库开头按记录续做或回滚。被替换的条目记在 ``replaced`` 表里，旧片单据此不再重新入库
这些集和特典，也不再把它们算作自己的片源。
"""

import json
import os
import re
import time
import unicodedata
import uuid
from pathlib import Path

from ..bd_structure import (
    has_decimal_episode,
    has_recap_marker,
    mask_titles,
    titles_of,
)
from ..db import readonly_library
from ..release_titles import same_film
from ..storage import json_dict
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    classify_in,
    episode_key,
    folded_path,
    rename_new,
    source_keys,
    stamp,
    token,
)
from .ledger import tier_rank
from .publish import (
    _path_key,
    library_root,
    matches_product,
    owns_file,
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
# Explicit `S01E05`, `S01E05-E06`, or `S01E05-S01E06` marks in an outside file name
# (excluding decimal episodes such as `S01E01.5`).
_SXE = re.compile(
    r"(?<![a-z0-9])S(\d{1,3})E(\d{1,4})(?:-(?:S(\d{1,3})E|E?)(\d{1,4}))?(?!\d|\.\d)",
    re.IGNORECASE,
)
_PLEX_EXTRA_TAG = re.compile(
    r"-(?:behindthescenes|deleted|featurette|interview|other|scene|short|trailer)$",
    re.IGNORECASE,
)
# Pieces of one film that Plex plays as one; "part 2" is judged as a chapter instead.
_STACKED = re.compile(r"(?<![a-z0-9])(?:pt|cd|dis[ck])[ ._-]?\d{1,2}(?!\d)", re.IGNORECASE)
# Folders of bonus material beside a film: this app's, Plex's and those of releases.
_REEL_FOLDERS = frozenset(
    "other extra extras bonus sp sps special specials menu menus trailer trailers featurettes "
    "interviews scenes shorts 特典 特典映像 映像特典".split()
) | {"behind the scenes", "deleted scenes"}
_SEASON_DIR_RE = re.compile(r"^(?:s|season[ ._-]*)0*(\d+)$", re.IGNORECASE)
_SPECIALS_DIR_RE = re.compile(r"^(?:s0+|season[ ._-]*0+|specials?)$", re.IGNORECASE)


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


def sibling_collections(data_dir, collection):
    """Collections (this one included) holding the same work in the same episode order."""
    own = str(collection["id"])
    found = {own}
    wanted = _work_ref(collection["work"])
    order = str(collection.get("order") or "aired")
    with readonly_library(data_dir, timeout=30, row_factory=None) as db:
        if db is None:
            return found
        rows = db.execute(
            """SELECT id, work FROM collections
               WHERE COALESCE(NULLIF(ordering, ''), 'aired') = ?
                 AND json_extract(work, '$.provider') = ?
                 AND CAST(json_extract(work, '$.source_id') AS TEXT) = ?""",
            (order, wanted[0], wanted[2]),
        ).fetchall()
    for cid, work in rows:
        try:
            parsed = json.loads(work or "{}")
        except (TypeError, ValueError):
            continue
        if _work_ref(parsed) == wanted:
            found.add(str(cid))
    return found


def _reports(data_dir, ids):
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    with readonly_library(data_dir, timeout=30, row_factory=None) as db:
        if db is None:
            return {}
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
            names = [
                entry.name
                for entry in os.scandir(folder)
                if entry.is_file(follow_symlinks=False)
            ]
        listings[key] = names
    return listings[key]


def is_sidecar_name(video_stem, name):
    """Whether ``name`` is one of the subtitle names written for a video with this stem."""
    suffix = Path(name).suffix
    if suffix.lower() not in SIDECARS:
        return False
    folded_name = folded_path(name)
    head = folded_path(video_stem) + "."
    if not folded_name.startswith(head):
        return False
    return bool(
        _SIDECAR_TAIL.fullmatch(folded_name[len(head) : len(folded_name) - len(suffix)])
    )


def _sidecars(db, video, recorded=(), listings=None):
    """Subtitles this app wrote for one video: next to it, in ``Subs`` or in ``Subtitles``."""
    listings = {} if listings is None else listings
    found = {Path(p) for p in recorded or () if p}
    # The other parts of a split film are recorded with it, each with its own subtitles.
    for part in [video, *(p for p in found if p.suffix.lower() in VIDEO_SUFFIXES)]:
        for folder in (part.parent, part.parent / "Subs", part.parent / "Subtitles"):
            for name in _listing(folder, listings):
                if is_sidecar_name(part.stem, name):
                    found.add(folder / name)
    return sorted(p for p in found if p != video and owns_file(db, p))


def _replacement_candidates(db, key, siblings, new_source, new_dest):
    """Yield one version per owner, with every episode sharing the physical path.

    Another collection may have adopted only one episode of the file. Consult
    all owners together so that none of them releases it early or gets left
    pointing at a removed file when the final replacement commits.
    """
    siblings = sorted(siblings)
    marks = ",".join("?" for _ in siblings)
    paths = db.execute(
        f"""SELECT DISTINCT dest FROM episode_versions
            WHERE state='installed' AND target=? AND collection IN ({marks}) AND dest<>''""",
        [str(key), *siblings],
    ).fetchall()
    for (dest,) in paths:
        path = Path(dest)
        if path == new_dest and same_content(new_source, path):
            continue
        if not owns_file(db, path):
            continue  # Gone or changed by hand: leave this whole group alone.
        owners, sharing = {}, set()
        for row in db.execute(
            f"""SELECT * FROM episode_versions
                WHERE state='installed' AND dest=? AND collection IN ({marks})""",
            [dest, *siblings],
        ):
            sharing.add(row["target"])
            if row["target"] == key or row["collection"] not in owners:
                owners[row["collection"]] = row
        for row in owners.values():
            yield path, row, sorted(sharing)


def plan_episode(data_dir, collection, key, new_source, new_dest, siblings, listings=None):
    """Old installed versions of ``key`` that the new BD file replaces.

    A version is skipped when it is the new file itself, when its file is gone, or when
    its file was changed outside this app. ``sharing`` lists every episode stored in the
    same old file; the caller drops the entry unless the plan brings all of them again.
    """
    cid = str(collection["id"])
    old = []
    with database(data_dir) as db:
        for dest, row, sharing in _replacement_candidates(
            db, key, siblings, Path(new_source), Path(new_dest)
        ):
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


# --- Old files this app did not write -------------------------------------------


def external_keys(name, collection, folder_name):
    """Episode keys an outside file name stands for, or ``[]`` when unsure.

    Every explicit ``SxxEyy`` mark in the name must agree; without one, the app's own
    file-name mapping decides, read as if the file sat in this season folder. Decimal
    episodes, recaps, and Plex extra suffixes are never matched. A movie's file has to
    name this very film (see ``same_film``).
    """
    if (collection.get("work") or {}).get("kind") == "movie":
        stem = unicodedata.normalize("NFKC", Path(name).stem)
        known = (
            classify_in(collection, name) == "video"
            and not _PLEX_EXTRA_TAG.search(stem)
            and not _STACKED.search(stem)
            and same_film(stem, collection)
        )
        return ["movie"] if known else []
    relative = f"{folder_name}/{name}"
    if classify_in(collection, relative) != "video":
        return []
    stem = unicodedata.normalize("NFKC", Path(name).stem)
    if _PLEX_EXTRA_TAG.search(stem):
        return []
    work = collection.get("work") or {}
    masked = mask_titles(stem, titles_of(work)) if titles_of(work) else stem
    if has_decimal_episode(masked) or has_recap_marker(masked):
        return []
    matches = list(_SXE.finditer(stem))
    if matches:
        spans = set()
        for match in matches:
            season, first = int(match[1]), int(match[2])
            if match[3] and int(match[3]) != season:
                return []
            last = int(match[4]) if match[4] else first
            spans.add((season, first, last))
        if len(spans) != 1:
            return []
        season, first, last = spans.pop()
        if last < first or last - first > 3:
            return []
        return [episode_key(season, ep) for ep in range(first, last + 1)]
    keys, reason = source_keys(relative, collection)
    return [] if not keys or str(reason).startswith("MAPPING") else list(keys)


def _is_owned_write(db, path):
    writer = _writer(db, path)
    return bool(writer and writer["phase"] == "done")


def _outside(db, path, expected_identity=""):
    """Snapshot of a file no completed write receipt of this app covers, or None."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or _is_owned_write(db, path):
        return None
    current = _identity(path)
    if expected_identity and current != expected_identity:
        return None
    return {
        "path": str(path),
        "identity": current,
        "writes_source": "",
        "writes_identity": "",
        "outside": True,
    }


def _outside_videos(db, folder, collection, listings):
    """Outside episode files in one season folder: ``{path: keys}``."""
    found = {}
    for name in _listing(folder, listings):
        if Path(name).suffix.lower() not in VIDEO_SUFFIXES:
            continue
        path = folder / name
        if _is_owned_write(db, path) or path.is_symlink():
            continue
        keys = external_keys(name, collection, folder.name)
        if keys:
            found[path] = keys
    return found


def _outside_subtitles(db, video, folder_videos, listings):
    """Outside subtitles named after an outside video, never another video's."""
    stems = sorted(
        (folded_path(Path(n).stem) for n in folder_videos), key=len, reverse=True
    )
    video_stem = folded_path(video.stem)
    found = []
    for folder in (video.parent, video.parent / "Subs", video.parent / "Subtitles"):
        for name in _listing(folder, listings):
            suffix = Path(name).suffix.lower()
            if suffix not in SIDECARS:
                continue
            folded_name = folded_path(name)
            owner = next(
                (s for s in stems if folded_name.startswith(s + ".")),
                None,
            )
            if owner != video_stem:
                continue
            # Do not attach a decimal episode subtitle (e.g. `S01E01.5.zh.ass`) to `S01E01`.
            tail = folded_name[len(video_stem) + 1 : len(folded_name) - len(suffix)]
            if tail and tail.split(".", 1)[0].isdecimal():
                continue
            candidate = folder / name
            if candidate.is_symlink() or _is_owned_write(db, candidate):
                continue
            found.append(candidate)
    return sorted(found)


def _matches_season_dir(name, season):
    if season == 0:
        return bool(_SPECIALS_DIR_RE.fullmatch(name))
    match = _SEASON_DIR_RE.fullmatch(name)
    return bool(match and int(match[1]) == season)


def _season_directories(new_dest, season, root=None):
    """Target season folder plus same-season alias dirs (e.g. ``Season 1``) in the same show."""
    parent = new_dest.parent
    root_resolved = Path(root).resolve() if root is not None else None
    if root_resolved is not None:
        try:
            parent_resolved = parent.resolve()
        except OSError:
            return []
        if parent_resolved == root_resolved or not parent_resolved.is_relative_to(
            root_resolved
        ):
            return []
    dirs, seen = [], set()

    def add(folder):
        if not folder.is_dir() or folder.is_symlink():
            return
        k = _path_key(folder)
        if k not in seen:
            seen.add(k)
            dirs.append(folder)

    add(parent)
    show_dir = parent.parent
    if not show_dir.is_dir() or show_dir.is_symlink():
        return dirs
    if root_resolved is not None:
        show_resolved = show_dir.resolve()
        if show_resolved == root_resolved or not show_resolved.is_relative_to(
            root_resolved
        ):
            return dirs
    elif not _matches_season_dir(parent.name, season):
        return dirs
    try:
        entries = list(os.scandir(show_dir))
    except OSError:
        return dirs
    for entry in sorted(entries, key=lambda e: e.name):
        if entry.is_dir(follow_symlinks=False) and _matches_season_dir(
            entry.name, season
        ):
            add(Path(entry.path))
    return dirs


def _film_folder(new_dest, root):
    """The movie's own folder, or nothing when it lies directly in the library root."""
    parent = new_dest.parent
    if root is None or not parent.is_dir() or parent.is_symlink():
        return []
    home, folder = Path(root).resolve(), parent.resolve()
    return [parent] if folder != home and folder.is_relative_to(home) else []


def version_folders(new_dest, season, root):
    """Where older versions next to a new file are looked for."""
    if season is None:
        return _film_folder(Path(new_dest), root)
    return _season_directories(Path(new_dest), season, root)


def _plex_films(db, collection, root, seen):
    """Files of this movie that Plex found in another folder of the library."""
    found = []
    for name in collection.get("plex_files") or ():
        path = Path(name)
        if (
            _path_key(path.parent) in seen
            or not _film_folder(path, root)
            or path.is_symlink()
            or not path.is_file()
            or _is_owned_write(db, path)
            or external_keys(path.name, collection, path.parent.name) != ["movie"]
        ):
            continue
        found.append(path)
    return found


def _same_exact_target(candidate, new_dest, new_source):
    try:
        return (
            candidate.name == new_dest.name
            and candidate.parent.resolve() == new_dest.parent.resolve()
            and same_content(Path(new_source), candidate)
        )
    except OSError:
        return False


def plan_outside(
    data_dir, collection, key, new_source, new_dest, listings=None, *, root=None
):
    """Old episode files for ``key`` that something other than this app put in the
    new file's season folder (or same-season alias folder), or in the movie's own
    folder or wherever Plex has that movie, with their subtitles."""
    season = season_of(key)
    listings = {} if listings is None else listings
    new_dest = Path(new_dest)
    groups = []
    with database(data_dir) as db:
        places = [
            (folder, _outside_videos(db, folder, collection, listings))
            for folder in version_folders(new_dest, season, root)
        ]
        if season is None:
            seen = {_path_key(folder) for folder, _ in places} | {_path_key(new_dest.parent)}
            places += [
                (path.parent, {path: [str(key)]})
                for path in _plex_films(db, collection, root, seen)
            ]
        for folder, videos in places:
            names = [p.name for p in videos] + [
                n
                for n in _listing(folder, listings)
                if Path(n).suffix.lower() in VIDEO_SUFFIXES and folder / n not in videos
            ]
            for path, keys in sorted(videos.items()):
                if key not in keys:
                    continue
                if _same_exact_target(path, new_dest, new_source):
                    continue
                subtitles = _outside_subtitles(db, path, names, listings)
                group_files = [path, *subtitles]
                groups.append(
                    {
                        "outside": True,
                        "collection": "",
                        "version": "outside:" + _path_key(path),
                        "target": str(key),
                        "tier": "outside",
                        "transfer_id": "",
                        "dest": str(path),
                        "source": "",
                        "own": False,
                        "sharing": sorted(keys),
                        "identities": {str(p): _identity(p) for p in group_files},
                        "files": [str(p) for p in group_files],
                    }
                )
    return groups


def _live_titles(data_dir, ids):
    """Titles of the collections among ``ids`` that have not been deleted."""
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    with readonly_library(data_dir, timeout=30, row_factory=None) as db:
        rows = [] if db is None else db.execute(
            f"SELECT id, work FROM collections WHERE state<>'deleted' AND id IN ({marks})",
            sorted(ids),
        ).fetchall()
    return {str(cid): str((json_dict(work)).get("title") or "") for cid, work in rows}


def _occupying_group(key, dest, files, **fields):
    return {
        "chosen": True,
        "collection": "",
        "version": "file:" + _path_key(dest),
        "target": str(key),
        "tier": "unknown",
        "transfer_id": "",
        "dest": str(dest),
        "source": "",
        "own": False,
        "sharing": [str(key)],
        "identities": {str(p): _identity(p) for p in files},
        "files": [str(p) for p in files],
        **fields,
    }


def plan_occupant(data_dir, collection, key, keys, dest, listings=None):
    """The one file standing on the path of a new episode, once a person chose to replace
    it: ``(groups, "")``, or ``([], reason)`` when it may not be removed here.

    ``keys`` are the episodes the new file brings. Unlike a BD replacement this takes the
    file on that very path only, with its subtitles, and never any extras.
    """
    dest, listings = Path(dest), {} if listings is None else listings
    cid = str(collection["id"])
    if dest.is_symlink() or not dest.is_file():
        return [], "媒体库里的这个文件已经不在原处"
    with database(data_dir) as db:
        if not _is_owned_write(db, dest):
            videos = [
                n for n in _listing(dest.parent, listings) if Path(n).suffix.lower() in VIDEO_SUFFIXES
            ]
            files = [dest, *_outside_subtitles(db, dest, videos, listings)]
            return [_occupying_group(key, dest, files, outside=True, tier="outside")], ""
        if not owns_file(db, dest):
            return [], "这个文件由星轨入库后又被改动过，为避免误删，不能在这里替换"
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM episode_versions WHERE state='installed' AND dest=?", (str(dest),)
            )
        ]
        recorded = [p for r in rows for p in json.loads(r["sidecars"] or "[]")]
        files = [dest, *_sidecars(db, dest, recorded, listings)]
    owners = {str(r["collection"]) for r in rows}
    siblings = sibling_collections(data_dir, collection)
    foreign = _live_titles(data_dir, owners - siblings)
    if foreign:
        return [], f"这个文件归片单《{next(iter(foreign.values()))}》管理，请先在那张片单里处理"
    sharing = {str(r["target"]) for r in rows if str(r["collection"]) in siblings}
    if beyond := sorted(sharing - set(keys)):
        return [], f"这个文件还包含 {'、'.join(beyond)}，新下载的文件里没有"
    if not rows:
        # Written by this app for an order whose ledger entry is gone.
        return [_occupying_group(key, dest, files, orphan=True)], ""
    chosen = {}
    for row in rows:
        if row["target"] == key or row["collection"] not in chosen:
            chosen[row["collection"]] = row
    return [
        _occupying_group(
            key,
            dest,
            files,
            collection=str(row["collection"]),
            version=str(row["id"]),
            target=str(row["target"]),
            tier=str(row["tier"] or "unknown"),
            transfer_id=str(row["transfer_id"] or ""),
            source=str(row["source"] or ""),
            own=str(row["collection"]) == cid,
            sharing=sorted(sharing) or [str(key)],
        )
        for row in chosen.values()
    ], ""


def same_episode_files(data_dir, collection, key, new_dest, *, root, siblings, listings=None):
    """Every other file in the library that holds ``key``, with the episodes it holds and
    what kept it from being recognized: ``{path: (keys, note)}``.

    Looks where a BD replacement looks, and also at what that leaves alone: files changed
    by hand, a film whose name does not match, and what Plex found in another folder.
    Read-only; nothing here decides that a file may go (see ``plan_occupant``)."""
    season, new_dest = season_of(key), Path(new_dest)
    listings = {} if listings is None else listings
    found = {}

    def add(path, keys, note=""):
        if _path_key(path) != _path_key(new_dest) and not path.is_symlink() and path.is_file():
            found.setdefault(str(path), (sorted(keys), note))

    with database(data_dir) as db:
        held = {}
        marks = ",".join("?" for _ in siblings)
        for row in db.execute(
            f"""SELECT dest,target FROM episode_versions
                WHERE state='installed' AND dest<>'' AND collection IN ({marks})""",
            sorted(siblings),
        ):
            held.setdefault(row["dest"], set()).add(row["target"])
        for dest, keys in held.items():
            if key in keys:
                add(Path(dest), keys)
        folders = version_folders(new_dest, season, root)
        for folder in folders:
            for name in _listing(folder, listings):
                path = folder / name
                if path.suffix.lower() not in VIDEO_SUFFIXES or str(path) in held:
                    continue
                keys = external_keys(name, collection, folder.name)
                if key in keys:
                    add(path, keys)
            if season is None:
                for path in _film_videos(db, folder, collection, listings)[0]:
                    add(path, [key], "文件名对不上这部电影，不能确定是同一部")
    looked = {_path_key(f) for f in folders} | {_path_key(new_dest.parent)}
    for name in collection.get("plex_files") or ():
        path = Path(name)
        if _path_key(path.parent) in looked:
            continue
        keys = external_keys(path.name, collection, path.parent.name)
        if key in keys:
            add(path, keys, "Plex 里认作同一部作品，但不在这次入库的目录里")
    return found


def film_subtitles(data_dir, replaced, listings=None):
    """Subtitles another tool left beside an old film that this app has registered, each
    as a group of its own. The new film can take over the old one's name, so they would
    otherwise go on playing with it."""
    listings = {} if listings is None else listings
    groups = []
    with database(data_dir) as db:
        for old in replaced:
            if old.get("outside") or old["target"] != "movie":
                continue
            video = Path(old["dest"])
            videos = [
                n for n in _listing(video.parent, listings) if Path(n).suffix.lower() in VIDEO_SUFFIXES
            ]
            for path in _outside_subtitles(db, video, videos, listings):
                groups.append(
                    {
                        "outside": True,
                        "subtitle": True,
                        "collection": "",
                        "version": "outside:" + _path_key(path),
                        "target": "movie",
                        "tier": old["tier"],
                        "transfer_id": "",
                        "dest": str(path),
                        "source": "",
                        "own": False,
                        "sharing": ["movie"],
                        "identities": {str(path): _identity(path)},
                        "files": [str(path)],
                    }
                )
    return groups


def _season_marked(name, season):
    return bool(
        re.search(
            rf"(?<![a-z0-9])(?:S0*{season}|Season[ ._-]*0*{season})(?![0-9])",
            name,
            re.IGNORECASE,
        )
    )


def outside_season_extras(data_dir, collection, season_folder, season, clearing, listings=None):
    """Outside extras of one season, once all its outside episode files are being cleared.

    ``clearing`` holds the outside episode paths this plan deletes. Covers the season's
    ``Other`` folder and, in the show's root ``Other`` folder, only names that mark this
    season (``S01-NCOP.mkv``). Returns the paths, or ``[]`` while old episodes remain.
    """
    listings = {} if listings is None else listings
    season_folder = Path(season_folder)
    with database(data_dir) as db:
        remaining = set(_outside_videos(db, season_folder, collection, listings))
        if not clearing or remaining - {Path(p) for p in clearing}:
            return []
        found = []
        for other, marked_only in (
            (season_folder / "Other", False),
            (season_folder.parent / "Other", True),
        ):
            for folder in (other, other / "Subs", other / "Subtitles"):
                for name in _listing(folder, listings):
                    suffix = Path(name).suffix.lower()
                    if suffix not in VIDEO_SUFFIXES and suffix not in SIDECARS:
                        continue
                    if marked_only and not _season_marked(name, season):
                        continue
                    if _outside(db, folder / name) is not None:
                        found.append(str(folder / name))
    return sorted(found)


def _film_videos(db, folder, collection, listings):
    """Videos in a movie's folder that this app did not write: ``(features, reels)``."""
    features, reels = [], []
    for entry in sorted(os.scandir(folder), key=lambda e: e.name) if folder.is_dir() else ():
        path = folder / entry.name
        if path.suffix.lower() not in VIDEO_SUFFIXES or entry.is_dir():
            continue
        if path.is_symlink():
            features.append(path)
        elif not _is_owned_write(db, path):
            reel = classify_in(collection, path.name) == "extra" or _PLEX_EXTRA_TAG.search(path.stem)
            (reels if reel else features).append(path)
    return features, reels


def _reel_folders(folder):
    return [
        folder / entry.name
        for entry in (os.scandir(folder) if folder.is_dir() else ())
        if entry.is_dir(follow_symlinks=False) and entry.name.casefold() in _REEL_FOLDERS
    ]


def outside_film_extras(data_dir, collection, folder, clearing, listings=None):
    """Bonus material of the old release in a movie's folder, once its film goes.

    ``clearing`` holds the old films this plan deletes. While any other film that this
    app did not write stays in the folder, the reels may be that one's: none go.
    """
    listings = {} if listings is None else listings
    folder, clearing = Path(folder), {_path_key(Path(p)) for p in clearing}
    with database(data_dir) as db:
        features, reels = _film_videos(db, folder, collection, listings)
        if not clearing or any(_path_key(p) not in clearing for p in features):
            return []
        videos = [p.name for p in (*features, *reels)]
        found = set(reels)
        for reel in reels:
            found.update(_outside_subtitles(db, reel, videos, listings))
        for home in _reel_folders(folder):
            for top, _, names in os.walk(home):
                for name in names:
                    path = Path(top) / name
                    suffix = path.suffix.lower()
                    if (suffix in VIDEO_SUFFIXES or suffix in SIDECARS) and _outside(db, path):
                        found.add(path)
    return sorted(map(str, found))


def _prune_film_folder(data_dir, folder):
    """Drop the folders the old release leaves empty. A file of any kind keeps its folder."""
    from .cleanup import prune

    with database(data_dir) as db:
        current = any(_is_owned_write(db, p) for p in folder.iterdir() if p.is_file())
    for empty in _reel_folders(folder) if current else [folder]:
        prune(empty)


def cleanup_outside_extras(data_dir, collection, entries, now=None):
    """Delete outside extras planned in ``entries`` (season or movie folder, season,
    paths), but only once no outside episode file is left in that folder."""
    now = _now(now)
    job = {
        "id": uuid.uuid4().hex,
        "collection": str(collection["id"]),
        "target": "outside-extras",
        "created": now,
        "plan": {"groups": [{"files": []}]},
    }
    snaps = job["plan"]["groups"][0]["files"]
    with database(data_dir) as db:
        for entry in entries or ():
            folder = Path(entry["folder"])
            if (
                _film_videos(db, folder, collection, {})[0]
                if entry["season"] is None
                else _outside_videos(db, folder, collection, {})
            ):
                continue  # Some old episodes are still there; keep their extras.
            stamps = entry.get("stamps") or {}
            for path in entry["files"]:
                snap = _outside(db, path)
                # A file that changed after the plan was made is not the one it listed.
                if snap is not None and stamps.get(path) in (None, token(stamp(path))):
                    snaps.append(snap)
        if snaps:
            db.execute("BEGIN IMMEDIATE")
            _store(db, job, "deleting", now)
    removed = finish_job(data_dir, job["id"], now)[1] if snaps else []
    for entry in entries or ():
        if entry["season"] is None and Path(entry["folder"]).is_dir():
            _prune_film_folder(data_dir, Path(entry["folder"]))
    return removed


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
    if not owns_file(db, path):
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
            if old.get("outside"):
                # A file this app never wrote: still there, still not ours, and unmodified since preview.
                expected = old.get("identities") or {}
                head = _outside(db, old["dest"], expected.get(old["dest"], ""))
                if head is None:
                    continue
                files = [head]
                for name in old["files"][1:]:
                    snap = _outside(db, name, expected.get(name, ""))
                    if snap is not None:
                        files.append(snap)
                for snap in files:
                    snap["incoming"] = incoming.get(_path_key(Path(snap["path"])), "")
                groups.append({**old, "files": files})
                continue
            if not old.get("orphan"):
                row = db.execute(
                    "SELECT state, dest FROM episode_versions WHERE id=?", (old["version"],)
                ).fetchone()
                if not row or row["state"] != "installed" or row["dest"] != old["dest"]:
                    continue  # Already handled, or the version changed since the preview.
            head = _snapshot_file(db, old["dest"])
            seen = (old.get("identities") or {}).get(old["dest"])
            if head is None or (seen and head["identity"] != seen):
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
            "source_stamp": video["stamp"],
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
        # Two collections can have registered one file (a deleted one and its successor):
        # it is listed twice but moved once.
        moved = {}
        for snap in blocking:
            name = f"{len(moved)}-{Path(snap['path']).name}"
            snap["moved"] = moved.setdefault(_path_key(Path(snap["path"])), str(jobdir / name))
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        _store(db, job, "moving" if blocking else "staged", now)
    if blocking:
        try:
            Path(job["plan"]["jobdir"]).mkdir(parents=True, exist_ok=True)
            for path, aside in {s["moved"]: (s["path"], s["moved"]) for s in blocking}.values():
                os.replace(path, aside)
        except OSError:
            # Put back what was moved now: until then the episode is not in the library.
            finish_job(data_dir, job["id"], now)
            raise
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _store(db, job, "staged", now)
    return job


def _installed_new(db, plan, *, full=False):
    """Whether the new episode file is in place (its write receipt or its bytes)."""
    video = Path(plan["video"])
    if not video.is_file() or video.is_symlink():
        return False
    writer = _writer(db, video)
    if writer and writer["phase"] == "done" and writer["source"] == plan["source"]:
        if not owns_file(db, video) or not matches_product(db, plan["source"], video, full=full):
            _conflict(video)
        return True
    try:
        source = Path(plan["source"])
        return (plan.get("source_stamp") == stamp(source) and matches_product(db, source, video, full=True))
    except OSError:
        return False


def _matches(path, snap):
    try:
        return not Path(path).is_symlink() and Path(path).is_file() and _identity(path) == snap["identity"]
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
        if group.get("outside"):
            continue  # No ledger entry: the files just go.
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


def _conflict(path):
    raise MediaError("TARGET_CONFLICT", f"换版期间文件发生变化，已保留旧版，请核对：{path}")


def _restore(db, snap):
    """Put a moved old file back; a half-published new file on its path goes first."""
    moved, original = Path(snap["moved"]), Path(snap["path"])
    if not _matches(original, snap):
        if not _matches(moved, snap):
            _conflict(moved)
        if original.exists() or original.is_symlink():
            writer = _writer(db, original)
            if not (snap["incoming"] and writer and writer["source"] == snap["incoming"]
                    and owns_file(db, original) and matches_product(db, snap["incoming"], original, full=True)):
                _conflict(original)
            original.unlink()
        rename_new(moved, original, strict=True)
    if _matches(moved, snap) and moved.samefile(original):
        moved.unlink()  # A fallback hard link, possibly created before a crash.
    # The old file keeps its own receipt, so it can still be cleared later; a file
    # this app never wrote gets none.
    if snap["writes_source"]:
        db.execute(
            "INSERT OR REPLACE INTO writes VALUES(?,?,?,'done')",
            (_path_key(original), snap["writes_source"], snap["writes_identity"]),
        )
    else:
        db.execute("DELETE FROM writes WHERE dest=?", (_path_key(original),))


def _change_times(plan):
    return [Path(plan[key]).stat().st_ctime_ns for key in ("source", "video")]


def finish_job(data_dir, job_id, now=None, *, recovering=False):
    """Complete or roll back one replacement job. Returns (outcome, removed paths)."""
    now = _now(now)
    with database(data_dir) as db:
        row = db.execute("SELECT * FROM replace_jobs WHERE id=?", (job_id,)).fetchone()
    if not row or row["phase"] in {"done", "restored"}:
        return (row["phase"] if row else "missing"), []
    job = _load(row)
    plan = job["plan"]
    snaps = [s for g in plan.get("groups", ()) for s in g.get("files", ())]
    # Only an interrupted install needs another full comparison. Do it before
    # taking a SQLite write lock and bind the result to both files.
    checked = None
    if recovering and plan.get("video") and Path(plan["video"]).is_file():
        with database(data_dir) as db:
            checked = _change_times(plan) if Path(plan["source"]).is_file() else None
            if not _installed_new(db, plan, full=True):
                checked = None

    def installed(db):
        if not _installed_new(db, plan):
            return False
        if recovering and (not checked or checked != _change_times(plan)):
            _conflict(plan["video"])
        return True

    if job["phase"] in {"moving", "staged"}:
        with database(data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            if installed(db):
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
            if plan.get("video") and not installed(db):
                _conflict(plan["video"])
            for snap in snaps:
                if _remove(db, snap):
                    removed.append(snap["path"])
            _store(db, job, "done", now)
    if plan.get("jobdir"):
        try:
            Path(plan["jobdir"]).rmdir()
        except OSError:
            pass  # Never delete unknown files left in staging.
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
    return [finish_job(data_dir, job_id, now, recovering=True) for job_id in ids]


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
        files = [dest] if owns_file(db, dest) else []
        if files and dest.suffix.lower() in VIDEO_SUFFIXES:
            files += _sidecars(db, dest, (), listings)
        if files:
            found.append((dest, writer["source"], files))
    return found


def _releases_to_check(db, cid, releases):
    releases = {tuple(r) for r in releases}
    # Releases this collection replaced earlier, so an interrupted cleanup finishes later.
    for r in db.execute(
        # A person replacing single episodes keeps the old release's extras.
        """SELECT collection, item, transfer FROM replaced
           WHERE by_collection=? AND tier NOT IN ('web','tv','unknown')""",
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
