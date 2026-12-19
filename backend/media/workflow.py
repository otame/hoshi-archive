"""Compute a side-effect-free library plan from individually mapped source files."""

import os
import re
import unicodedata
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from ..bd_structure import (
    episode_evidence,
    has_decimal_episode,
    in_specials_directory,
    seasons_in,
    titles_of,
)
from ..orders import follows_broadcast, group_of
from ..release_groups import credited_groups, preferred_name, same_group
from ..release_seasons import episode_matches
from . import rar
from .core import (
    VIDEO_SUFFIXES,
    MediaError,
    classify,
    classify_in,
    clean_segment,
    confined,
    episode_key,
    film_matches,
    infer_keys,
    legacy_stamp,
    plex_path,
    probe,
    source_keys,
    stamp,
    token,
    transfer_continuations,
)
from .decisions import (
    chosen_subtitle_id,
    is_hardsub_confirmed,
    is_waived,
    sanitize_subtitles,
)
from .episode_audio import indexed_audio
from .ledger import (
    _load_transfer_metadata,
    active_versions,
    candidate_version_id,
    classify_source_text,
    has_bd_or_disc_source,
    legacy_version_id,
    tier_rank,
)
from .movie_pack import sort_files
from .mux_publish import mux_status
from .naming import configured_naming, show_naming
from .publish import (
    _path_key,
    _validate_destination,
    library_root,
    order_allowed,
    plan_version,
    same_content,
    settings_stamp,
    source_roots,
    subtitle_owned,
)
from .release_assets import (
    SIDECARS,
    association,
    extra_destination,
    extra_season,
    file_operation,
    indexed_subtitles,
    other_folder,
    same_video_name,
    sidecar_files,
)
from .replace import (
    EXTRA_PREFIX,
    doomed_extras,
    film_subtitles,
    is_bd,
    outside_film_extras,
    outside_season_extras,
    plan_episode,
    plan_outside,
    replaced_items,
    season_of,
    sibling_collections,
    version_folders,
)
from .subtitles import (
    LIMIT_FILE,
    TEXT,
    allowed,
    bundle_key,
    database,
    fits_episode,
    import_subtitles,
    inspect_text,
    language,
    pool,
    purpose,
)


def issue(code, message, **context):
    return {"code": code, "message": message, **context}


@lru_cache(maxsize=1024)
def _text_candidate(name, path, signature, names=()):
    if signature[2] > LIMIT_FILE:
        raise MediaError("SUBTITLE_LIMIT", "单个字幕超过大小限制")
    return inspect_text(name, Path(path).read_bytes(), names)


def _track_language(title, tags):
    """The title names the language first; a bare "Chinese" in it or in the old ISO
    639-2 field ("chi") takes the script from an IETF tag ("zh-Hans") when one says it."""
    found = [
        language(value)
        for value in (
            title,
            tags.get("language_ietf") or tags.get("language-ietf"),
            tags.get("language"),
        )
        if value
    ]
    known = [lang for lang in found if lang != "und"]
    if not known:
        return "und"
    if known[0] == "zh":
        return next((lang for lang in known if lang.startswith("zh-")), "zh")
    return known[0]


def _with_track_languages(streams, path):
    """Add each MKV subtitle track's LanguageBCP47, which ffprobe leaves out, to the
    stream's tags. Streams and tracks are paired in order, and only when both list the
    same subtitle tracks with the same old language code."""
    if Path(path).suffix.lower() != ".mkv":
        return streams
    from .matroska import subtitle_languages

    try:
        tracks = subtitle_languages(str(path), tuple(stamp(path)))
    except OSError:
        return streams
    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not any(bcp47 for _, bcp47 in tracks) or len(tracks) != len(subtitles):
        return streams
    for stream, (legacy, _) in zip(subtitles, tracks):
        reported = str((stream.get("tags") or {}).get("language") or "und")
        if reported.casefold() != legacy.casefold():
            return streams
    extra = {id(s): bcp47 for s, (_, bcp47) in zip(subtitles, tracks) if bcp47}
    return [
        (
            {**s, "tags": {"language_ietf": extra[id(s)], **(s.get("tags") or {})}}
            if id(s) in extra
            else s
        )
        for s in streams
    ]


def _embedded(streams, names=()):
    options = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        title = tags.get("title", "")
        lang = _track_language(title, tags)
        kind = (
            "partial"
            if (s.get("disposition") or {}).get("forced")
            else purpose(title, names)
        )
        if kind == "unknown" and lang in ("zh-Hans", "zh-Hant"):
            kind = "dialogue"
        idx = str(s.get("index", ""))
        options.append(
            {
                "id": "track:" + idx,
                "source": "embedded",
                "label": title or f"内封轨 {idx}",
                "language": lang,
                "purpose": kind,
                "trusted": True,
                "format": s.get("codec_name"),
                "bitmap": s.get("codec_name")
                in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"},
            }
        )
    return options


def _nearby(path, roots, indexed=None, published_db=None, names=()):
    entries = dict(indexed or {})
    for folder in [path.parent, path.parent / "Subs", path.parent / "Subtitles"]:
        if not folder.is_dir() or not any(
            folder.resolve().is_relative_to(Path(r).resolve()) for r in roots if r
        ):
            continue
        for entry in folder.iterdir():
            if entry.suffix.lower() not in SIDECARS:
                continue
            if not same_video_name(entry.name, path):
                continue
            entry = confined(entry, roots)
            entries.setdefault(entry, entry.name)
    for entry, label in sorted(entries.items()):
        if not entry.is_file():
            continue
        if published_db:
            record = published_db.execute(
                "SELECT source FROM writes WHERE dest=? AND phase='done'",
                (_path_key(entry),),
            ).fetchone()
            if record and Path(record["source"]) != entry:
                label = "/".join(Path(record["source"]).parts[-2:])
        item = {"language": language(label), "purpose": purpose(label, names)}
        ext = entry.suffix.lower()
        if ext in TEXT:
            try:
                item.update(
                    _text_candidate(label, str(entry), tuple(stamp(entry)), names)
                )
            except MediaError as exc:
                item["invalid"] = exc.message
        else:
            with entry.open("rb") as stream:
                head = stream.read(16384)
            if ext in {".idx", ".sub", ".sup"}:
                item["bitmap"] = True
                if (
                    ext in {".idx", ".sub"}
                    and not entry.with_suffix(
                        ".sub" if ext == ".idx" else ".idx"
                    ).is_file()
                ):
                    item["invalid"] = "缺少配套的 VobSub 文件"
            if not head or ext == ".sup" and not head.startswith(b"PG"):
                item["invalid"] = "字幕格式不符或文件为空"
            elif ext == ".vtt" and not head.lstrip(b"\xef\xbb\xbf").startswith(
                b"WEBVTT"
            ):
                item["invalid"] = "WebVTT 字幕缺少文件头"
        for part in reversed(Path(label.replace("\\", "/")).parts):
            script = language(part)
            if script != "und":
                item["language"] = script
                break
        if item["purpose"] == "unknown" and (
            item["language"] in ("zh-Hans", "zh-Hant") or item.get("dialogue_timeline")
        ):
            item["purpose"] = "dialogue"
        yield {
            **item,
            "id": "sidecar:" + token(str(entry))[:20],
            "source": "sidecar",
            "label": label,
            "path": str(entry),
            "format": ext[1:],
            "trusted": True,
        }


def _collect_candidates(
    key,
    path,
    asset,
    media,
    loaded,
    roots,
    decisions,
    collection,
    indexed=None,
    published_db=None,
    version_id=None,
):
    work_titles = titles_of(collection["work"])
    options = [
        *_embedded(_with_track_languages(media["streams"], path), work_titles),
        *_nearby(path, roots, indexed, published_db, work_titles),
    ]
    seen = {o["id"] for o in options}
    selected_sub = chosen_subtitle_id(decisions, key, version_id=version_id)
    for original in loaded:
        if original["source"] == "bundled" and "bundle_transfer" in original:
            original = {**original, "trusted": True, "key": key}
            if original["purpose"] == "unknown" and (
                original["language"] in ("zh-Hans", "zh-Hant")
                or original.get("dialogue_timeline")
            ):
                original["purpose"] = "dialogue"
        reviewed = original.get("reviewed_for")
        if reviewed and (reviewed != key or selected_sub != original["id"]):
            continue
        bag_keys, _ = infer_keys(original["label"])
        if reviewed:
            bag_keys = [key]
        number_hint = original.get("episode_hint")
        if (
            not bag_keys
            and number_hint is not None
            and collection["work"]["kind"] == "tv"
            and follows_broadcast(collection)
        ):
            seasons = {
                t.get("season")
                for t in collection["targets"]
                if t.get("season") not in (None, 0)
            }
            if len(seasons) == 1 and film_matches(
                collection["work"], original["label"]
            ):
                # Scope candidate display to the matching episode. A number from
                # the archive alone never proves that two BD editions are timed alike.
                if key != f"S{next(iter(seasons)):02d}E{number_hint:02d}":
                    continue
        manual = original["id"] == selected_sub
        # Generic uploads are available for explicit assignment. Named episodes
        # and candidates scoped by a remote lookup cannot bleed into other rows.
        if (
            original.get("key")
            and original["key"] != key
            or bag_keys
            and key not in bag_keys
        ):
            continue
        if original["id"] in seen:
            continue
        item = dict(original)
        if item.get("remote_id"):
            options = [o for o in options if o["id"] != item["remote_id"]]
        elif any(o.get("remote_id") == item["id"] for o in options):
            continue
        same_release = same_video_name(item["label"], path)
        group = re.match(r"\[([^\]]+)\]", path.stem)
        publisher = str(item.get("attribution", ""))
        explicit_release = group and bool(
            re.search(
                r"(?:适配|对应|匹配|timed\s+for)\s*[:：]?\s*"
                + re.escape(group[1])
                + r"(?:\s*版|\b)",
                publisher,
                re.I,
            )
        )
        item["trusted"] = bool(
            item.get("trusted")
            or item.get("season_matched")
            or same_release
            or (bag_keys and explicit_release)
        )
        if not bag_keys and not item.get("key") and not same_release:
            item["needs_assignment"] = not manual
        options.append(item)
        seen.add(item["id"])
    try:
        duration = float(media["format"].get("duration") or 0)
    except (KeyError, ValueError):
        duration = 0
    for item in options:
        if duration and item.get("end", 0) > duration + max(2, duration * 0.005):
            item["invalid"] = "字幕时间轴超出视频"
    return options


def _select(options, key, decisions, policy, *, version_id=None):
    selected = chosen_subtitle_id(decisions, key, version_id=version_id)
    if selected:
        item = next(
            (o for o in options if selected in (o["id"], o.get("remote_id"))), None
        )
        if (
            item
            and not item.get("invalid")
            and item.get("purpose") != "partial"
            and item.get("language") not in ("en", "ja")
        ):
            if not policy.get("text_only") or not item.get("bitmap"):
                if (
                    item.get("language") != "zh-Hant"
                    or not policy.get("strict_simplified")
                    and policy.get("allow_traditional", True)
                ):
                    return (
                        item
                        if item.get("path") or item["source"] == "embedded"
                        else None
                    )
        # A previously chosen remote file may have expired. A suitable local
        # dialogue track can still satisfy the collection's policy.
        options = [
            o for o in options if o["source"] in {"embedded", "sidecar", "bundled"}
        ]
    eligible = [
        c
        for c in options
        if allowed(c, policy)
        and c.get("trusted")
        and not c.get("needs_assignment")
        and (c.get("path") or c["source"] == "embedded")
    ]

    def rank(c):
        origin = 0 if c["source"] in ("embedded", "sidecar", "bundled") else 1
        return (
            origin,
            not c.get("preferred_pack"),
            {"zh-Hans": 0, "zh-Hant": 1, "zh": 2}.get(c["language"], 3),
            c.get("attachment_priority", 4000),
        )

    if eligible:
        best = min(map(rank, eligible))
        choices = [c for c in eligible if rank(c) == best]
        if len(choices) == 1 or all(
            c["source"] in ("sidecar", "embedded", "bundled") for c in choices
        ):
            return choices[0]
    return None


def _file_not_ready(path, asset):
    """Whether a download is missing, unfinished, or not yet at its announced size."""
    return (
        not path.is_file()
        or asset.get("complete") is False
        or asset.get("size") is not None
        and path.stat().st_size != asset["size"]
    )


def _import_bundled_archive(data_dir, collection, asset, rel, roots, assets):
    """Import the subtitles of a ZIP, 7z or RAR that came with the download.

    Members go to the private subtitle pool, never next to the download, so a torrent
    that is still seeding stays byte-for-byte unchanged. A RAR set is read through its
    first volume once every volume of the download is complete.
    """
    from .network import _once

    path = confined(asset["path"], roots)
    if not path.is_file():
        return []
    tid = asset.get("transfer_id")
    later = []
    if path.suffix.lower() == ".rar":
        if any(
            other.get("complete") is False
            and other.get("transfer_id") == tid
            and rar.is_volume(other.get("relative") or other["path"])
            for other in assets
        ):
            return []  # wait for every volume
        later = rar.volume_set(path)[1:]
        for volume in later:
            confined(volume, roots)
    if sum(p.stat().st_size for p in (path, *later)) > 96 * 1024**2:
        return []
    result = _once(
        data_dir,
        collection,
        bundle_key(path, stamp(path), tid, later),
        lambda: import_subtitles(
            data_dir,
            collection,
            path.name,
            path if path.suffix.lower() == ".rar" else path.read_bytes(),
            "bundled",
            {"bundle_label": rel, "bundle_transfer": tid},
        ),
    )
    return result["issues"]


def _bundled_archive_issues(data_dir, collection, roots, asset, rel, assets):
    """Import a subtitle archive shipped in the release once; return its issues."""
    try:
        return list(_import_bundled_archive(data_dir, collection, asset, rel, roots, assets))
    except (MediaError, OSError, ValueError) as exc:
        # Say why for a RAR, such as a missing volume.
        detail = (
            "：" + exc.message
            if Path(rel).suffix.lower() == ".rar" and isinstance(exc, MediaError)
            else ""
        )
        return [issue("SUBTITLE_ARCHIVE", "同包字幕归档无法读取" + detail, relative=rel)]


def _non_video_issues(data_dir, collection, roots, asset, rel, category, assets):
    """Issues of a release member that is not an episode video."""
    issues = []
    if category == "disc":
        issues.append(issue("DISC_UNSUPPORTED", "原盘待处理", relative=rel))
    if (
        category in ("auxiliary", "fonts")
        and Path(rel).suffix.lower() in (".zip", ".7z", ".rar")
        and not rar.continues(rel)  # read through the set's first volume
    ):
        issues.extend(
            _bundled_archive_issues(data_dir, collection, roots, asset, rel, assets)
        )
    return issues


def _manual_keys(manual_map, asset_id, rel):
    """The user's own assignment of a file; an empty list means "ignore it"."""
    keys = manual_map.get(asset_id, manual_map.get(rel)) or []
    if isinstance(keys, str):
        keys = [keys]
    return keys


def _links_one_episode(asset):
    return (
        asset.get("link_role") == "episode"
        and isinstance(asset.get("link_target_keys"), list)
        and len(asset["link_target_keys"]) == 1
    )


def _linked_episode_keys(asset, rel, collection, continued):
    """Keys of a file linked to one episode. The link holds only when the file's own
    number (or, lacking one, its release's) plus the link offset is that episode."""
    target_key = str(asset["link_target_keys"][0])
    ep_offset = int(asset.get("episode_offset") or 0)
    tmatch = re.fullmatch(r"S(\d+)E(\d+)", target_key)
    if not tmatch:
        return source_keys(
            rel,
            collection,
            release=asset.get("release", ""),
            continuations=continued,
        )
    want_season, want_ep = int(tmatch[1]), int(tmatch[2])
    reason = "episode_offset" if ep_offset else "episode_link"
    ev = episode_evidence(
        rel,
        asset.get("release", ""),
        default_season=want_season,
        work=collection["work"],
        use_release_season=False,
    )
    parts = asset.get("parts") or collection.get("parts")
    if episode_matches(ev, want_season, want_ep, ep_offset, parts):
        return [episode_key(want_season, want_ep)], reason
    if ev.is_decimal_or_recap or ev.numbers:
        return [], "MAPPING_CONFLICT"
    rel_ev = episode_evidence(
        asset.get("release", ""),
        "",
        default_season=want_season,
        work=collection["work"],
    )
    if episode_matches(rel_ev, want_season, want_ep, ep_offset, parts):
        return [episode_key(want_season, want_ep)], reason
    return [], "MAPPING_REQUIRED"


def _inferred_keys(asset, rel, collection, continued, include_specials):
    """Keys read from the file name, unless the collection's order or its specials
    make the name unreliable."""
    keys, reason = source_keys(
        rel, collection, release=asset.get("release", ""), continuations=continued
    )
    if keys and (part := asset.get("pack_part")):
        # 分段包的自动对应不能越界，尤其不能把下半包的本地集号当成上半季。
        if any(
            not (match := re.fullmatch(r"S(\d+)E(\d+)", key))
            or int(match[1]) != part["season"]
            or not part["first"] <= int(match[2]) <= part["last"]
            for key in keys
        ):
            return [], "MAPPING_CONFLICT"
    if keys and (
        collection.get("order") == "dvd"
        and asset.get("order") != "dvd"
        and not re.search(
            r"DVD[ ._-]*order", rel + " " + str(asset.get("release", "")), re.I
        )
    ):
        keys, reason = [], "MAPPING_REQUIRED"
    if keys and group_of(collection.get("order")) and not follows_broadcast(collection):
        # 这个剧集组调换了集的先后：文件名里的集号是按哪种顺序数的说不准，和 DVD 集序一样要核对。
        keys, reason = [], "MAPPING_REQUIRED"
    if (
        keys
        and include_specials
        and any(not k.startswith("S00") for k in keys)
        and classify(rel, None, collection["work"]) == "extra"
    ):
        keys, reason = [], "MAPPING_REQUIRED"
    return keys, reason


def _unnumbered_sp_member(asset, rel, work):
    """An unresolved number or an explicit episode link still needs review."""
    if asset.get("link_role", "pack") != "pack" or not in_specials_directory(rel):
        return False
    evidence = episode_evidence(
        rel, asset.get("release", ""), work=work, use_release_season=False
    )
    return (
        not evidence.numbers
        and evidence.reason != "MAPPING_CONFLICT"
        and not has_decimal_episode(Path(rel.replace("\\", "/")).stem)
    )


def _complete_specials_transfer(found, special_keys):
    """One pack must uniquely account for every selected special."""
    transfers = set()
    for key in special_keys:
        options = found.get(key, ())
        if len(options) != 1:
            return None
        transfers.add(options[0]["asset"].get("transfer_id"))
    return transfers.pop() if len(transfers) == 1 else None


def _source_entries(
    data_dir, config, collection, assets, decisions, all_keys, listing=None, roles=None
):
    """Sort the downloaded files into episodes, extras and problems.

    ``roles`` is what ``movie_pack.sort_files`` made of a movie's other videos.

    ``listing``, when given, receives every main video with the episodes it stands
    for right now (none when it is unassigned or ignored): what a person
    re-sequencing a pack by hand chooses from.
    """
    found, issues, extras = defaultdict(list), [], []
    listing = [] if listing is None else listing
    roots = source_roots(data_dir, config)
    special_keys = {k for k in all_keys if k.startswith("S00")}
    pending_specials = []
    continuations = transfer_continuations(assets, collection)
    for a in assets:
        rel = str(a.get("relative") or Path(a["path"]).name)
        continued = continuations.get(a.get("transfer_id")) or {}
        category = classify_in(collection, rel)
        manual_map = decisions.get("mappings") or {}
        asset_id = str(a.get("transfer_id", "")) + ":" + rel
        manual = asset_id in manual_map or rel in manual_map
        role = (roles or {}).get(asset_id)
        if asset_id in decisions.get("extra_assets", ()) and manual_map.get(asset_id) == []:
            extras.append({"relative": rel, "type": "extra", "transfer_id": a.get("transfer_id")})
            # Still listed, so that a wrong choice can be taken back.
            listing.append(
                {
                    "relative": rel,
                    "asset_id": asset_id,
                    "transfer_id": a.get("transfer_id"),
                    "keys": [],
                    "mapping": "manual",
                    "extra": True,
                }
            )
            continue
        if manual and category == "extra":
            category = "video"  # The user's own assignment outranks the file name.
        elif role == "extra":
            category = "extra"
        if category != "video":
            extras.append(
                {"relative": rel, "type": category, "transfer_id": a.get("transfer_id")}
            )
            issues.extend(
                _non_video_issues(data_dir, collection, roots, a, rel, category, assets)
            )
            continue
        listed = {
            "relative": rel,
            "asset_id": asset_id,
            "transfer_id": a.get("transfer_id"),
            "keys": [],
            "mapping": "manual" if manual else None,
        }
        listing.append(listed)
        if role == "film":
            listed["mapping"] = "film"
            issues.append(
                issue(
                    "OTHER_FILM",
                    "同一个下载里还有另一部电影，请把它收进自己的片单，或者忽略",
                    relative=rel,
                    asset_id=asset_id,
                )
            )
            continue
        try:
            path = confined(a["path"], roots)
        except MediaError as exc:
            issues.append(exc.issue(relative=rel))
            continue
        if _file_not_ready(path, a):
            issues.append(issue("FILE_UNAVAILABLE", "等待下载文件就绪", relative=rel))
            continue
        if manual:
            keys = _manual_keys(manual_map, asset_id, rel)
            if not keys:  # explicit ignore
                continue
            reason = "manual"
        elif _links_one_episode(a):
            keys, reason = _linked_episode_keys(a, rel, collection, continued)
        else:
            keys, reason = _inferred_keys(
                a, rel, collection, continued, bool(special_keys)
            )
        if keys:
            listed.update(keys=list(keys), mapping=reason)
        if not keys:
            problem = issue(
                reason if reason.startswith("MAPPING") else "MAPPING_REQUIRED",
                "请确认该文件的季集范围",
                relative=rel,
                asset_id=asset_id,
                suggested=keys,
            )
            if (
                special_keys
                and reason == "MAPPING_REQUIRED"
                and _unnumbered_sp_member(a, rel, collection["work"])
            ):
                pending_specials.append((a.get("transfer_id"), problem))
            else:
                issues.append(problem)
            continue
        if not set(keys).issubset(all_keys):
            if manual or len(keys) > 1:
                issues.append(
                    issue(
                        "TARGET_OUTSIDE",
                        "选择范围中含有未收藏的集",
                        relative=rel,
                        asset_id=asset_id,
                    )
                )
            continue
        item = {
            "asset": a,
            "path": path,
            "keys": keys,
            "reason": reason,
            "relative": rel,
            "asset_id": asset_id,
        }
        for key in keys:
            if all(existing["path"] != path for existing in found[key]):
                found[key].append(item)
    # The unnumbered reels can precede the real special in the file list.
    if pending_specials:
        complete = _complete_specials_transfer(found, special_keys)
        for transfer, problem in pending_specials:
            if complete and transfer == complete:
                extras.append(
                    {"relative": problem["relative"], "type": "extra", "transfer_id": transfer}
                )
                listing[:] = [
                    video for video in listing if video["asset_id"] != problem["asset_id"]
                ]
            else:
                issues.append(problem)
    return found, issues, extras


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
                owners[unicodedata.normalize("NFC", path.stem).casefold()] = owner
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


def _extra_video_ids(extras):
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

    def __init__(
        self,
        db,
        assets,
        extras,
        collection,
        roots,
        root,
        naming,
        indexed,
        audio_index,
        bundles,
        doomed,
        swept_sources,
        retiring,
    ):
        self.db, self.collection, self.naming = db, collection, naming
        self.roots, self.root = roots, root
        self.indexed, self.audio_index, self.bundles = indexed, audio_index, bundles
        self.doomed, self.swept_sources, self.retiring = doomed, swept_sources, retiring
        self.continuations = transfer_continuations(assets, collection)
        self.by_rel, self.transfer_seasons, self.releases = _index_extra_assets(
            assets, collection, _extra_video_ids(extras)
        )
        self.folders = {}
        self.published_seasons = defaultdict(set)
        self.matched_subs = {p for group in indexed.values() for p in group}
        self.loose_subtitles = {}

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
                        owners.pop(
                            unicodedata.normalize("NFC", gone.stem).casefold(), None
                        )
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
        if src in self.matched_subs:
            return []
        if str(src) in self.swept_sources:
            info.update(published=True, replaced=True)
            return []
        if _file_not_ready(src, asset):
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
            *_nearby(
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
        if str(src) in self.swept_sources:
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


def _plan_extras(
    db,
    assets,
    extras,
    collection,
    roots,
    root,
    indexed,
    audio_index,
    bundles,
    files,
    issues,
    naming=None,
    *,
    doomed=frozenset(),
    swept_sources=frozenset(),
    retiring=frozenset(),
):
    """Plan extras. ``doomed`` holds old extras that this plan deletes first, so their
    names are free again; ``swept_sources`` are this collection's extras that a BD
    release already replaced, and ``retiring`` the ``(transfer, season)`` of its own
    packs being replaced in this plan. Neither comes back."""
    if not extras and not bundles.get(None):
        return
    planner = _ExtrasPlanner(
        db,
        assets,
        extras,
        collection,
        roots,
        root,
        naming,
        indexed,
        audio_index,
        bundles,
        doomed,
        swept_sources,
        retiring,
    )
    planner.load_published_folders()
    for info in extras:
        rel = info["relative"]
        for asset in planner.by_rel.get((info.get("transfer_id"), rel), []):
            raw = Path(asset["path"])
            if info["type"] != "extra" and raw.suffix.lower() not in SIDECARS:
                continue
            try:
                files.extend(planner.place_asset(info, asset, raw))
            except (MediaError, OSError) as exc:
                error = (
                    exc
                    if isinstance(exc, MediaError)
                    else MediaError("FILE_UNAVAILABLE", "附属文件读取失败")
                )
                issues.append(error.issue(relative=rel))
    for item in bundles.get(None, []):
        placed = planner.place_bundle_member(item)
        if placed:
            extra, entry = placed
            extras.append(extra)
            files.append(entry)


def _option_group(option):
    asset = option.get("asset") or {}
    group = str(asset.get("release_group") or "").strip()
    if group:
        return group
    for text in (asset.get("release", ""), option.get("relative", "")):
        if text:
            groups = credited_groups(text)
            if groups:
                return groups[0]
    return ""


def _option_revision(option):
    asset = option.get("asset") or {}
    rev = int(asset.get("revision") or 0)
    if rev >= 1:
        return rev
    for text in (option.get("relative", ""), asset.get("release", "")):
        if text:
            ev = episode_evidence(text)
            if ev.revision > 1:
                return int(ev.revision)
    return 1


_BD_LOSSLESS_AUDIO = frozenset(
    {
        "flac",
        "truehd",
        "mlp",
        "alac",
        "wav",
        "pcm_s16le",
        "pcm_s24le",
        "pcm_s32le",
        "pcm_bluray",
    }
)
_BD_PGS_SUBTITLES = frozenset({"hdmv_pgs_subtitle", "pgs"})


def _media_is_bd(media) -> bool:
    """Whether ffprobe streams carry unambiguous Blu-ray markers (lossless audio or PGS)."""
    for s in (media or {}).get("streams") or ():
        if not isinstance(s, dict):
            continue
        kind = str(s.get("codec_type") or "").lower()
        codec = str(s.get("codec_name") or "").lower()
        if kind == "audio":
            if codec in _BD_LOSSLESS_AUDIO or codec.startswith("pcm_"):
                return True
            if codec in {"dts", "dca"}:
                profile = str(s.get("profile") or "").lower()
                if "ma" in re.split(r"[^a-z0-9]+", profile):
                    return True
        elif kind == "subtitle" and codec in _BD_PGS_SUBTITLES:
            return True
    return False


def _option_tier(item, roots):
    """Source tier of a mapped file: the asset's tier, corrected by BD/WEB evidence.

    Overriding an explicit ``web`` transfer still requires an explicit BD/disc marker so
    WEB tracking rules stay isolated; an ``unknown`` transfer (such as a VCB-Studio or
    Ma10p/FLAC BD pack whose torrent title omits literal ``BDRip``) falls back to the
    full source classifier after explicit checks return unknown.
    """
    path = item["path"]
    asset_tier = (item["asset"] or {}).get("tier") or "unknown"
    rel_text = item.get("relative") or ""
    release_text = (item["asset"] or {}).get("release") or ""
    file_source = classify_source_text(path, roots=roots, explicit_only=True)
    if file_source == "unknown" and rel_text:
        file_source = classify_source_text(rel_text, explicit_only=True)
    if file_source == "unknown" and release_text:
        file_source = classify_source_text(release_text, explicit_only=True)
    if asset_tier == "web" and (
        file_source == "bd"
        or has_bd_or_disc_source(path, roots=roots)
        or has_bd_or_disc_source(rel_text)
        or has_bd_or_disc_source(release_text)
    ):
        return "bdrip"
    if asset_tier == "unknown":
        if file_source == "unknown":
            file_source = classify_source_text(path, roots=roots, explicit_only=False)
        if file_source == "unknown" and rel_text:
            file_source = classify_source_text(rel_text, explicit_only=False)
        if file_source == "unknown" and release_text:
            file_source = classify_source_text(release_text, explicit_only=False)
        if file_source in {"bd", "web"}:
            return "bdrip" if file_source == "bd" else "web"
    return asset_tier


def _resolved_installed_tier(installed, previous, roots, transfer_meta):
    """Resolve an installed episode's tier, recovering BD/WEB evidence from its
    recorded source path, release group, or transfer title when tier is ``unknown``."""
    tier = str((installed or {}).get("tier") or "unknown").lower()
    if tier != "unknown":
        return tier
    texts = []
    if installed and installed.get("source"):
        texts.append(str(installed["source"]))
    if previous and "source" in previous.keys() and previous["source"]:
        src = str(previous["source"])
        if src not in texts:
            texts.append(src)
    tid = str((installed or {}).get("transfer_id") or "")
    tr = transfer_meta.get(tid) if tid else None
    if tr:
        tr_tier = str(tr.get("tier") or "unknown").lower()
        if tr_tier in {"tv", "web", "bdrip", "remux"}:
            return tr_tier
        if tr.get("title"):
            texts.append(str(tr["title"]))
    for explicit_only in (True, False):
        for text in texts:
            found = classify_source_text(text, roots=roots, explicit_only=explicit_only)
            if found in {"bd", "web"}:
                return "bdrip" if found == "bd" else "web"
    group = str((installed or {}).get("release_group") or "").strip()
    if group:
        found = classify_source_text(f"[{group}]", explicit_only=False)
        if found in {"bd", "web"}:
            return "bdrip" if found == "bd" else "web"
    return "unknown"


def _qualifies_v2_swap(option, installed, allow_v2, *, roots=()):
    if not allow_v2 or not installed or option.get("reason") == "previous":
        return False
    if str(installed.get("tier") or "").lower() != "web":
        return False
    asset = option.get("asset") or {}
    if str(asset.get("tier") or "").lower() != "web":
        return False
    if (
        has_bd_or_disc_source(option["path"], roots=roots)
        or has_bd_or_disc_source(option["path"].name)
        or has_bd_or_disc_source(option.get("relative") or "")
        or has_bd_or_disc_source(asset.get("release") or "")
    ):
        return False
    inst_rev = max(1, int(installed.get("revision") or 1))
    cand_rev = _option_revision(option)
    if cand_rev <= inst_rev:
        return False
    inst_group = str(installed.get("release_group") or "").strip()
    cand_group = _option_group(option)
    if not inst_group or not cand_group or preferred_name(inst_group) != preferred_name(cand_group):
        return False
    inst_dest = installed.get("dest")
    if not inst_dest or Path(inst_dest).suffix.lower() != option["path"].suffix.lower():
        return False
    if str(option["path"]) == str(installed.get("source") or ""):
        return False
    return True


def _kept_destination(root, prior, key, keys, suffix):
    """A published episode keeps its file name when the naming settings change.

    Otherwise the next plan would publish a second copy under the new name. The name is
    kept only when the published file covered exactly the same episodes.
    """
    previous = prior.get(key)
    if not previous:
        return None
    old = Path(previous["dest"])
    if not old.is_relative_to(root):
        return None
    covered = {k for k, row in prior.items() if row["dest"] == previous["dest"]}
    if covered != set(keys):
        return None
    return old.with_suffix(suffix.lower())


def _plan_naming(data_dir, config, collection, root):
    try:
        return show_naming(data_dir, config, collection, root)
    except MediaError:
        # An unusable title is reported on each episode row below.
        return configured_naming(config)


def _published_targets(data_dir, cid):
    with database(data_dir) as db:
        return {
            r["target"]: r
            for r in db.execute("SELECT * FROM published WHERE collection=?", (cid,))
        }


def _unknown_tier_transfers(data_dir, installed_versions):
    """Transfer metadata of installed versions whose tier is still unknown."""
    unknown_tids = {
        str(v["transfer_id"])
        for v in installed_versions.values()
        if (v.get("tier") or "unknown") == "unknown" and v.get("transfer_id")
    }
    return _load_transfer_metadata(data_dir, unknown_tids) if unknown_tids else {}


def _without_retired_sources(data_dir, cid, found, installed_versions):
    with database(data_dir) as db:
        # Sources this collection already moved past never win a slot back, even when
        # their download is the only one left (e.g. still seeding after a newer pack).
        retired_sources = {
            r["source"]
            for r in db.execute(
                """SELECT source FROM episode_versions
                   WHERE collection=? AND state IN ('superseded','replaced')""",
                (cid,),
            )
        } - {v.get("source") for v in installed_versions.values()}
    return {
        k: [o for o in opts if str(o["path"]) not in retired_sources]
        for k, opts in found.items()
    }


def _episodes_by_transfer(found, installed_versions):
    """Episodes each download covers here, and each installed download's episodes."""
    transfer_keys = defaultdict(set)
    for k, opts in found.items():
        for o in opts:
            if (o["asset"] or {}).get("transfer_id"):
                transfer_keys[o["asset"]["transfer_id"]].add(k)
    installed_by_transfer = defaultdict(set)
    for k, v in installed_versions.items():
        if v.get("transfer_id"):
            installed_by_transfer[v["transfer_id"]].add(k)
    return transfer_keys, installed_by_transfer


def _bundled_subtitles(loaded, assets, collection, videos):
    """Split archived subtitles off the pool, each resolved once to the video of the
    torrent it came from (``None`` when it matched none)."""
    bundles = defaultdict(list)
    archived = [
        o for o in loaded if o["source"] == "bundled" and "bundle_transfer" in o
    ]
    replaced = {(item["label"], item.get("sha256")) for item in archived}
    loaded = [
        o
        for o in loaded
        if o["source"] != "bundled"
        or (
            "bundle_transfer" not in o and (o["label"], o.get("sha256")) not in replaced
        )
    ]
    continuations = transfer_continuations(assets, collection) if archived else {}
    for item in archived:
        if item["bundle_transfer"] in videos:
            member = item["bundle_label"] + "/" + item["label"]
            matched = association(
                member,
                videos[item["bundle_transfer"]],
                collection,
                continuations=continuations.get(item["bundle_transfer"]),
            )
            bundles[matched].append(item)
    return loaded, bundles


def _ordering_issue(data_dir, root, collection):
    try:
        order_allowed(data_dir, root, collection)
    except MediaError as exc:
        return exc.issue()
    return None


# A WEB and a BD of one film differ by logos and a second of black, not by scenes.
FILM_LENGTH_SLACK = 1.02


@dataclass
class _PlanContext:
    """What one build_plan run decides every episode from."""

    data_dir: object
    config: dict
    collection: dict
    cid: str
    targets: dict
    root: Path
    roots: list
    naming: object
    decisions: dict
    prior: dict
    installed_versions: dict
    transfer_meta: dict
    swept_episodes: dict
    transfer_keys: dict
    installed_by_transfer: dict
    allow_v2_replace: bool
    sub_meta: dict
    loaded: list
    bundles: dict
    indexed: dict
    audio_index: dict
    ordering_issue: object
    # Downloads of this collection's subscription: transfer id -> from a backup subgroup.
    transfer_roles: dict = field(default_factory=dict)
    listings: dict = field(default_factory=dict)
    siblings: object = None
    film_home: object = None  # folder of the movie this plan publishes

    def replaced_by(self, key, path, dest):
        """Older versions of the episode a BD at ``path`` clears: in this and sibling
        collections (not this very source) and outside the managed folders."""
        if self.siblings is None:
            self.siblings = sibling_collections(self.data_dir, self.collection)
        return [
            r
            for r in plan_episode(
                self.data_dir,
                self.collection,
                key,
                path,
                dest,
                self.siblings,
                self.listings,
            )
            if not (r["own"] and r["source"] == str(path))
        ] + [
            r
            for r in plan_outside(
                self.data_dir, self.collection, key, path, dest, self.listings, root=self.root
            )
            if key != "movie" or self._same_length(path, r["dest"])
        ]

    def _same_length(self, new, old):
        """Another cut of a film can carry the same name. Unreadable files are kept."""
        try:
            lengths = [
                float(probe(Path(p), self.config)["format"]["duration"]) for p in (new, old)
            ]
        except (MediaError, OSError, KeyError, TypeError, ValueError):
            return False
        return min(lengths) > 0 and max(lengths) <= min(lengths) * FILM_LENGTH_SLACK


@dataclass
class _Episode:
    """The one source chosen for a target, and what the plan has decided for it."""

    key: str
    item: dict
    path: Path
    installed: object
    previous: object
    retired: bool
    v2_swap: bool
    item_rev: int
    item_group: str
    # The tier that decides whether this file clears older versions as a BD.
    effective_tier: str
    version_id: str
    # The primary subgroup's release takes the place of a backup subgroup's one.
    group_swap: bool = False
    dest: Path = None
    replaces: list = field(default_factory=list)
    doomed: set = field(default_factory=set)
    doomed_keys: set = field(default_factory=set)


def _installed_identity(installed):
    """Tier, revision and release group of the installed version (or the defaults)."""
    installed = installed or {}
    return (
        installed.get("tier") or "unknown",
        max(1, int(installed.get("revision") or 1)),
        str(installed.get("release_group") or ""),
    )


def _new_row(ctx, key, target, installed):
    installed_id = installed["id"] if installed else legacy_version_id(ctx.cid, key)
    tier, revision, group = _installed_identity(installed)
    return {
        "key": key,
        "title": target.get("title", ""),
        "version_id": installed_id,
        "tier": tier,
        "revision": revision,
        "release_group": group,
        "downloaded": False,
        "subtitle_satisfied": False,
        "subtitle_published": False,
        "waived": is_waived(ctx.decisions, key, version_id=installed_id),
        "published": False,
        "status": "missing",
        "source": None,
        "destination": None,
        "subtitle": None,
        "issues": [],
        "candidates": [],
    }


def _mark_swept(row, by):
    # A BD release took this episode's place; it counts as done here. A download
    # added to this collection later still competes normally.
    row.update(
        downloaded=True,
        published=True,
        subtitle_satisfied=True,
        subtitle_published=True,
        replaced=True,
        replaced_by=by["by_collection"],
        tier=by["tier"] or row["tier"],
        status="replaced",
        covering_transfers=[],
    )


def _contending_options(ctx, options, installed, previous):
    """Narrow the files mapped to an installed episode: a v2 of the installed WEB
    release, or a fresh BD pack, may take its place; otherwise the installed file stays.
    Returns the options and whether they are a v2 swap."""
    if previous and installed and options:
        v2_candidates = [
            o
            for o in options
            if _qualifies_v2_swap(o, installed, ctx.allow_v2_replace, roots=ctx.roots)
        ]
        if v2_candidates:
            return [max(v2_candidates, key=_option_revision)], True
    if previous and len(options) > 1:
        existing = [o for o in options if str(o["path"]) == previous["source"]]
        if existing:
            # A newly downloaded BD pack replaces the installed one when it brings
            # every episode that pack installed. A supplement that only fills gaps
            # keeps the installed version; a source already replaced never returns.
            old_tid = str((installed or {}).get("transfer_id") or "")
            fresh_bd = [
                o
                for o in options
                if o not in existing
                and old_tid
                and (o["asset"] or {}).get("transfer_id") not in ("", None, old_tid)
                and ctx.transfer_keys[o["asset"]["transfer_id"]]
                >= ctx.installed_by_transfer[old_tid]
                and is_bd(_option_tier(o, ctx.roots))
            ]
            options = fresh_bd if len(fresh_bd) == 1 else existing
    return options, False


def _option_transfer(option):
    return str((option.get("asset") or {}).get("transfer_id") or "")


def _primary_replacement(ctx, options, installed):
    """The primary subgroup's WEB download for an episode whose installed version is not
    from the current primary subgroup (a backup one, or the primary before it changed;
    both downloaded by this collection's subscription), or None. A download of the
    installed version's own group is a revision, not a replacement.
    """
    roles = ctx.transfer_roles
    old_tid = str((installed or {}).get("transfer_id") or "")
    if (
        not roles
        or not roles.get(old_tid)
        or str(installed.get("tier") or "").lower() != "web"
    ):
        return None
    picks = [
        o
        for o in options
        if o.get("reason") != "previous"
        and _option_transfer(o) not in ("", old_tid)
        and roles.get(_option_transfer(o)) is False
        and str(o["path"]) != str(installed.get("source") or "")
        and not is_bd(_option_tier(o, ctx.roots))
        and _other_group(_option_group(o), installed.get("release_group"))
    ]
    return max(picks, key=_option_revision) if picks else None


def _other_group(candidate, installed_group):
    """Both groups known and not sharing a member."""
    candidate, installed_group = str(candidate or ""), str(installed_group or "")
    return bool(
        candidate.strip()
        and installed_group.strip()
        and not same_group(candidate, installed_group)
    )


def _prefer_primary(ctx, options):
    """Of an episode's unpublished downloads, the primary subgroup's one wins over the
    backup subgroups' ones instead of asking which to keep."""
    roles = ctx.transfer_roles
    if len(options) < 2 or not roles:
        return options
    primary = [o for o in options if roles.get(_option_transfer(o)) is False]
    backup = [o for o in options if roles.get(_option_transfer(o)) is True]
    if len(primary) == 1 and len(primary) + len(backup) == len(options):
        return primary
    return options


def _library_fallback(root, key, previous):
    # Persist completed state when a user subsequently retires a torrent.
    dest = confined(previous["dest"], [root])
    if not dest.is_file():
        return []
    return [
        {
            "path": dest,
            "keys": [key],
            "relative": dest.name,
            "asset": {},
            "reason": "previous",
            "asset_id": "library:" + key,
        }
    ]


def _mark_mapping_conflict(row, key, options):
    row.update(downloaded=True, status="mapping_conflict")
    row["issues"].append(
        issue(
            "MAPPING_CONFLICT",
            "多个文件对应同一集，请确认或忽略其中一个",
            key=key,
            assets=[
                {"relative": o["relative"], "asset_id": o["asset_id"]} for o in options
            ],
        )
    )


def _adopt_candidate_version(ctx, row, ep):
    """The chosen file becomes a new version of the episode, with its own decisions."""
    ep.version_id = candidate_version_id(ctx.cid, ep.key, ep.item["asset_id"], ep.path)
    row["version_id"] = ep.version_id
    row["waived"] = is_waived(ctx.decisions, ep.key, version_id=ep.version_id)


def _chosen_episode(ctx, row, key, item, installed, previous, v2_swap, group_swap=False):
    """Resolve the tier, revision and group of the one file chosen for a target and
    record them, with its source, on the row."""
    installed_tier, installed_rev, installed_group = _installed_identity(installed)
    path = item["path"]
    retired = item["reason"] == "previous"
    item_rev = installed_rev if retired else _option_revision(item)
    item_group = installed_group if retired else (_option_group(item) or installed_group)
    asset_tier = (
        ((item["asset"] or {}).get("tier") or "unknown")
        if retired
        else _option_tier(item, ctx.roots)
    )
    effective_installed_tier = (
        _resolved_installed_tier(installed, previous, ctx.roots, ctx.transfer_meta)
        if retired
        else installed_tier
    )
    candidate_tier = (
        effective_installed_tier if retired or asset_tier == "unknown" else asset_tier
    )
    row["tier"] = candidate_tier
    row["revision"] = installed_rev if v2_swap else item_rev
    row["release_group"] = item_group
    row["transfer_id"] = str((item["asset"] or {}).get("transfer_id") or "")
    ep = _Episode(
        key=key,
        item=item,
        path=path,
        installed=installed,
        previous=previous,
        retired=retired,
        v2_swap=v2_swap,
        group_swap=group_swap,
        item_rev=item_rev,
        item_group=item_group,
        effective_tier=effective_installed_tier if retired else asset_tier,
        version_id=row["version_id"],
    )
    if (
        installed is not None
        and not retired
        and (tier_rank(candidate_tier) > tier_rank(installed_tier) >= 0 or v2_swap)
    ):
        _adopt_candidate_version(ctx, row, ep)
    row.update(
        downloaded=True,
        source=str(path),
        relative=item["relative"],
        mapping=item["reason"],
        source_identity=token([item["asset_id"], str(path), stamp(path)]),
    )
    return ep


def _external_audio(row, audio):
    if audio:
        row["external_audio"] = [a["relative"] for a in audio]
        if any(a.get("error") or not a.get("stamp") for a in audio):
            raise MediaError(
                "AUDIO_FILE_UNAVAILABLE",
                "请等待外挂音轨下载完整或检查文件路径",
            )
    return audio


def _episode_destination(ctx, ep, audio):
    previous = ep.previous
    suffix = ".mkv" if audio else ep.path.suffix
    if (
        previous
        and Path(previous["dest"]).suffix.lower() == ".mkv"
        and (ep.retired or previous["source"] == str(ep.path))
    ):
        suffix = ".mkv"
    dest = _kept_destination(ctx.root, ctx.prior, ep.key, ep.item["keys"], suffix)
    if dest is None:
        dest = plex_path(
            ctx.root,
            ctx.collection["work"],
            [ctx.targets[k] for k in ep.item["keys"]],
            suffix,
            ctx.naming,
        )
    if ep.retired:
        dest = Path(previous["dest"])
    return dest


def _plan_replacement(ctx, row, ep):
    """Old versions this BD clears; one of this collection's own makes it a new version."""
    ep.replaces = ctx.replaced_by(ep.key, ep.path, ep.dest)
    if ep.key == "movie":
        ep.replaces += film_subtitles(ctx.data_dir, ep.replaces, ctx.listings)
    if not ep.retired and any(r["own"] for r in ep.replaces):
        _adopt_candidate_version(ctx, row, ep)
    ep.doomed = {p for r in ep.replaces for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}


def _plan_group_swap(ctx, row, ep):
    """The primary subgroup's release replaces another subgroup's installed episode:
    only that version of this collection goes, with its subtitles. A file changed by
    hand stays, and so does that version."""
    old_id = str(ep.installed.get("id") or "")
    ep.replaces = [
        r
        for r in plan_episode(
            ctx.data_dir,
            ctx.collection,
            ep.key,
            ep.path,
            ep.dest,
            {ctx.cid},
            ctx.listings,
        )
        if r["own"] and r["version"] == old_id
    ]
    old_dest = Path(str(ep.installed.get("dest") or ""))
    if (
        not ep.replaces
        and str(old_dest) not in ("", ".")
        and old_dest.is_file()
        # The same bytes already on the same path: only the ledger changes.
        and not (old_dest == ep.dest and same_content(ep.path, old_dest))
    ):
        raise MediaError(
            "GROUP_SWAP_BLOCKED",
            "其他字幕组的版本在媒体库里被改动过，没有自动换成主字幕组的版本",
        )
    _adopt_candidate_version(ctx, row, ep)
    row["replacing_backup"] = True
    ep.doomed = {p for r in ep.replaces for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}


def _treat_as_bd(ctx, row, ep):
    """The streams prove a BD after all, so it clears older versions too."""
    ep.effective_tier = "bdrip"
    row["tier"] = "bdrip"
    _plan_replacement(ctx, row, ep)


def _publishes_as_mux(ctx, ep, audio):
    """Whether the video is (re)built as an MKV with its external audio."""
    if audio:
        return True
    if ep.previous and not any(r["own"] for r in ep.replaces):
        with database(ctx.data_dir) as db:
            return (
                db.execute(
                    "SELECT 1 FROM episode_mux WHERE dest=? LIMIT 1",
                    (_path_key(ep.dest),),
                ).fetchone()
                is not None
            )
    return False


def _prior_video(ep):
    # A BD replacement job retires the old release after the new MKV is installed.
    if ep.previous and ep.previous["dest"] not in ep.doomed:
        old = Path(ep.previous["dest"])
        if old != ep.dest and old.with_suffix(".mkv") == ep.dest:
            return {
                "path": str(old),
                "stamp": stamp(old) if old.exists() else None,
            }
    return None


def _check_mux_destination(ctx, row, ep, audio, prior_video):
    _validate_destination(ep.dest, ctx.root)
    if ep.dest.exists() and _path_key(ep.dest) not in ep.doomed_keys:
        with database(ctx.data_dir) as db:
            summary = mux_status(db, ctx.cid, ep.path, ep.dest, audio)
        if summary:
            row["audio_mux"] = summary
            row["published"] = not prior_video
    elif not audio:
        raise MediaError("AUDIO_FILE_UNAVAILABLE", "需要原有外挂音轨才能重新生成视频")


def _probe_if_available(path, config):
    try:
        return probe(path, config)
    except MediaError as exc:
        if exc.code != "PROBE_UNAVAILABLE":
            raise
    return None


def _check_existing_destination(ctx, row, ep):
    """An existing destination is this file already, the installed v1 of a v2 swap, a
    file this plan clears, or a conflict. Returns whether a v2 swap is needed and the
    streams probed on the way (if any)."""
    if same_content(ep.path, ep.dest):
        row["published"] = True
        return False, None
    if (
        ep.v2_swap
        and ep.installed
        and Path(ep.installed["dest"]).resolve() == ep.dest.resolve()
    ):
        row["published"] = True
        return True, None
    media = None
    if _path_key(ep.dest) not in ep.doomed_keys:
        if not ep.retired and ep.effective_tier == "unknown":
            media = _probe_if_available(ep.path, ctx.config)
            if media is not None and _media_is_bd(media):
                _treat_as_bd(ctx, row, ep)
        if _path_key(ep.dest) not in ep.doomed_keys:
            raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
    return False, media


def _reject_external_segments(row, path):
    if path.suffix.lower() == ".mkv":
        from .matroska import external_segments

        linked = external_segments(str(path), tuple(stamp(path)))
        if linked:
            row["dependencies"] = [
                {"kind": "matroska_segment", "uid": uid} for uid in linked
            ]
            raise MediaError(
                "EXTERNAL_SEGMENTS",
                "该 MKV 引用了外部片段，需保留原包结构并人工核对",
            )


class _Subtitles(NamedTuple):
    options: list
    chosen: object
    assumption: str
    implicit_web_sub: bool


def _subtitle_candidates(ctx, ep, media):
    with database(ctx.data_dir) if ep.retired else nullcontext() as provenance:
        return _collect_candidates(
            ep.key,
            ep.path,
            ep.item["asset"],
            media,
            [*ctx.loaded, *ctx.bundles.get(ep.path, [])],
            [*ctx.roots, ctx.root],
            ctx.decisions,
            ctx.collection,
            ctx.indexed.get(ep.path),
            provenance,
            version_id=ep.version_id,
        )


def _local_simplified(options):
    return any(
        o["source"] in {"embedded", "sidecar", "bundled"}
        and o.get("trusted")
        and o.get("language") == "zh-Hans"
        and allowed(o, {})
        and not o.get("needs_assignment")
        for o in options
    )


def _plan_subtitles(ctx, row, ep, media):
    """Choose the episode's subtitle and record on the row whether it is satisfied."""
    options = _subtitle_candidates(ctx, ep, media)
    row["duration_seconds"] = media.get("format", {}).get("duration")
    chosen = _select(
        options,
        ep.key,
        ctx.decisions,
        ctx.collection.get("policy") or {},
        version_id=ep.version_id,
    )
    row["candidates"] = [{k: v for k, v in o.items() if k != "path"} for o in options]
    # A manual burned-in subtitle decision belongs to the inspected video
    # version. Accept both current and legacy (device-numbered) identities.
    legacy_source_identity = token(
        [ep.item["asset_id"], str(ep.path), legacy_stamp(ep.path)]
    )
    hard_confirmed = is_hardsub_confirmed(
        ctx.decisions,
        ep.key,
        {row["source_identity"], legacy_source_identity},
        version_id=ep.version_id,
    )
    assumption = (
        ctx.collection.get("subtitle_assumption")
        or ctx.decisions.get("web_subtitle_assumption")
        or ctx.sub_meta.get("subtitle_assumption")
        or ("hardsub_zh_hans" if ctx.collection.get("kind") == "tracking" else "detect")
    )
    implicit_web_sub = row["tier"] == "web" and assumption != "detect"
    row["subtitle_satisfied"] = bool(chosen or hard_confirmed or implicit_web_sub)
    if implicit_web_sub and not chosen and not hard_confirmed:
        row["subtitle_assumed"] = assumption
        row["subtitle_assumption"] = assumption
    row["local_simplified"] = _local_simplified(options)
    row["subtitle_published"] = bool(
        row["published"]
        and (
            hard_confirmed
            or implicit_web_sub
            or chosen
            and chosen["source"] == "embedded"
        )
    )
    if chosen:
        row["subtitle"] = {k: v for k, v in chosen.items() if k != "path"}
    return _Subtitles(options, chosen, assumption, implicit_web_sub)


def _v2_swap(ctx, row, ep, subs):
    from .supersede import has_published_sidecars

    with database(ctx.data_dir) as db:
        if has_published_sidecars(db, ep.dest, ep.installed["id"]):
            raise MediaError(
                "SUPERSEDE_SIDECAR_UNSUPPORTED",
                "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
            )
    row["status"] = "ready"
    row["pending_swap"] = True
    row["candidate_revision"] = ep.item_rev
    _, installed_rev, installed_group = _installed_identity(ep.installed)
    return {
        "key": ep.key,
        "from_version": ep.installed["id"],
        "to_version": ep.version_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": installed_rev,
        "new_revision": ep.item_rev,
        "old_group": installed_group,
        "new_group": ep.item_group,
        "source": str(ep.path),
        "destination": str(ep.dest),
        "stamp": stamp(ep.path),
        "transfer_id": str((ep.item["asset"] or {}).get("transfer_id") or ""),
        "subtitle_snapshot": {
            "assumption": subs.assumption if subs.implicit_web_sub else "",
            "satisfied": row["subtitle_satisfied"],
        },
    }


def _plan_companions(ctx, row, ep, subs):
    """Sidecar subtitles published next to the video; an old one of our own may be
    replaced only when the user explicitly chose the new subtitle."""
    chosen = subs.chosen
    companions = sidecar_files(ep.dest, ep.key, subs.options, chosen)
    if ep.retired:
        if (
            chosen
            and chosen.get("path")
            and Path(chosen["path"]).is_relative_to(ctx.root)
        ):
            row["subtitle_published"] = True
        companions = [
            f for f in companions if not Path(f["source"]).is_relative_to(ctx.root)
        ]
    explicit_sub = bool(
        chosen_subtitle_id(ctx.decisions, ep.key, version_id=ep.version_id)
    )
    for entry in companions:
        side, sub = Path(entry["destination"]), Path(entry["source"])
        if (
            side.exists()
            and not same_content(sub, side)
            and _path_key(side) not in ep.doomed_keys
        ):
            if (
                explicit_sub
                and chosen
                and chosen.get("path") == str(sub)
                and subtitle_owned(ctx.data_dir, side)
            ):
                entry["replace_owned"] = True
            else:
                raise MediaError("TARGET_CONFLICT", "媒体库已有其他版本的同名字幕")
        if chosen and chosen.get("path") == str(sub):
            row["subtitle_published"] = (
                row["published"]
                and side.is_file()
                and _path_key(side) not in ep.doomed_keys
                and not entry.get("replace_owned")
            )
    return companions


def _video_file(row, ep, audio, mux, prior_video):
    return {
        "key": ep.key,
        "kind": "video",
        "source": str(ep.path),
        "destination": str(ep.dest),
        "stamp": stamp(ep.path),
        "tier": row["tier"],
        "revision": ep.item_rev,
        "release_group": ep.item_group,
        "transfer_id": str((ep.item["asset"] or {}).get("transfer_id") or ""),
        "version_id": ep.version_id,
        **(
            {
                "audio": audio,
                "mode": "existing" if row["published"] else "mux",
            }
            if mux
            else {}
        ),
        **({"prior_video": prior_video} if prior_video else {}),
        **({"replaces": ep.replaces} if ep.replaces else {}),
    }


def _plan_chosen_episode(ctx, row, ep, files, swaps):
    """Plan publishing the chosen file: destination, old versions a BD clears, audio
    mux, subtitles and sidecars. Raises MediaError/OSError when it cannot go ahead."""
    audio = _external_audio(row, ctx.audio_index.get(ep.path, []))
    ep.dest = _episode_destination(ctx, ep, audio)
    row["destination"] = str(ep.dest)
    # A BD clears every older version of this episode, including old files that
    # were put in its season folder by hand or by another tool. A new download
    # counts only on its own evidence (an unmarked file never inherits "BD"); a
    # BD already in place counts on its recorded tier / source evidence.
    if is_bd(ep.effective_tier):
        _plan_replacement(ctx, row, ep)
    elif ep.group_swap:
        _plan_group_swap(ctx, row, ep)
    mux = _publishes_as_mux(ctx, ep, audio)
    prior_video = _prior_video(ep) if mux else None
    need_v2_swap, media = False, None
    if mux:
        _check_mux_destination(ctx, row, ep, audio, prior_video)
    elif ep.dest.exists():
        need_v2_swap, media = _check_existing_destination(ctx, row, ep)
    if media is None:
        media = probe(ep.path, ctx.config)
    if ep.effective_tier == "unknown" and _media_is_bd(media):
        _treat_as_bd(ctx, row, ep)
    _reject_external_segments(row, ep.path)
    subs = _plan_subtitles(ctx, row, ep, media)
    if not row["subtitle_satisfied"] and any(r.get("subtitle") for r in ep.replaces or ()):
        # The old subtitle may be the only one in Chinese: it stays with the new film.
        ep.replaces = [r for r in ep.replaces if not r.get("subtitle")]
        ep.doomed = {p for r in ep.replaces for p in r["files"]}
        ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}
    if ctx.ordering_issue:
        raise MediaError(ctx.ordering_issue["code"], ctx.ordering_issue["message"])
    if need_v2_swap:
        swaps.append(_v2_swap(ctx, row, ep, subs))
        return
    files.extend(_plan_companions(ctx, row, ep, subs))
    row["status"] = "published" if row["published"] else "ready"
    files.append(_video_file(row, ep, audio, mux, prior_video))


def _plan_target(ctx, key, target, options, files, swaps):
    """Plan one target of the collection; returns its report row."""
    installed = ctx.installed_versions.get(key)
    row = _new_row(ctx, key, target, installed)
    if key in ctx.swept_episodes and key not in ctx.installed_versions and not options:
        _mark_swept(row, ctx.swept_episodes[key])
        return row
    row["covering_transfers"] = sorted(
        {
            item["asset"]["transfer_id"]
            for item in options
            if item["asset"].get("transfer_id")
        }
    )
    previous = ctx.prior.get(key)
    primary = _primary_replacement(ctx, options, installed) if previous else None
    if primary is not None:
        options, v2_swap, group_swap = [primary], False, True
    else:
        options, v2_swap = _contending_options(ctx, options, installed, previous)
        group_swap = False
        if not previous:
            options = _prefer_primary(ctx, options)
    if previous and not options:
        options = _library_fallback(ctx.root, key, previous)
    if not options:
        return row
    if len(options) > 1:
        _mark_mapping_conflict(row, key, options)
        return row
    ep = _chosen_episode(
        ctx, row, key, options[0], installed, previous, v2_swap, group_swap
    )
    try:
        _plan_chosen_episode(ctx, row, ep, files, swaps)
    except (MediaError, OSError) as exc:
        error = (
            exc
            if isinstance(exc, MediaError)
            else MediaError("FILE_UNAVAILABLE", "源文件或目标目录不可读")
        )
        row["status"] = error.code.lower()
        row["issues"].append(error.issue(key=key))
    return row


def _drop_blocked_files(rows, files):
    # A merged MKV and its sidecars must represent one complete, approved unit.
    blocked = {
        r["source"]
        for r in rows
        if r["source"] and r["status"] not in ("ready", "published")
    }
    return [
        f
        for f in files
        if not any(r["key"] == f["key"] and r["source"] in blocked for r in rows)
    ]


def _settle_replaces(files, rows):
    """An old file holding several episodes goes only when this plan brings all of
    them. Returns the old versions each episode still replaces."""
    video_keys = {f["key"] for f in files if f["kind"] == "video"}
    for f in files:
        if f.get("replaces"):
            f["replaces"] = [r for r in f["replaces"] if set(r["sharing"]) <= video_keys]
            if not f["replaces"]:
                del f["replaces"]
    replacing = {f["key"]: f["replaces"] for f in files if f.get("replaces")}
    for row in rows:
        if row["key"] in replacing:
            row["replaces"] = [
                {"collection": r["collection"], "target": r["target"], "tier": r["tier"]}
                for r in replacing[row["key"]]
            ]
    return replacing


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


def _retiring_extras(ctx, replacing):
    """Extras that go with the episodes this plan replaces: the doomed paths, the
    ``(collection, transfer, season)`` packs to clean up, and outside extras."""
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
    extra_doomed = extra_doomed | {p for e in outside_extras for p in e["files"]}
    return extra_doomed, extra_cleanup, outside_extras


def _add_extras(ctx, assets, extras, files, issues, swept_extras, doomed, cleanup):
    try:
        with database(ctx.data_dir) as db:
            _plan_extras(
                db,
                assets,
                extras,
                ctx.collection,
                ctx.roots,
                ctx.root,
                ctx.indexed,
                ctx.audio_index,
                ctx.bundles,
                files,
                issues,
                ctx.naming,
                doomed=doomed,
                swept_sources=swept_extras,
                retiring={(t, s) for o, t, s in cleanup if o == ctx.cid},
            )
    except (MediaError, OSError) as exc:
        issues.append(
            exc.issue()
            if isinstance(exc, MediaError)
            else issue("FILE_UNAVAILABLE", "特典目录读取失败")
        )


def _assign_modes(files, root, config, doomed_file_keys):
    """How each file gets into the library, and its size."""
    # Estimate the bytes that would need a copy using the closest existing parent.
    # The actual link operation can still discover a mount boundary (EXDEV).
    ancestor = root
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    target_device = ancestor.stat().st_dev
    for f in files:
        dest = Path(f["destination"])
        if "audio" in f:
            f["size"] = f["stamp"][2] + sum(a["stamp"][2] for a in f["audio"])
            continue
        if dest.exists() and _path_key(dest) not in doomed_file_keys:
            f["mode"] = "existing"
        elif (
            config.get("publish_mode") == "copy"
            or Path(f["source"]).stat().st_dev != target_device
            and config.get("publish_mode") != "hardlink"
        ):
            f["mode"] = "copy"
        else:
            f["mode"] = "hardlink"
        f["size"] = f["stamp"][2]


def _assemble_plan(ctx, rows, issues, files, swaps, extras, cleanup, outside_extras):
    bytes_by_path = {
        f["destination"]: f["size"] for f in files if f["mode"] in {"copy", "mux"}
    }
    plan = {
        "collection_id": ctx.cid,
        "rows": rows,
        "issues": issues,
        "files": files,
        "swaps": swaps,
        "extras": extras,
        "required_bytes": sum(bytes_by_path.values()),
        "settings_stamp": settings_stamp(ctx.config, ctx.collection),
        "decision_stamp": token(ctx.decisions),
    }
    if cleanup:
        plan["extra_cleanup"] = [list(r) for r in cleanup]
    if outside_extras:
        plan["outside_extras"] = outside_extras
    plan["progress"] = {
        "total": len(rows),
        "downloaded": sum(r["downloaded"] for r in rows),
        "subtitled": sum(r["subtitle_satisfied"] for r in rows),
        "published": sum(r["published"] for r in rows),
        "waived": sum(r["waived"] for r in rows),
    }
    plan["id"] = plan["plan_version"] = plan_version(plan)
    return plan


def build_plan(data_dir, config, collection, assets, decisions=None):
    decisions = decisions or {}
    cid = str(collection["id"])
    if any(a.get("specials_as_episodes") for a in assets):
        collection = {**collection, "specials_as_episodes": True}
    targets = {t["key"]: t for t in collection["targets"]}
    root = library_root(config, collection)
    roots = source_roots(data_dir, config)
    naming = _plan_naming(data_dir, config, collection, root)
    listing = []
    assets, roles = sort_files(
        collection, assets, decisions, collection.get("film_neighbours")
    )
    found, issues, extras = _source_entries(
        data_dir, config, collection, assets, decisions, targets, listing, roles
    )
    extra_videos = _extra_video_ids(extras)
    indexed, videos = indexed_subtitles(
        assets, found, roots, collection, extra_videos=extra_videos
    )
    audio_index = indexed_audio(assets, found, roots, collection, extra_videos=extra_videos)
    prior = _published_targets(data_dir, cid)
    installed_versions = active_versions(data_dir, cid)
    transfer_meta = _unknown_tier_transfers(data_dir, installed_versions)
    # Items of this collection that a BD release (here or in another collection) replaced.
    swept = replaced_items(data_dir, cid)
    swept_episodes = {k: v for k, v in swept.items() if not k.startswith(EXTRA_PREFIX)}
    swept_extras = {v["source"] for k, v in swept.items() if k.startswith(EXTRA_PREFIX)}
    found = _without_retired_sources(data_dir, cid, found, installed_versions)
    transfer_keys, installed_by_transfer = _episodes_by_transfer(
        found, installed_versions
    )
    sub_meta = collection.get("subscription") or {}
    allow_v2_replace = bool(config.get("rss_v2_enabled", False)) and bool(
        collection.get("allow_v2_replace", sub_meta.get("allow_v2_replace", False))
    )
    loaded = pool(data_dir, collection)
    decisions = sanitize_subtitles(decisions, loaded, fits_episode)
    loaded, bundles = _bundled_subtitles(loaded, assets, collection, videos)
    ctx = _PlanContext(
        data_dir=data_dir,
        config=config,
        collection=collection,
        cid=cid,
        targets=targets,
        root=root,
        roots=roots,
        naming=naming,
        decisions=decisions,
        prior=prior,
        installed_versions=installed_versions,
        transfer_meta=transfer_meta,
        swept_episodes=swept_episodes,
        transfer_keys=transfer_keys,
        installed_by_transfer=installed_by_transfer,
        allow_v2_replace=allow_v2_replace,
        sub_meta=sub_meta,
        loaded=loaded,
        bundles=bundles,
        indexed=indexed,
        audio_index=audio_index,
        ordering_issue=_ordering_issue(data_dir, root, collection),
        transfer_roles=dict(collection.get("transfer_roles") or {}),
    )
    rows, files, swaps = [], [], []
    for key, target in targets.items():
        rows.append(_plan_target(ctx, key, target, found.get(key, []), files, swaps))
    files = _drop_blocked_files(rows, files)
    replacing = _settle_replaces(files, rows)
    doomed_files = {p for group in replacing.values() for r in group for p in r["files"]}
    ctx.film_home = next((Path(f["destination"]).parent for f in files if f["key"] == "movie"), None)
    extra_doomed, extra_cleanup, outside_extras = _retiring_extras(ctx, replacing)
    doomed_files |= extra_doomed
    doomed_file_keys = {_path_key(Path(p)) for p in doomed_files}
    for row in rows:
        issues.extend(row["issues"])
    if not ctx.ordering_issue and any(row["destination"] for row in rows):
        _add_extras(
            ctx, assets, extras, files, issues, swept_extras, extra_doomed, extra_cleanup
        )
    _assign_modes(files, root, config, doomed_file_keys)
    plan = _assemble_plan(
        ctx, rows, issues, files, swaps, extras, extra_cleanup, outside_extras
    )
    plan["videos"] = listing
    return plan
