"""Choose login artwork from the public poster wall without starting a sync."""

import json
import random
from functools import lru_cache
from urllib.parse import urlsplit

from ..clock import local_today
from . import archive, fixtures
from .common import db_at
from .cover_cache import _bundled_ids, wall_poster

# 登录页海报墙：只用随应用打包的 Bangumi 公开缩略图里、首播在这一年及以前的老作品。
CLASSIC_UNTIL = 2012
CLASSIC_MIN_VOTES = 100
WALL_SIZE = 28


def _annual_cards(folder, mode, today):
    if mode == "demo":
        yield fixtures.cards(today.year) or fixtures.cards(2026)
        return
    with db_at(folder) as con:
        cached = con.execute(
            "SELECT cards FROM years WHERE namespace='live' AND year=?", (today.year,)
        ).fetchone()
    if cached:
        yield json.loads(cached["cards"])
    for year in (today.year, today.year - 1):
        yield (archive.year(year) or {}).get("rows", [])


def _eligible(cards, mode, today):
    eligible = {}
    for card in cards:
        poster = card.get("poster") or ""
        if mode == "demo":
            if not poster.startswith("/art/cover-"):
                continue
        else:
            url = urlsplit(poster)
            if url.scheme != "https" or url.hostname not in {
                "api.bgm.tv",
                "lain.bgm.tv",
                "lain.bangumi.tv",
            }:
                continue
        if (
            card.get("type") == "TV"
            and "JP" in card.get("regions", [])
            and (mode == "demo" or card["date"] <= today.isoformat())
        ):
            eligible[poster] = {
                "id": card["subject_id"],
                "title": card["title"],
                "image": wall_poster(card),
            }
    return list(eligible.values())


def wallpaper_choices(folder, mode):
    today = local_today()
    for cards in _annual_cards(folder, mode, today):
        choices = _eligible(cards, mode, today)
        if choices:
            local = [w for w in choices if w["image"].startswith("/art/")]
            if len(local) >= 2:
                choices = local
            return random.sample(choices, min(8, len(choices)))
    return []


@lru_cache(maxsize=2)
def _classic_pool(modified):
    bundled = _bundled_ids()
    found = []
    for year in range(1950, CLASSIC_UNTIL + 1):
        for card in (archive.year(year) or {}).get("rows", []):
            ident = str(card["subject_id"])
            if ident in bundled and card.get("type") == "TV":
                found.append(
                    {
                        "id": card["subject_id"],
                        "title": card["title"],
                        "image": f"/art/bangumi/{ident}.jpg",
                        "votes": card.get("votes") or 0,
                    }
                )
    known = [w for w in found if w["votes"] >= CLASSIC_MIN_VOTES]
    if len(known) < WALL_SIZE:
        known = sorted(found, key=lambda w: -w["votes"])[:WALL_SIZE]
    return tuple({k: w[k] for k in ("id", "title", "image")} for w in known)


def classic_wall(limit=WALL_SIZE):
    """A shuffled set of well-known older covers for the login poster wall."""
    try:
        modified = archive.PATH.stat().st_mtime_ns
    except FileNotFoundError:
        return []
    pool = list(_classic_pool(modified))
    return random.sample(pool, min(limit, len(pool)))
