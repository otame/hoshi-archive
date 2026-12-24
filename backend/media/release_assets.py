"""Associate a torrent's subtitle files to its videos and plan Plex companion assets."""

import re
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath

from ..bd_structure import in_specials_directory, seasons_in
from .arc_mapping import resolve_subtitle_key, same_arc_folder
from .core import (
    MediaError,
    classify,
    classify_in,
    clean_segment,
    confined,
    source_keys,
    stamp,
    token,
    transfer_continuations,
)
from .naming import LEGACY_NAMING, show_folder

SIDECARS = {".ass", ".ssa", ".srt", ".vtt", ".smi", ".sup", ".idx", ".sub"}


def _name_key(value):
    # Zero padding does not change a name: "Show - 1.chs.ass" is for "Show - 01.mkv".
    return re.sub(r"(?<!\d)0+(?=\d)", "", value.casefold())


def same_video_name(name, video):
    value, stem = _name_key(Path(name).stem), _name_key(video.stem)
    if value == stem:
        return True
    # "Show - 1.5" is a recap episode, not a language track of "Show - 01".
    return value.startswith(stem + ".") and not re.match(
        r"\d+(?:\.|$)", value[len(stem) + 1 :]
    )


def association(
    label, videos, collection, *, release="", continuations=None, arc_plan=None
):
    """Use only the videos in this transfer, with explicit season/episode scope.

    ``continuations`` are the transfer's ``season_continuations``: an "S2" subtitle
    then follows its "S2" video into the selected season it continues.
    """
    continuations = continuations or {}
    rel = PurePosixPath(label.replace("\\", "/"))
    # A confirmed S00 mapping or extra can sit under a regular season's folder.
    # A same-directory sidecar follows that exact video, never its local number.
    neighbors = {
        (path, key) for path, key, name in videos
        if (key is None or key.startswith("S00"))
        and (video := PurePosixPath(name.replace("\\", "/"))).parent == rel.parent
        and same_video_name(rel.name, video)
    }
    if neighbors:
        paths = {path for path, _ in neighbors}
        return next(iter(paths)) if len(paths) == 1 else None
    season_hints = [hints for part in rel.parts if (hints := seasons_in(part))]
    seasons = set.intersection(*season_hints) if season_hints else set()
    if season_hints and not seasons:
        return None
    seasons |= {continuations[s][0] for s in seasons if s in continuations}
    include_specials = any(t.get("season") == 0 for t in collection["targets"])
    subtitle_as_video = str(rel.with_suffix(".mkv"))
    is_extra = classify_in(collection, subtitle_as_video) == "extra"
    # Leftover SP videos only become extras after the whole pack is mapped.
    # Only consider companions beside them or in their sidecar folders.
    if include_specials and not is_extra and in_specials_directory(rel):
        folders = {rel.parent}
        if rel.parent.name.casefold() in {"audio", "subs", "subtitles"}:
            folders.add(rel.parent.parent)
        for _, key, name in videos:
            if key is None:
                video = PurePosixPath(name.replace("\\", "/"))
                if video.parent in folders and same_video_name(rel.name, video):
                    is_extra = True
                    break
    # If a user manually mapped an extra-named video to an episode, still allow its
    # same-stem companion subtitles/audio to associate with that overridden video.
    if is_extra:
        overridden = {
            path
            for path, key, name in videos
            if key is not None
            and classify_in(collection, name) == "extra"
            and same_video_name(rel.name, PurePosixPath(name))
        }
        if len(overridden) > 1:
            neighbors = {
                path
                for path, key, name in videos
                if path in overridden
                and PurePosixPath(name.replace("\\", "/")).parent == rel.parent
            }
            overridden = neighbors or overridden
        if len(overridden) == 1:
            return next(iter(overridden))
    special_only = (
        include_specials
        and not is_extra
        and classify(subtitle_as_video, None, collection.get("work")) == "extra"
    )
    candidates = [
        (path, key, name)
        for path, key, name in videos
        if (key is None) == is_extra
        and (not special_only or key and key.startswith("S00"))
        and (
            not seasons
            or (
                key is None
                and extra_season(
                    collection, name, release, continuations=continuations
                )
                in seasons
            )
            or (
                key is None
                and len(seasons) > 1
                and PurePosixPath(name).parent == rel.parent
            )
            or key == "movie"
            or (key is not None and int(key[1:].split("E")[0]) in seasons)
        )
    ]
    arc_key = None
    if not is_extra and not seasons:
        resolved_key, _, _ = resolve_subtitle_key(
            str(rel), collection, arc_plan=arc_plan, release=release
        )
        if resolved_key:
            arc_key = resolved_key
            # Never allow a subtitle inside a resolved arc directory (e.g. a paused or
            # ignored duplicate arc) to bleed onto a video from another arc folder.
            candidates = [
                c
                for c in candidates
                if c[1] == arc_key and same_arc_folder(str(rel), c[2])
            ]
    exact = {
        path
        for path, _, name in candidates
        if same_video_name(rel.name, PurePosixPath(name))
    }
    if len(exact) > 1:
        neighbors = {
            path
            for path, _, name in candidates
            if path in exact and PurePosixPath(name).parent == rel.parent
        }
        exact = neighbors or exact
    if exact:
        return next(iter(exact)) if len(exact) == 1 else None
    if is_extra:
        return None
    keys, _ = source_keys(
        rel, collection, release=release, continuations=continuations
    )
    if not keys and arc_key:
        keys = [arc_key]
    options = {path for path, key, _ in candidates if key in keys}
    return next(iter(options)) if len(options) == 1 else None


def indexed_subtitles(
    assets, found, roots, collection, *, extra_videos, arc_plans=None
):
    videos = defaultdict(list)
    for key, items in found.items():
        for item in items:
            videos[item["asset"].get("transfer_id")].append(
                (item["path"], key, item["relative"])
            )
    for a in assets:
        rel = a.get("relative") or Path(a["path"]).name
        path = Path(a["path"])
        if (a.get("transfer_id"), rel) in extra_videos and not any(
            path == known for known, _, _ in videos[a.get("transfer_id")]
        ):
            videos[a.get("transfer_id")].append((path, None, rel))
    assigned = defaultdict(dict)
    continuations = transfer_continuations(assets, collection)
    for a in assets:
        path = Path(a["path"])
        if path.suffix.lower() not in SIDECARS or not a.get("complete", True):
            continue
        rel = a.get("relative") or path.name
        dest = association(
            rel,
            videos[a.get("transfer_id")],
            collection,
            release=a.get("release", ""),
            continuations=continuations.get(a.get("transfer_id")),
            arc_plan=(arc_plans or {}).get(a.get("transfer_id")),
        )
        if dest is not None:
            try:
                path = confined(path, roots)
            except MediaError:
                continue
            if path.is_file() and (
                a.get("size") is None or path.stat().st_size == a["size"]
            ):
                assigned[dest][path] = rel
    return assigned, videos


def file_operation(key, kind, src, dst):
    return dict(
        key=key, kind=kind, source=str(src), destination=str(dst), stamp=stamp(src)
    )


def written_suffix(item, chosen=False):
    """What a subtitle's file name ends with in the library; the chosen Chinese one is ".zh"."""
    lang, label = item.get("language") or "und", item.get("label", "")
    code = {"zh-Hans": "zh", "zh-Hant": "chi", "zh": "zho"}.get(lang, lang)
    if chosen and lang.startswith("zh"):
        code = "zh"
    note = ".forced" if re.search(r"forced|强制|強制", label, re.I) else ""
    if not note and re.search(r"\b(SDH|CC)\b", label, re.I):
        note = ".sdh"
    return f".{code}{note}{Path(item['path']).suffix.lower()}"


def sidecar_files(dest, key, options, chosen, kind="subtitle"):
    """Keep the preferred legacy .zh path and give every additional language its own file."""
    source = [
        o
        for o in options
        if o.get("path")
        and o.get("source") in {"sidecar", "bundled"}
        and not o.get("needs_assignment")
        and o.get("trusted")
    ]
    if chosen and chosen.get("path"):
        source.insert(0, chosen)
    seen, taken = set(), set()
    vobsub_stems = {}
    files = []
    for item in source:
        path = Path(item["path"])
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        label = item.get("label", "")
        ext = path.suffix.lower()
        end = written_suffix(item, chosen and item["id"] == chosen["id"])
        if ext in {".idx", ".sub"}:
            # Keep a VobSub .idx/.sub pair under the exact same stem & directory.
            pair_key = (
                str(PurePosixPath(str(label or path.name).replace("\\", "/")).with_suffix("")).casefold(),
                end.removesuffix(ext),
            )
            if pair_key in vobsub_stems:
                side = vobsub_stems[pair_key].with_suffix(ext)
            else:
                side = dest.with_name(dest.stem + end)
                if side in taken or side.with_suffix(".sub" if ext == ".idx" else ".idx") in taken:
                    side = dest.parent / "Subs" / side.name
                if side in taken or side.with_suffix(".sub" if ext == ".idx" else ".idx") in taken:
                    side = (
                        dest.parent
                        / "Subtitles"
                        / (dest.stem + "." + token(pair_key)[:8] + end)
                    )
                vobsub_stems[pair_key] = side
        else:
            side = dest.with_name(dest.stem + end)
            if side in taken:
                side = dest.parent / "Subs" / side.name
            if side in taken:
                # Additional same-language editions still belong to this episode.
                side = (
                    dest.parent
                    / "Subtitles"
                    / (dest.stem + "." + token(item["id"])[:8] + end)
                )
        taken.add(side)
        files.append(file_operation(key, kind, path, side))
    return files


def extra_season(
    collection, relative="", release="", transfer_seasons=None, continuations=None
):
    """Return a proven target season, including zero; shared extras have no season.

    With the release's ``season_continuations``, an "S2" bonus of a pack that numbers
    one long season as S1 and S2 belongs to that season.
    """
    if collection["work"]["kind"] != "tv":
        return None
    selected = {
        t["season"] for t in collection["targets"] if t.get("season") is not None
    }
    parts = PurePosixPath(str(relative).replace("\\", "/")).parts
    scopes = [
        hints
        for part in (*parts, release or "")
        if (hints := seasons_in(unicodedata.normalize("NFKC", part)))
    ]
    # An S01-S02 pack with one selected season still contains show-level extras.
    possible = set.intersection(*scopes) if scopes else (transfer_seasons or selected)
    if continuations:
        possible = {continuations.get(s, (s, 0))[0] for s in possible}
    if len(possible) == 1:
        season = next(iter(possible))
        if season in selected:
            return season
    return None


def other_folder(root, collection, season, naming=None):
    targets = collection["targets"]
    if not targets:
        raise MediaError("TARGET_OUTSIDE", "片单没有目标剧集")
    naming = naming or LEGACY_NAMING
    if collection["work"]["kind"] == "movie":
        folder = naming.folder or show_folder(
            collection["work"], naming.movie_folder_format
        )
        return Path(root) / folder / "Other"
    show = Path(root) / (
        naming.folder or show_folder(collection["work"], naming.folder_format)
    )
    return (show / f"S{season:02d}" if season is not None else show) / "Other"


def colliding_extra_path(destination, season, source):
    label = f"S{season:02d}" if season is not None else "Extra"
    return destination.with_name(
        f"{destination.stem} - {label}-{token(str(source))[:10]}{destination.suffix}"
    )


def extra_destination(folder, season, rel, source, owners, previous):
    if source in previous:
        return previous[source]
    path = PurePosixPath(rel.replace("\\", "/"))
    dest = folder / (clean_segment(path.stem) + path.suffix.lower())
    stem = dest.stem.casefold()
    if stem in owners and owners[stem] != source:
        dest = colliding_extra_path(dest, season, source)
        stem = dest.stem.casefold()
        if stem in owners and owners[stem] != source:
            raise MediaError("TARGET_CONFLICT", "特典的备用名称已被其他文件占用")
    owners[stem] = source
    return dest
