"""TMDB/TVDB 作品（搜索结果）级别的入库与 BD/WEB 片源状态。

海报墙按 Bangumi 条目计算片源；搜索结果是整部 TMDB/TVDB 作品，因此这里直接按作品 ID
汇总 Plex 在库剧集与本应用入库台账，再套用已关联条目的手动片源标注。全程只读本地缓存，
不发起任何上游元数据请求。
"""

from collections import defaultdict
from pathlib import Path

from .. import plex as plex_mod
from ..media.ledger import collection_library_summaries, summarize_tier
from ..settings import known_media_roots
from . import fixtures
from .common import CatalogError, db_at, namespace
from .discovery import (
    _MERGED_REASON_PRIORITY,
    _card_episode_scopes,
    _key_to_slot,
    _load_collection_headers,
    _load_collection_reports,
    _parse_subject_link,
    _reconcile_slot_sources,
    _safe_json_dict,
    _safe_json_list,
    _slot_in_scope,
    subject,
)
from .plex_matches import (
    _build_or_get_index,
    _resolve_slot_observations,
    _work_slot_observations,
)

_KNOWN = {"bd", "web", "mixed"}


def _kind(work) -> str:
    return "movie" if work.get("kind") == "movie" else "tv"


def _identities(provider, source_id, external_ids=None) -> set[str]:
    ids = set()
    if provider in ("tmdb", "tvdb") and str(source_id or "").strip():
        ids.add(f"{provider}:{str(source_id).strip()}")
    if isinstance(external_ids, dict):
        for p, v in external_ids.items():
            if p in ("tmdb", "tvdb") and v:
                ids.add(f"{p}:{v}")
    return ids


def _work_identities(work) -> set[str]:
    return _identities(
        str(work.get("provider") or ""), work.get("source_id"), work.get("external_ids")
    )


def _without_specials(slots):
    """特典（S00）不计入作品片源，除非作品只有特典，与按正片季划分的海报墙条目保持一致。"""
    slots = set(slots)
    regular = {s for s in slots if not (isinstance(s, tuple) and s[0] == 0)}
    return regular if regular else slots


def _plex_slots(work):
    if work.get("kind") == "movie":
        return {"movie"}
    slots = set()
    for season, episodes in (work.get("seasons") or {}).items():
        try:
            s_int = int(season)
        except (TypeError, ValueError):
            continue
        for ep in episodes or ():
            try:
                slots.add((s_int, int(ep)))
            except (TypeError, ValueError):
                continue
    return _without_specials(slots)


def _plex_observations(root, config, wanted, activity):
    """Return per-work {slot: [observations]} for Plex items carrying the work's TMDB/TVDB GUID."""
    per_work = [defaultdict(list) for _ in wanted]
    status, plex_works = plex_mod.snapshot(
        root, config, with_works=True, activity=activity
    )
    if status.get("state") != "ready" or not plex_works:
        return per_work
    section_tiers = (config.get("plex_section_tiers") if isinstance(config, dict) else None) or {}
    by_id, _, _ = _build_or_get_index(status, plex_works)
    for idx, (kind, ids) in enumerate(wanted):
        found = {}
        for ident in ids:
            # .get：不要往跨请求共享的缓存索引里写入空键。
            for pw in by_id.get((kind, ident), ()):
                found[id(pw)] = pw
        for pw in found.values():
            for slot in _plex_slots(pw):
                per_work[idx][slot].extend(
                    _work_slot_observations(pw, slot, section_tiers)
                )
    return per_work


def _override_scopes(root, config, wanted, overrides, bound_slots, activity=None):
    """For each work, map overridden subject -> slots of that work the subject covers.

    Exact episodes (confirmed mappings, community episode ranges) always count. A
    mapping that names only a season is not trusted to mean the whole season (split
    cours share one): those subjects cover the Plex episodes the poster wall assigns
    them and their bound collections' episodes inside their verified range.
    """
    links = _override_links(root, config, wanted, overrides, bound_slots)
    linked = sorted({sid for per_work in links for sid in per_work})
    plex_slots, local_scopes = _wall_scopes(root, config, linked, activity)
    scopes = [defaultdict(set) for _ in wanted]
    for idx, per_work in enumerate(links):
        for sid, link in per_work.items():
            scope = set(link["exact"])
            if sid in plex_slots:
                scope |= plex_slots[sid]
                scope |= {
                    s
                    for s in link["bound"]
                    if _slot_in_scope(s, local_scopes.get(sid))
                }
            if scope:
                scopes[idx][sid] = scope
    return scopes


def _wall_scopes(root, config, sids, activity=None):
    """Slots the poster wall gives each subject, from local data only.

    Returns ``(plex slots by subject, local episode scope by subject)``. A subject
    whose card is not cached locally is left out.
    """
    cards = []
    for sid in sids:
        try:
            cards.append(subject(root, config, sid, offline=True))
        except CatalogError:
            continue
    if not cards:
        return {}, {}
    from .plex_matches import annotate

    _, marked = annotate(root, config, cards, activity)
    plex_slots = {
        int(card["subject_id"]): set((card.get("_plex_slot_tiers") or {}).keys())
        for card in marked
    }
    return plex_slots, _card_episode_scopes(root, config, cards)


def _override_links(root, config, wanted, overrides, bound_slots):
    """For each work, overridden subjects linked to it: exact slots and bound slots."""
    ns = namespace(config)
    sids = sorted(overrides)
    decisions = defaultdict(list)
    community = {}
    with db_at(root) as conn:
        for offset in range(0, len(sids), 400):
            chunk = sids[offset : offset + 400]
            params = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"""SELECT subject, action, provider, kind, work_id, work, checked
                    FROM decisions WHERE namespace=? AND subject IN ({params})""",
                [ns, *chunk],
            ):
                decisions[int(row["subject"])].append(row)
            if ns == "live":
                for row in conn.execute(
                    f"SELECT subject, payload FROM community WHERE subject IN ({params})",
                    chunk,
                ):
                    community[int(row["subject"])] = (
                        _safe_json_dict(row["payload"]).get("targets") or []
                    )

    links = [{} for _ in wanted]

    def link(idx, sid):
        return links[idx].setdefault(sid, {"exact": set(), "bound": set()})

    for idx, (kind, ids) in enumerate(wanted):
        for sid, slots in bound_slots[idx].items():
            if sid in overrides:
                link(idx, sid)["bound"] |= slots
        for sid in sids:
            rows = decisions.get(sid, [])
            confirmed = [r for r in rows if r["action"] == "confirm"]
            if confirmed:
                for r in confirmed:
                    saved = _safe_json_dict(r["work"])
                    r_ids = _identities(
                        str(r["provider"] or ""), r["work_id"], saved.get("external_ids")
                    )
                    if str(r["kind"] or "tv") != kind or not (r_ids & ids):
                        continue
                    exact = link(idx, sid)["exact"]
                    if kind == "movie":
                        exact.add("movie")
                        continue
                    for entry in _safe_json_list(r["checked"]):
                        if isinstance(entry, list) and entry:
                            slot = _key_to_slot(entry[0])
                            if isinstance(slot, tuple):
                                exact.add(slot)
                continue
            proposals = (
                community.get(sid, [])
                if ns == "live"
                else fixtures.fixture_map({"subject_id": sid})
            )
            rejected = {
                (str(r["kind"] or ""), f"{r['provider']}:{r['work_id']}") for r in rows
            }
            for target in proposals or ():
                if not isinstance(target, dict) or target.get("id") is None:
                    continue
                ref = f"tmdb:{target['id']}"
                if target.get("type") != kind or ref not in ids or (kind, ref) in rejected:
                    continue
                exact = link(idx, sid)["exact"]
                if kind == "movie":
                    exact.add("movie")
                    continue
                season = target.get("season")
                start = target.get("episode")
                if season is None or start is None:
                    # Only a season: the episodes come from the wall's matching.
                    continue
                end = target.get("episodeEnd") or start
                for ep in range(int(start), int(end) + 1):
                    exact.add((int(season), ep))
    return links


def works_library_states(root, config, works, *, activity=None, library=None):
    """Resolve in-library and BD/WEB source state for TMDB/TVDB works, aligned with ``works``."""
    wanted = [(_kind(w), _work_identities(w)) for w in works]
    if not wanted:
        return []
    by_identity = defaultdict(set)
    for idx, (kind, ids) in enumerate(wanted):
        for ident in ids:
            by_identity[(kind, ident)].add(idx)

    plex_obs = _plex_observations(root, config, wanted, activity)

    # 本应用片单：按作品 ID（含外部 ID）关联，与是否绑定海报条目无关。
    matched = defaultdict(list)  # work idx -> [collection meta]
    bound_slots = [defaultdict(set) for _ in wanted]
    for row in _load_collection_headers(root, library):
        cw = _safe_json_dict(row["work"])
        ckind = _kind(cw)
        hits = set()
        for ident in _work_identities(cw):
            hits |= by_identity.get((ckind, ident), set())
        if not hits:
            continue
        bound = _parse_subject_link(row["link_source"])
        slots = {"movie"} if ckind == "movie" else set()
        for t in _safe_json_list(row["targets"]):
            if isinstance(t, dict) and t.get("key"):
                slots.add(_key_to_slot(t["key"]))
        meta = {
            "id": str(row["id"]),
            "kind": row["kind"] or "archive",
            "library_root": row["library_root"] or "",
            "subject": bound,
        }
        for idx in hits:
            matched[idx].append(meta)
            if bound is not None:
                bound_slots[idx][bound] |= slots

    known_roots = known_media_roots(config)
    summaries = {}
    cids = {m["id"] for metas in matched.values() for m in metas}
    if cids:
        data_dir = library.folder if library is not None else Path(root)
        reports = _load_collection_reports(root, cids, library)
        by_cid = {m["id"]: m for metas in matched.values() for m in metas}
        summaries = collection_library_summaries(
            data_dir,
            [
                {
                    "id": cid,
                    "kind": by_cid[cid]["kind"],
                    "library_root": by_cid[cid]["library_root"],
                    "report": reports.get(cid, {}),
                }
                for cid in cids
            ],
            roots=known_roots,
        )

    ns = namespace(config)
    with db_at(root) as conn:
        overrides = {
            int(r["subject"]): str(r["tier"]).strip().lower()
            for r in conn.execute(
                "SELECT subject, tier FROM source_overrides WHERE namespace=?", (ns,)
            )
            if str(r["tier"]).strip().lower() in {"bd", "web"}
        }
    scopes = (
        _override_scopes(root, config, wanted, overrides, bound_slots, activity)
        if overrides
        else [{} for _ in wanted]
    )

    existing_roots = [
        plex_mod.canonical_path(r)
        for r in known_roots
        if r and Path(r).is_dir() and plex_mod.canonical_path(r)
    ]

    states = []
    for idx in range(len(wanted)):
        local = defaultdict(list)
        fallback_count = 0
        fallback = []  # (tier, reason)
        for meta in matched.get(idx, ()):
            summary = summaries.get(meta["id"]) or {}
            ep_tiers = summary.get("episode_tiers") or {}
            ep_dests = summary.get("episode_dests") or {}
            if ep_tiers:
                for key, tier in ep_tiers.items():
                    local[_key_to_slot(key)].append(
                        (tier, str(ep_dests.get(key) or ""), meta["library_root"])
                    )
                continue
            published = int(summary.get("published_count") or 0)
            if published <= 0:
                continue
            fallback_count = max(fallback_count, published)
            manual = overrides.get(meta["subject"])
            if manual:
                fallback.append((manual, "manual"))
            elif summary.get("source_tier") in _KNOWN:
                fallback.append((summary["source_tier"], "app_ledger"))

        plex_files = {}
        for slot, obs in plex_obs[idx].items():
            plex_files[slot] = _resolve_slot_observations(obs)[2]

        merged = {}
        for slot in _without_specials(set(local) | set(plex_files)):
            merged[slot] = _reconcile_slot_sources(
                local.get(slot, []), plex_files.get(slot, []), existing_roots
            )
        for sid, scope in scopes[idx].items():
            for slot in merged:
                if slot in scope:
                    merged[slot] = (overrides[sid], "manual")

        known = [(t, r) for t, r in merged.values() if t in _KNOWN] + fallback
        count = max(len(merged), fallback_count)
        in_library = count > 0
        if known:
            source = summarize_tier([t for t, _ in known])
        else:
            source = "unknown" if in_library else None
        if source in {"bd", "web"}:
            reasons = [r for t, r in known if t == source and r and r != "unknown"]
            reason = (
                "manual"
                if "manual" in reasons
                else min(reasons, key=lambda r: _MERGED_REASON_PRIORITY.get(r, 90))
                if reasons
                else f"filename_{source}"
            )
        else:
            reason = source
        states.append(
            {
                "in_library": in_library,
                "plex_downloaded": bool(plex_files),
                "library_source": source,
                "library_source_reason": reason,
                "library_count": count,
            }
        )
    return states
