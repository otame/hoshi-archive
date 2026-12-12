"""Discover additional seasons in a BD download and expand the existing archive."""

import re
from collections import defaultdict
from pathlib import PurePosixPath

from fastapi import HTTPException

from . import catalog
from .bd_structure import (
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    in_specials_directory,
    mask_titles,
    titles_of,
)
from .media.core import (
    classify,
    episode_key,
    season_continuations,
    special_by_title,
    token,
)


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
    mappings = c["decisions"].get("mappings", {})
    manifests = batch.get("pack_manifests", {}).copy()
    ready = defaultdict(list)
    confirmed_ova = set()
    for asset in batch.get("assets", []):
        if asset.get("link_role", "pack") == "pack" and asset.get("transfer_id"):
            ready[asset["transfer_id"], asset.get("release", "")].append(asset["relative"])
            if asset.get("specials_as_episodes"):
                confirmed_ova.add(asset["transfer_id"])
    manifests.update(ready)
    found = []
    for (tid, release), paths in manifests.items():
        if tid in confirmed_ova:
            continue
        continued = season_continuations(paths, c, release)
        regular_present = False
        unnumbered = []
        for path in paths:
            asset_id = f"{tid}:{path}"
            if asset_id in mappings or path in mappings or classify(path, 0, work) != "video":
                continue
            ev = episode_evidence(path, release, work=work, use_release_season=False)
            if ev.reason in {"MAPPING_CONFLICT", "DECIMAL_OR_RECAP"}:
                continue
            if ev.numbers and episode_title_conflicts(work, ev.title_prefix, release, path):
                continue
            season = continued.get(ev.season, (ev.season, 0))[0]
            if ev.special or (season is None and bonus_material(path, None, work)):
                season = 0
            if ev.numbers and (season is None or season in selected - {0}):
                regular_present = True
            if season is None and ev.numbers:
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
                if season is None:
                    # Without any identified episode this could be one of the
                    # user's regular files awaiting manual mapping.
                    unnumbered.append(
                        {"asset_id": asset_id, "relative": path, "season": 0, "keys": []}
                    )
                    continue
            if season in selected:
                continue
            clear = ev.season == season or (ev.special and ev.season is None)
            keys = [episode_key(season, n) for n in ev.numbers] if clear else []
            found.append({"asset_id": asset_id, "relative": path, "season": season, "keys": keys})
        if regular_present and 0 not in selected:
            found.extend(unnumbered)
    return sorted(found, key=lambda x: x["asset_id"])


def prepare(c, batch):
    candidates = discover(c, batch)
    if not candidates:
        return
    if token(candidates) != c["decisions"].get("dismissed_scope"):
        batch["scope_candidates"] = candidates
    # In particular, do not publish SP01 as an extra while a decision is pending.
    held = {item["asset_id"] for item in candidates}
    batch["assets"] = [
        a
        for a in batch.get("assets", [])
        if f"{a.get('transfer_id')}:{a.get('relative')}" not in held
    ]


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
    return token([active, c["targets"], c["report"].get("scope_candidates", [])])


def options(library, cid):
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
    selected = {t["season"] for t in c["targets"]}
    groups = defaultdict(list)
    for target in available:
        if target["season"] not in selected:
            groups[target["season"]].append(target)
    items = []
    for season, targets in sorted(groups.items()):
        files = []
        known = {t["key"] for t in targets}
        for candidate in c["report"].get("scope_candidates", []):
            if candidate["season"] != season:
                continue
            keys = candidate["keys"]
            if not keys and season == 0 and c["order"] == "aired":
                keys = special_by_title(candidate["relative"], targets, work)
            files.append({**candidate, "keys": keys if set(keys) <= known else []})
        covered = {key for f in files for key in f["keys"]}
        items.append(
            {"season": season, "targets": targets, "files": files, "covered": len(covered)}
        )
    return {"items": items, "token": token([_snapshot(c, active), items])}


def expand(library, cid, body):
    from .library import dump, progress
    from .media.subtitles import database

    seasons = body.get("seasons", [])
    mappings = body.get("mappings", {})
    dismiss = body.get("dismiss") is True
    if (
        not isinstance(seasons, list)
        or any(type(s) is not int for s in seasons)
        or not isinstance(mappings, dict)
        or bool(seasons) == dismiss
        or any(not isinstance(v, str) for v in mappings.values())
    ):
        raise HTTPException(422, "请选择要追加的完整季度，或保留原范围")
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
            targets.sort(key=lambda t: (t["season"], t["episode"]))
            decisions.pop("dismissed_scope", None)

        identity, _ = library._collection_identity(
            c["work"], c["order"], targets, c["policy"], c["library_root"]
        )
        owner = library._owner_key(c["work"], c["order"], targets, c["library_root"])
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
                    dump(c["link_source"] if dismiss else None),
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
                else "追加入库 " + "、".join(f"S{s:02d}" for s in sorted(set(seasons))),
                now=stamp,
            )
        library.changed.set()
    return {"accepted": True}
