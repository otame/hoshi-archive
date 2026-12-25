"""One answer to "can I watch this in Plex yet?" for every collection.

This app acquires and organises; Plex plays. An episode is *settled* once its file sits
in the media library with its subtitle, and *ready* once a connected Plex server has
picked it up as well. Where an episode is not there yet, its stage names the one thing
it is waiting for. Watch state comes from Plex and is only ever shown, never written.
"""

import re
from collections import Counter
from datetime import timedelta

from . import plex
from .catalog.common import namespace
from .catalog.plex_matches import _build_or_get_index
from .clock import local_today
from .release_seasons import air_date

# In the order an episode moves through them.
# `library`: Plex already has the episode although this collection holds no file for it.
STAGES = ("waiting", "downloading", "organizing", "subtitle", "plex", "library", "ready")
# A group may take days to release an episode after it airs. For this long a followed show
# is simply waiting for it; later than that, the episode was probably missed.
RELEASE_WAIT = timedelta(days=14)
_SLOT = re.compile(r"S(\d{1,3})E(\d{1,4})", re.I)


def _unscheduled(targets):
    """Episodes with no air date yet that come after every dated one of their season.

    A season airing in two parts lists the second part without dates until it is
    scheduled. An undated episode followed by a dated one is just a gap in the metadata,
    and a season without a single date says nothing either way.
    """
    last = {}
    for target in targets:
        if air_date(target.get("date")) and isinstance(target.get("episode"), int):
            season = target.get("season")
            last[season] = max(last.get(season, 0), target["episode"])
    return {
        target.get("key")
        for target in targets
        if not air_date(target.get("date"))
        and isinstance(target.get("episode"), int)
        and target["episode"] > last.get(target.get("season"), target["episode"])
    }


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


def _on_its_way(collection, activity):
    """Which missing episodes a running download may still bring: a test for a target key.

    A followed show only counts what the downloader is fetching right now; its later
    episodes have not aired. Otherwise a season download may bring any episode, while a
    download of single episodes brings just those."""
    if activity is None:
        transfers = collection.get("download_progress") or {}
        running = int(transfers.get("count") or 0) > int(transfers.get("finished") or 0)
        return lambda key: running and not _tracking(collection)
    if _tracking(collection):
        return lambda key: key in activity.downloading
    return lambda key: activity.season or key in activity.keys


def _requested(collection, activity, episodes):
    """How far the episodes this collection was asked to download have got, when it only
    ever downloaded single ones. The season as a whole is counted separately."""
    if activity is None or activity.packs or _tracking(collection):
        return None
    wanted = [e for e in episodes if e["key"] in activity.requested]
    if not wanted or len(wanted) == len(episodes):
        return None
    return {
        "done": sum(e["stage"] in ("ready", "plex", "library") for e in wanted),
        "total": len(wanted),
        "keys": [e["key"] for e in wanted],
    }


def describe(
    collection,
    *,
    activity=None,
    by_id=None,
    season_sets=None,
    watch=None,
    machine="",
    web="",
    today=None,
):
    """`by_id` is the Plex index, or None while no Plex library has been read.
    `activity` says which episodes the downloads are for (`controls.Activity`)."""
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
    found_sets = None
    if not movie and found:
        if season_sets is not None:
            found_sets = {
                id(item): season_sets.get(id(item))
                or {str(s): set(eps) for s, eps in (item.get("seasons") or {}).items()}
                for item in found
            }
        else:
            found_sets = {
                id(item): {str(s): set(eps) for s, eps in (item.get("seasons") or {}).items()}
                for item in found
            }
    report = collection.get("report") or {}
    rows = {
        row["key"]: row
        for row in report.get("rows") or []
        if isinstance(row, dict) and row.get("key")
    }
    tracking = _tracking(collection)
    on_its_way = _on_its_way(collection, activity)
    dp = collection.get("download_progress") or {}
    finished_download = bool(
        int(dp.get("finished") or 0) > 0
        or any(t.get("status") == "ready" for t in (report.get("transfers") or ()))
    )

    episodes = []
    holds = Counter()
    for target in collection.get("targets") or []:
        row = rows.get(target.get("key")) or {}
        slot = "movie" if movie else _slot(target, row)
        if movie:
            holder = found[0] if found else None
        elif slot and found:
            s_key, e_num = str(slot[0]), slot[1]
            holder = next(
                (item for item in found if e_num in found_sets[id(item)].get(s_key, ())),
                None,
            )
        else:
            holder = None
        if row.get("published") and (row.get("subtitle_satisfied") or row.get("waived")):
            if row.get("subtitle_published") is False and not row.get("waived"):
                # A subtitle was matched but is not in the library yet, or cannot be written.
                stage = "subtitle" if row.get("issues") else "organizing"
            else:
                stage = "ready" if holder is not None or not connected else "plex"
        elif row.get("published"):
            stage = "subtitle"
        elif row.get("downloaded"):
            stage = "organizing"
        elif on_its_way(target.get("key")):
            stage = "downloading"
        elif finished_download and not rows:
            # H75：下载已完成但后台尚未识别出逐集报告时，不标为「等待下载」，标为等待整理。
            stage = "organizing"
        else:
            stage = "library" if holder is not None else "waiting"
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
    today = today or local_today()
    dates = {t.get("key"): air_date(t.get("date")) for t in collection.get("targets") or []}
    # Waiting because it has not aired is nothing to act on; waiting for a download may be.
    waiting = [dates[e["key"]] for e in counted if e["stage"] == "waiting" and dates[e["key"]]]
    unaired = sum(day > today for day in waiting)
    if tracking:
        later_part = _unscheduled(collection.get("targets") or [])
        unaired += sum(e["stage"] == "waiting" and e["key"] in later_part for e in counted)
    unreleased = sum(today - RELEASE_WAIT <= day <= today for day in waiting) if tracking else 0
    own = stages["ready"] + stages["plex"]
    settled = own + stages["library"]
    # Once tracking is stopped, episodes that never arrived are no longer expected.
    expected = len(counted) - (stages["waiting"] if collection.get("cancelled") else 0)
    # A pack may still need review even when Plex has every selected episode.
    # Preserve the per-episode counts: these files aren't confirmed targets yet.
    reviewing = report.get("scope_candidates") and not collection.get("cancelled")
    # Episodes Plex already had never finish a collection that has brought none itself.
    done = bool(own) and settled >= expected and not tracking and not reviewing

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
    requested = _requested(collection, activity, episodes)
    return {
        "total": len(counted),
        "ready": stages["ready"] + stages["library"],
        "settled": settled,
        **({"requested": requested} if requested else {}),
        **({"unaired": unaired} if unaired else {}),
        **({"unreleased": unreleased} if unreleased else {}),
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


def _plex_index_with_sets(root, config, *, activity=None, cached_only=False):
    status, works = plex.snapshot(
        root, config, with_works=True, activity=activity, cached_only=cached_only
    )
    if status.get("state") != "ready":
        return None, None
    by_id, _, season_sets = _build_or_get_index(status, works)
    return by_id, season_sets


def plex_index(root, config, *, activity=None, cached_only=False):
    """`describe` 要的 `by_id`；没连 Plex 或还没读到媒体库时是 None。"""
    return _plex_index_with_sets(root, config, activity=activity, cached_only=cached_only)[0]


def annotate(root, config, collections, *, mode=None, activity=None):
    """从同一份下载状态计算片单进度和逐集就绪状态。"""
    from .transfers import controls

    transfers = {}
    cid = collections[0]["id"] if len(collections) == 1 else None
    sizes = controls.summaries(root, mode or namespace(config), cid, activity=transfers)
    idle = controls.Activity()
    empty = controls.summary([])
    by_id, season_sets = _plex_index_with_sets(root, config, activity=activity)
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
            collection,
            activity=transfers.get(cid, idle),
            by_id=by_id,
            season_sets=season_sets,
            watch=watch,
            machine=machine,
            web=web,
        )
    return collections


def collections(library, *, limit=200, activity=None):
    """The library's collections, newest first, each with its readiness."""
    found = library.listed("updated")[:limit]
    return annotate(library.folder, library.config(), found, activity=activity)


def brief(state):
    """What a card needs: where a collection stands, without the per-episode list."""
    return {key: value for key, value in state.items() if key != "episodes"}
