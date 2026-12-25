"""Map downloaded files to episodes and discover nearby and archived subtitles."""

import hashlib
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from ..bd_structure import (
    bonus_kind,
    episode_evidence,
    has_decimal_episode,
    in_specials_directory,
)
from ..orders import follows_broadcast, group_of
from ..release_seasons import episode_matches
from . import rar
from .arc_mapping import arc_directory, plan_transfer_arcs
from .core import (
    MediaError,
    active_plan_caches,
    classify,
    classify_in,
    confined,
    confirmed_key,
    confirmed_part,
    episode_key,
    issue,
    probe,
    runtime_matches,
    scoped_keys,
    source_keys,
    special_by_title,
    stamp,
    token,
    transfer_continuations,
)
from .decisions import part_number
from .publish import (
    _path_key,
    source_roots,
)
from .release_assets import (
    SIDECARS,
    association,
    same_video_name,
)
from .subtitles import (
    BROKEN_HEAD,
    LIMIT_FILE,
    TEXT,
    bundle_key,
    import_subtitles,
    inspect_text,
    language,
    purpose,
    recorded_label,
)


@lru_cache(maxsize=1024)
def _text_candidate(name, path, signature, names=()):
    if signature[2] > LIMIT_FILE:
        raise MediaError("SUBTITLE_LIMIT", "单个字幕超过大小限制")
    raw = Path(path).read_bytes()
    return {**inspect_text(name, raw, names), "sha256": hashlib.sha256(raw).hexdigest()}


def _resolved_roots(roots, caches):
    raw = tuple(str(r) for r in roots if r)
    if caches is not None:
        cached = caches["roots"].get(raw)
        if cached is not None:
            return cached
    resolved = tuple(Path(r).resolve() for r in raw)
    if caches is not None:
        caches["roots"][raw] = resolved
    return resolved


def _folder_sidecars(folder, resolved_roots, caches):
    key = (str(folder), resolved_roots)
    if caches is not None:
        cached = caches["sidecar_dirs"].get(key)
        if cached is not None:
            return cached
    if not folder.is_dir():
        found = ()
    else:
        resolved_folder = folder.resolve()
        if not any(resolved_folder.is_relative_to(r) for r in resolved_roots):
            found = ()
        else:
            found = tuple(
                entry for entry in folder.iterdir() if entry.suffix.lower() in SIDECARS
            )
    if caches is not None:
        caches["sidecar_dirs"][key] = found
    return found


def nearby_subtitles(path, roots, indexed=None, published_db=None, names=()):
    entries = dict(indexed or {})
    caches = active_plan_caches()
    resolved_roots = _resolved_roots(roots, caches)
    for folder in [path.parent, path.parent / "Subs", path.parent / "Subtitles"]:
        for entry in _folder_sidecars(folder, resolved_roots, caches):
            if not same_video_name(entry.name, path):
                continue
            entry = confined(entry, roots)
            entries.setdefault(entry, entry.name)
    for entry, label in sorted(entries.items()):
        if not entry.is_file():
            continue
        written = ""
        if published_db:
            record = published_db.execute(
                "SELECT source FROM writes WHERE dest=? AND phase='done'",
                (_path_key(entry),),
            ).fetchone()
            if record and Path(record["source"]) != entry:
                written = entry.name
                # 成品名只写 .zh，简繁、配音和地区要从来源的原名里认；显示仍用成品名。
                source = Path(record["source"])
                if recorded := recorded_label(published_db, source):
                    label = recorded
                elif not re.fullmatch(r"[0-9a-f]{64}", source.stem):
                    label = "/".join(source.parts[-2:])
        item = {"language": language(label), "purpose": purpose(label, names)}
        ext = entry.suffix.lower()
        if ext in TEXT:
            try:
                item.update(
                    _text_candidate(label, str(entry), tuple(stamp(entry)), names)
                )
            except MediaError as exc:
                item["invalid"] = exc.message
            if item.get("broken_head"):
                item["invalid"] = BROKEN_HEAD + "；在「只补字幕」里修复，或重新上传这份，写入时只改文件头"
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
                # 名字只写了「中文」时，以对白里读出的简繁为准。
                if script != "zh" or not item["language"].startswith("zh-"):
                    item["language"] = script
                    item.pop("language_source", None)
                break
        if item["language"] == "und" and label != entry.name:
            # 源文件名没标语言，入库时写进成品名的是核对过的结果。
            item["language"] = language(entry.name)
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
            **({"written": written} if written else {}),
        }


def file_not_ready(path, asset):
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
    fixed = bool(asset.get("season_fixed"))
    if episode_matches(ev, want_season, want_ep, ep_offset, parts, season_fixed=fixed):
        return [episode_key(want_season, want_ep)], reason
    if ev.is_decimal_or_recap or ev.numbers:
        return [], "MAPPING_CONFLICT"
    rel_ev = episode_evidence(
        asset.get("release", ""),
        "",
        default_season=want_season,
        work=collection["work"],
    )
    if episode_matches(rel_ev, want_season, want_ep, ep_offset, parts, season_fixed=fixed):
        return [episode_key(want_season, want_ep)], reason
    if want_season == 0:
        specials = collection["targets"]
        titled = special_by_title(rel, specials, collection["work"]) or special_by_title(
            str(asset.get("release", "")).replace("/", " "), specials, collection["work"]
        )
        if titled == [target_key]:
            return titled, "special_title"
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


def _prepare_arc_plans(assets, collection, decisions, roots, roles):
    """Pre-compute story-arc mappings per transfer for seasonless subdirectory videos."""
    if collection.get("work", {}).get("kind") != "tv":
        return {}
    manual_map = decisions.get("mappings") or {}
    extra_assets = set(decisions.get("extra_assets") or ())
    candidates_by_transfer = defaultdict(list)
    release_by_transfer = {}
    manual_by_transfer_dir = defaultdict(lambda: defaultdict(set))
    explicit_by_transfer = defaultdict(set)
    dvd_order = collection.get("order") == "dvd"
    work = collection["work"]

    for a in assets:
        tid = a.get("transfer_id")
        if a.get("selected"):
            continue  # 只收指定几集的下载按选定的范围对集。
        rel = str(a.get("relative") or Path(a["path"]).name)
        asset_id = str(tid or "") + ":" + rel
        if a.get("release"):
            release_by_transfer.setdefault(tid, a["release"])
        if asset_id in extra_assets and manual_map.get(asset_id) == []:
            continue
        manual = asset_id in manual_map or rel in manual_map
        category = classify_in(collection, rel)
        role = (roles or {}).get(asset_id)
        if manual and category == "extra":
            category = "video"
        elif role == "extra":
            category = "extra"
        if category != "video" or role == "film":
            continue
        try:
            path = confined(a["path"], roots)
        except MediaError:
            continue
        if file_not_ready(path, a):
            continue
        if manual:
            keys = _manual_keys(manual_map, asset_id, rel)
            if keys:
                explicit_by_transfer[tid].update(keys)
                dkey, _ = arc_directory(rel)
                if dkey:
                    manual_by_transfer_dir[tid][dkey].update(keys)
            continue
        if _links_one_episode(a):
            continue
        if dvd_order and a.get("order") != "dvd" and not re.search(
            r"DVD[ ._-]*order", rel + " " + str(a.get("release", "")), re.I
        ):
            continue
        ev = episode_evidence(rel, "", work=work, use_release_season=False)
        if ev.season is not None and ev.numbers:
            explicit_by_transfer[tid].update(
                episode_key(ev.season, n) for n in ev.numbers
            )
            continue
        if in_specials_directory(rel):
            continue
        candidates_by_transfer[tid].append({"asset_id": asset_id, "relative": rel})

    plans = {}
    for tid, cand_videos in candidates_by_transfer.items():
        plan = plan_transfer_arcs(
            cand_videos,
            collection,
            release=release_by_transfer.get(tid, ""),
            manual_by_dir=manual_by_transfer_dir.get(tid),
            explicit_keys=explicit_by_transfer.get(tid),
        )
        if plan.active:
            plans[tid] = plan
    return plans


def _bonus(category, role, rel, collection):
    """按文件名会归入附加视频的，记下它是哪一类；手动改动以后仍列在附加视频里。"""
    if category != "extra" and role != "extra":
        return {}
    return {"bonus": bonus_kind(rel, collection["work"]) or "other"}


def _automatic_extra(rel, ident, transfer, bonus):
    return {
        "relative": rel,
        "asset_id": ident,
        "transfer_id": transfer,
        "keys": [],
        "mapping": "extra",
        "extra": True,
        **bonus,
    }


def source_entries(
    data_dir,
    config,
    collection,
    assets,
    decisions,
    all_keys,
    listing=None,
    roles=None,
    arc_plans=None,
):
    """Sort the downloaded files into episodes, extras and problems.

    ``roles`` is what ``movie_pack.sort_files`` made of a movie's other videos.

    ``listing``, when given, receives every main video with the episodes it stands
    for right now (none when it is unassigned or ignored): what a person
    re-sequencing a pack by hand chooses from.
    """
    found, issues, extras = defaultdict(list), [], []
    outside = defaultdict(list)
    listing = [] if listing is None else listing
    roots = source_roots(data_dir, config)
    special_keys = {k for k in all_keys if k.startswith("S00")}
    pending_specials = []
    continuations = transfer_continuations(assets, collection)
    computed_arcs = _prepare_arc_plans(assets, collection, decisions, roots, roles)
    if arc_plans is not None:
        arc_plans.update(computed_arcs)
    for a in assets:
        rel = str(a.get("relative") or Path(a["path"]).name)
        continued = continuations.get(a.get("transfer_id")) or {}
        category = classify_in(collection, rel)
        manual_map = decisions.get("mappings") or {}
        asset_id = str(a.get("transfer_id", "")) + ":" + rel
        manual = asset_id in manual_map or rel in manual_map
        # 下载前后核对清单时给这个文件定的集号；之后在片单里另外改过的，以改过的为准。
        picked = None if manual else confirmed_key(a.get("selected"), rel)
        manual = manual or picked is not None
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
                    **_bonus(category, role, rel, collection),
                }
            )
            continue
        bonus = _bonus(category, role, rel, collection)
        if manual and category == "extra":
            category = "video"  # The user's own assignment outranks the file name.
        elif role == "extra":
            category = "extra"
        if category != "video":
            extras.append(
                {"relative": rel, "type": category, "transfer_id": a.get("transfer_id")}
            )
            if category == "extra":
                # 自动归入 Other 的也列出来，可以逐个忽略或改成某一集。
                listing.append(_automatic_extra(rel, asset_id, a.get("transfer_id"), bonus))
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
            **bonus,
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
        if file_not_ready(path, a):
            issues.append(issue("FILE_UNAVAILABLE", "等待下载文件就绪", relative=rel))
            continue
        if manual:
            keys = _manual_keys(manual_map, asset_id, rel) if picked is None else [picked]
            if not any(keys):  # explicit ignore
                continue
            reason = "manual"
        elif _links_one_episode(a):
            keys, reason = _linked_episode_keys(a, rel, collection, continued)
        elif (scope := a.get("selected")) and scope["keys"] != ["movie"]:
            keys, reason = scoped_keys(
                rel, scope, {**collection, "parts": a.get("parts") or collection.get("parts")},
                release=a.get("release", ""),
            )
            if keys and not set(keys) <= set(scope["keys"]):
                keys, reason = [], "MAPPING_CONFLICT"  # 只收选定的集，不碰其他集。
        elif (
            (arc_plan := computed_arcs.get(a.get("transfer_id")))
            and asset_id in arc_plan.paused_videos
        ):
            issues.append(arc_plan.paused_videos[asset_id])
            continue
        elif (
            (arc_plan := computed_arcs.get(a.get("transfer_id")))
            and asset_id in arc_plan.video_mappings
        ):
            keys, reason = arc_plan.video_mappings[asset_id]
        else:
            keys, reason = _inferred_keys(
                a, rel, collection, continued, bool(special_keys)
            )
            if reason == "special_title" and len(keys) == 1:
                target = all_keys.get(keys[0]) if isinstance(all_keys, dict) else None
                if target and target.get("runtime"):
                    try:
                        media = probe(path, config)
                        dur = float((media.get("format") or {}).get("duration") or 0)
                    except (MediaError, OSError, TypeError, ValueError):
                        dur = 0.0
                    if runtime_matches(dur, target.get("runtime")) is False:
                        keys, reason = [], "MAPPING_REQUIRED"
        part = None
        if manual and len(keys) == 1:
            part = (
                part_number(decisions, keys[0], asset_id, rel)
                if picked is None else confirmed_part(a.get("selected"), rel)
            )
        if keys:
            listed.update(keys=list(keys), mapping=reason, **({"part": part} if part else {}))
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
            else:
                outside[a.get("transfer_id")].append((rel, keys[0]))
            continue
        item = {
            "asset": a,
            "path": path,
            "keys": keys,
            "reason": reason,
            "relative": rel,
            "asset_id": asset_id,
            **({"part": part} if part else {}),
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
                rel, ident = problem["relative"], problem["asset_id"]
                kept = _automatic_extra(
                    rel, ident, transfer, _bonus("extra", None, rel, collection)
                )
                listing[:] = [kept if v["asset_id"] == ident else v for v in listing]
            else:
                issues.append(problem)
    issues.extend(_all_outside(found, outside))
    return found, issues, extras


def _all_outside(found, outside):
    """A download none of whose episodes were selected. Some extra episodes in a pack are
    normal; when it is all of them, their numbers were probably read wrongly, and the
    download would otherwise lie there without a word."""
    used = {item["asset"].get("transfer_id") for items in found.values() for item in items}
    for transfer, videos in outside.items():
        if transfer in used:
            continue
        keys = sorted({key for _, key in videos})
        span = keys[0] if len(keys) == 1 else f"{keys[0]}–{keys[-1]}"
        yield issue(
            "PACK_OUTSIDE",
            f"下载里的 {len(videos)} 个视频认成了 {span}，都不在片单里，没有入库。"
            "请在「修正文件与目标集的对应」里核对",
            relative=videos[0][0],
            transfer_id=transfer,
        )


def bundled_subtitles(loaded, assets, collection, videos, *, arc_plans=None):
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
                arc_plan=(arc_plans or {}).get(item["bundle_transfer"]),
            )
            bundles[matched].append(item)
    return loaded, bundles
