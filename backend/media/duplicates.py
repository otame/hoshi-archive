"""跨命名查重只读检查清单：按作品与季集归组，区分硬链接、重复副本和多版本。

本模块严格只读，不提供任何删除、移动或改名操作，与下载源文件清理（``manual_cleanup``）
完全独立。检查按开销从低到高分阶段进行：

1. 先比对 ``(st_dev, st_ino)``：共享同一 inode 的多个路径归为 ``hardlink``，不计入可释放空间；
2. 再比对文件大小、星轨纳管状态、配套外挂字幕、音轨与活动做种依赖；
3. 仅对「同大小、不同 inode」的候选复用已有 SHA-256 缓存或按需懒计算，大小唯一的文件绝不读盘哈希。
"""

import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

from .. import plex
from ..bd_structure import fold_title, work_names
from ..db import readonly_library, transfer_path
from ..plex_import import _local, _plex_files, _plex_items
from ..release_groups import credited_groups
from ..storage import json_dict
from ..transfers.client import pure_path
from ..transfers.store import db as transfer_db
from . import publish
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    digest,
    folded_path,
    plex_path,
    probe,
    provider_tag,
    source_keys,
    token,
)
from .ledger import classify_source_text
from .movie_parts import tails
from .naming import LEGACY_NAMING, configured_naming
from .plan_summary import describe_tracks
from .publish import _path_key, source_roots
from .release_assets import SIDECARS, same_video_name
from .replace import (
    _matches_season_dir,
    _work_ref,
    external_keys,
    is_sidecar_name,
    season_of,
    version_folders,
)
from .subtitles import LIMIT_FILE, database, language

_HASH_CACHE_COLLECTION = "_hash_cache"
_PROVIDER_TAG_RE = re.compile(r"[\[{]((?:tmdb|tvdb|imdb)-[a-z0-9]+)[\]}]", re.IGNORECASE)
_TRAILING_META_RE = re.compile(
    r"(?:\s*(?:[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]|[\[{][^\]}]+[\]}]))+\s*$"
)
_ACTIVE_TRANSFER_STATUSES = frozenset(
    {
        "ready",
        "downloading",
        "retiring",
        "blocked",
        "uncertain",
        "queued",
        "submitting",
        "metadata",
    }
)


def _stat_info(path: Path):
    try:
        st = path.stat(follow_symlinks=False)
    except OSError:
        return None
    if path.is_symlink() or not path.is_file():
        return None
    return st


def _inode_key(st, path_key: str):
    if st.st_ino:
        return (st.st_dev, st.st_ino)
    return ("path", path_key)


def _inode_label(st) -> str:
    return f"{st.st_dev}:{st.st_ino}"


def _work_collections(data_dir, collection) -> tuple[set[str], list[str]]:
    """Same-work non-deleted collections (including other roots like tracking_root)."""
    own = str(collection["id"])
    cids = {own}
    extra_roots: list[str] = []
    if collection.get("library_root"):
        extra_roots.append(str(collection["library_root"]))
    with readonly_library(data_dir, timeout=30, row_factory=None) as db:
        if db is None:
            return cids, extra_roots
        rows = db.execute(
            "SELECT id, work, ordering, library_root FROM collections "
            "WHERE state NOT IN ('deleting','deleted')"
        ).fetchall()
    wanted = _work_ref(collection["work"])
    order = str(collection.get("order") or "aired")
    is_movie = (collection.get("work") or {}).get("kind") == "movie"
    for cid, raw_work, ordering, root in rows:
        try:
            parsed = json.loads(raw_work or "{}")
        except (TypeError, ValueError):
            continue
        if _work_ref(parsed) != wanted:
            continue
        if not is_movie and str(ordering or "aired") != order:
            continue
        cids.add(str(cid))
        if root:
            extra_roots.append(str(root))
    return cids, extra_roots


def _allowed_roots(config, collection, extra_roots) -> list[Path]:
    kind = (collection.get("work") or {}).get("kind")
    keys = ("movie_root",) if kind == "movie" else ("tv_root", "tracking_root")
    raw = [collection.get("library_root"), *extra_roots, *(config.get(k) for k in keys)]
    roots: list[Path] = []
    seen: set[str] = set()
    for item in raw:
        if not item:
            continue
        try:
            resolved = Path(item).resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        key = folded_path(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def _work_provider_tags(work: dict) -> set[str]:
    tags: set[str] = set()
    primary = provider_tag(work)
    if primary:
        tags.add(primary.casefold())
    ext = work.get("external_ids") or {}
    for key, prefix in (("tmdb", "tmdb"), ("tmdb_id", "tmdb"), ("tvdb", "tvdb"), ("tvdb_id", "tvdb")):
        val = str(ext.get(key) or "").strip()
        if val.isdecimal():
            tags.add(f"{prefix}-{val}".casefold())
    for key in ("imdb", "imdb_id"):
        val = str(ext.get(key) or "").strip()
        if re.fullmatch(r"tt\d+", val, re.IGNORECASE):
            tags.add(f"imdb-{val}".casefold())
    return tags


def _folder_matches_work(folder_name: str, work: dict, tags: set[str], folded_titles: set[str]) -> bool:
    found_tags = {m.group(1).casefold() for m in _PROVIDER_TAG_RE.finditer(folder_name)}
    if found_tags:
        if found_tags & tags:
            return True
        return False
    stripped = _TRAILING_META_RE.sub("", unicodedata.normalize("NFKC", folder_name)).strip()
    folded = fold_title(stripped)
    return bool(folded and folded in folded_titles)


def _load_ledger_records(data_dir, siblings: set[str]):
    """Read managed episode versions, published rows, and completed writes for sibling collections."""
    managed: dict[str, dict] = {}
    by_key: dict[str, list[Path]] = defaultdict(list)
    writes_by_dest: dict[str, dict] = {}
    verified_by_dest: dict[str, tuple[str, str, str]] = {}
    with database(data_dir) as db:
        if siblings:
            ids = sorted(siblings)
            marks = ",".join("?" for _ in ids)
            for row in db.execute(
                f"SELECT collection, target, source, dest FROM published WHERE collection IN ({marks})",
                ids,
            ):
                dest = str(row["dest"] or "")
                if not dest:
                    continue
                path = Path(dest)
                pk = _path_key(path)
                managed.setdefault(
                    pk,
                    {
                        "managed": True,
                        "collection_id": str(row["collection"]),
                        "target": str(row["target"]),
                        "tier": "unknown",
                        "release_group": "",
                        "transfer_id": "",
                        "source": str(row["source"] or ""),
                        "sidecars": [],
                    },
                )
                by_key[str(row["target"])].append(path)
            for row in db.execute(
                f"""SELECT collection, target, tier, release_group, transfer_id, source, dest, sidecars
                    FROM episode_versions
                    WHERE state='installed' AND collection IN ({marks})""",
                ids,
            ):
                dest = str(row["dest"] or "")
                if not dest:
                    continue
                path = Path(dest)
                pk = _path_key(path)
                try:
                    sidecars = json.loads(row["sidecars"] or "[]")
                except (TypeError, ValueError):
                    sidecars = []
                managed[pk] = {
                    "managed": True,
                    "collection_id": str(row["collection"]),
                    "target": str(row["target"]),
                    "tier": str(row["tier"] or "unknown"),
                    "release_group": str(row["release_group"] or ""),
                    "transfer_id": str(row["transfer_id"] or ""),
                    "source": str(row["source"] or ""),
                    "sidecars": [
                        str(s) for s in sidecars
                        if s and Path(s).suffix.lower() not in VIDEO_SUFFIXES
                    ],
                }
                by_key[str(row["target"])].append(path)
        for row in db.execute("SELECT dest, source, identity FROM writes WHERE phase='done'"):
            writes_by_dest[str(row["dest"])] = {
                "source": str(row["source"] or ""),
                "identity": str(row["identity"] or ""),
            }
        for row in db.execute("SELECT dest, identity, source, source_identity FROM verified"):
            verified_by_dest[str(row["dest"])] = (
                str(row["identity"] or ""),
                str(row["source"] or ""),
                str(row["source_identity"] or ""),
            )
    return managed, by_key, writes_by_dest, verified_by_dest


def _load_plex_candidates(data_dir, config, collection) -> dict[str, list[Path]]:
    """Read cached Plex snapshot (non-blocking, read-only) for files belonging to this work."""
    if not config.get("plex_url"):
        return {}
    try:
        status, works = plex.snapshot(
            data_dir, {**config, "data_dir": data_dir}, with_works=True, cached_only=True
        )
    except Exception:
        return {}
    if status.get("state") != "ready" or not works:
        return {}
    work = collection.get("work") or {}
    kind = "movie" if work.get("kind") == "movie" else "tv"
    items = _plex_items(status, works, work)
    if not items:
        return {}
    section_tiers = config.get("plex_section_tiers") or {}
    mounts = plex.library_mounts(config, works)
    found: dict[str, list[Path]] = defaultdict(list)
    for target in collection.get("targets") or ():
        key = str(target.get("key") or "")
        if not key:
            continue
        if kind == "movie":
            slot = "movie"
        else:
            season, episode = target.get("season"), target.get("episode")
            if not isinstance(season, int) or not isinstance(episode, int):
                continue
            slot = (season, episode)
        for plex_file, _, _ in _plex_files(items, slot, section_tiers):
            local = _local(config, plex_file, mounts)
            if _stat_info(local) is not None:
                found[key].append(local.resolve() if local.drive else local)
    return found


def _renumbered(data_dir, config, collection, own) -> list[dict]:
    """同一作品里 Plex 记在别的季集号下、却和片单某一集是同一集的文件。

    依次按单集编号、播出日期、单集标题认，对上不止一集就不算。认不出的不列，由人判断。
    """
    if not config.get("plex_url") or (collection.get("work") or {}).get("kind") == "movie":
        return []
    try:
        status, works = plex.snapshot(
            data_dir, {**config, "data_dir": data_dir}, with_works=True, cached_only=True
        )
    except Exception:
        return []
    if status.get("state") != "ready" or not works:
        return []
    items = _plex_items(status, works, collection["work"])
    provider = collection["work"].get("provider")
    marks = {"id": defaultdict(set), "date": defaultdict(set), "title": defaultdict(set)}
    slots = {}
    for target in collection.get("targets") or ():
        key = target["key"]
        slots[(target.get("season"), target.get("episode"))] = key
        for kind, value in (
            ("id", target.get("provider_episode_id")),
            ("date", str(target.get("date") or "")[:10]),
            ("title", fold_title(target.get("title") or "")),
        ):
            # 「第 3 集」这样的标题只是集号，换了集序以后正好会认错。
            if value and not (kind == "title" and _PLAIN_TITLE.fullmatch(value)):
                marks[kind][str(value)].add(key)
    section_tiers = config.get("plex_section_tiers") or {}
    mounts = plex.library_mounts(config, works)
    found, seen = [], {_path_key(path) for path in own.values()}
    for item in items:
        ids = defaultdict(set)
        for guid, pos in (item.get("episode_ids") or {}).items():
            if guid.startswith(f"{provider}:") and len(pos) == 2:
                ids[tuple(pos)].add(guid.split(":", 1)[1])
        for season, episodes in (item.get("season_ep_meta") or {}).items():
            for episode, meta in episodes.items():
                slot = int(season), int(episode)
                if slot in slots:
                    continue
                for kind, values in (
                    ("id", ids[slot]),
                    ("date", {meta.get("date")}),
                    ("title", {fold_title(meta.get("title") or "")}),
                ):
                    keys = set().union(*(marks[kind].get(str(v), ()) for v in values if v))
                    if keys:
                        break
                if len(keys) != 1:
                    continue
                (key,) = keys
                for plex_file, _, _ in _plex_files([item], slot, section_tiers):
                    path = _local(config, plex_file, mounts)
                    st = _stat_info(path)
                    if st is None or _path_key(path) in seen:
                        continue
                    seen.add(_path_key(path))
                    media = _probe_inode(path, config)
                    mine = own.get(key)
                    found.append({
                        "key": key, "plex_key": f"S{slot[0]:02d}E{slot[1]:02d}", "matched_by": kind,
                        "path": str(path), "size": st.st_size, "minutes": _minutes(path, config),
                        "own_path": str(mine or ""), "own_minutes": _minutes(mine, config),
                        "audio": media["audio"], "embedded_subtitles": media["embedded_subtitles"],
                    })
    return sorted(found, key=lambda row: (row["key"], row["path"]))


_PLAIN_TITLE = re.compile(r"(?:第|episode|ep|e|#)?\d{1,4}(?:集|話|话|回)?")


def _minutes(path, config):
    try:
        return round(float(probe(path, config)["format"]["duration"]) / 60, 1) if path else None
    except (MediaError, OSError, KeyError, TypeError, ValueError):
        return None


def _scan_directories(config, collection, roots: list[Path], seed_paths: list[tuple[str, Path]]) -> list[Path]:
    """Collect candidate folders belonging to this work across naming schemes without scanning unrelated shows."""
    work = collection.get("work") or {}
    is_movie = work.get("kind") == "movie"
    target_seasons = {
        int(t["season"])
        for t in collection.get("targets") or ()
        if not is_movie and isinstance(t.get("season"), int)
    }
    dirs: list[Path] = []
    seen: set[str] = set()

    def add_dir(folder: Path):
        if folder.name == ".anime-bd-staging":
            return
        if not folder.is_dir() or folder.is_symlink():
            return
        try:
            resolved = folder.resolve()
        except OSError:
            return
        if not any(resolved == r or resolved.is_relative_to(r) for r in roots):
            return
        key = _path_key(resolved)
        if key not in seen:
            seen.add(key)
            dirs.append(folder)

    # 1. Version folders around every known managed / Plex file.
    for key, path in seed_paths:
        season = None if is_movie else season_of(key)
        for root in roots:
            try:
                if path.resolve().is_relative_to(root):
                    for folder in version_folders(path, season, root):
                        add_dir(folder)
            except OSError:
                continue
        add_dir(path.parent)

    # 2. Expected destination folders under both current and legacy naming rules.
    namings = [configured_naming(config), LEGACY_NAMING]
    sample_targets = []
    if is_movie:
        if collection.get("targets"):
            sample_targets.append(collection["targets"][0])
    else:
        seen_seasons: set[int] = set()
        for t in collection.get("targets") or ():
            s = t.get("season")
            if isinstance(s, int) and s not in seen_seasons:
                seen_seasons.add(s)
                sample_targets.append(t)
    for root in roots:
        for naming in namings:
            for target in sample_targets:
                try:
                    expected = plex_path(root, work, [target], ".mkv", naming)
                except MediaError:
                    continue
                season = None if is_movie else target.get("season")
                for folder in version_folders(expected, season, root):
                    add_dir(folder)

    # 3. Cross-naming show/movie folders matching provider tag or work titles in allowed roots.
    tags = _work_provider_tags(work)
    folded_titles = {
        fold_title(name) for name in work_names(work) if len(fold_title(name)) >= 2
    }
    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                continue
            if not _folder_matches_work(entry.name, work, tags, folded_titles):
                continue
            work_dir = Path(entry.path)
            add_dir(work_dir)
            if not is_movie:
                try:
                    sub_entries = sorted(os.scandir(work_dir), key=lambda e: e.name)
                except OSError:
                    continue
                for sub in sub_entries:
                    if sub.is_dir(follow_symlinks=False) and any(
                        _matches_season_dir(sub.name, s) for s in target_seasons
                    ):
                        add_dir(Path(sub.path))
    return dirs


def _infer_keys_for_file(path: Path, collection: dict) -> list[str]:
    keys = external_keys(path.name, collection, path.parent.name)
    if keys:
        return keys
    inferred, reason = source_keys(path.name, collection)
    if inferred and not str(reason).startswith("MAPPING"):
        return list(inferred)
    return []


def _map_remote_path(config: dict, raw_path: str) -> Path | None:
    if not raw_path:
        return None
    normalized = str(raw_path).replace("\\", "/")
    mappings = sorted(
        (m for m in config.get("path_mappings") or () if isinstance(m, dict) and m.get("remote") and m.get("local")),
        key=lambda m: len(str(m["remote"])),
        reverse=True,
    )
    for m in mappings:
        remote = str(m["remote"]).replace("\\", "/").rstrip("/")
        if normalized == remote:
            return Path(m["local"])
        if normalized.startswith(remote + "/"):
            rel = normalized[len(remote) + 1 :]
            return Path(m["local"]).joinpath(*pure_path(rel).parts)
    candidate = Path(raw_path)
    if candidate.exists():
        return candidate
    dl_root = config.get("download_root")
    if dl_root:
        name = pure_path(raw_path).name
        if name:
            joined = Path(dl_root) / name
            if joined.exists():
                return joined
    return None


def _seeding_index(
    data_dir,
    config: dict,
    siblings: set[str],
    managed: dict[str, dict],
    writes_by_dest: dict[str, dict],
):
    """Build inode and path lookup tables for files pinned by active/seeding downloads."""
    mode = config.get("mode", "demo")
    tpath = transfer_path(Path(data_dir), mode)
    inode_transfers: dict[tuple[int, int], list[str]] = defaultdict(list)
    path_transfers: dict[str, list[str]] = defaultdict(list)
    if not tpath.is_file():
        return inode_transfers, path_transfers

    referenced_tids = {
        rec["transfer_id"]
        for rec in managed.values()
        if rec.get("transfer_id")
    }
    active_rows = []
    try:
        with transfer_db(data_dir, mode) as conn:
            sibling_list = sorted(siblings)
            linked_tids: set[str] = set(referenced_tids)
            if sibling_list:
                marks = ",".join("?" for _ in sibling_list)
                linked_tids.update(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT transfer_id FROM links WHERE collection IN ({marks})",
                        sibling_list,
                    )
                )
            if not linked_tids:
                return inode_transfers, path_transfers
            tids = sorted(linked_tids)
            marks = ",".join("?" for _ in tids)
            rows = conn.execute(
                f"""SELECT t.id, t.title, t.status, t.retention_mode,
                           o.info, o.manifest, cs.transfer_id AS stopped
                    FROM transfers t
                    LEFT JOIN transfer_observations o ON o.transfer_id = t.id
                    LEFT JOIN controlled_stops cs ON cs.transfer_id = t.id
                    WHERE t.id IN ({marks}) AND t.status <> 'retired'""",
                tids,
            ).fetchall()
            for r in rows:
                status = str(r["status"] or "")
                retention = str(r["retention_mode"] or "")
                if r["stopped"] is not None or status == "paused_remote":
                    continue
                if status in _ACTIVE_TRANSFER_STATUSES or retention in ("keep_seeding", "seed_until"):
                    active_rows.append(dict(r))
    except sqlite3.Error:
        return inode_transfers, path_transfers

    if not active_rows:
        return inode_transfers, path_transfers

    active_by_id = {str(r["id"]): r for r in active_rows}

    def register_source(src: Path, label: str):
        st = _stat_info(src)
        if st is None:
            return
        pk = _path_key(src)
        if label not in path_transfers[pk]:
            path_transfers[pk].append(label)
        if st.st_ino:
            ikey = (st.st_dev, st.st_ino)
            if label not in inode_transfers[ikey]:
                inode_transfers[ikey].append(label)

    # 1. Sources recorded in ledger / writes pointing to active transfers or download dirs.
    dl_roots = [Path(r).resolve() for r in source_roots(data_dir, config) if r and Path(r).exists()]
    for rec in managed.values():
        tid = rec.get("transfer_id") or ""
        src = rec.get("source") or ""
        if tid in active_by_id and src:
            label = str(active_by_id[tid]["title"] or tid)
            register_source(Path(src), label)
    for w in writes_by_dest.values():
        src = w.get("source") or ""
        if not src:
            continue
        src_path = Path(src)
        if mode == "demo":
            for tid, row in active_by_id.items():
                dl_dir = (Path(data_dir) / "downloads" / tid).resolve()
                try:
                    if src_path.resolve().is_relative_to(dl_dir):
                        register_source(src_path, str(row["title"] or tid))
                except OSError:
                    continue

    # 2. Files inside active transfer folders (demo downloads/ or live observed paths).
    for tid, row in active_by_id.items():
        label = str(row["title"] or tid)
        if mode == "demo":
            pack = Path(data_dir) / "downloads" / tid
            if pack.is_dir() and not pack.is_symlink():
                for child in pack.rglob("*"):
                    if child.suffix.lower() in VIDEO_SUFFIXES:
                        register_source(child, label)
        else:
            info = json_dict(row.get("info"))
            manifest = []
            try:
                parsed = json.loads(row.get("manifest") or "[]")
                if isinstance(parsed, list):
                    manifest = parsed
            except (TypeError, ValueError):
                manifest = []
            content_raw = str(info.get("content_path") or "")
            save_raw = str(info.get("save_path") or "")
            mapped_content = _map_remote_path(config, content_raw) if content_raw else None
            mapped_save = _map_remote_path(config, save_raw) if save_raw else None
            if mapped_content and mapped_content.is_file():
                register_source(mapped_content, label)
            elif mapped_save and manifest:
                for entry in manifest:
                    rel = entry.get("name") if isinstance(entry, dict) else str(entry or "")
                    if not rel or Path(rel).suffix.lower() not in VIDEO_SUFFIXES:
                        continue
                    candidate = mapped_save.joinpath(*pure_path(rel).parts)
                    if any(candidate.resolve().is_relative_to(r) for r in dl_roots if candidate.exists()):
                        register_source(candidate, label)
            elif mapped_content and mapped_content.is_dir():
                for child in mapped_content.rglob("*"):
                    if child.suffix.lower() in VIDEO_SUFFIXES:
                        register_source(child, label)

    return inode_transfers, path_transfers


def _companion_subtitles(video: Path, folder_videos: list[str], recorded_sidecars: list[str]) -> list[dict]:
    """Find companion subtitles belonging strictly to `video`."""
    stems = sorted(
        {folded_path(Path(n).stem) for n in [*folder_videos, video.name]},
        key=len,
        reverse=True,
    )
    video_stem = folded_path(video.stem)
    found_paths: dict[str, Path] = {}

    for rec in recorded_sidecars:
        p = Path(rec)
        if _stat_info(p) is not None and p.suffix.lower() in SIDECARS:
            found_paths[_path_key(p)] = p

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
            name = entry.name
            suffix = Path(name).suffix.lower()
            if suffix not in SIDECARS:
                continue
            folded_name = folded_path(name)
            owner = next((s for s in stems if folded_name.startswith(s + ".")), None)
            if owner == video_stem:
                tail = folded_name[len(video_stem) + 1 : len(folded_name) - len(suffix)]
                if tail and tail.split(".", 1)[0].isdecimal():
                    continue
            elif not (is_sidecar_name(video.stem, name) or (owner is None and same_video_name(name, video))):
                continue
            p = Path(entry.path)
            found_paths.setdefault(_path_key(p), p)

    items = []
    for _, sub_path in sorted(found_paths.items(), key=lambda kv: str(kv[1])):
        st = _stat_info(sub_path)
        if st is None:
            continue
        sub_sig = None
        if st.st_size <= LIMIT_FILE:
            try:
                sub_sig = hashlib.sha256(sub_path.read_bytes()).hexdigest()
            except OSError:
                sub_sig = None
        if sub_sig is None:
            sub_sig = f"size:{st.st_size}:{sub_path.name}"
        items.append(
            {
                "path": str(sub_path),
                "name": sub_path.name,
                "language": language(sub_path.name),
                "size": st.st_size,
                "_sig": sub_sig,
                "_inode": _inode_key(st, _path_key(sub_path)),
                "unique": False,
            }
        )
    return items


def _mark_unique_subtitles(entries: list[dict]) -> bool:
    """Flag subtitles whose content does not appear on any other candidate in the group."""
    any_unique = False
    for idx, entry in enumerate(entries):
        other_sigs = {
            sub["_sig"]
            for j, other in enumerate(entries)
            if j != idx
            for sub in other["subtitles"]
        }
        other_inodes = {
            sub["_inode"]
            for j, other in enumerate(entries)
            if j != idx
            for sub in other["subtitles"]
        }
        for sub in entry["subtitles"]:
            is_unique = sub["_sig"] not in other_sigs and sub["_inode"] not in other_inodes
            sub["unique"] = is_unique
            if is_unique:
                any_unique = True
    return any_unique


def _audio_signature(streams: list[dict]) -> tuple[tuple[str, str, int, str], ...]:
    tracks = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        tracks.append(
            (
                (tags.get("language") or "und").strip().lower(),
                str(s.get("codec_name") or "").strip().lower(),
                int(s.get("channels") or 0),
                str(tags.get("title") or "").strip().casefold(),
            )
        )
    return tuple(tracks)


def _video_summary(streams: list[dict]) -> str:
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        return ""
    parts = []
    height = video.get("height")
    if height:
        parts.append(f"{height}p")
    codec = str(video.get("codec_name") or "").strip().upper()
    if codec:
        parts.append(codec)
    return " ".join(parts)


def _probe_inode(path: Path, config: dict) -> dict:
    try:
        streams = probe(path, config)["streams"]
    except (MediaError, OSError) as exc:
        msg = exc.message if isinstance(exc, MediaError) else "无法读取媒体轨道"
        return {
            "video": "",
            "audio": [],
            "embedded_subtitles": [],
            "audio_sig": None,
            "probe_error": msg,
        }
    described = describe_tracks(streams)
    return {
        "video": _video_summary(streams),
        "audio": described["audio"],
        "embedded_subtitles": described["subtitles"],
        "audio_sig": _audio_signature(streams),
        "probe_error": None,
    }


def _hash_cache_id(path: Path, st) -> str:
    return "sha256:" + token([_path_key(path), 0, st.st_ino, st.st_size, st.st_mtime_ns])


def _lookup_cached_sha256(data_dir, path: Path, st) -> str | None:
    identity = (str(path.resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    with publish._digests_lock:
        cached = publish._digests.get(identity)
        if cached is not None:
            publish._digests.move_to_end(identity)
            return cached
    cache_id = _hash_cache_id(path, st)
    try:
        with database(data_dir) as db:
            row = db.execute(
                "SELECT result FROM requests WHERE collection=? AND id=? AND state='done'",
                (_HASH_CACHE_COLLECTION, cache_id),
            ).fetchone()
        if row:
            payload = json_dict(row["result"])
            value = payload.get("sha256")
            if isinstance(value, str) and len(value) == 64:
                publish._remember(publish._digests, identity, value)
                return value
    except sqlite3.Error:
        pass
    return None


def _store_cached_sha256(data_dir, path: Path, st, value: str):
    try:
        after = path.stat(follow_symlinks=False)
    except OSError:
        return
    if (after.st_ino, after.st_size, after.st_mtime_ns) != (st.st_ino, st.st_size, st.st_mtime_ns):
        return
    identity = (str(path.resolve()), after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    publish._remember(publish._digests, identity, value)
    cache_id = _hash_cache_id(path, after)
    try:
        with database(data_dir) as db:
            db.execute(
                "INSERT OR REPLACE INTO requests(collection, id, state, result, updated) "
                "VALUES(?, ?, 'done', ?, ?)",
                (
                    _HASH_CACHE_COLLECTION,
                    cache_id,
                    json.dumps({"sha256": value}, separators=(",", ":")),
                    time.time(),
                ),
            )
    except sqlite3.Error:
        pass


def _verified_equivalent(path_a: Path, st_a, path_b: Path, st_b, verified_by_dest: dict) -> bool:
    """Check whether `verified` table or `publish._clones` already proves two files are byte-identical."""
    id_a = (str(path_a.resolve()), st_a.st_dev, st_a.st_ino, st_a.st_size, st_a.st_mtime_ns)
    id_b = (str(path_b.resolve()), st_b.st_dev, st_b.st_ino, st_b.st_size, st_b.st_mtime_ns)
    if publish._known_same(id_a, id_b) or publish._known_same(id_b, id_a):
        return True
    va = verified_by_dest.get(_path_key(path_a))
    vb = verified_by_dest.get(_path_key(path_b))
    tok_a = token([0, st_a.st_ino, st_a.st_size, st_a.st_mtime_ns])
    tok_b = token([0, st_b.st_ino, st_b.st_size, st_b.st_mtime_ns])
    if va and va[0] == tok_a and va[1] == id_b[0] and va[2] == tok_b:
        return True
    if vb and vb[0] == tok_b and vb[1] == id_a[0] and vb[2] == tok_a:
        return True
    if va and vb and va[0] == tok_a and vb[0] == tok_b and va[1] == vb[1] and va[2] == vb[2]:
        return True
    return False


def _reclaimable_for_clusters(inode_meta: dict, content_clusters: dict) -> int:
    """Compute exact reclaimable bytes accounting for intra-group and external hardlinks."""
    reclaimable = 0
    for inodes in content_clusters.values():
        if len(inodes) < 2:
            continue
        unshared = [ino for ino in inodes if inode_meta[ino]["external_links"] == 0]
        shared = [ino for ino in inodes if inode_meta[ino]["external_links"] > 0]
        if shared:
            reclaimable += sum(inode_meta[ino]["size"] for ino in unshared)
        elif len(unshared) > 1:
            reclaimable += sum(inode_meta[ino]["size"] for ino in unshared[1:])
    return reclaimable


def _classify_group(
    data_dir,
    config: dict,
    key: str,
    target: dict,
    candidates: list[Path],
    *,
    managed: dict[str, dict],
    writes_by_dest: dict[str, dict],
    verified_by_dest: dict[str, tuple[str, str, str]],
    plex_paths: set[str],
    seeding_inodes: dict[tuple[int, int], list[str]],
    seeding_paths: dict[str, list[str]],
    folder_video_cache: dict[str, list[str]],
    roots_str: list[str],
) -> tuple[dict | None, int, int]:
    """Classify one episode's candidate files. Returns (group_dict, computed_hashes, cached_hashes)."""
    stats: list[tuple[Path, str, os.stat_result, object]] = []
    for path in candidates:
        st = _stat_info(path)
        if st is None:
            continue
        pk = _path_key(path)
        stats.append((path, pk, st, _inode_key(st, pk)))
    if len(stats) < 2:
        return None, 0, 0

    # Stage 1: Group by (st_dev, st_ino) first.
    in_group_counts: dict[object, int] = defaultdict(int)
    inode_rep: dict[object, tuple[Path, os.stat_result]] = {}
    for path, _, st, ikey in stats:
        in_group_counts[ikey] += 1
        inode_rep.setdefault(ikey, (path, st))

    inode_meta = {}
    for ikey, (rep_path, rep_st) in inode_rep.items():
        external = max(0, int(rep_st.st_nlink) - in_group_counts[ikey])
        inode_meta[ikey] = {
            "path": rep_path,
            "st": rep_st,
            "size": int(rep_st.st_size),
            "nlink": int(rep_st.st_nlink),
            "in_group": in_group_counts[ikey],
            "external_links": external,
        }

    # Probe media tracks once per unique inode.
    media_by_inode = {
        ikey: _probe_inode(meta["path"], config) for ikey, meta in inode_meta.items()
    }

    # Stage 2/3: Lazy SHA-256 ONLY for same-size, different-inode candidates.
    hashed_count = 0
    cached_count = 0
    hash_by_inode: dict[object, tuple[str | None, str]] = {}
    content_key_by_inode: dict[object, object] = {}

    if len(inode_meta) == 1:
        only_inode = next(iter(inode_meta))
        hash_by_inode[only_inode] = (None, "skipped_hardlink")
        content_key_by_inode[only_inode] = ("inode", only_inode)
    else:
        by_size: dict[int, list[object]] = defaultdict(list)
        for ikey, meta in inode_meta.items():
            by_size[meta["size"]].append(ikey)
        for size, same_size_inodes in by_size.items():
            if len(same_size_inodes) == 1:
                only = same_size_inodes[0]
                hash_by_inode[only] = (None, "skipped_size")
                content_key_by_inode[only] = ("size", size, only)
                continue
            # Check verified/cached pairs first before any disk hash.
            resolved_sha: dict[object, tuple[str, str]] = {}
            for ikey in same_size_inodes:
                meta = inode_meta[ikey]
                cached = _lookup_cached_sha256(data_dir, meta["path"], meta["st"])
                if cached is not None:
                    resolved_sha[ikey] = (cached, "cached")
                    cached_count += 1
            # Propagate cached hash across verified-identical copies without hashing.
            for ikey in same_size_inodes:
                if ikey in resolved_sha:
                    continue
                meta_a = inode_meta[ikey]
                for other_key, (other_sha, _) in list(resolved_sha.items()):
                    meta_b = inode_meta[other_key]
                    if _verified_equivalent(
                        meta_a["path"], meta_a["st"], meta_b["path"], meta_b["st"], verified_by_dest
                    ):
                        resolved_sha[ikey] = (other_sha, "cached")
                        cached_count += 1
                        break
            # Check if all remaining unresolved inodes are verified-equivalent to each other.
            unresolved = [ikey for ikey in same_size_inodes if ikey not in resolved_sha]
            if unresolved and len(unresolved) == len(same_size_inodes):
                first = unresolved[0]
                m0 = inode_meta[first]
                if all(
                    _verified_equivalent(
                        m0["path"], m0["st"], inode_meta[u]["path"], inode_meta[u]["st"], verified_by_dest
                    )
                    for u in unresolved[1:]
                ):
                    for u in unresolved:
                        hash_by_inode[u] = (None, "cached")
                        content_key_by_inode[u] = ("verified_group", size, first)
                        cached_count += 1
                    continue
            # Compute SHA-256 lazily for remaining same-size, different-inode files.
            for ikey in same_size_inodes:
                if ikey in resolved_sha:
                    sha, status = resolved_sha[ikey]
                else:
                    meta = inode_meta[ikey]
                    sha = digest(meta["path"])
                    _store_cached_sha256(data_dir, meta["path"], meta["st"], sha)
                    status = "computed"
                    hashed_count += 1
                hash_by_inode[ikey] = (sha, status)
                content_key_by_inode[ikey] = ("sha256", sha)

    # Assemble per-file records with managed status, subtitles, audio, and seeding status.
    entries = []
    for path, pk, st, ikey in stats:
        rec = managed.get(pk)
        write_rec = writes_by_dest.get(pk)
        is_managed = bool(rec or write_rec)
        tier = (rec.get("tier") if rec else "") or "unknown"
        if tier == "unknown":
            inferred_tier = classify_source_text(str(path), roots=roots_str)
            tier = {"bd": "bdrip"}.get(inferred_tier, inferred_tier) or "unknown"
        release_group = (rec.get("release_group") if rec else "") or next(
            iter(credited_groups(path.name)), ""
        )
        parent_key = _path_key(path.parent)
        if parent_key not in folder_video_cache:
            try:
                folder_video_cache[parent_key] = [
                    e.name
                    for e in os.scandir(path.parent)
                    if e.is_file(follow_symlinks=False)
                    and Path(e.name).suffix.lower() in VIDEO_SUFFIXES
                ]
            except OSError:
                folder_video_cache[parent_key] = [path.name]
        subs = _companion_subtitles(
            path,
            folder_video_cache[parent_key],
            rec.get("sidecars", []) if rec else [],
        )
        seed_labels = list(
            dict.fromkeys(
                [
                    *seeding_paths.get(pk, ()),
                    *(seeding_inodes.get((st.st_dev, st.st_ino), ()) if st.st_ino else ()),
                ]
            )
        )
        media_info = media_by_inode[ikey]
        sha, hash_status = hash_by_inode[ikey]
        entries.append(
            {
                "path": str(path),
                "name": path.name,
                "size": int(st.st_size),
                "inode": _inode_label(st),
                "inode_group": 0,
                "nlink": int(st.st_nlink),
                "external_links": inode_meta[ikey]["external_links"],
                "managed": is_managed,
                "collection_id": rec.get("collection_id") if rec else None,
                "via_plex": pk in plex_paths,
                "tier": tier,
                "release_group": release_group,
                "video": media_info["video"],
                "audio": list(media_info["audio"]),
                "embedded_subtitles": list(media_info["embedded_subtitles"]),
                "subtitles": subs,
                "seeding": bool(seed_labels),
                "seeding_transfers": seed_labels,
                "sha256": sha,
                "hash_status": hash_status,
                "probe_error": media_info["probe_error"],
                "_inode_key": ikey,
            }
        )

    # Sort deterministically: managed first, then size desc, then path.
    entries.sort(key=lambda e: (not e["managed"], -e["size"], e["path"]))
    inode_numbers: dict[object, int] = {}
    for entry in entries:
        ikey = entry["_inode_key"]
        if ikey not in inode_numbers:
            inode_numbers[ikey] = len(inode_numbers) + 1
        entry["inode_group"] = inode_numbers[ikey]

    has_unique_subtitles = _mark_unique_subtitles(entries)

    # Classification & reclaimable space.
    content_clusters: dict[object, list[object]] = defaultdict(list)
    for ikey, ckey in content_key_by_inode.items():
        content_clusters[ckey].append(ikey)

    if len(inode_meta) == 1:
        kind = "hardlink"
    elif len(content_clusters) == 1:
        kind = "duplicate"
    else:
        kind = "version"

    physical_bytes = sum(meta["size"] for meta in inode_meta.values())
    reclaimable_bytes = 0 if kind == "hardlink" else _reclaimable_for_clusters(inode_meta, content_clusters)

    # Explicit auto-clean blockers.
    blockers: list[dict] = []
    if kind == "hardlink":
        blockers.append(
            {
                "code": "hardlink_only",
                "message": "均为同一文件的硬链接，删除链接不会释放磁盘空间",
            }
        )
    if kind == "version":
        blockers.append(
            {
                "code": "different_versions",
                "message": "文件内容不同，属于多版本，需人工核对后决定保留哪一份",
            }
        )
    probed_audio = {
        info["audio_sig"]
        for info in media_by_inode.values()
        if info["audio_sig"] is not None
    }
    if len(probed_audio) > 1:
        blockers.append(
            {
                "code": "different_audio",
                "message": "不同文件的音轨配置不一致，自动清理可能丢失独有音轨",
            }
        )
    if has_unique_subtitles:
        blockers.append(
            {
                "code": "unique_subtitles",
                "message": "存在独有外挂字幕，删除对应副本会丢失字幕",
            }
        )
    if any(e["seeding"] for e in entries):
        blockers.append(
            {
                "code": "active_seeding",
                "message": "存在正在做种或未清理的下载任务共用该文件，停止做种前不可自动清理",
            }
        )
    elif kind == "duplicate" and reclaimable_bytes == 0 and any(
        e["external_links"] > 0 for e in entries
    ):
        blockers.append(
            {
                "code": "external_hardlink",
                "message": "所有副本均存在组外硬链接，移除不会释放磁盘空间",
            }
        )

    # Strip internal helper keys.
    public_files = []
    for entry in entries:
        clean_subs = [
            {k: v for k, v in sub.items() if not k.startswith("_")}
            for sub in entry["subtitles"]
        ]
        public_files.append(
            {
                **{k: v for k, v in entry.items() if not k.startswith("_")},
                "subtitles": clean_subs,
            }
        )

    group = {
        "key": key,
        "season": target.get("season"),
        "episode": target.get("episode"),
        "kind": kind,
        "physical_bytes": physical_bytes,
        "reclaimable_bytes": reclaimable_bytes,
        "auto_clean_safe": not blockers,
        "blockers": blockers,
        "files": public_files,
    }
    return group, hashed_count, cached_count


def inspect(data_dir, config: dict, collection: dict) -> dict:
    """Read-only cross-naming duplicate audit for one collection."""
    work = collection.get("work") or {}
    targets = [t for t in collection.get("targets") or () if isinstance(t, dict) and t.get("key")]
    target_by_key = {str(t["key"]): t for t in targets}
    target_order = [str(t["key"]) for t in targets]

    siblings, extra_roots = _work_collections(data_dir, collection)
    roots = _allowed_roots(config, collection, extra_roots)
    roots_str = [str(r) for r in roots]

    managed, ledger_by_key, writes_by_dest, verified_by_dest = _load_ledger_records(data_dir, siblings)
    plex_by_key = _load_plex_candidates(data_dir, config, collection)
    seeding_inodes, seeding_paths = _seeding_index(
        data_dir, config, siblings, managed, writes_by_dest
    )

    candidates_by_key: dict[str, dict[str, Path]] = defaultdict(dict)
    plex_paths: set[str] = set()
    seed_paths: list[tuple[str, Path]] = []

    def add_candidate(ep_key: str, path: Path):
        if ep_key not in target_by_key:
            return
        if _stat_info(path) is None:
            return
        pk = _path_key(path)
        if pk not in candidates_by_key[ep_key]:
            candidates_by_key[ep_key][pk] = path
            seed_paths.append((ep_key, path))

    # 1. Known ledger files for sibling collections.
    for ep_key, paths in ledger_by_key.items():
        for path in paths:
            add_candidate(ep_key, path)

    # 2. Report destinations (in case a published row isn't in episode_versions yet).
    for row in (collection.get("report") or {}).get("rows") or ():
        if isinstance(row, dict) and row.get("key") and row.get("destination"):
            add_candidate(str(row["key"]), Path(row["destination"]))

    # 3. Plex-reported files for this work.
    for ep_key, paths in plex_by_key.items():
        for path in paths:
            if _stat_info(path) is not None:
                plex_paths.add(_path_key(path))
                add_candidate(ep_key, path)

    # 4. Scan work directories across naming schemes for unmanaged / cross-naming files.
    scan_dirs = _scan_directories(config, collection, roots, seed_paths)
    for folder in scan_dirs:
        try:
            dir_entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in dir_entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            if Path(entry.name).suffix.lower() not in VIDEO_SUFFIXES:
                continue
            path = Path(entry.path)
            pk = _path_key(path)
            if pk in managed and managed[pk].get("target"):
                add_candidate(managed[pk]["target"], path)
                continue
            for ep_key in _infer_keys_for_file(path, collection):
                add_candidate(ep_key, path)

    groups = []
    total_hashed = 0
    total_cached = 0
    folder_video_cache: dict[str, list[str]] = {}
    for ep_key in target_order:
        files = list(candidates_by_key.get(ep_key, {}).values())
        # 一集分成几段时，后面几段不是另一个版本。
        segments = tails(files)
        files = [f for f in files if f not in segments]
        if len(files) < 2:
            continue
        group, hashed, cached = _classify_group(
            data_dir,
            config,
            ep_key,
            target_by_key[ep_key],
            files,
            managed=managed,
            writes_by_dest=writes_by_dest,
            verified_by_dest=verified_by_dest,
            plex_paths=plex_paths,
            seeding_inodes=seeding_inodes,
            seeding_paths=seeding_paths,
            folder_video_cache=folder_video_cache,
            roots_str=roots_str,
        )
        total_hashed += hashed
        total_cached += cached
        if group is not None:
            groups.append(group)

    summary = {
        "scanned_episodes": len(target_order),
        "groups": len(groups),
        "hardlink_groups": sum(g["kind"] == "hardlink" for g in groups),
        "duplicate_groups": sum(g["kind"] == "duplicate" for g in groups),
        "version_groups": sum(g["kind"] == "version" for g in groups),
        "blocked_groups": sum(not g["auto_clean_safe"] for g in groups),
        "reclaimable_bytes": sum(g["reclaimable_bytes"] for g in groups),
        "hashed_files": total_hashed,
        "cached_hashes": total_cached,
    }
    return {
        "collection_id": str(collection["id"]),
        "read_only": True,
        "work": {
            "provider": str(work.get("provider") or ""),
            "kind": str(work.get("kind") or ""),
            "source_id": str(work.get("source_id") or ""),
            "title": str(work.get("title") or ""),
        },
        "summary": summary,
        "groups": groups,
        "renumbered": _renumbered(
            data_dir, config, collection,
            {key: next(iter(paths.values())) for key, paths in candidates_by_key.items() if paths},
        ),
    }


def inspect_collection(library, cid: str) -> dict:
    """Inspect one collection on demand via a Library instance."""
    c = library.collection(cid)
    return inspect(library.folder, library._config_for(c), c)


def inspect_library(library) -> list[dict]:
    """Inspect all listed collections on demand (read-only)."""
    results = []
    for c in library.listed():
        audit = inspect(library.folder, library._config_for(c), c)
        if audit["groups"] or audit["renumbered"]:
            results.append(audit)
    return results
