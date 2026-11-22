"""Match Bangumi subjects against the last complete Plex inventory before pagination."""

import json
import re
from collections import defaultdict

from .. import plex
from . import fixtures, matching
from .common import db_at, fold, namespace


def _matches(work, season, start=None, end=None):
    if work["kind"] == "movie":
        return {"movie"}
    if season is None:
        return set()
    episodes = work["seasons"].get(str(season), [])
    return {(int(season), e) for e in episodes if start is None or start <= e <= end}


def _confirmed_matches(row, by_id):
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
    found = set()
    for work in works.values():
        if row["kind"] == "movie":
            found.add("movie")
            continue
        episode_ids = work.get("episode_ids", {})
        provider = row["provider"]
        has_episode_ids = any(guid.startswith(provider + ":") for guid in episode_ids)
        for key, source_id, _ in json.loads(row["checked"]):
            # Episode GUIDs remain stable when DVD and broadcast numbering differ.
            match = episode_ids.get(f"{provider}:{source_id}")
            if match:
                found.add(tuple(match))
            elif (
                not has_episode_ids
                and row["ordering"] == "aired"
                and identity in work["ids"]
            ):
                ep = re.fullmatch(r"S(\d+)E(\d+)", key)
                if ep:
                    found.update(_matches(work, int(ep[1]), int(ep[2]), int(ep[2])))
    return found


def annotate(root, config, cards, activity=None):
    status, works = plex.snapshot(root, config, with_works=True, activity=activity)
    if status["state"] != "ready":
        return status, cards
    by_id, by_name = defaultdict(list), defaultdict(list)
    for work in works:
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
        found = set()
        decisions = manual[sid]
        confirmed = [r for r in decisions if r["action"] == "confirm"]
        proposals = (
            community.get(sid, []) if ns == "live" else fixtures.fixture_map(card)
        )
        if confirmed:
            for row in confirmed:
                found.update(_confirmed_matches(row, by_id))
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
                    found.update(_matches(work, target.get("season"), start, end))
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
                found.update(_matches(next(iter(candidates.values())), 1))
        marked.append(
            {**card, "plex_downloaded": bool(found), "plex_count": len(found)}
        )
    return status, marked
