"""The demo catalogue people see: Studio TRIGGER's works, as scraped from TMDB.

``scripts/scrape_showcase.py`` writes the snapshot next to this file with the same code
the live app scrapes with. Only records and image addresses are kept; the pictures are
loaded from TMDB's image CDN when viewed.

A demo also needs a season in progress, so the best-known series are put on this
season's broadcast calendar as reruns, on the weekday they first aired.
"""

import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from ..clock import local_today
from .common import fold

_FILE = Path(__file__).with_name("showcase.json")
# Subject numbers for the poster wall are derived from the TMDB id, one per season.
_TV, _MOVIE, _RERUN = 40_000_000, 90_000_000, 100_000_000
_LINEUP = 12
_RECENT_DAYS = 150


@lru_cache(maxsize=1)
def _records():
    try:
        data = json.loads(_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return ()
    rows = data.get("works") if isinstance(data, dict) else None
    return tuple(
        row for row in rows or [] if isinstance(row, dict) and isinstance(row.get("work"), dict)
    )


def available():
    return bool(_records())


@lru_cache(maxsize=1)
def _index():
    found = {}
    for record in _records():
        work = record["work"]
        found["tmdb", work["kind"], str(work["source_id"])] = record
        other = (work.get("external_ids") or {}).get("tvdb")
        if other:
            found.setdefault(("tvdb", work["kind"], str(other)), record)
    return found


def _as(provider, record):
    work = record["work"]
    if provider == "tmdb":
        return work
    ids = work.get("external_ids") or {}
    return {
        **work,
        "provider": "tvdb",
        "source_id": str(ids["tvdb"]),
        "orders": ["aired"],
        "external_ids": {**ids, "tmdb": str(work["source_id"])},
    }


def works(provider):
    return [
        _as(provider, record)
        for (source, _kind, _ident), record in _index().items()
        if source == provider
    ]


def find_works(provider, query, kind=None, year=None):
    q = fold(query)
    out = []
    for work in works(provider):
        names = [
            work["source_id"],
            work["title"],
            work["original_title"],
            work.get("english_title") or "",
            *(work.get("romanized_titles") or []),
            *work["aliases"],
        ]
        if (
            (not kind or work["kind"] == kind)
            and (not year or work["year"] == year)
            and any(q in fold(str(name)) for name in names if name)
        ):
            out.append(work)
    return out


def targets(work):
    record = _index().get((work["provider"], work["kind"], str(work["source_id"])))
    if record is None:
        return None
    return [
        row
        if row["key"] == "movie"
        else {**row, "fixture_content": f"{row['season']}-{row['episode']}"}
        for row in record["episodes"]
    ]


def artwork(provider, kind, source_id):
    record = _index().get((provider, kind, str(source_id)))
    if record is None:
        return {"logos": [], "backdrops": [], "posters": []}
    return {
        "logos": list(record["logos"]),
        "backdrops": list(record["backdrops"]),
        "posters": list(record.get("posters") or []),
    }


def _card(record, season=None):
    work = record["work"]
    ident = int(work["source_id"])
    base = dict(
        title=work["title"],
        original_title=work["original_title"],
        type=record["form"],
        regions=["JP"],
        poster=work["poster"],
        score=record["score"] if record["votes"] else None,
        votes=record["votes"],
        url=None,
        aliases=list(work["aliases"][:8]),
        summary=work["overview"],
    )
    if season is None:
        return dict(base, subject_id=_MOVIE + ident, date=work["date"], episode_count=1)
    number = season["season"]
    return dict(
        base,
        subject_id=_TV + ident * 100 + number,
        title=work["title"] if number == 1 else f"{work['title']} 第{number}季",
        date=season["date"],
        poster=season["poster"] or work["poster"],
        episode_count=season["episode_count"] or None,
    )


def _seasons(record):
    return [row for row in record["seasons"] if row["date"] and 0 < row["season"] < 100]


@lru_cache(maxsize=1)
def _catalogue():
    cards = []
    for record in _records():
        if record["work"]["kind"] == "movie":
            cards.append(_card(record))
        else:
            cards.extend(_card(record, season) for season in _seasons(record))
    return tuple(cards)


def _season_start(today):
    return date(today.year, (today.month - 1) // 3 * 3 + 1, 1)


def lineup(today=None):
    """This season's calendar: recent premieres as they are, the classics as reruns."""
    today = today or local_today()
    start = _season_start(today)
    series = sorted(
        (
            record
            for record in _records()
            if record["work"]["kind"] == "tv"
            and record["logos"]
            and record["backdrops"]
            and _seasons(record)
        ),
        key=lambda record: (-record["votes"], record["work"]["source_id"]),
    )
    cards = []
    for record in series[:_LINEUP]:
        seasons = _seasons(record)
        begun = [row for row in seasons if row["date"] <= today.isoformat()]
        latest = _card(record, begun[-1]) if begun else None
        if latest and (today - date.fromisoformat(latest["date"])).days <= _RECENT_DAYS:
            cards.append(latest)
            continue
        card = _card(record, seasons[0])
        shift = (date.fromisoformat(card["date"]).isoweekday() - start.isoweekday()) % 7
        cards.append(
            dict(
                card,
                subject_id=card["subject_id"] + _RERUN,
                date=(start + timedelta(days=shift)).isoformat(),
            )
        )
    return cards


def cards(year, today=None):
    today = today or local_today()
    out = [card for card in _catalogue() if card["date"][:4] == str(year)]
    if year == today.year:
        out.extend(card for card in lineup(today) if card["subject_id"] >= _RERUN)
    return out


def years(today=None):
    today = today or local_today()
    return sorted({int(card["date"][:4]) for card in _catalogue()} | {today.year})


def subject(subject_id, today=None):
    for card in _catalogue():
        if card["subject_id"] == subject_id:
            return card
    for card in lineup(today):
        if card["subject_id"] == subject_id:
            return card
    return None


def targets_of(subject_id):
    """The TMDB work behind one wall subject, in the shared mapping's shape."""
    ident = subject_id - _RERUN if subject_id >= _RERUN else subject_id
    if _MOVIE <= ident < _RERUN:
        number = ident - _MOVIE
        return [{"type": "movie", "id": number}] if ("tmdb", "movie", str(number)) in _index() else []
    if _TV <= ident < _MOVIE:
        number, season = divmod(ident - _TV, 100)
        return (
            [{"type": "tv", "id": number, "season": season}]
            if ("tmdb", "tv", str(number)) in _index()
            else []
        )
    return []
