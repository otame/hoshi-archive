"""Match Bangumi subjects against the last complete Plex inventory before pagination."""

import json
import re
from collections import defaultdict

from .. import plex
from ..media.ledger import normalize_source_tier, summarize_tier
from . import fixtures, matching
from .common import db_at, fold, namespace


def _work_slot_tier(work, slot):
    if slot == "movie":
        return normalize_source_tier(work.get("source_tier"))
    season, ep = slot
    season_tiers = work.get("season_tiers")
    if isinstance(season_tiers, dict):
        per_season = season_tiers.get(str(season))
        if isinstance(per_season, dict):
            return normalize_source_tier(per_season.get(str(ep)))
    return "unknown"


def _merge_slot_tier(slot_tiers, slot, tier):
    normalized = normalize_source_tier(tier)
    prev = slot_tiers.get(slot)
    slot_tiers[slot] = summarize_tier([prev, normalized]) if prev else normalized


def _matches(work, season, start=None, end=None, season_set_map=None):
    if work["kind"] == "movie":
        return {"movie"}
    if season is None:
        return set()
    s_key = str(season)
    s_int = int(season)
    if season_set_map is not None:
        eps_set = season_set_map.get(s_key)
        if not eps_set:
            return set()
        if start is None:
            return {(s_int, e) for e in eps_set}
        if end is None or end == start:
            return {(s_int, start)} if start in eps_set else set()
        if end - start < len(eps_set):
            return {(s_int, e) for e in range(start, end + 1) if e in eps_set}
        return {(s_int, e) for e in eps_set if start <= e <= end}
    episodes = work["seasons"].get(s_key, [])
    return {(s_int, e) for e in episodes if start is None or start <= e <= end}


def _work_multi_spans(work):
    spans = []
    seen = set()
    for raw in work.get("multi_episodes") or ():
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            span = (int(raw[0]), int(raw[1]), int(raw[2]))
            if span[2] > span[1] and span not in seen:
                seen.add(span)
                spans.append(span)
    for raw in (work.get("episode_ids") or {}).values():
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            span = (int(raw[0]), int(raw[1]), int(raw[2]))
            if span[2] > span[1] and span not in seen:
                seen.add(span)
                spans.append(span)
    return spans


def _confirmed_matches(row, by_id, season_sets=None):
    saved = json.loads(row["work"])
    identity = f"{row['provider']}:{row['work_id']}"
    identities = {
        identity,
        *(
            f"{p}:{v}"
            for p, v in (saved.get("external_ids") or {}).items()
            if p in ("tmdb", "tvdb") and v
        ),
    }
    works = {id(work): work for ref in identities for work in by_id[(row["kind"], ref)]}
    checked = json.loads(row["checked"])
    checked_slots = set()
    for key, _, _ in checked:
        ep = re.fullmatch(r"S(\d+)E(\d+)", str(key))
        if ep:
            checked_slots.add((int(ep[1]), int(ep[2])))
    found = {}
    for work in works.values():
        if row["kind"] == "movie":
            _merge_slot_tier(found, "movie", _work_slot_tier(work, "movie"))
            continue
        episode_ids = work.get("episode_ids", {})
        provider = row["provider"]
        has_episode_ids = any(guid.startswith(provider + ":") for guid in episode_ids)
        same_aired = row["ordering"] == "aired" and identity in work["ids"]
        multi_spans = _work_multi_spans(work) if same_aired else []
        s_map = season_sets.get(id(work)) if season_sets is not None else None
        for key, source_id, _ in checked:
            # Episode GUIDs remain stable when DVD and broadcast numbering differ.
            match = episode_ids.get(f"{provider}:{source_id}")
            if match:
                if len(match) >= 3:
                    s_num, start_num, end_num = int(match[0]), int(match[1]), int(match[2])
                    _merge_slot_tier(
                        found, (s_num, start_num), _work_slot_tier(work, (s_num, start_num))
                    )
                    if same_aired and end_num > start_num:
                        for ep_num in range(start_num + 1, end_num + 1):
                            if (s_num, ep_num) in checked_slots:
                                slot = (s_num, ep_num)
                                _merge_slot_tier(found, slot, _work_slot_tier(work, slot))
                else:
                    slot = (int(match[0]), int(match[1]))
                    _merge_slot_tier(found, slot, _work_slot_tier(work, slot))
            elif same_aired:
                ep = re.fullmatch(r"S(\d+)E(\d+)", str(key))
                if not ep:
                    continue
                s_num, ep_num = int(ep[1]), int(ep[2])
                if not has_episode_ids:
                    for slot in _matches(work, s_num, ep_num, ep_num, s_map):
                        _merge_slot_tier(found, slot, _work_slot_tier(work, slot))
                elif any(
                    span_s == s_num and span_start < ep_num <= span_end
                    for span_s, span_start, span_end in multi_spans
                ):
                    slot = (s_num, ep_num)
                    _merge_slot_tier(found, slot, _work_slot_tier(work, slot))
    return found


def annotate(root, config, cards, activity=None):
    status, works = plex.snapshot(root, config, with_works=True, activity=activity)
    if status["state"] != "ready":
        return status, cards
    by_id, by_name = defaultdict(list), defaultdict(list)
    season_sets = {}
    for work in works:
        if work.get("kind") != "movie":
            season_sets[id(work)] = {
                str(s): set(eps) for s, eps in (work.get("seasons") or {}).items()
            }
        for identity in work["ids"]:
            by_id[(work["kind"], identity)].append(work)
        for title in {fold(s) for s in work["titles"]}:
            by_name[(work["kind"], title, work["year"])].append(work)

    ns = namespace(config)
    if ns == "live":
        matching._update_background(root)
    manual = defaultdict(list)
    community = {}
    with db_at(root) as conn:
        for offset in range(0, len(cards), 400):
            ids = [row["subject_id"] for row in cards[offset : offset + 400]]
            params = ",".join("?" for _ in ids)
            for row in conn.execute(
                f"SELECT * FROM decisions WHERE namespace=? AND subject IN ({params})",
                [ns, *ids],
            ):
                manual[row["subject"]].append(row)
            if ns == "live":
                for row in conn.execute(
                    f"SELECT subject,payload FROM community WHERE subject IN ({params})",
                    ids,
                ):
                    community[row["subject"]] = json.loads(row["payload"]).get(
                        "targets", []
                    )
    marked = []
    for card in cards:
        sid = card["subject_id"]
        slot_tiers = {}
        decisions = manual[sid]
        confirmed = [r for r in decisions if r["action"] == "confirm"]
        proposals = (
            community.get(sid, []) if ns == "live" else fixtures.fixture_map(card)
        )
        if confirmed:
            for row in confirmed:
                for slot, tier in _confirmed_matches(row, by_id, season_sets).items():
                    _merge_slot_tier(slot_tiers, slot, tier)
        elif proposals:
            rejected = {
                (r["kind"], r["provider"] + ":" + r["work_id"]) for r in decisions
            }
            for target in proposals:
                ref = (target["type"], "tmdb:" + str(target["id"]))
                if ref in rejected:
                    continue
                start = target.get("episode")
                end = target.get("episodeEnd") or start
                for work in by_id[ref]:
                    for slot in _matches(
                        work, target.get("season"), start, end, season_sets.get(id(work))
                    ):
                        _merge_slot_tier(slot_tiers, slot, _work_slot_tier(work, slot))
        elif not decisions:
            # A unique exact title, work type and premiere year can identify a movie
            # or the first season. A series name alone cannot identify a later cour.
            kind = "movie" if card["type"] == "Movie" else "tv"
            candidates = {}
            for name in (card.get("title"), card.get("original_title")):
                if name:
                    for work in by_name[(kind, fold(name), card["date"][:4])]:
                        candidates[id(work)] = work
            if len(candidates) == 1:
                work = next(iter(candidates.values()))
                for slot in _matches(work, 1, season_set_map=season_sets.get(id(work))):
                    _merge_slot_tier(slot_tiers, slot, _work_slot_tier(work, slot))
        marked.append(
            {
                **card,
                "plex_downloaded": bool(slot_tiers),
                "plex_count": len(slot_tiers),
                "plex_source_tier": (
                    summarize_tier(slot_tiers.values()) if slot_tiers else None
                ),
                "_plex_slot_tiers": slot_tiers,
            }
        )
    return status, marked
