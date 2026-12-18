"""集序：播出集序（aired）、TheTVDB 的 DVD 集序（dvd）和 TMDB 剧集组（"group:<剧集组 ID>"）。

发行包、字幕包和 RSS 标题里的集号是按播出顺序数的。DVD 集序会调换集的先后，所以按集号自动
对应只给播出集序用。TMDB 剧集组多数只是把播出集序重新分季（按篇章、按放送段落），集的先后
不变：这样的片单和播出集序一样按集号自动对应；调换了先后的剧集组和 DVD 集序一样保守。
"""

import re
from collections import defaultdict

GROUP_ORDER = "group:"


def group_of(order):
    """The TMDB episode group an order names, or None for aired and dvd."""
    if isinstance(order, str) and order.startswith(GROUP_ORDER):
        group = order[len(GROUP_ORDER) :]
        if re.fullmatch(r"[0-9a-f]{24}", group):
            return group
    return None


def _slot(key):
    found = re.fullmatch(r"S(\d+)E(\d+)", str(key or ""))
    return (int(found[1]), int(found[2])) if found else None


def follows_broadcast(collection):
    """片单的集号能不能按播出顺序读：播出集序，或者只是把播出集序重新分季的剧集组。

    剧集组片单的每一集都记着它在播出集序里的集号（``aired_key``）。剧集组的每一季都要是
    播出集序里同一季中连续的一段、先后不变，才算；有一集对不上就不算。"""
    order = collection.get("order") or "aired"
    if order == "aired":
        return True
    if not group_of(order):
        return False
    seasons = defaultdict(list)
    for target in collection.get("targets") or ():
        if not isinstance(target, dict):
            return False
        aired = _slot(target.get("aired_key"))
        if aired is None or target.get("season") is None or target.get("episode") is None:
            return False
        seasons[target["season"]].append((int(target["episode"]), aired))
    if not seasons:
        return False
    for rows in seasons.values():
        rows.sort()
        for (episode, (season, number)), (next_episode, (next_season, next_number)) in zip(
            rows, rows[1:]
        ):
            if next_episode != episode + 1 or next_season != season or next_number != number + 1:
                return False
    return True


def aired_keys(targets):
    """``{片单集号: 播出集号}``：剧集组片单的集在播出集序里的集号；播出集序的片单为空。"""
    return {
        t["key"]: t["aired_key"]
        for t in targets or ()
        if isinstance(t, dict) and t.get("key") and _slot(t.get("aired_key"))
    }
