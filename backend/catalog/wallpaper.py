"""Choose login artwork from the public poster wall without starting a sync."""

import json
import random
from datetime import date
from urllib.parse import urlsplit

from . import archive, fixtures
from .common import db_at
from .cover_cache import wall_poster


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
    today = date.today()
    for cards in _annual_cards(folder, mode, today):
        choices = _eligible(cards, mode, today)
        if choices:
            local = [w for w in choices if w["image"].startswith("/art/")]
            if len(local) >= 2:
                choices = local
            return random.sample(choices, min(8, len(choices)))
    return []
