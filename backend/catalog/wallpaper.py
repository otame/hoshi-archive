"""Choose login artwork from the public poster wall without starting a sync."""

import json
import random
from urllib.parse import urlsplit

from ..clock import local_today
from . import archive, fixtures
from .common import db_at

# 登录页海报墙的封面：正式模式取 Bangumi 图床上的当季封面；演示模式取演示包自带的封面，
# 虚构条目库是本地图片，默认的 TRIGGER 片库是 TMDB 图片 CDN 上的海报。
_COVER_HOSTS = {
    "live": {"api.bgm.tv", "lain.bgm.tv", "lain.bangumi.tv"},
    "demo": {"image.tmdb.org"},
}


def _allowed_cover(poster, mode):
    if mode == "demo" and poster.startswith("/art/cover-"):
        return True
    url = urlsplit(poster)
    return url.scheme == "https" and url.hostname in _COVER_HOSTS.get(mode, ())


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
        if not _allowed_cover(poster, mode):
            continue
        if (
            card.get("type") == "TV"
            and "JP" in card.get("regions", [])
            and (mode == "demo" or card["date"] <= today.isoformat())
        ):
            eligible[poster] = {
                "id": card["subject_id"],
                "title": card["title"],
                "image": poster,
            }
    return list(eligible.values())


def wallpaper_choices(folder, mode):
    today = local_today()
    for cards in _annual_cards(folder, mode, today):
        choices = _eligible(cards, mode, today)
        if choices:
            return random.sample(choices, min(8, len(choices)))
    return []

