"""Plan destinations and retirements for extras and loose subtitles."""

import os
import re
from collections import defaultdict
from pathlib import Path

from ..bd_structure import (
    seasons_in,
    titles_of,
)
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    classify_in,
    clean_segment,
    confined,
    folded_path,
    issue,
    stamp,
    token,
    transfer_continuations,
)
from .mux_publish import mux_status
from .publish import (
    _path_key,
    _validate_destination,
    same_content,
)
from .release_assets import (
    SIDECARS,
    extra_destination,
    extra_season,
    file_operation,
    other_folder,
    same_video_name,
    sidecar_files,
)
from .replace import (
    doomed_extras,
    outside_film_extras,
    outside_season_extras,
    season_of,
    version_folders,
)
from .source_files import file_not_ready, nearby_subtitles
from .subtitles import (
    database,
)


def _extra_names(db, folder):
    # Keep reservations as well as the exact casing of already published names.
    prefix = _path_key(folder) + os.sep
    written = {
        path: Path(source)
        for path, source in db.execute(
            "SELECT dest,source FROM writes WHERE dest>=? AND dest<?",
            (prefix, prefix + "\U0010ffff"),
        )
    }
    owners = {
        Path(path).stem: source
        for path, source in written.items()
        if Path(path).parent == Path(prefix) and Path(path).suffix in VIDEO_SUFFIXES
    }
    previous = {}
    if folder.is_dir():
        for path in folder.iterdir():
            owner = written.get(_path_key(path))
            if path.suffix.lower() in VIDEO_SUFFIXES:
                owners[folded_path(path.stem)] = owner
            if owner is not None and not path.is_symlink() and path.is_file():
                previous[owner] = path
        loose = folder / "Subtitles"
        if loose.is_dir() and not loose.is_symlink():
            for path in loose.iterdir():
                owner = written.get(_path_key(path))
                if owner is not None and not path.is_symlink() and path.is_file():
                    previous[owner] = path
    return owners, previous


def _extra_video_operation(db, key, src, dst, audio, info, doomed):
    mkv = dst.with_suffix(".mkv")
    if (
        not audio
        and not db.execute(
            "SELECT 1 FROM episode_mux WHERE dest=? AND source=? LIMIT 1",
            (_path_key(mkv), str(src)),
        ).fetchone()
    ):
        return file_operation(key, "extra", src, dst)
    if audio:
        info["external_audio"] = [a["relative"] for a in audio]
        if any(a.get("error") or not a.get("stamp") for a in audio):
            raise MediaError(
                "AUDIO_FILE_UNAVAILABLE", "请等待特典外挂音频下载完整或检查文件路径"
            )
    summary = None if str(mkv) in doomed else mux_status(db, None, src, mkv, audio)
    if not summary and not audio:
        raise MediaError("AUDIO_FILE_UNAVAILABLE", "需要原有外挂音频才能重新生成此特典")
    op = file_operation(key, "extra", src, mkv)
    op.update(audio=audio, mode="existing" if summary else "mux")
    if summary:
        info["audio_mux"] = summary
    # Look up the original reservation even when a crash already installed the
    # MKV or removed the old file before committing the write receipts.
    old = dst if dst != mkv else dst.with_suffix(src.suffix.lower())
    if (
        old != mkv
        and db.execute(
            "SELECT 1 FROM writes WHERE dest=? AND source=? AND phase='done'",
            (_path_key(old), str(src)),
        ).fetchone()
    ):
        op["prior_video"] = {
            "path": str(old),
            "stamp": stamp(old) if old.exists() else None,
        }
        op["mode"] = "mux"
    return op


def extra_video_ids(extras):
    return {
        (item.get("transfer_id"), item["relative"])
        for item in extras
        if item["type"] == "extra"
    }


def _index_extra_assets(assets, collection, extra_videos):
    """Assets by ``(transfer, relative path)``, with the seasons each transfer's videos
    name and each transfer's release title."""
    by_rel = defaultdict(list)
    transfer_seasons = defaultdict(set)
    releases = {}
    for a in assets:
        transfer = a.get("transfer_id")
        relative = a.get("relative") or Path(a["path"]).name
        by_rel[(transfer, relative)].append(a)
        if transfer is not None:
            if a.get("release"):
                releases[transfer] = a["release"]
            if (
                (transfer, relative) not in extra_videos
                and classify_in(collection, relative) == "video"
            ):
                transfer_seasons[transfer].update(seasons_in(relative))
    return by_rel, transfer_seasons, releases


def _check_extra_targets(entries, doomed):
    """A destination that holds other content and is not cleared first is a conflict."""
    for entry in entries:
        target = Path(entry["destination"])
        if (
            target.exists()
            and str(target) not in doomed
            and "audio" not in entry
            and not same_content(Path(entry["source"]), target)
        ):
            raise MediaError("TARGET_CONFLICT", "附属文件的目标位置已有其他内容")


class _ExtrasPlanner:
    """Where one plan puts a collection's extras and loose subtitles.

    It remembers the Other folder of each season with the names already taken there,
    the seasons each source was published to before, and the loose subtitle names
    handed out so far.
    """

    def __init__(self, db, ctx, assets, extras, doomed, swept_sources, cleanup):
        self.db, self.collection, self.naming = db, ctx.collection, ctx.naming
        self.roots, self.root = ctx.roots, ctx.root
        self.indexed, self.audio_index, self.bundles = ctx.indexed, ctx.audio_index, ctx.bundles
        self.doomed, self.swept_sources = doomed, swept_sources
        self.retiring = {(t, s) for o, t, s in cleanup if o == ctx.cid}
        self.continuations = transfer_continuations(assets, ctx.collection)
        self.by_rel, self.transfer_seasons, self.releases = _index_extra_assets(
            assets, ctx.collection, extra_video_ids(extras)
        )
        self.folders = {}
        self.published_seasons = defaultdict(set)
        self.matched_subs = {p for group in ctx.indexed.values() for p in group}
        self.loose_subtitles = {}
        self.ignored = ctx.ignored_extras
        self.held = {(h["transfer_id"], h["relative"]) for h in ctx.held_subtitles}

    def location(self, season):
        """The season's Other folder, the names taken in it, and this collection's
        files already published there by source."""
        if season not in self.folders:
            folder = other_folder(self.root, self.collection, season, self.naming)
            _validate_destination(folder, self.root)
            owners, previous = _extra_names(self.db, folder)
            if self.doomed:
                previous = {
                    s: p for s, p in previous.items() if str(p) not in self.doomed
                }
                for path in self.doomed:
                    gone = Path(path)
                    if gone.parent == folder:
                        owners.pop(folded_path(gone.stem), None)
            self.folders[season] = (folder, owners, previous)
            for source in self.folders[season][2]:
                self.published_seasons[source].add(season)
        return self.folders[season]

    def load_published_folders(self):
        # A shared transfer can belong to several orders. A previously registered
        # source must not be written again just because another order implies a season.
        series_other = other_folder(self.root, self.collection, None, self.naming)
        if not series_other.is_symlink() and series_other.is_dir():
            self.location(None)
        if self.collection["work"]["kind"] == "tv" and series_other.parent.is_dir():
            _validate_destination(series_other.parent, self.root)
            for child in series_other.parent.iterdir():
                other = child / "Other"
                if (
                    re.fullmatch(r"S(?:\d{2}|[1-9]\d{2,})", child.name)
                    and not child.is_symlink()
                    and not other.is_symlink()
                    and other.is_dir()
                ):
                    self.location(int(child.name[1:]))

    def destination_season(self, source, relative, transfer, release):
        """The season a source goes to; one it was published to before wins."""
        requested = extra_season(
            self.collection,
            relative,
            release,
            self.transfer_seasons.get(transfer),
            self.continuations.get(transfer),
        )
        already = self.published_seasons.get(source)
        if not already or requested in already:
            return requested
        if len(already) == 1:
            return next(iter(already))
        raise MediaError("TARGET_CONFLICT", "该附属文件已有多个入库位置，请核对媒体库")

    def _of_unplaced_video(self, transfer, relative):
        """A subtitle stays out with a video the user left out, or one that has no episode
        in this collection yet."""
        return (transfer, relative) in self.held or any(
            same_video_name(Path(relative).name, video)
            for video in self.ignored.get(transfer, ())
        )

    def loose_destination(self, folder, name, src):
        dst = folder / "Subtitles" / name
        other = self.loose_subtitles.get(_path_key(dst))
        if (other is not None and other != src) or (
            dst.exists() and not same_content(src, dst)
        ):
            # The .idx and .sub files of a VobSub pair must still have the same stem.
            suffix = token(str(src.with_suffix("")))[:10]
            dst = dst.with_name(f"{dst.stem}-{suffix}{dst.suffix}")
        self.loose_subtitles[_path_key(dst)] = src
        return dst

    def place_asset(self, info, asset, raw):
        """File operations that publish one extra or loose subtitle of a release.
        ``info`` (the extra's report entry) records where it goes."""
        rel = info["relative"]
        src = confined(raw, self.roots)
        if src in self.matched_subs or (
            info["type"] != "extra" and self._of_unplaced_video(asset.get("transfer_id"), rel)
        ):
            return []
        if str(src) in self.swept_sources:
            info.update(published=True, replaced=True)
            return []
        if file_not_ready(src, asset):
            raise MediaError("FILE_UNAVAILABLE", "等待下载附属文件就绪")
        key = "extra:" + token([asset.get("transfer_id"), rel])[:24]
        transfer = asset.get("transfer_id")
        season = self.destination_season(
            src, rel, transfer, asset.get("release") or self.releases.get(transfer)
        )
        if (transfer, season) in self.retiring:
            # Its pack is being replaced: do not take a name from the new pack.
            info.update(published=True, replaced=True)
            return []
        folder, owners, previous = self.location(season)
        if info["type"] == "extra":
            dst, entries = self._extra_video(info, key, src, folder, season, owners, previous)
        else:
            dst, entries = self._loose_subtitle(key, src, rel, raw, folder, previous)
        # The source tells this pack's file apart from a later pack's file
        # that ends up on the same path.
        info.update(
            destination=str(dst),
            published=False,
            extra_season=season,
            source=str(src),
        )
        _check_extra_targets(entries, self.doomed)
        info["published"] = all(
            Path(e["destination"]).is_file() and e.get("mode") != "mux" for e in entries
        )
        return entries

    def _extra_video(self, info, key, src, folder, season, owners, previous):
        """An extra video (remuxed with its external audio if any) and its subtitles."""
        dst = extra_destination(folder, season, info["relative"], src, owners, previous)
        video = _extra_video_operation(
            self.db, key, src, dst, self.audio_index.get(src, []), info, self.doomed
        )
        dst = Path(video["destination"])
        extrasubs = [
            *nearby_subtitles(
                src,
                self.roots,
                self.indexed.get(src),
                names=titles_of(self.collection["work"]),
            ),
            *({**s, "trusted": True} for s in self.bundles.get(src, [])),
        ]
        entries = [
            *sidecar_files(dst, key, extrasubs, None, "extra_subtitle"),
            video,
        ]
        return dst, entries

    def _loose_subtitle(self, key, src, rel, raw, folder, previous):
        # Keep unassigned subtitles away from the episode sidecars.
        name = (
            clean_segment(src.stem)
            + "-"
            + token(Path(rel).with_suffix("").as_posix())[:8]
            + raw.suffix.lower()
        )
        dst = previous.get(src) or self.loose_destination(folder, name, src)
        return dst, [file_operation(key, "extra_subtitle", src, dst)]

    def place_bundle_member(self, item):
        """Report entry and file operation of an archived subtitle that matched no
        video; ``None`` when it stays out of this plan."""
        member = Path(item["label"])
        origin = item["bundle_label"] + "/" + str(member.with_suffix(""))
        src = Path(item["path"])
        if str(src) in self.swept_sources or self._of_unplaced_video(
            item.get("bundle_transfer"), item["label"]
        ):
            return None
        name = (
            clean_segment(member.stem) + "-" + token(origin)[:8] + member.suffix.lower()
        )
        transfer = item.get("bundle_transfer")
        season = self.destination_season(
            src, origin, transfer, self.releases.get(transfer)
        )
        if (transfer, season) in self.retiring:
            return None
        folder, _, previous = self.location(season)
        dst = previous.get(src) or self.loose_destination(folder, name, src)
        entry = file_operation("extra:" + item["id"], "extra_subtitle", src, dst)
        extra = {
            "relative": origin + member.suffix,
            "type": "subtitle",
            "extra_season": season,
            "published": same_content(src, dst),
            "destination": str(dst),
            "source": str(src),
        }
        return extra, entry

    def plan(self, extras, files, issues):
        self.load_published_folders()
        for info in extras:
            rel = info["relative"]
            for asset in self.by_rel.get((info.get("transfer_id"), rel), []):
                raw = Path(asset["path"])
                if info["type"] != "extra" and raw.suffix.lower() not in SIDECARS:
                    continue
                try:
                    files.extend(self.place_asset(info, asset, raw))
                except (MediaError, OSError) as exc:
                    error = (
                        exc
                        if isinstance(exc, MediaError)
                        else MediaError("FILE_UNAVAILABLE", "附属文件读取失败")
                    )
                    issues.append(error.issue(relative=rel))
        for item in self.bundles.get(None, []):
            placed = self.place_bundle_member(item)
            if placed:
                extra, entry = placed
                extras.append(extra)
                files.append(entry)


def _film_extras(ctx, replacing):
    """Outside extras beside each old version of the movie that this plan replaces,
    whoever put that version there: only the new release stays."""
    clearing = defaultdict(set)
    for r in replacing.get("movie", ()):
        if r.get("subtitle"):
            continue
        for folder in version_folders(r["dest"], None, ctx.root):
            clearing[str(folder)].add(r["dest"])
    entries = []
    for folder, films in sorted(clearing.items()):
        found = outside_film_extras(
            ctx.data_dir, ctx.collection, folder, films, ctx.listings
        )
        if found or Path(folder) != ctx.film_home:
            entries.append({"folder": folder, "season": None, "files": found})
    return entries


def _outside_extras(data_dir, collection, replacing, listings):
    # Outside extras of a season go once all its outside episode files go in this plan.
    outside_by_season = defaultdict(set)
    for group in replacing.values():
        for r in group:
            if r.get("outside") and season_of(r["target"]) is not None:
                outside_by_season[(str(Path(r["dest"]).parent), season_of(r["target"]))].add(
                    r["dest"]
                )
    outside_extras = []
    for (folder, season), clearing in sorted(outside_by_season.items(), key=str):
        found = outside_season_extras(
            data_dir, collection, folder, season, clearing, listings
        )
        if found:
            outside_extras.append({"folder": folder, "season": season, "files": found})
    return outside_extras


def _leave_chosen(ctx, entries):
    """Take the old extras the user wants to keep out of the cleanup. The rest go with the
    identity they have now: one that changes later is not the file that was shown."""
    wanted = set(ctx.decisions.get("kept_extras") or ())
    found = []
    for entry in entries:
        kept = [p for p in entry["files"] if p in wanted]
        files = [p for p in entry["files"] if p not in wanted]
        ctx.kept_extras.extend([entry["season"], p] for p in kept)
        if files or not entry["files"]:
            found.append(
                {**entry, "files": files, "stamps": {p: token(stamp(p)) for p in files}}
            )
    return found


def retiring_extras(ctx, replacing):
    """Extras that go with the episodes this plan replaces: the doomed paths, the
    ``(collection, transfer, season)`` packs to clean up, and outside extras.
    A file the user chose to replace takes no extras with it."""
    replacing = {
        key: kept
        for key, group in replacing.items()
        if (kept := [r for r in group if not r.get("chosen")])
    }
    extra_doomed, extra_cleanup = doomed_extras(
        ctx.data_dir,
        ctx.cid,
        {
            (r["collection"], r["transfer_id"], season_of(r["target"]))
            for group in replacing.values()
            for r in group
            if r.get("collection") and r.get("transfer_id")
        },
        {
            r["version"]
            for group in replacing.values()
            for r in group
            if not r.get("outside") and r.get("version")
        },
    )
    outside_extras = [
        *_outside_extras(ctx.data_dir, ctx.collection, replacing, ctx.listings),
        *_film_extras(ctx, replacing),
    ]
    outside_extras = _leave_chosen(ctx, outside_extras)
    extra_doomed = extra_doomed | {p for e in outside_extras for p in e["files"]}
    return extra_doomed, extra_cleanup, outside_extras


def held_subtitles(assets, indexed, bundles, waiting):
    """Subtitles named after a video that has no episode in this collection yet. They wait
    for it; in Other nobody would find them again."""
    placed = {str(path) for group in indexed.values() for path in group}
    loose = [
        (a.get("transfer_id"), a.get("relative") or Path(a["path"]).name)
        for a in assets
        if Path(a["path"]).suffix.lower() in SIDECARS and str(a["path"]) not in placed
    ]
    loose += [(i.get("bundle_transfer"), i["label"]) for i in bundles.get(None, [])]
    found = []
    for transfer, relative in loose:
        for video, reason in waiting.get(transfer, ()):
            if same_video_name(Path(relative).name, video):
                found.append(
                    {
                        "transfer_id": transfer,
                        "relative": relative,
                        "video": str(video),
                        "reason": reason,
                    }
                )
                break
    return found


def add_extras(ctx, assets, extras, files, issues, swept_extras, doomed, cleanup):
    """Reuse names of doomed files and skip sources already swept or retiring."""
    if not extras and not ctx.bundles.get(None):
        return
    try:
        with database(ctx.data_dir) as db:
            planner = _ExtrasPlanner(db, ctx, assets, extras, doomed, swept_extras, cleanup)
            planner.plan(extras, files, issues)
    except (MediaError, OSError) as exc:
        issues.append(
            exc.issue()
            if isinstance(exc, MediaError)
            else issue("FILE_UNAVAILABLE", "特典目录读取失败")
        )
