"""Discover additional seasons in a BD download and expand the existing archive."""

import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from fastapi import HTTPException

from . import catalog, uncounted
from .bd_structure import (
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    in_shorts_directory,
    in_specials_directory,
    mask_titles,
    titles_of,
)
from .media.core import (
    AUDIO_SUFFIXES,
    classify,
    episode_key,
    season_continuations,
    token,
)
from .media.release_assets import SIDECARS, same_video_name
from .orders import follows_broadcast
from .storage import compute_collection_identity, compute_owner_key, dump

_sp_reel = re.compile(
    r"(?:^|[\W_])(?:events?(?:[ ._-]*\d+[a-z]?)?|compilations?|recaps?|ASMR)(?=$|[\W_])",
    re.IGNORECASE,
)


def eligible(c):
    return (
        c.get("kind", "archive") == "archive"
        and c["work"].get("kind") == "tv"
        and c.get("target_mode", "frozen") == "frozen"
    )


def discover(c, batch):
    """Read selected file names only. No catalog or downloader calls in this pass."""
    if not eligible(c):
        return []
    work = c["work"]
    selected = {t["season"] for t in c["targets"]}
    selected_keys = {t["key"] for t in c["targets"]}
    # 整包收藏只收了一季里的一段（按海报条目核实过，或者不从第 1 集起），或者有不计入的集
    # （包里真有这一集时要问）。只要个别集的片单和收整季的片单，不在这里追问多出来的集号。
    episodes = [t["episode"] for t in c["targets"] if t["season"]]
    segment = bool((c.get("policy") or {}).get("season_pack")) and (
        bool(c.get("link_source"))
        or bool(uncounted.entries(c))
        or bool(episodes) and min(episodes) > 1
    )
    mappings = c["decisions"].get("mappings", {})
    manifests = batch.get("pack_manifests", {}).copy()
    # Use the same saved part boundaries as manifest validation and publication.
    # The order alone doesn't know that this release's S2 can be S01E26–E50.
    parts = batch.get("pack_parts", {}).copy()
    ready = defaultdict(list)
    confirmed_ova = set()
    for asset in batch.get("assets", []):
        if asset.get("link_role", "pack") == "pack" and asset.get("transfer_id"):
            ready[asset["transfer_id"], asset.get("release", "")].append(asset["relative"])
            if asset.get("parts"):
                parts[asset["transfer_id"]] = (asset["parts"], asset.get("pack_part"))
            if asset.get("specials_as_episodes"):
                confirmed_ova.add(asset["transfer_id"])
    manifests.update(ready)
    found = []
    limited = batch.get("limited_packs") or ()
    for (tid, release), paths in manifests.items():
        if tid in confirmed_ova or tid in limited:
            continue  # 只收指定几集的下载，其余文件在核对清单时已经定过。
        scope = c
        if tid in parts:
            segments, pinned = parts[tid]
            scope = {**c, "parts": segments, "pack_part": pinned}
        continued = season_continuations(paths, scope, release)
        regular_present = False
        unnumbered = []
        earlier = _whole_season_numbers(paths, scope, release, continued) if segment else None
        for path in paths:
            asset_id = f"{tid}:{path}"
            if asset_id in mappings or path in mappings or classify(path, 0, work) != "video":
                continue
            ev = episode_evidence(path, release, work=work, use_release_season=False)
            # A TV + SP root identifies the pack, not the numbering of its shorts.
            # Quarantine these before regular-season title checks (including when
            # only part of season zero has previously been added).
            local = in_shorts_directory(path) or (
                in_specials_directory(path) and ev.numbers and not ev.special
            )
            if local and not (ev.season == 0 and ev.reason == "explicit"):
                found.append({"asset_id": asset_id, "relative": path, "season": 0, "keys": []})
                continue
            if ev.reason in {"MAPPING_CONFLICT", "DECIMAL_OR_RECAP"}:
                continue
            if ev.numbers and episode_title_conflicts(work, ev.title_prefix, release, path):
                if ev.special or ev.season == 0:
                    found.append({"asset_id": asset_id, "relative": path, "season": 0, "keys": []})
                continue
            season = continued.get(ev.season, (ev.season, 0))[0]
            if ev.special or (season is None and bonus_material(path, None, work)):
                season = 0
            if ev.numbers and (season is None or season in selected - {0}):
                regular_present = True
            if season is None and ev.numbers:
                # 同一季里不在当前范围的集：整包按这一季的集号数时才认得出来。
                extra = [k for k in (episode_key(earlier, n) for n in ev.numbers)
                         if k not in selected_keys] if earlier else []
                if extra and len(extra) == len(ev.numbers):
                    found.append(
                        {"asset_id": asset_id, "relative": path, "season": earlier, "keys": extra}
                    )
                continue
            if not ev.numbers:
                # An unnumbered title can be an OVA. Never suggest promotion for
                # announcements and promo reels commonly placed in an SP folder.
                if re.search(r"(?i)announcement|teaser|promo|予告|告知|宣传|宣傳", path):
                    continue
                # Only filter suggestions here. Once S00 is selected, give the
                # catalog's actual episode titles priority over these words.
                if in_specials_directory(path) and _sp_reel.search(
                    mask_titles(PurePosixPath(path.replace("\\", "/")).stem, titles_of(work))
                ):
                    continue
                if in_specials_directory(path):
                    season = 0
                if season is None:
                    # Without any identified episode this could be one of the
                    # user's regular files awaiting manual mapping.
                    unnumbered.append(
                        {"asset_id": asset_id, "relative": path, "season": 0, "keys": []}
                    )
                    continue
            offset = continued.get(ev.season, (ev.season, 0))[1] if season else 0
            clear = (
                ev.season == season or (ev.special and ev.season is None)
                or bool(season) and season in selected and ev.season in continued
            )
            keys = [episode_key(season, n + offset) for n in ev.numbers] if clear else []
            if season in selected and (
                set(keys) <= selected_keys
                # 一个文件同时有选了和没选的集时，由选定的集收下它。
                or season and (not segment or set(keys) & selected_keys)
            ):
                continue
            found.append({"asset_id": asset_id, "relative": path, "season": season, "keys": keys})
        if regular_present and 0 not in selected:
            found.extend(unnumbered)
    return sorted(found, key=lambda x: x["asset_id"])


def _whole_season_numbers(paths, c, release, continued):
    """文件只写「01」这类集号时，确认它们就是所选这一季的集号，返回季号。

    所选范围的每一集都要在清单里，而且还有不在范围内的：「01–12」对着已选的第 2–12 集，
    多出来的就是第 1 集。后半季从 01 重新数时两边对不齐，不猜。"""
    seasons = {t["season"] for t in c["targets"]} - {0}
    if len(seasons) != 1 or continued or c.get("pack_part"):
        return None
    season = next(iter(seasons))
    wanted = {t["episode"] for t in c["targets"] if t["season"] == season}
    numbers = set()
    for path in paths:
        if classify(path, None, c["work"]) != "video":
            continue
        ev = episode_evidence(path, release, work=c["work"], use_release_season=False)
        if ev.season is None and not episode_title_conflicts(c["work"], ev.title_prefix, release, path):
            numbers.update(ev.numbers)
    return season if wanted < numbers else None


def prepare(c, batch):
    candidates = discover(c, batch)
    if not eligible(c):
        return
    if candidates and token(candidates) != c["decisions"].get("dismissed_scope"):
        batch["scope_candidates"] = candidates
    # In particular, do not publish SP01 as an extra while a decision is pending.
    held = {item["asset_id"] for item in candidates}
    mappings = c["decisions"].get("mappings", {})
    if not held and not mappings:
        return
    # Otherwise, same-name subtitles would be published as loose files in Other
    # before we even know which episode they accompany.
    pending = defaultdict(list)
    assets = []
    for a in batch.get("assets", []):
        tid, rel = a.get("transfer_id"), a.get("relative", "")
        asset = f"{tid}:{rel}"
        ignored = (
            mappings.get(asset, mappings.get(rel)) == []
            and asset not in c["decisions"].get("extra_assets", ())
        )
        if asset in held or ignored:
            video = PurePosixPath(rel.replace("\\", "/"))
            pending[tid, video.parent].append(video)
        if asset not in held:
            assets.append(a)

    def companion(a):
        path = PurePosixPath(a.get("relative", "").replace("\\", "/"))
        if path.suffix.lower() not in SIDECARS | AUDIO_SUFFIXES:
            return False
        parents = [path.parent]
        if path.parent.name.casefold() in {"audio", "subs", "subtitles"}:
            parents.append(path.parent.parent)
        return any(
            same_video_name(path.name, video)
            for parent in parents for video in pending.get((a.get("transfer_id"), parent), ())
        )

    batch["assets"] = [a for a in assets if not companion(a)]


def _active(library, c):
    from .transfers.service import list_transfers

    if not eligible(c) or c["cancelled"] or c["state"] != "active":
        raise HTTPException(409, "只能为进行中的 BD 剧集片单追加入库范围")
    rows = list_transfers(library.folder, library.config(), c["id"])
    active = [
        r["id"]
        for r in rows
        if r["link_role"] == "pack" and r["status"] not in {"retiring", "retired"}
    ]
    if not active or any(r["status"] == "retiring" for r in rows):
        raise HTTPException(409, "没有可复用的下载任务，源文件可能已清理")
    return sorted(active)


def _snapshot(c, active):
    report = c["report"]
    return token([
        active, c["targets"], report.get("scope_candidates", []),
        report.get("videos", []), c["decisions"].get("mappings", {}),
        _occupied(c),
    ])


def _occupied(c):
    occupied = {
        r["key"] for r in c["report"].get("rows", [])
        if r.get("source") or r.get("published") or r.get("downloaded")
    }
    # A mapping may have been saved from the manifest before any file is ready.
    for keys in c["decisions"].get("mappings", {}).values():
        occupied.update([keys] if isinstance(keys, str) else keys)
    return sorted(occupied)


def _unassigned(c, active):
    # Also handle old reports generated before short directories were recognised.
    return [
        {"asset_id": v["asset_id"], "relative": v["relative"], "season": 0, "keys": []}
        for v in c["report"].get("videos", [])
        if v.get("transfer_id") in active and not v.get("keys") and v.get("mapping") != "manual"
    ]


def options(library, cid):
    from .media import media_review, volumes
    from .media.publish import source_roots
    from .transfers.service import load_assets

    c = library.collection(cid)
    active = _active(library, c)
    work = c["work"]
    available = catalog.get_episodes(
        {**library.config(), "data_dir": library.folder},
        work["provider"],
        "tv",
        str(work["source_id"]),
        c["order"],
    )
    selected = {t["key"] for t in c["targets"]}
    specials = [t for t in available if t["season"] == 0]
    unassigned = _unassigned(c, active)
    candidates = c["report"].get("scope_candidates", [])
    config = library._config_for(c)
    batch = load_assets(library.folder, config, c)
    by_id = media_review._asset_lookup(batch.get("assets", []), source_roots(library.folder, config))

    def probed_duration(asset_id):
        _, path = by_id.get(asset_id, (None, None))
        if path is None:
            return None
        media, _ = media_review._probe_optional(path, config)
        if media is None:
            return None
        return volumes.seconds((media.get("format") or {}).get("duration")) or None

    suggestions = {}
    if follows_broadcast(c):
        for f in [*candidates, *unassigned]:
            if f["season"] == 0:
                tentative = f["keys"][0] if len(f.get("keys") or ()) == 1 else None
                verdict = media_review.match_special(
                    f["relative"],
                    specials,
                    work,
                    duration=probed_duration(f["asset_id"]),
                    tentative_key=tentative,
                )
                suggestions[f["asset_id"]] = (
                    [verdict["suggested_key"]] if verdict["suggested_key"] else []
                )
    # Several locally numbered shorts may share even their complete title.
    counts = Counter(
        key for f in [*candidates, *unassigned]
        for key in (
            suggestions[f["asset_id"]] if f["asset_id"] in suggestions else f["keys"]
        )
    )
    for f in unassigned:
        f["keys"] = [k for k in suggestions.get(f["asset_id"], []) if counts[k] == 1]
    groups = defaultdict(list)
    for target in available:
        if target["key"] not in selected:
            groups[target["season"]].append(target)
    items = []
    for season, targets in sorted(groups.items()):
        files = []
        known = {t["key"] for t in targets}
        for candidate in candidates:
            if candidate["season"] != season:
                continue
            keys = (
                suggestions[candidate["asset_id"]]
                if candidate["asset_id"] in suggestions
                else candidate["keys"]
            )
            if any(counts[k] > 1 for k in keys):
                keys = []
            files.append({**candidate, "keys": keys if set(keys) <= known else []})
        covered = {key for f in files for key in f["keys"]}
        items.append(
            {"season": season, "targets": targets, "files": files, "covered": len(covered)}
        )
    return {
        "items": items,
        "unassigned": unassigned,
        "occupied": _occupied(c),
        "token": token([_snapshot(c, active), items]),
    }


def _review(c, active, groups, review, targets):
    # Only accept files shown in this snapshot and targets from this work/order.
    known = {f["asset_id"] for f in [*c["report"].get("scope_candidates", []), *_unassigned(c, active)]}
    available = {t["key"]: t for group in groups.values() for t in group["targets"]}
    existing = {t["key"] for t in targets}
    occupied = set(_occupied(c))
    decisions = c["decisions"]
    mappings = decisions.setdefault("mappings", {})
    for asset, value in review.items():
        if asset not in known or asset.partition(":")[0] not in active or asset in mappings:
            raise HTTPException(422, "请选择当前下载任务中待核对的文件")
        if value in {"extra", "ignore"}:
            mappings[asset] = []
            if value == "extra":
                decisions.setdefault("extra_assets", []).append(asset)
            continue
        if value in occupied:
            raise HTTPException(422, "目标集已有文件或重复指定，请重新核对")
        if value not in existing:
            target = available.get(value)
            if not target:
                raise HTTPException(422, "所选集号不在当前作品集序中")
            targets.append(target)
        mappings[asset] = [value]
        occupied.add(value)


def expand(library, cid, body):
    from .library import progress
    from .media.subtitles import database

    seasons = body.get("seasons", [])
    mappings = body.get("mappings", {})
    review = body.get("review", {})
    dismiss = body.get("dismiss") is True
    if (
        not isinstance(seasons, list)
        or any(type(s) is not int for s in seasons)
        or not isinstance(mappings, dict)
        or not isinstance(review, dict)
        or any(not isinstance(v, str) for v in review.values())
        or bool(seasons or review) == dismiss
        or (review and mappings)
        or any(not isinstance(v, str) for v in mappings.values())
    ):
        raise HTTPException(422, "请选择要追加的季度、核对文件或保留原范围")
    # Resolve catalog metadata outside the worker locks. Only server-supplied
    # targets can be added, and existing snapshots and user decisions are kept.
    preview = options(library, cid)
    if body.get("token") != preview["token"]:
        raise HTTPException(409, "下载文件或入库范围已变化，请重新查看")
    with library.working(), library.guard:
        c = library.collection(cid)
        active = _active(library, c)
        candidates = c["report"].get("scope_candidates", [])
        snapshot = _snapshot(c, active)
        if token([snapshot, preview["items"]]) != preview["token"]:
            raise HTTPException(409, "下载文件或入库范围已变化，请重新查看")
        decisions = c["decisions"]
        targets = list(c["targets"])
        if dismiss:
            if not candidates or mappings:
                raise HTTPException(422, "没有待确认的额外文件")
            decisions["dismissed_scope"] = token(candidates)
        else:
            groups = {item["season"]: item for item in preview["items"]}
            if not set(seasons) <= groups.keys():
                raise HTTPException(422, "所选季度不在可追加范围内")
            selected = [groups[s] for s in sorted(set(seasons))]
            allowed = {
                f["asset_id"]: {t["key"] for t in group["targets"]}
                for group in selected
                for f in group["files"]
            }
            if len(set(mappings.values())) != len(mappings) or any(
                key not in allowed.get(asset, set()) for asset, key in mappings.items()
            ):
                raise HTTPException(422, "文件与所选新增季度不匹配")
            if mappings:
                decisions.setdefault("mappings", {}).update({k: [v] for k, v in mappings.items()})
            for item in selected:
                targets.extend(item["targets"])
            if review:
                _review(c, active, groups, review, targets)
            targets.sort(key=lambda t: (t["season"], t["episode"]))
            decisions.pop("dismissed_scope", None)

        uncounted.forget(decisions, targets)
        scope = uncounted.whole({"targets": targets, "decisions": decisions})
        identity = compute_collection_identity(
            c["library_root"], c["work"], c["order"], scope, c["policy"]
        )
        owner = compute_owner_key(c["library_root"], c["work"], c["order"], scope)
        if not dismiss and library.store.one(
            "SELECT id FROM collections WHERE id<>? AND (identity=? OR owner_key=?) AND state<>'deleted'",
            (cid, identity, owner),
        ):
            raise HTTPException(409, "已有相同范围的片单，请查看已有片单")
        report = c["report"]
        report.pop("scope_candidates", None)
        report.pop("source_cleanup", None)
        report.pop("plan_version", None)
        report["complete"] = False
        report["progress"] = {**progress(len(targets)), **c["progress"], "total": len(targets)}
        if report.get("rows"):
            rows = {r["key"]: r for r in report["rows"]}
            report["rows"] = [
                rows.get(t["key"], {"key": t["key"], "status": "missing"}) for t in targets
            ]
        # A previous completion receipt must not authorize a shared torrent's
        # retirement while the newly added episodes are still being processed.
        with database(library.folder) as conn:
            conn.executemany(
                "DELETE FROM requests WHERE collection=? AND id=?",
                [(cid, "source-proof:" + tid) for tid in active],
            )
        stamp = library.utcnow()
        with library.store.tx() as run:
            run("DELETE FROM plans WHERE collection_id=?", (cid,))
            run(
                """UPDATE collections SET targets=?, identity=?, owner_key=?, decisions=?,
                   link_source=?, report=?, updated=?, lifecycle='collecting', next_run=0,
                   failure=NULL WHERE id=?""",
                (
                    dump(targets),
                    identity,
                    c["owner_key"] if dismiss else owner,
                    dump(decisions),
                    dump(c["link_source"] if len(targets) == len(c["targets"]) else None),
                    dump(report),
                    stamp,
                    cid,
                ),
            )
            library.log(
                run,
                cid,
                "scope",
                "保留原入库范围"
                if dismiss
                else f"核对 {len(review)} 个文件，新增 {len(targets) - len(c['targets'])} 集"
                if review
                else "追加入库 " + "、".join(f"S{s:02d}" for s in sorted(set(seasons))),
                now=stamp,
            )
        library.changed.set()
    library.invalidate_reviews(cid)
    return {"accepted": True}
