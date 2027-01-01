"""Choose login artwork from the public poster wall without starting a sync."""

import json
import random
from urllib.parse import urlsplit

from ..clock import local_today
from . import archive, fixtures
from .common import db_at

# 登录页优先用今年已开播的 Bangumi 封面，年初不够时从去年补齐。
_COVER_HOSTS = {"api.bgm.tv", "lain.bgm.tv", "lain.bangumi.tv"}
_WALL_SIZE = 8


def _allowed_cover(poster, mode):
    if mode == "demo":
        return poster.startswith("/art/cover-")
    url = urlsplit(poster)
    return url.scheme == "https" and url.hostname in _COVER_HOSTS


def _annual_cards(folder, mode, today):
    if mode == "demo":
        yield fixtures.cards(today.year) or fixtures.cards(2026)
        return
    for year in (today.year, today.year - 1):
        with db_at(folder) as con:
            cached = con.execute(
                "SELECT cards FROM years WHERE namespace='live' AND year=?", (year,)
            ).fetchone()
        if cached:
            yield json.loads(cached["cards"])
        yield (archive.year(year) or {}).get("rows", [])


def _eligible(cards, mode, today):
    eligible = []
    for card in cards:
        poster = card.get("poster") or ""
        if not _allowed_cover(poster, mode):
            continue
        if (
            card.get("type") == "TV"
            and "JP" in card.get("regions", [])
            and (mode == "demo" or card["date"] <= today.isoformat())
        ):
            eligible.append(
                {"id": card["subject_id"], "title": card["title"], "image": poster}
            )
    return eligible


def wallpaper_choices(folder, mode):
    today = local_today()
    selected = []
    seen_ids = set()
    seen_images = set()
    for cards in _annual_cards(folder, mode, today):
        choices = _eligible(cards, mode, today)
        random.shuffle(choices)
        for choice in choices:
            if choice["id"] in seen_ids or choice["image"] in seen_images:
                continue
            selected.append(choice)
            seen_ids.add(choice["id"])
            seen_images.add(choice["image"])
            if len(selected) == _WALL_SIZE:
                return selected
    return selected

