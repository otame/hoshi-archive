"""Version-scoped subtitle, waiver, and hardsub decisions with legacy read compatibility."""

import json

from .core import token
from .ledger import is_legacy_version_id


def is_waived(decisions, key, *, version_id=None):
    decisions = decisions or {}
    scoped = (decisions.get("waivers_v2") or {}).get(key)
    if version_id and isinstance(scoped, list) and version_id in scoped:
        return True
    if is_legacy_version_id(version_id):
        return key in (decisions.get("waivers") or [])
    return False


def chosen_subtitle_id(decisions, key, *, version_id=None):
    decisions = decisions or {}
    scoped = (decisions.get("subtitles_v2") or {}).get(key)
    if version_id and isinstance(scoped, dict) and version_id in scoped:
        return scoped[version_id]
    if is_legacy_version_id(version_id):
        return (decisions.get("subtitles") or {}).get(key)
    return None


def is_hardsub_confirmed(decisions, key, identities, *, version_id=None):
    decisions = decisions or {}
    scoped = (decisions.get("hardsubs_v2") or {}).get(key)
    if version_id and isinstance(scoped, dict) and scoped.get(version_id) in identities:
        return True
    if is_legacy_version_id(version_id):
        legacy = decisions.get("hardsubs") or {}
        return isinstance(legacy, dict) and legacy.get(key) in identities
    return False


def hardsub_file(decisions, key, *, version_id=None):
    """确认硬字幕时那份视频文件的标识，和它的路径、所属下载无关。"""
    files = ((decisions or {}).get("hardsub_files") or {}).get(key)
    return files.get(str(version_id)) if version_id and isinstance(files, dict) else None


def record_waive(decisions, key, *, version_id=None):
    if version_id:
        v2 = decisions.setdefault("waivers_v2", {})
        if not isinstance(v2, dict):
            v2 = decisions["waivers_v2"] = {}
        v2[key] = sorted(set(v2.get(key) or []) | {str(version_id)})
    if is_legacy_version_id(version_id):
        decisions["waivers"] = sorted(set(decisions.get("waivers") or []) | {key})
    return decisions


def record_subtitle(decisions, key, candidate_id, *, version_id=None):
    if version_id:
        v2 = decisions.setdefault("subtitles_v2", {})
        if not isinstance(v2, dict):
            v2 = decisions["subtitles_v2"] = {}
        entry = v2.setdefault(key, {})
        if not isinstance(entry, dict):
            entry = v2[key] = {}
        entry[str(version_id)] = candidate_id
    if is_legacy_version_id(version_id):
        legacy = decisions.setdefault("subtitles", {})
        if not isinstance(legacy, dict):
            legacy = decisions["subtitles"] = {}
        legacy[key] = candidate_id
    return decisions


def old_subtitles(decisions, key, candidate_id):
    """确认换上这份字幕时，片库以前写入的同语言字幕怎么处理：``replace`` 换掉，``keep`` 都留着。
    这次选择没有说明时返回 None，旧件原样不动。"""
    swap = ((decisions or {}).get("subtitle_swaps") or {}).get(key)
    if isinstance(swap, dict) and swap.get("id") == candidate_id:
        return swap.get("old")
    return None


def record_subtitle_swap(decisions, key, candidate_id, *, keep=False):
    decisions["subtitle_swaps"] = {
        **(decisions.get("subtitle_swaps") or {}),
        key: {"id": candidate_id, "old": "keep" if keep else "replace"},
    }


def record_hardsub(decisions, key, source_identity, *, version_id=None, file=None):
    if version_id and file:
        files = decisions.setdefault("hardsub_files", {})
        if not isinstance(files, dict):
            files = decisions["hardsub_files"] = {}
        files[key] = {**(files.get(key) or {}), str(version_id): file}
    if version_id:
        v2 = decisions.setdefault("hardsubs_v2", {})
        if not isinstance(v2, dict):
            v2 = decisions["hardsubs_v2"] = {}
        entry = v2.setdefault(key, {})
        if not isinstance(entry, dict):
            entry = v2[key] = {}
        entry[str(version_id)] = source_identity
    if is_legacy_version_id(version_id):
        legacy = decisions.setdefault("hardsubs", {})
        if not isinstance(legacy, dict):
            legacy = decisions["hardsubs"] = {}
        legacy[key] = source_identity
    return decisions


def subtitle_choice(decisions, conflict):
    """What the user picked for a subtitle that stands on another one's path, if both are
    still the files the choice was made for."""
    chosen = ((decisions or {}).get("subtitle_targets") or {}).get(conflict["path"])
    names = ("source_identity", "existing_identity")
    if chosen and all(chosen.get(n) == conflict[n] for n in names):
        return chosen["action"]
    return None


def record_subtitle_choices(decisions, action, conflicts):
    targets = decisions.setdefault("subtitle_targets", {})
    for conflict in conflicts:
        targets[conflict["path"]] = {
            "action": action,
            "source_identity": conflict["source_identity"],
            "existing_identity": conflict["existing_identity"],
        }


def sanitize_subtitles(decisions, loaded, fits_episode):
    """Drop stale uploaded subtitle assignments that do not fit the assigned episode."""
    if not decisions:
        return decisions
    saved = {c["id"]: c for c in loaded}
    updated = dict(decisions)
    if selected := decisions.get("subtitles"):
        if isinstance(selected, dict):
            updated["subtitles"] = {
                key: ident
                for key, ident in selected.items()
                if ident not in saved or fits_episode(saved[ident], key)
            }
    if scoped := decisions.get("subtitles_v2"):
        if isinstance(scoped, dict):
            cleaned_v2 = {}
            for key, mapping in scoped.items():
                if not isinstance(mapping, dict):
                    continue
                valid = {
                    vid: ident
                    for vid, ident in mapping.items()
                    if ident not in saved or fits_episode(saved[ident], key)
                }
                if valid:
                    cleaned_v2[key] = valid
            updated["subtitles_v2"] = cleaned_v2
    return updated


MAX_SEQUENCE = 500


def sequence_from(targets, start):
    """The episodes a run of files fills when its first file is ``start``.

    The provider's order is the standard: the rest of that season, then every later
    regular season. A run that starts in the specials stays there. ``None`` when
    ``start`` is not one of the targets.
    """
    numbered = sorted(
        (int(t["season"]), int(t["episode"]), t["key"])
        for t in targets
        if t.get("season") is not None and t.get("episode") is not None
    )
    first = next((row for row in numbered if row[2] == start), None)
    if first is None:
        return None
    return [
        key
        for season, episode, key in numbered
        if (season, episode) >= first[:2] and (season == first[0] or first[0] > 0)
    ]


def _not_bonus(decisions, names):
    """These files are no longer filed as bonus material by hand."""
    chosen = decisions.get("extra_assets")
    if chosen:
        decisions["extra_assets"] = [name for name in chosen if name not in names]


def forget_parts(decisions, names):
    """这些文件换了对应以后，它们原先参与的分段不再成立。"""
    parts = decisions.get("episode_parts")
    if parts:
        decisions["episode_parts"] = {
            key: files for key, files in parts.items() if not set(files) & set(names)
        }


def record_parts(decisions, parts):
    """一集由几个文件连续组成：``{集: [文件, …]}``，按播放顺序。"""
    if parts:
        decisions["episode_parts"] = {
            **(decisions.get("episode_parts") or {}),
            **{key: list(files) for key, files in parts.items()},
        }
    return decisions


def part_number(decisions, key, *names):
    """这个文件是 ``key`` 的第几段；没有说明过分段时为 None。"""
    files = ((decisions or {}).get("episode_parts") or {}).get(key) or []
    return next((files.index(name) + 1 for name in names if name in files), None)


def record_sequence(decisions, files, keys):
    """Give each file, in order, the next episode of ``keys``."""
    forget_parts(decisions, files)
    mappings = decisions.setdefault("mappings", {})
    if not isinstance(mappings, dict):
        mappings = decisions["mappings"] = {}
    for name, key in zip(files, keys, strict=False):
        mappings[name] = [key]
    _not_bonus(decisions, set(files))
    return decisions


def record_mappings(decisions, chosen, extras=()):
    """Give each file exactly the episodes picked for it; none means "ignore it", or,
    for one in ``extras``, "publish it as bonus material"."""
    mappings = decisions.setdefault("mappings", {})
    if not isinstance(mappings, dict):
        mappings = decisions["mappings"] = {}
    forget_parts(decisions, chosen)
    mappings.update({name: list(keys) for name, keys in chosen.items()})
    _not_bonus(decisions, set(chosen))
    if extras:
        mappings.update({name: [] for name in extras})
        kept = decisions.get("extra_assets") or []
        decisions["extra_assets"] = [*kept, *(n for n in extras if n not in kept)]
    return decisions


def mapping_stamp(decisions):
    """现在这份手动对应的版本；报告里记着它核对的是哪一版。"""
    return token([
        decisions.get("mappings") or {}, sorted(decisions.get("extra_assets") or ()),
        *([parts] if (parts := decisions.get("episode_parts")) else []),
    ])


def mapping_progress(collection):
    """手动对应保存了几个文件、报告已经按其中几个核对过。保存以后要重新核对下载清单，
    核对完成之前报告还是上一份。"""
    decisions, report = collection["decisions"], collection["report"]
    mappings = decisions.get("mappings") or {}
    extras = set(decisions.get("extra_assets") or ())
    saved = checked = 0
    for video in report.get("videos") or ():
        name = next((n for n in (video["asset_id"], video["relative"]) if n in mappings), None)
        if name is None:
            continue
        saved += 1
        checked += (
            video.get("mapping") == "manual"
            and list(video["keys"]) == _as_list(mappings[name])
            and bool(video.get("extra")) == (video["asset_id"] in extras)
        )
    known = report.get("mapping_stamp")
    updating = bool(known) and known != mapping_stamp(decisions)
    return {"saved": saved, "checked": checked if updating else saved, "updating": updating}


def _as_list(keys):
    return [keys] if isinstance(keys, str) else list(keys)


def effective_keys(row, collection):
    """单集下载现在实际对应哪几集。下载时按发布编号登记，之后改过集号就以改过的为准，
    忽略或放进 Other 的不占任何一集。"""
    linked = json.loads(row.get("link_target_keys") or "[]")
    mappings = (collection.get("decisions") or {}).get("mappings") or {}
    prefix = f"{row['id']}:"
    videos = {
        v["asset_id"]: v
        for v in (collection.get("report") or {}).get("videos") or ()
        if v.get("transfer_id") == row["id"] and v.get("mapping") != "extra"
    }
    if not videos:
        # 下载还没核对，或者源文件已经清理：只有按任务记下的改动能确定属于它。
        moved = [k for name, keys in mappings.items() if name.startswith(prefix) for k in _as_list(keys)]
        return sorted(set(moved)) or linked
    found = set()
    for name, video in videos.items():
        chosen = mappings.get(name, mappings.get(video["relative"]))
        found.update(_as_list(chosen) if chosen is not None else video["keys"] or linked)
    return sorted(found)


def clear_mappings(decisions, names):
    """Forget what was decided by hand about these files; their names decide again."""
    mappings = decisions.get("mappings")
    forget_parts(decisions, names)
    if isinstance(mappings, dict):
        for name in names:
            mappings.pop(name, None)
    _not_bonus(decisions, set(names))
    return decisions
