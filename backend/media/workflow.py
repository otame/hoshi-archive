"""Compute a side-effect-free library plan from individually mapped source files."""

import os
import re
import unicodedata
from collections import defaultdict
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path

from ..bd_structure import episode_evidence, seasons_in, titles_of
from ..release_groups import credited_groups, preferred_name
from .episode_audio import indexed_audio
from .mux_publish import mux_status
from .naming import configured_naming, show_naming
from .core import (
    MediaError,
    VIDEO_SUFFIXES,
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
from . import rar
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


def _embedded(streams, names=()):
    options = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        title = tags.get("title", "")
        lang = language(title)
        if lang == "und":
            lang = language(
                tags.get("language_ietf")
                or tags.get("language-ietf")
                or tags.get("language", "")
            )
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


from .decisions import (
    chosen_subtitle_id,
    is_hardsub_confirmed,
    is_waived,
    sanitize_subtitles,
)
from .ledger import (
    _load_transfer_metadata,
    active_versions,
    candidate_version_id,
    classify_source_text,
    has_bd_or_disc_source,
    legacy_version_id,
    tier_rank,
)
from .replace import (
    EXTRA_PREFIX,
    doomed_extras,
    is_bd,
    outside_season_extras,
    plan_episode,
    plan_outside,
    replaced_items,
    season_of,
    sibling_collections,
)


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
        *_embedded(media["streams"], work_titles),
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
            and collection["order"] == "aired"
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


def _bundled_subtitles(data_dir, collection, asset, rel, roots, assets):
    """Import the subtitles of a ZIP, 7z or RAR that came with the download.

    Members go to the private subtitle pool, never next to the download, so a torrent
    that is still seeding stays byte-for-byte unchanged.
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
        later = rar.volumes(path)[1:]
        for volume in later:
            confined(volume, roots)
    if sum(p.stat().st_size for p in (path, *later)) > 96 * 1024**2:
        return []

    def run():
        result = import_subtitles(
            data_dir,
            collection,
            path.name,
            path if path.suffix.lower() == ".rar" else path.read_bytes(),
            "bundled",
            {"bundle_label": rel, "bundle_transfer": tid},
        )
        for problem in result["issues"]:
            if problem["code"] == "RAR_TOOL":
                # A decoder installed later reads it then: do not keep this result.
                raise MediaError(problem["code"], problem["message"])
        return result

    key = bundle_key(path, stamp(path), tid, later)
    return _once(data_dir, collection, key, run)["issues"]


def _source_entries(data_dir, config, collection, assets, decisions, all_keys):
    found, issues, extras = defaultdict(list), [], []
    roots = source_roots(data_dir, config)
    include_specials = any(k.startswith("S00") for k in all_keys)
    continuations = transfer_continuations(assets, collection)
    for a in assets:
        rel = str(a.get("relative") or Path(a["path"]).name)
        continued = continuations.get(a.get("transfer_id")) or {}
        category = classify_in(collection, rel)
        manual_map = decisions.get("mappings") or {}
        asset_id = str(a.get("transfer_id", "")) + ":" + rel
        manual = asset_id in manual_map or rel in manual_map
        if manual and category == "extra":
            category = "video"  # The user's own assignment outranks the file name.
        if category != "video":
            extras.append(
                {"relative": rel, "type": category, "transfer_id": a.get("transfer_id")}
            )
            if category == "disc":
                issues.append(issue("DISC_UNSUPPORTED", "原盘待处理", relative=rel))
            suffix = Path(rel).suffix.lower()
            if (
                category in ("auxiliary", "fonts")
                and suffix in (".zip", ".7z", ".rar")
                and not rar.continues(rel)  # read through the set's first volume
            ):
                try:
                    issues.extend(
                        _bundled_subtitles(data_dir, collection, a, rel, roots, assets)
                    )
                except MediaError as exc:
                    issues.append(
                        exc.issue(relative=rel)
                        if exc.code == "RAR_TOOL"
                        else issue(
                            "SUBTITLE_ARCHIVE",
                            "同包字幕归档无法读取"
                            + ("：" + exc.message if suffix == ".rar" else ""),
                            relative=rel,
                        )
                    )
                except OSError:
                    issues.append(
                        issue("SUBTITLE_ARCHIVE", "同包字幕归档无法读取", relative=rel)
                    )
            continue
        try:
            path = confined(a["path"], roots)
        except MediaError as exc:
            issues.append(exc.issue(relative=rel))
            continue
        if (
            not path.is_file()
            or a.get("complete") is False
            or a.get("size") is not None
            and path.stat().st_size != a["size"]
        ):
            issues.append(issue("FILE_UNAVAILABLE", "等待下载文件就绪", relative=rel))
            continue
        if manual:
            keys = manual_map.get(asset_id, manual_map.get(rel)) or []
            if isinstance(keys, str):
                keys = [keys]
            if not keys:  # explicit ignore
                continue
            reason = "manual"
        elif (
            a.get("link_role") == "episode"
            and isinstance(a.get("link_target_keys"), list)
            and len(a["link_target_keys"]) == 1
        ):
            target_key = str(a["link_target_keys"][0])
            ep_offset = int(a.get("episode_offset") or 0)
            tmatch = re.fullmatch(r"S(\d+)E(\d+)", target_key)
            if tmatch:
                want_season, want_ep = int(tmatch[1]), int(tmatch[2])
                ev = episode_evidence(
                    rel,
                    a.get("release", ""),
                    default_season=want_season,
                    work=collection["work"],
                    use_release_season=False,
                )
                if (
                    not ev.is_decimal_or_recap
                    and len(ev.numbers) == 1
                    and (ev.season if ev.season is not None else want_season)
                    == want_season
                    and int(ev.numbers[0]) + ep_offset == want_ep
                ):
                    keys = [episode_key(want_season, want_ep)]
                    reason = "episode_offset" if ep_offset else "episode_link"
                elif not ev.is_decimal_or_recap and not ev.numbers:
                    rel_ev = episode_evidence(
                        a.get("release", ""),
                        "",
                        default_season=want_season,
                        work=collection["work"],
                    )
                    if (
                        not rel_ev.is_decimal_or_recap
                        and len(rel_ev.numbers) == 1
                        and (
                            rel_ev.season
                            if rel_ev.season is not None
                            else want_season
                        )
                        == want_season
                        and int(rel_ev.numbers[0]) + ep_offset == want_ep
                    ):
                        keys = [episode_key(want_season, want_ep)]
                        reason = "episode_offset" if ep_offset else "episode_link"
                    else:
                        keys, reason = [], "MAPPING_REQUIRED"
                else:
                    keys, reason = [], "MAPPING_CONFLICT"
            else:
                keys, reason = source_keys(
                    rel,
                    collection,
                    release=a.get("release", ""),
                    continuations=continued,
                )
        else:
            keys, reason = source_keys(
                rel, collection, release=a.get("release", ""), continuations=continued
            )
            if keys and (
                collection.get("order") == "dvd"
                and a.get("order") != "dvd"
                and not re.search(
                    r"DVD[ ._-]*order", rel + " " + str(a.get("release", "")), re.I
                )
            ):
                keys, reason = [], "MAPPING_REQUIRED"
            if (
                keys
                and include_specials
                and any(not k.startswith("S00") for k in keys)
                and classify(rel, None, collection["work"]) == "extra"
            ):
                keys, reason = [], "MAPPING_REQUIRED"
        if not keys:
            issues.append(
                issue(
                    reason
                    if not keys and reason.startswith("MAPPING")
                    else "MAPPING_REQUIRED",
                    "请确认该文件的季集范围",
                    relative=rel,
                    asset_id=asset_id,
                    suggested=keys,
                )
            )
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
    by_rel = defaultdict(list)
    transfer_seasons = defaultdict(set)
    releases = {}
    continuations = transfer_continuations(assets, collection)
    for a in assets:
        transfer = a.get("transfer_id")
        relative = a.get("relative") or Path(a["path"]).name
        by_rel[(transfer, relative)].append(a)
        if transfer is not None:
            if a.get("release"):
                releases[transfer] = a["release"]
            if classify_in(collection, relative) == "video":
                transfer_seasons[transfer].update(seasons_in(relative))
    folders = {}
    published_seasons = defaultdict(set)

    def location(season):
        if season not in folders:
            folder = other_folder(root, collection, season, naming)
            _validate_destination(folder, root)
            owners, previous = _extra_names(db, folder)
            if doomed:
                previous = {s: p for s, p in previous.items() if str(p) not in doomed}
                for path in doomed:
                    gone = Path(path)
                    if gone.parent == folder:
                        owners.pop(unicodedata.normalize("NFC", gone.stem).casefold(), None)
            folders[season] = (folder, owners, previous)
            for source in folders[season][2]:
                published_seasons[source].add(season)
        return folders[season]

    # A shared transfer can belong to several orders. A previously registered
    # source must not be written again just because another order implies a season.
    series_other = other_folder(root, collection, None, naming)
    if not series_other.is_symlink() and series_other.is_dir():
        location(None)
    if collection["work"]["kind"] == "tv" and series_other.parent.is_dir():
        _validate_destination(series_other.parent, root)
        for child in series_other.parent.iterdir():
            other = child / "Other"
            if (
                re.fullmatch(r"S(?:\d{2}|[1-9]\d{2,})", child.name)
                and not child.is_symlink()
                and not other.is_symlink()
                and other.is_dir()
            ):
                location(int(child.name[1:]))

    def destination_season(source, relative, transfer, release):
        requested = extra_season(
            collection,
            relative,
            release,
            transfer_seasons.get(transfer),
            continuations.get(transfer),
        )
        already = published_seasons.get(source)
        if not already or requested in already:
            return requested
        if len(already) == 1:
            return next(iter(already))
        raise MediaError("TARGET_CONFLICT", "该附属文件已有多个入库位置，请核对媒体库")

    matched_subs = {p for group in indexed.values() for p in group}
    loose_subtitles = {}

    def loose_destination(folder, name, src):
        dst = folder / "Subtitles" / name
        other = loose_subtitles.get(_path_key(dst))
        if (other is not None and other != src) or (
            dst.exists() and not same_content(src, dst)
        ):
            # The .idx and .sub files of a VobSub pair must still have the same stem.
            suffix = token(str(src.with_suffix("")))[:10]
            dst = dst.with_name(f"{dst.stem}-{suffix}{dst.suffix}")
        loose_subtitles[_path_key(dst)] = src
        return dst

    for info in extras:
        rel = info["relative"]
        for asset in by_rel.get((info.get("transfer_id"), rel), []):
            raw = Path(asset["path"])
            ext = raw.suffix.lower()
            if info["type"] != "extra" and ext not in SIDECARS:
                continue
            try:
                src = confined(raw, roots)
                if src in matched_subs:
                    continue
                if str(src) in swept_sources:
                    info.update(published=True, replaced=True)
                    continue
                if (
                    not src.is_file()
                    or asset.get("complete") is False
                    or (
                        asset.get("size") is not None
                        and src.stat().st_size != asset["size"]
                    )
                ):
                    raise MediaError("FILE_UNAVAILABLE", "等待下载附属文件就绪")
                key = "extra:" + token([asset.get("transfer_id"), rel])[:24]
                transfer = asset.get("transfer_id")
                season = destination_season(
                    src, rel, transfer, asset.get("release") or releases.get(transfer)
                )
                if (transfer, season) in retiring:
                    # Its pack is being replaced: do not take a name from the new pack.
                    info.update(published=True, replaced=True)
                    continue
                folder, owners, previous = location(season)
                if info["type"] == "extra":
                    dst = extra_destination(folder, season, rel, src, owners, previous)
                    video = _extra_video_operation(
                        db, key, src, dst, audio_index.get(src, []), info, doomed
                    )
                    dst = Path(video["destination"])
                    extrasubs = [
                        *_nearby(
                            src,
                            roots,
                            indexed.get(src),
                            names=titles_of(collection["work"]),
                        ),
                        *({**s, "trusted": True} for s in bundles.get(src, [])),
                    ]
                    entries = [
                        *sidecar_files(dst, key, extrasubs, None, "extra_subtitle"),
                        video,
                    ]
                else:
                    # Keep unassigned subtitles away from the episode sidecars.
                    name = (
                        clean_segment(src.stem)
                        + "-"
                        + token(str(Path(rel).with_suffix("")))[:8]
                        + ext
                    )
                    dst = previous.get(src) or loose_destination(folder, name, src)
                    entries = [file_operation(key, "extra_subtitle", src, dst)]
                # The source tells this pack's file apart from a later pack's file
                # that ends up on the same path.
                info.update(
                    destination=str(dst),
                    published=False,
                    extra_season=season,
                    source=str(src),
                )
                for entry in entries:
                    target = Path(entry["destination"])
                    if (
                        target.exists()
                        and str(target) not in doomed
                        and "audio" not in entry
                        and not same_content(Path(entry["source"]), target)
                    ):
                        raise MediaError(
                            "TARGET_CONFLICT", "附属文件的目标位置已有其他内容"
                        )
                info["published"] = all(
                    Path(e["destination"]).is_file() and e.get("mode") != "mux" for e in entries
                )
                files.extend(entries)
            except (MediaError, OSError) as exc:
                error = (
                    exc
                    if isinstance(exc, MediaError)
                    else MediaError("FILE_UNAVAILABLE", "附属文件读取失败")
                )
                issues.append(error.issue(relative=rel))
    for item in bundles.get(None, []):
        member = Path(item["label"])
        origin = item["bundle_label"] + "/" + str(member.with_suffix(""))
        src = Path(item["path"])
        if str(src) in swept_sources:
            continue
        name = (
            clean_segment(member.stem) + "-" + token(origin)[:8] + member.suffix.lower()
        )
        transfer = item.get("bundle_transfer")
        season = destination_season(src, origin, transfer, releases.get(transfer))
        if (transfer, season) in retiring:
            continue
        folder, _, previous = location(season)
        dst = previous.get(src) or loose_destination(folder, name, src)
        entries = file_operation("extra:" + item["id"], "extra_subtitle", src, dst)
        extras.append(
            {
                "relative": origin + member.suffix,
                "type": "subtitle",
                "extra_season": season,
                "published": same_content(src, dst),
                "destination": str(dst),
                "source": str(src),
            }
        )
        files.append(entries)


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


def build_plan(data_dir, config, collection, assets, decisions=None):
    decisions = decisions or {}
    cid = str(collection["id"])
    if any(a.get("specials_as_episodes") for a in assets):
        collection = {**collection, "specials_as_episodes": True}
    targets = {t["key"]: t for t in collection["targets"]}
    root = library_root(config, collection)
    roots = source_roots(data_dir, config)
    try:
        naming = show_naming(data_dir, config, collection, root)
    except MediaError:
        # An unusable title is reported on each episode row below.
        naming = configured_naming(config)
    found, issues, extras = _source_entries(
        data_dir, config, collection, assets, decisions, targets
    )
    indexed, videos = indexed_subtitles(assets, found, roots, collection)
    audio_index = indexed_audio(assets, found, roots, collection)
    with database(data_dir) as db:
        prior = {
            r["target"]: r
            for r in db.execute("SELECT * FROM published WHERE collection=?", (cid,))
        }
    installed_versions = active_versions(data_dir, cid)
    unknown_tids = {
        str(v["transfer_id"])
        for v in installed_versions.values()
        if (v.get("tier") or "unknown") == "unknown" and v.get("transfer_id")
    }
    transfer_meta = (
        _load_transfer_metadata(data_dir, unknown_tids) if unknown_tids else {}
    )
    # Items of this collection that a BD release (here or in another collection) replaced.
    swept = replaced_items(data_dir, cid)
    swept_episodes = {k: v for k, v in swept.items() if not k.startswith(EXTRA_PREFIX)}
    swept_extras = {v["source"] for k, v in swept.items() if k.startswith(EXTRA_PREFIX)}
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
    found = {
        k: [o for o in opts if str(o["path"]) not in retired_sources]
        for k, opts in found.items()
    }
    siblings = None
    listings = {}
    # Episodes each download covers here, and each installed download's episodes.
    transfer_keys = defaultdict(set)
    for k, opts in found.items():
        for o in opts:
            if (o["asset"] or {}).get("transfer_id"):
                transfer_keys[o["asset"]["transfer_id"]].add(k)
    installed_by_transfer = defaultdict(set)
    for k, v in installed_versions.items():
        if v.get("transfer_id"):
            installed_by_transfer[v["transfer_id"]].add(k)
    sub_meta = collection.get("subscription") or {}
    allow_v2_replace = bool(config.get("rss_v2_enabled", False)) and bool(
        collection.get("allow_v2_replace", sub_meta.get("allow_v2_replace", False))
    )
    loaded = pool(data_dir, collection)
    decisions = sanitize_subtitles(decisions, loaded, fits_episode)
    # Resolve each bundled member once, scoped to the torrent it came from.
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
    rows, files, swaps = [], [], []
    ordering_issue = None
    try:
        order_allowed(data_dir, root, collection)
    except MediaError as exc:
        ordering_issue = exc.issue()
    for key, target in targets.items():
        installed = installed_versions.get(key)
        installed_id = installed["id"] if installed else legacy_version_id(cid, key)
        installed_tier = (installed or {}).get("tier") or "unknown"
        installed_rev = max(1, int((installed or {}).get("revision") or 1))
        installed_group = str((installed or {}).get("release_group") or "")
        version_id = installed_id
        waived = is_waived(decisions, key, version_id=version_id)
        row = {
            "key": key,
            "title": target.get("title", ""),
            "version_id": version_id,
            "tier": installed_tier,
            "revision": installed_rev,
            "release_group": installed_group,
            "downloaded": False,
            "subtitle_satisfied": False,
            "subtitle_published": False,
            "waived": waived,
            "published": False,
            "status": "missing",
            "source": None,
            "destination": None,
            "subtitle": None,
            "issues": [],
            "candidates": [],
        }
        rows.append(row)
        options = found.get(key, [])
        if key in swept_episodes and key not in installed_versions and not options:
            # A BD release took this episode's place; it counts as done here. A download
            # added to this collection later still competes normally.
            by = swept_episodes[key]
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
            continue
        row["covering_transfers"] = sorted(
            {
                item["asset"]["transfer_id"]
                for item in options
                if item["asset"].get("transfer_id")
            }
        )
        previous = prior.get(key)
        v2_swap = False
        if previous and installed and options:
            v2_candidates = [
                o
                for o in options
                if _qualifies_v2_swap(o, installed, allow_v2_replace, roots=roots)
            ]
            if v2_candidates:
                best_v2 = max(v2_candidates, key=_option_revision)
                options = [best_v2]
                v2_swap = True
        if previous and not v2_swap and len(options) > 1:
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
                    and transfer_keys[o["asset"]["transfer_id"]]
                    >= installed_by_transfer[old_tid]
                    and is_bd(_option_tier(o, roots))
                ]
                options = fresh_bd if len(fresh_bd) == 1 else existing
        if previous and not options:
            # Persist completed state when a user subsequently retires a torrent.
            dest = confined(previous["dest"], [root])
            if dest.is_file():
                options = [
                    {
                        "path": dest,
                        "keys": [key],
                        "relative": dest.name,
                        "asset": {},
                        "reason": "previous",
                        "asset_id": "library:" + key,
                    }
                ]
        if not options:
            continue
        if len(options) > 1:
            row.update(downloaded=True, status="mapping_conflict")
            row["issues"].append(
                issue(
                    "MAPPING_CONFLICT",
                    "多个文件对应同一集，请确认或忽略其中一个",
                    key=key,
                    assets=[
                        {"relative": o["relative"], "asset_id": o["asset_id"]}
                        for o in options
                    ],
                )
            )
            continue
        item = options[0]
        path = item["path"]
        retired = item["reason"] == "previous"
        item_rev = installed_rev if retired else _option_revision(item)
        item_group = installed_group if retired else (_option_group(item) or installed_group)
        asset_tier = (
            ((item["asset"] or {}).get("tier") or "unknown")
            if retired
            else _option_tier(item, roots)
        )
        effective_installed_tier = (
            _resolved_installed_tier(installed, previous, roots, transfer_meta)
            if retired
            else installed_tier
        )
        candidate_tier = (
            effective_installed_tier
            if retired or asset_tier == "unknown"
            else asset_tier
        )
        row["tier"] = candidate_tier
        row["revision"] = installed_rev if v2_swap else item_rev
        row["release_group"] = item_group
        row["transfer_id"] = str((item["asset"] or {}).get("transfer_id") or "")
        if (
            installed is not None
            and not retired
            and (
                tier_rank(candidate_tier) > tier_rank(installed_tier) >= 0
                or v2_swap
            )
        ):
            version_id = candidate_version_id(cid, key, item["asset_id"], path)
            row["version_id"] = version_id
            row["waived"] = is_waived(decisions, key, version_id=version_id)
        row.update(
            downloaded=True,
            source=str(path),
            relative=item["relative"],
            mapping=item["reason"],
            source_identity=token([item["asset_id"], str(path), stamp(path)]),
        )
        try:
            audio = audio_index.get(path, [])
            if audio:
                row["external_audio"] = [a["relative"] for a in audio]
                if any(a.get("error") or not a.get("stamp") for a in audio):
                    raise MediaError(
                        "AUDIO_FILE_UNAVAILABLE",
                        "请等待外挂音轨下载完整或检查文件路径",
                    )
            suffix = ".mkv" if audio else path.suffix
            if (
                previous
                and Path(previous["dest"]).suffix.lower() == ".mkv"
                and (retired or previous["source"] == str(path))
            ):
                suffix = ".mkv"
            dest = _kept_destination(root, prior, key, item["keys"], suffix)
            if dest is None:
                dest = plex_path(
                    root,
                    collection["work"],
                    [targets[k] for k in item["keys"]],
                    suffix,
                    naming,
                )
            if retired:
                dest = Path(previous["dest"])
            row["destination"] = str(dest)
            # A BD clears every older version of this episode, including old files that
            # were put in its season folder by hand or by another tool. A new download
            # counts only on its own evidence (an unmarked file never inherits "BD"); a
            # BD already in place counts on its recorded tier / source evidence.
            def _plan_replaces():
                nonlocal siblings
                if siblings is None:
                    siblings = sibling_collections(data_dir, collection)
                return [
                    r
                    for r in plan_episode(
                        data_dir, collection, key, path, dest, siblings, listings
                    )
                    if not (r["own"] and r["source"] == str(path))
                ] + plan_outside(
                    data_dir, collection, key, path, dest, listings, root=root
                )

            effective_tier = effective_installed_tier if retired else asset_tier
            replaces = _plan_replaces() if is_bd(effective_tier) else []
            if not retired and any(r["own"] for r in replaces):
                version_id = candidate_version_id(cid, key, item["asset_id"], path)
                row["version_id"] = version_id
                row["waived"] = is_waived(decisions, key, version_id=version_id)
            doomed = {p for r in replaces for p in r["files"]}
            doomed_keys = {_path_key(Path(p)) for p in doomed}
            known_mux = False
            if previous and not audio and not any(r["own"] for r in replaces):
                with database(data_dir) as db:
                    known_mux = (
                        db.execute(
                            "SELECT 1 FROM episode_mux WHERE dest=? LIMIT 1",
                            (_path_key(dest),),
                        ).fetchone()
                        is not None
                    )
            mux = bool(audio) or known_mux
            prior_video = None
            # A BD replacement job retires the old release after the new MKV is installed.
            if mux and previous and previous["dest"] not in doomed:
                old = Path(previous["dest"])
                if old != dest and old.with_suffix(".mkv") == dest:
                    prior_video = {
                        "path": str(old),
                        "stamp": stamp(old) if old.exists() else None,
                    }
            need_v2_swap = False
            media = None
            if mux:
                _validate_destination(dest, root)
                if dest.exists() and _path_key(dest) not in doomed_keys:
                    with database(data_dir) as db:
                        summary = mux_status(db, cid, path, dest, audio)
                    if summary:
                        row["audio_mux"] = summary
                        row["published"] = not prior_video
                elif not audio:
                    raise MediaError(
                        "AUDIO_FILE_UNAVAILABLE", "需要原有外挂音轨才能重新生成视频"
                    )
            elif dest.exists():
                if not same_content(path, dest):
                    if v2_swap and installed and Path(installed["dest"]).resolve() == dest.resolve():
                        need_v2_swap = True
                        row["published"] = True
                    elif _path_key(dest) not in doomed_keys:
                        if not retired and effective_tier == "unknown":
                            try:
                                media = probe(path, config)
                            except MediaError as exc:
                                if exc.code != "PROBE_UNAVAILABLE":
                                    raise
                            if media is not None and _media_is_bd(media):
                                effective_tier = asset_tier = "bdrip"
                                row["tier"] = "bdrip"
                                replaces = _plan_replaces()
                                if any(r["own"] for r in replaces):
                                    version_id = candidate_version_id(
                                        cid, key, item["asset_id"], path
                                    )
                                    row["version_id"] = version_id
                                    row["waived"] = is_waived(
                                        decisions, key, version_id=version_id
                                    )
                                doomed = {p for r in replaces for p in r["files"]}
                                doomed_keys = {_path_key(Path(p)) for p in doomed}
                        if _path_key(dest) not in doomed_keys:
                            raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
                else:
                    row["published"] = True
            if media is None:
                media = probe(path, config)
            if effective_tier == "unknown" and _media_is_bd(media):
                effective_tier = "bdrip"
                row["tier"] = "bdrip"
                replaces = _plan_replaces()
                if not retired and any(r["own"] for r in replaces):
                    version_id = candidate_version_id(cid, key, item["asset_id"], path)
                    row["version_id"] = version_id
                    row["waived"] = is_waived(decisions, key, version_id=version_id)
                doomed = {p for r in replaces for p in r["files"]}
                doomed_keys = {_path_key(Path(p)) for p in doomed}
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
            with database(data_dir) if retired else nullcontext() as provenance:
                options = _collect_candidates(
                    key,
                    path,
                    item["asset"],
                    media,
                    [*loaded, *bundles.get(path, [])],
                    [*roots, root],
                    decisions,
                    collection,
                    indexed.get(path),
                    provenance,
                    version_id=version_id,
                )
            row["duration_seconds"] = media.get("format", {}).get("duration")
            chosen = _select(
                options,
                key,
                decisions,
                collection.get("policy") or {},
                version_id=version_id,
            )
            row["candidates"] = [
                {k: v for k, v in o.items() if k != "path"} for o in options
            ]
            # A manual burned-in subtitle decision belongs to the inspected video
            # version. Accept both current and legacy (device-numbered) identities.
            legacy_source_identity = token(
                [item["asset_id"], str(path), legacy_stamp(path)]
            )
            hard_confirmed = is_hardsub_confirmed(
                decisions,
                key,
                {row["source_identity"], legacy_source_identity},
                version_id=version_id,
            )
            subtitle_assumption = (
                collection.get("subtitle_assumption")
                or sub_meta.get("subtitle_assumption")
                or "hardsub_zh_hans"
            )
            implicit_web_sub = (
                collection.get("kind") == "tracking"
                and row["tier"] == "web"
                and subtitle_assumption != "detect"
            )
            row["subtitle_satisfied"] = bool(
                chosen or hard_confirmed or implicit_web_sub
            )
            if implicit_web_sub and not chosen and not hard_confirmed:
                row["subtitle_assumed"] = subtitle_assumption
                row["subtitle_assumption"] = subtitle_assumption
            row["local_simplified"] = any(
                o["source"] in {"embedded", "sidecar", "bundled"}
                and o.get("trusted")
                and o.get("language") == "zh-Hans"
                and allowed(o, {})
                and not o.get("needs_assignment")
                for o in options
            )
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
            if ordering_issue:
                raise MediaError(ordering_issue["code"], ordering_issue["message"])
            if need_v2_swap:
                from .supersede import has_published_sidecars

                with database(data_dir) as db:
                    if has_published_sidecars(db, dest, installed["id"]):
                        raise MediaError(
                            "SUPERSEDE_SIDECAR_UNSUPPORTED",
                            "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
                        )
                row["status"] = "ready"
                row["pending_swap"] = True
                row["candidate_revision"] = item_rev
                swaps.append(
                    {
                        "key": key,
                        "from_version": installed["id"],
                        "to_version": version_id,
                        "old_tier": "web",
                        "new_tier": "web",
                        "old_revision": installed_rev,
                        "new_revision": item_rev,
                        "old_group": installed_group,
                        "new_group": item_group,
                        "source": str(path),
                        "destination": str(dest),
                        "stamp": stamp(path),
                        "transfer_id": str((item["asset"] or {}).get("transfer_id") or ""),
                        "subtitle_snapshot": {
                            "assumption": subtitle_assumption if implicit_web_sub else "",
                            "satisfied": row["subtitle_satisfied"],
                        },
                    }
                )
                continue
            companions = sidecar_files(dest, key, options, chosen)
            if retired:
                if (
                    chosen
                    and chosen.get("path")
                    and Path(chosen["path"]).is_relative_to(root)
                ):
                    row["subtitle_published"] = True
                companions = [
                    f for f in companions if not Path(f["source"]).is_relative_to(root)
                ]
            explicit_sub = bool(
                chosen_subtitle_id(decisions, key, version_id=version_id)
            )
            for entry in companions:
                side, sub = Path(entry["destination"]), Path(entry["source"])
                if (
                    side.exists()
                    and not same_content(sub, side)
                    and _path_key(side) not in doomed_keys
                ):
                    if (
                        explicit_sub
                        and chosen
                        and chosen.get("path") == str(sub)
                        and subtitle_owned(data_dir, side)
                    ):
                        entry["replace_owned"] = True
                    else:
                        raise MediaError("TARGET_CONFLICT", "媒体库已有其他版本的同名字幕")
                if chosen and chosen.get("path") == str(sub):
                    row["subtitle_published"] = (
                        row["published"]
                        and side.is_file()
                        and _path_key(side) not in doomed_keys
                        and not entry.get("replace_owned")
                    )
            files.extend(companions)
            row["status"] = "published" if row["published"] else "ready"
            files.append(
                {
                    "key": key,
                    "kind": "video",
                    "source": str(path),
                    "destination": str(dest),
                    "stamp": stamp(path),
                    "tier": row["tier"],
                    "revision": item_rev,
                    "release_group": item_group,
                    "transfer_id": str((item["asset"] or {}).get("transfer_id") or ""),
                    "version_id": version_id,
                    **(
                        {
                            "audio": audio,
                            "mode": "existing" if row["published"] else "mux",
                        }
                        if mux
                        else {}
                    ),
                    **({"prior_video": prior_video} if prior_video else {}),
                    **({"replaces": replaces} if replaces else {}),
                }
            )
        except (MediaError, OSError) as exc:
            error = (
                exc
                if isinstance(exc, MediaError)
                else MediaError("FILE_UNAVAILABLE", "源文件或目标目录不可读")
            )
            row["status"] = error.code.lower()
            row["issues"].append(error.issue(key=key))
    # A merged MKV and its sidecars must represent one complete, approved unit.
    blocked = {
        r["source"]
        for r in rows
        if r["source"] and r["status"] not in ("ready", "published")
    }
    files = [
        f
        for f in files
        if not any(r["key"] == f["key"] and r["source"] in blocked for r in rows)
    ]
    # An old file holding several episodes goes only when this plan brings all of them.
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
    doomed_files = {p for group in replacing.values() for r in group for p in r["files"]}
    extra_doomed, extra_cleanup = doomed_extras(
        data_dir,
        cid,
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
    # Outside extras of a season go once all its outside episode files go in this plan.
    outside_by_season = defaultdict(set)
    for group in replacing.values():
        for r in group:
            if r.get("outside"):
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
    extra_doomed = extra_doomed | {p for e in outside_extras for p in e["files"]}
    doomed_files |= extra_doomed
    doomed_file_keys = {_path_key(Path(p)) for p in doomed_files}
    for row in rows:
        issues.extend(row["issues"])
    if not ordering_issue and any(row["destination"] for row in rows):
        try:
            with database(data_dir) as db:
                _plan_extras(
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
                    naming,
                    doomed=extra_doomed,
                    swept_sources=swept_extras,
                    retiring={(t, s) for o, t, s in extra_cleanup if o == cid},
                )
        except (MediaError, OSError) as exc:
            issues.append(
                exc.issue()
                if isinstance(exc, MediaError)
                else issue("FILE_UNAVAILABLE", "特典目录读取失败")
            )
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
    bytes_by_path = {
        f["destination"]: f["size"] for f in files if f["mode"] in {"copy", "mux"}
    }
    plan = {
        "collection_id": cid,
        "rows": rows,
        "issues": issues,
        "files": files,
        "swaps": swaps,
        "extras": extras,
        "required_bytes": sum(bytes_by_path.values()),
        "settings_stamp": settings_stamp(config, collection),
        "decision_stamp": token(decisions),
    }
    if extra_cleanup:
        plan["extra_cleanup"] = [list(r) for r in extra_cleanup]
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
