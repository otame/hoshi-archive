"""Version-scoped subtitle, waiver, and hardsub decisions with legacy read compatibility."""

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


def record_sequence(decisions, files, keys):
    """Give each file, in order, the next episode of ``keys``."""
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
    mappings.update({name: list(keys) for name, keys in chosen.items()})
    _not_bonus(decisions, set(chosen))
    if extras:
        mappings.update({name: [] for name in extras})
        kept = decisions.get("extra_assets") or []
        decisions["extra_assets"] = [*kept, *(n for n in extras if n not in kept)]
    return decisions


def clear_mappings(decisions, names):
    """Forget what was decided by hand about these files; their names decide again."""
    mappings = decisions.get("mappings")
    if isinstance(mappings, dict):
        for name in names:
            mappings.pop(name, None)
    _not_bonus(decisions, set(names))
    return decisions
