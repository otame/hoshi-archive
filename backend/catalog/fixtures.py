"""Fictional records for the offline regression environment.

The app has no demo mode. ``mode="demo"`` is the simulation the test suites run on (see
``backend/app.py``): it lists these records, whose IDs are never issued to a live service,
instead of asking Bangumi, TMDB or TheTVDB.
"""

from datetime import date, timedelta

from ..clock import local_today
from .common import fold


def targets(work, order="aired"):
    if work["kind"] == "movie":
        return [
            {
                "key": "movie",
                "title": work["title"],
                "season": None,
                "episode": None,
                "provider_episode_id": work["source_id"],
                "date": work["date"],
            }
        ]
    rows = []
    if work["source_id"] in ("900013", "810013"):
        counts = (0, 13)
    else:
        counts = (2, 12, 2) if work["year"] == 2023 else (0, 6)
    for season, count in enumerate(counts):
        for number in range(1, count + 1):
            content = (
                {3: 4, 4: 3}.get(number, number)
                if season == 1 and order == "dvd"
                else number
            )
            aired = date.fromisoformat(work["date"]) + timedelta(
                days=(content - 1) * 7 + (season - 1) * 365
            )
            rows.append(
                {
                    "key": f"S{season:02}E{number:02}",
                    "season": season,
                    "episode": number,
                    "provider_episode_id": f"{work['source_id']}-{season}-{content}",
                    "title": f"航海日志 {content:02}"
                    if season
                    else f"特别篇 {content}",
                    "date": aired.isoformat(),
                    "fixture_content": f"{season}-{content}",
                }
            )
    return rows


def _fixture_groups(source_id):
    """TMDB-shaped episode groups of 星轨档案 (900001): one splits its first season in two
    parts, the other runs both seasons as one."""
    if str(source_id) != "900001":
        return []

    def piece(name, order, rows):
        return {
            "name": name,
            "order": order,
            "episodes": [
                {
                    "id": f"900001-{s}-{e}",
                    "show_id": 900001,
                    "season_number": s,
                    "episode_number": e,
                    "order": n,
                }
                for n, (s, e) in enumerate(rows)
            ],
        }

    first = [(1, e) for e in range(1, 13)]
    return [
        {
            "id": "6400000000000000000a0001",
            "name": "分段放送",
            "type": 7,
            "description": "第一季按放送分为两部分。",
            "groups": [
                piece("特别篇", 0, [(0, 1), (0, 2)]),
                piece("第一部分", 1, first[:6]),
                piece("第二部分", 2, first[6:]),
                piece("续篇", 3, [(2, 1), (2, 2)]),
            ],
        },
        {
            "id": "6400000000000000000a0002",
            "name": "连续编排",
            "type": 2,
            "description": "",
            "groups": [piece("全篇", 1, [*first, (2, 1), (2, 2)])],
        },
    ]


def _with_counts(group):
    return {
        **group,
        "group_count": len(group["groups"]),
        "episode_count": sum(len(g["episodes"]) for g in group["groups"]),
    }


def episode_groups(source_id):
    """What TMDB's /tv/{id}/episode_groups lists."""
    return [
        {k: v for k, v in _with_counts(g).items() if k != "groups"}
        for g in _fixture_groups(source_id)
    ]


def episode_group(source_id, group_id):
    """What TMDB's /tv/episode_group/{id} returns, or None for another series' group."""
    found = [g for g in _fixture_groups(source_id) if g["id"] == group_id]
    return _with_counts(found[0]) if found else None


_SYNOPSES = {
    2: "海岬尽头的小电台只在涨潮时开播。暑假返乡的少女接过话筒，把小镇的心事一封封读进海风里。",
    3: "一趟只在黄昏发车的夜行列车，载着各怀去处的乘客，驶过那座望不见尽头的跨海大桥。",
    5: "地图上没有标注的山顶天文台里，观测员们守着一颗只在零点出现的星。",
}


def works(provider):
    ids = (
        ["900001", "900002", "900003", "900013"]
        if provider == "tmdb"
        else ["810001", "810002", "810003", "810013"]
    )
    core = [
        {
            "provider": provider,
            "kind": kind,
            "source_id": wid,
            "title": title,
            "original_title": original,
            "year": year,
            "aliases": aliases,
            "date": f"{year}-04-01",
            "poster": f"/art/cover-{index + 1}.jpg",
            "overview": text,
            "orders": ["aired", "dvd"]
            if provider == "tvdb" and kind == "tv"
            else ["aired"],
            "external_ids": {"tvdb": "810001", "tmdb": "900001"}
            if year == 2023
            else {},
        }
        for index, (wid, (kind, title, original, year, aliases, text)) in enumerate(
            zip(
                ids,
                [
                    (
                        "tv",
                        "星轨档案",
                        "星軌の記録",
                        2023,
                        ["Hoshi Kiroku", "星軌檔案", "星路观察局", "轨道来信"],
                        "观测员从一段旧电波开始，追寻失落星港的航行档案。",
                    ),
                    (
                        "movie",
                        "星轨档案 剧场版",
                        "星軌の記録 劇場版",
                        2025,
                        ["Hoshi Kiroku Movie"],
                        "一封来自旧星港的电报，带来一次新的出航。",
                    ),
                    (
                        "tv",
                        "星轨档案",
                        "星軌日誌",
                        2001,
                        ["Hoshi Kiroku Classic"],
                        "同名旧作，讲述沿岸铁路的四季。",
                    ),
                    (
                        "tv",
                        "轨道补录",
                        "軌道追録",
                        2024,
                        ["Orbit Supplement"],
                        "十三集独立样本，可用两份发行包补齐。",
                    ),
                ],
            )
        )
    ]
    for index in (2, 3, 5):
        title, original, *_ = TITLES[index]
        tmdb_id, tvdb_id = str(900020 + index), str(810020 + index)
        core.append(
            dict(
                provider=provider,
                kind="tv",
                source_id=tmdb_id if provider == "tmdb" else tvdb_id,
                title=title,
                original_title=original,
                year=2026,
                aliases=[],
                date=f"2026-10-{index + 1:02}",
                poster=f"/art/cover-{index + 1}.jpg",
                overview=_SYNOPSES[index],
                orders=["aired", "dvd"] if provider == "tvdb" else ["aired"],
                external_ids={"tmdb": tmdb_id, "tvdb": tvdb_id},
            )
        )
    return core


# 群青列车, the one record with key art: pictures bundled under frontend/public/art.
_KEY_ART = ("900023", "810023")


def artwork(provider, kind, source_id):
    """Title logos, backdrops and posters by language, in the shape the scrapers return.

    One series has two logos and two textless backdrops; every other record has none and
    falls back to its poster and a plain text title.
    """
    if kind != "tv" or str(source_id) not in _KEY_ART:
        return {"logos": [], "backdrops": [], "posters": []}

    def picture(name, width, height, score, language="", region=""):
        return dict(
            url=f"/art/{name}",
            full=f"/art/{name}",
            language=language,
            region=region,
            width=width,
            height=height,
            score=score,
            source=provider,
        )

    return {
        "logos": [
            picture("title-zh.svg", 640, 220, 8.0, "zh", "CN"),
            picture("title-ja.svg", 640, 220, 6.0, "ja", "JP"),
        ],
        "backdrops": [
            picture("backdrop-1.svg", 1920, 1080, 8.0),
            picture("backdrop-2.svg", 1920, 1080, 6.0),
        ],
        "posters": [],
    }


def season_posters(provider, source_id):
    """Each season's own poster. One series has a second key visual."""
    return {"2": "/art/cover-5.jpg"} if str(source_id) in ("900001", "810001") else {}


def find_works(provider, query, kind=None, year=None):
    q = fold(query)
    return [
        w
        for w in works(provider)
        if (not kind or w["kind"] == kind)
        and (not year or w["year"] == year)
        and any(
            q in fold(v)
            for v in [w["source_id"], w["title"], w["original_title"], *w["aliases"]]
        )
    ]


# Six records in the same October archive, intentionally unrelated to real anime.
TITLES = [
    ("星路观察局", "軌道の観測者", 8.4, 700, "TV"),
    ("轨道来信", "軌道からの手紙", 8.4, 900, "TV"),
    ("潮汐电台", "潮騒ラジオ", 9.1, 80, "WEB"),
    ("群青列车", "群青列車", 8.4, 900, "TV"),
    ("雨后长街", "雨上がりの街", None, 0, "WEB"),
    ("零号天文台", "第零天文台", 7.5, 2000, "TV"),
]


def cards(year):
    def one(sid, title, original, when, score, votes, kind, art):
        return dict(
            subject_id=sid,
            title=title,
            original_title=original,
            date=when,
            type=kind,
            regions=["JP"],
            poster=f"/art/cover-{art}.jpg",
            score=score,
            votes=votes,
            url=None,
            aliases=[],
            summary="离线演示使用的虚构动画条目。",
            episode_count=6,
        )

    current = local_today().year
    if year in (2026, current):
        start = 3101 if year == 2026 else year * 100
        out = [
            one(start + i, *pair[:2], f"{year}-10-{i + 1:02}", *pair[2:], i + 1)
            for i, pair in enumerate(TITLES)
        ]
        out.extend(
            [
                one(
                    start + 6,
                    "春日环线",
                    "春の環状線",
                    f"{year}-01-01",
                    9.8,
                    42,
                    "TV",
                    1,
                ),
                one(
                    start + 7,
                    "海边的夏末",
                    "海辺にて",
                    f"{year}-09-30",
                    7.6,
                    610,
                    "TV",
                    3,
                ),
                one(
                    start + 8,
                    "漂流电影院",
                    "映画館",
                    f"{year}-10-02",
                    8.1,
                    123,
                    "Movie",
                    4,
                ),
                one(start + 9, "北国序曲", "北国の序曲", str(year), None, 0, "OVA", 5),
            ]
        )
        out.extend(
            [
                {
                    **one(
                        start + 10,
                        "南海风帆",
                        "南海风帆",
                        f"{year}-10-15",
                        8.0,
                        80,
                        "WEB",
                        3,
                    ),
                    "regions": ["CN"],
                },
                {
                    **one(
                        start + 11,
                        "西岸航线",
                        "Coastal Passage",
                        f"{year}-10-19",
                        7.4,
                        22,
                        "TV",
                        2,
                    ),
                    "regions": ["CA", "US"],
                },
                {
                    **one(
                        start + 12,
                        "远方的庭院",
                        "The Hidden Garden",
                        f"{year}-10-20",
                        None,
                        0,
                        "TV",
                        1,
                    ),
                    "regions": [],
                },
            ]
        )
        return out
    if year == 2025:
        return [
            one(3201, "雪夜档案", "雪の夜", "2025-12-31", 8.0, 133, "TV", 4),
            one(
                3202,
                "星轨档案 剧场版",
                "星軌の記録 劇場版",
                "2025-04-01",
                7.9,
                206,
                "Movie",
                2,
            ),
        ]
    if year == 2023:
        return [
            one(3301, "星轨档案", "星軌の記録", "2023-04-01", 8.2, 1430, "TV", 1),
            one(3303, "星路观察局", "軌道の観測者", "2023-04-01", 8.1, 820, "TV", 1),
            one(3304, "轨道来信", "軌道からの手紙", "2023-05-13", 8.7, 391, "TV", 2),
        ]
    if year == 2001:
        return [
            one(
                3301 if year == 2023 else 3302,
                "星轨档案",
                "星軌の記録",
                f"{year}-04-01",
                8.2,
                1430,
                "TV",
                1,
            )
        ]
    return []


def years():
    """Every year the fictional wall has something in."""
    return sorted({2001, 2023, 2025, 2026, local_today().year})


def subject(subject_id):
    for year in years():
        for card in cards(year):
            if card["subject_id"] == subject_id:
                return card
    return None


def calendar(today):
    """What the fictional broadcast calendar lists this season."""
    return cards(today.year)


def fixture_map(subject):
    ident = subject["subject_id"]
    first_parts = {3101, 3303, local_today().year * 100}
    second_parts = {3102, 3304, local_today().year * 100 + 1}
    if ident in first_parts | second_parts:
        start = 1 if ident in first_parts else 7
        return [
            {
                "type": "tv",
                "id": 900001,
                "season": 1,
                "episode": start,
                "episodeEnd": start + 5,
            }
        ]
    if ident in (3202, 3301):
        return (
            [{"type": "movie", "id": 900002}]
            if ident == 3202
            else [{"type": "tv", "id": 900001, "season": 1}]
        )
    if ident in (3103, 3104, 3106):
        return [{"type": "tv", "id": 900020 + ident - 3101, "season": 1}]
    return []
