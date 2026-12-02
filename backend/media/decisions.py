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


def record_hardsub(decisions, key, source_identity, *, version_id=None):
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
