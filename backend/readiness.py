"""One answer to "can I watch this in Plex yet?" for every collection.

This app acquires and organises; Plex plays. An episode is *settled* once its file sits
in the media library with its subtitle, and *ready* once a connected Plex server has
picked it up as well. Where an episode is not there yet, its stage names the one thing
it is waiting for. Watch state comes from Plex and is only ever shown, never written.
"""

import re
from collections import Counter

from . import plex
from .catalog.common import namespace
from .catalog.plex_matches import _build_or_get_index

# In the order an episode moves through them.
STAGES = ("waiting", "downloading", "organizing", "subtitle", "plex", "ready")
_SLOT = re.compile(r"S(\d{1,3})E(\d{1,4})", re.I)


def _slot(target, row):
    """Where Plex files this episode: the numbers in the name it was organised under."""
    for text in (str(row.get("destination") or "").rsplit("/", 1)[-1], str(target.get("key") or "")):
        found = _SLOT.search(text)
        if found:
            return int(found[1]), int(found[2])
    season, episode = target.get("season"), target.get("episode")
    if isinstance(season, int) and isinstance(episode, int):
        return season, episode
    return None


def _identities(work):
    ids = set()
    if work.get("provider") in ("tmdb", "tvdb") and work.get("source_id"):
        ids.add(f"{work['provider']}:{work['source_id']}")
    external = work.get("external_ids")
    for provider in ("tmdb", "tvdb"):
        if isinstance(external, dict) and external.get(provider):
            ids.add(f"{provider}:{external[provider]}")
    return ids


def _tracking(collection):
    return (
        collection.get("lifecycle") == "tracking"
        and collection.get("state") == "active"
        and not collection.get("cancelled")
    )


def describe(collection, *, downloading=(), by_id=None, watch=None, machine="", web=""):
    """`by_id` is the Plex index, or None while no Plex library has been read."""
    work = collection.get("work") or {}
    movie = work.get("kind") == "movie"
    connected = by_id is not None
    found = {}
    if connected:
        for identity in _identities(work):
            # .get: never add empty keys to an index shared between requests.
            for item in by_id.get(("movie" if movie else "tv", identity), ()):
                found[id(item)] = item
    found = list(found.values())
    report = collection.get("report") or {}
    rows = {
        row["key"]: row
        for row in report.get("rows") or []
        if isinstance(row, dict) and row.get("key")
    }
    transfers = collection.get("download_progress") or {}
    # 追更时只把单集下载明确关联的集标为下载中，后面还没播的集继续等待。
    tracking = _tracking(collection)
    busy = not tracking and int(transfers.get("count") or 0) > int(
        transfers.get("finished") or 0
    )

    episodes = []
    holds = Counter()
    for target in collection.get("targets") or []:
        row = rows.get(target.get("key")) or {}
        slot = "movie" if movie else _slot(target, row)
        holder = next(
            (
                item
                for item in found
                if movie
                or (
                    slot
                    and slot[1] in (item.get("seasons") or {}).get(str(slot[0]), ())
                )
            ),
            None,
        )
        if row.get("published") and (row.get("subtitle_satisfied") or row.get("waived")):
            stage = "ready" if holder is not None or not connected else "plex"
        elif row.get("published"):
            stage = "subtitle"
        elif row.get("downloaded"):
            stage = "organizing"
        else:
            in_progress = target.get("key") in downloading if tracking else busy
            stage = "downloading" if in_progress else "waiting"
        seen = ((watch or {}).get(holder.get("rating_key") or "") or {}).get(slot) if holder else None
        if holder is not None:
            holds[id(holder)] += 1
        episodes.append(
            {
                "key": target.get("key"),
                "stage": stage,
                "in_plex": holder is not None,
                "watched": bool(seen and seen["watched"]),
                "progress": seen["progress"] if seen else 0,
                "viewed": seen["viewed"] if seen else 0,
            }
        )

    # A later part of the season that nobody has collected yet is not waited for.
    later = set(report.get("later") or ())
    counted = [episode for episode in episodes if episode["key"] not in later]
    stages = Counter(episode["stage"] for episode in counted)
    settled = stages["ready"] + stages["plex"]
    # Once tracking is stopped, episodes that never arrived are no longer expected.
    expected = len(counted) - (stages["waiting"] if collection.get("cancelled") else 0)
    # A pack may still need review even when Plex has every selected episode.
    # Preserve the per-episode counts: these files aren't confirmed targets yet.
    reviewing = report.get("scope_candidates") and not collection.get("cancelled")
    done = bool(settled) and settled >= expected and not tracking and not reviewing

    viewing = None
    playable = [episode for episode in counted if episode["in_plex"]]
    if playable:
        watched = sum(episode["watched"] for episode in playable)
        started = watched or any(episode["progress"] for episode in playable)
        last = max(
            (index for index, episode in enumerate(counted) if episode["watched"]),
            default=-1,
        )
        upcoming = next(
            (episode for episode in counted[last + 1 :] if not episode["watched"]), None
        )
        viewing = {
            "state": "watched"
            if watched == len(playable) and len(playable) >= expected
            else "watching"
            if started
            else "unwatched",
            "watched": watched,
            "available": len(playable),
            "next": {key: upcoming[key] for key in ("key", "stage", "progress")}
            if upcoming and started
            else None,
            "last_viewed": max(episode["viewed"] for episode in playable),
        }
    return {
        "total": len(counted),
        "ready": stages["ready"],
        "settled": settled,
        "stages": {stage: stages[stage] for stage in STAGES if stages[stage]},
        "done": done,
        # off: no Plex library to compare with; unseen: Plex does not list this work yet.
        "plex": "off" if not connected else "listed" if found else "unseen",
        "watch": viewing,
        # The work itself, not an episode: Plex's own page knows best where to resume.
        # Where several libraries list it, the one that holds these episodes.
        "open_url": next(
            (
                link
                for link in (
                    plex.open_url(machine, item.get("rating_key") or "", web)
                    for item in sorted(found, key=lambda item: -holds[id(item)])
                )
                if link
            ),
            "",
        ),
        "episodes": [
            {key: episode[key] for key in ("key", "stage", "watched", "progress")}
            for episode in episodes
        ],
    }


def plex_index(root, config, *, activity=None, cached_only=False):
    """`describe` 要的 `by_id`；没连 Plex 或还没读到媒体库时是 None。"""
    status, works = plex.snapshot(
        root, config, with_works=True, activity=activity, cached_only=cached_only
    )
    return _build_or_get_index(status, works)[0] if status.get("state") == "ready" else None


def annotate(root, config, collections, *, mode=None, activity=None):
    """从同一份下载状态计算片单进度和逐集就绪状态。"""
    from .transfers import controls

    downloading = {}
    cid = collections[0]["id"] if len(collections) == 1 else None
    sizes = controls.summaries(root, mode or namespace(config), cid, downloading=downloading)
    empty = controls.summary([])
    by_id = plex_index(root, config, activity=activity)
    watch = None
    machine = ""
    web = plex.web_base(config)
    if by_id is not None:
        watch = plex.watch_index(root, config)
        machine = plex.machine(root, config)
    for collection in collections:
        cid = collection["id"]
        collection["download_progress"] = sizes.get(cid, empty)
        # 刚开始追更，后台还没刷新收藏报告时，后半季也要立即计入进度。
        # 列表缓存共用原报告，只在页面返回的副本上清掉过时的归档标记。
        report = collection.get("report") or {}
        if _tracking(collection) and report.get("later"):
            collection["report"] = {**report, "later": [], "complete": False}
        collection["readiness"] = describe(
            collection, downloading=downloading.get(cid, ()),
            by_id=by_id, watch=watch, machine=machine, web=web,
        )
    return collections


def collections(library, *, limit=200, activity=None):
    """The library's collections, newest first, each with its readiness."""
    rows = library.store.all(
        "SELECT * FROM collections WHERE state<>'deleted' ORDER BY updated DESC LIMIT ?",
        (limit,),
    )
    found = [library.from_row(row) for row in rows]
    return annotate(library.folder, library.config(), found, activity=activity)


def brief(state):
    """What a card needs: where a collection stands, without the per-episode list."""
    return {key: value for key, value in state.items() if key != "episodes"}
