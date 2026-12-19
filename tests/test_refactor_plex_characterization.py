"""拆分 plex._read_library_full 前的特征测试。

用一个假的 Plex（替换 plex.client._read）走完整读取：钉住返回值、观看记录、流探测缓存写入的
内容与顺序、网络请求顺序（分页与元数据补读交错），以及每次分类时目录角色的判断。
"""

import pytest

from backend import plex

CONFIG = {
    "plex_url": "http://plex.test/",
    "plex_token": "token",
    "tracking_root": "/track",
}


def _part(pid, file, size=1000, **extra):
    return {"id": pid, "file": file, "size": size, **extra}


def _row(rk, title, *parts, media=None, **extra):
    return {
        "ratingKey": rk,
        "title": title,
        "updatedAt": 1700000000,
        "Media": [{**(media or {}), "Part": list(parts)}],
        **extra,
    }


def _ep(rk, show, season, index, *parts, media=None, **extra):
    row = _row(rk, f"第{index}话", *parts, media=media, **extra)
    row.update(grandparentRatingKey=show, parentIndex=season, index=index)
    return row


FLAC = [{"streamType": 1, "codec": "h264"}, {"streamType": 2, "codec": "flac"}]
AAC_ASS = [
    {"streamType": 1, "codec": "h264"},
    {"streamType": 2, "codec": "aac"},
    {"streamType": 3, "codec": "ass"},
]
AAC = [{"streamType": 1, "codec": "h264"}, {"streamType": 2, "codec": "aac"}]
PGS = [{"streamType": 1, "codec": "h264"}, {"streamType": 3, "codec": "pgs"}]

SECTIONS = [
    {"key": "1", "type": "movie", "title": "电影", "Location": [{"path": "/movies"}]},
    {"key": "2", "type": "show", "title": "动画", "Location": [{"path": "/tv"}]},
    {"key": "9", "type": "artist", "title": "音乐", "Location": [{"path": "/music"}]},
    {"key": "3", "type": "show", "title": "动画二", "Location": [{"path": "/tv2"}]},
    {"key": "4", "type": "movie", "title": "剧场版", "Location": [{"path": "/films"}]},
]

LISTINGS = {
    ("1", 1): [
        _row(
            "101",
            "Alpha",
            _part(1011, "/movies/Alpha (2001)/Alpha.2001.1080p.BluRay.x264.mkv"),
            guid="tmdb://101",
            originalTitle="アルファ",
            year=2001,
            viewCount=2,
            viewOffset=0,
            duration=6000,
            lastViewedAt=1690000000,
        ),
        _row("102", "Beta", _part(1021, "/movies/Beta/Beta.mkv"), guid="tmdb://102"),
        _row("103", "Gamma", _part(1031, "/movies/Gamma/Gamma.mkv", exists=0)),
        _row(
            "104",
            "Delta",
            _part(1041, "/movies/Delta/Delta.mp4"),
            media={"container": "mp4", "audioCodec": "aac"},
            Guid=[{"id": "tmdb://104"}, {"id": "imdb://tt104"}],
            year="2004-05-06",
        ),
        _row("105", "Epsilon", _part(1051, "/track/Epsilon/Epsilon.mkv")),
        _row("106", "Zeta", _part(1061, "/movies/Zeta/Zeta.mkv")),
        _row(
            "107",
            "Eta",
            _part(1071, "/movies/Eta/Eta.mkv", size=2000),
            updatedAt=1700000001,
            viewOffset=1234,
        ),
    ],
    ("2", 2): [
        {"ratingKey": "201", "title": "Show A", "guid": "tvdb://5001", "year": 2010, "showOrdering": " aired "},
        {"ratingKey": "202", "title": "Show B", "Guid": [{"id": "tvdb://5002"}]},
        {"ratingKey": "203", "title": "Show C", "Guid": [{"id": "tvdb://5003"}], "showOrdering": "  "},
        {"ratingKey": "204", "title": "Show D", "Guid": [{"id": "tvdb://5004"}]},
        {"ratingKey": "205", "title": "Show E"},
        {"ratingKey": "206", "title": "Show F", "Guid": [{"id": "tvdb://5006"}]},
        {"ratingKey": "207", "title": "Show G", "Guid": [{"id": "tvdb://5007"}]},
    ],
    ("2", 4): [
        _ep(
            "2011",
            "201",
            1,
            1,
            _part(20111, "/tv/Show A [BDRip]/Season 1/Show A - 01.mkv", Stream=FLAC),
            viewCount=1,
            duration=1400,
        ),
        _ep("2021", "202", 2, 1, _part(20211, "/tv/Show B [WEB-DL]/Show B - 01.mkv")),
        _ep(
            "2012",
            "201",
            1,
            2,
            _part(20121, "/tv/Show A [BDRip]/Season 1/Show A - 02-03.mkv", Stream=AAC_ASS),
            index2=3,
        ),
        _ep("2013", "201", 2, 1, _part(20131, "/tv/Show A [BDRip]/Season 2/Show A - S02E01.mkv")),
        _ep("2014", "201", "", 9, _part(20141, "/tv/Show A [BDRip]/Extras/Making.mkv")),
        _ep(
            "2015",
            "201",
            2,
            2,
            _part(20151, "/tv/Show A [BDRip]/Season 2/Show A - S02E02.mkv", accessible="false"),
        ),
        _ep("2099", "999", 1, 1, _part(20991, "/tv/Unknown/Unknown - 01.mkv")),
        _ep(
            "2031",
            "203",
            2,
            1,
            _part(20311, "/tv/Show C S2 [BDRip]/Show C - 01.mkv"),
            Guid=[{"id": "tvdb://77031"}],
        ),
        _ep("2041", "204", 1, 1, _part(20411, "/tv/Show D/Show D - 01.mkv", exists="0")),
        _ep("2051", "205", 1, 1, _part(20511, "ep01.mkv")),
        _ep(
            "2052",
            "205",
            1,
            2,
            _part(20521, "/tv/Show E - 02.mp4", Stream=AAC),
            media={"container": "mp4"},
        ),
        _ep("2053", "205", 1, 3, _part(20531, "Season 1/Show E - 03")),
        _ep("2054", "205", 1, "x", _part(20541, "/tv/Show E - xx.mkv")),
        _ep("2055", "205", 1, 4, {"id": 20551, "size": 500, "Stream": AAC}, media={"container": "mkv"}),
        # Season folder inside a release folder that holds loose episodes too.
        _ep("2016", "201", 2, 3, _part(20161, "/tv/Show A [BDRip]/Show A - S02E03.mkv", Stream=AAC)),
        # Single-season show: grandparent may vote only when it names the season.
        _ep("2022", "202", 2, 2, _part(20221, "/tv/Show B Season 2 [BD]/Disc 1/Show B - 02.mkv")),
        _ep("2061", "206", 2, 1, _part(20611, "/tv/Show F [BDRip]/Season 2/Show F - 01.mkv", Stream=AAC)),
        # Two seasons of one show share a folder.
        _ep("2071", "207", 1, 1, _part(20711, "/tv/Show G [WEB]/Show G - 01.mkv", Stream=AAC)),
        _ep("2072", "207", 2, 1, _part(20721, "/tv/Show G [WEB]/Show G - S2 01.mkv", Stream=AAC)),
    ],
    ("3", 2): [
        {"ratingKey": "301", "title": "Show C", "Guid": [{"id": "tvdb://5003"}], "year": 2012},
    ],
    ("3", 4): [
        _ep("3011", "301", 1, 1, _part(30111, "/tv2/Show C/Show C - 01 [WEB-DL].mkv")),
        # Mixed containers in one folder.
        _ep("3012", "301", 1, 2, _part(30121, "/tv2/Show C/Show C - 02.mp4"), index2="1"),
    ],
    ("4", 1): [
        _row("401", "Theta", _part(4011, "/films/Theta/Theta.2020.WEB-DL.1080p.mkv"), year=2020),
    ],
}

METADATA = {
    "102": {
        "ratingKey": "102",
        "Media": [{"Part": [{"id": 1021, "file": "/movies/Beta/Beta.mkv", "Stream": FLAC}]}],
    },
    "2013": {
        "ratingKey": "2013",
        "Media": [{"Part": [{"id": 20131, "Stream": PGS}]}],
    },
    "2021": {
        "ratingKey": "2021",
        "Media": [{"Part": [{"id": 20211, "Stream": FLAC}]}],
    },
}

STREAM_CACHE = {"/movies/Zeta/Zeta.mkv|1000|1700000000": ("bd", "pgs_subtitle")}
FALLBACK_CACHE = {"/movies/Eta/Eta.mkv|2000": ("web", "mkv_softsub")}


class FakePlex:
    """In-memory stand-in for plex.client._read that logs every request in order."""

    def __init__(self):
        self.calls = []

    def read(self, session, base, path, params=None):
        assert base == "http://plex.test"
        if path == "/library/sections":
            self.calls.append(("sections",))
            return {"size": len(SECTIONS), "Directory": SECTIONS}
        if path.startswith("/library/metadata/"):
            keys = path.rsplit("/", 1)[1].split(",")
            self.calls.append(("metadata", tuple(keys)))
            return {"Metadata": [METADATA[k] for k in keys if k in METADATA]}
        section = path.split("/")[3]
        kind = params["type"]
        start = params["X-Plex-Container-Start"]
        rows = LISTINGS[(section, kind)]
        page = rows[start : start + params["X-Plex-Container-Size"]]
        self.calls.append(("items", section, kind, start))
        return {"size": len(page), "offset": start, "totalSize": len(rows), "Metadata": page}


@pytest.fixture
def fake_plex(monkeypatch):
    fake = FakePlex()
    monkeypatch.setattr(plex.client, "_read", fake.read)
    monkeypatch.setattr(plex.client, "_batch", 2)
    monkeypatch.setattr(plex.reading, "_meta_batch", 2)
    return fake


def install_classify_spy(monkeypatch):
    """Record every classification call: its options and the folder flags of each accessible part."""
    log = []
    original = plex.tiers._classify_item_versions

    def spy(row, **kwargs):
        flags_fn = kwargs.get("part_dir_flags")
        files = []
        for _, part in plex._accessible_media_parts(row):
            raw = part.get("file") if isinstance(part.get("file"), str) else ""
            files.append(plex.canonical_path(raw) if raw.strip() else "")
        log.append(
            (
                str(row.get("ratingKey") or ""),
                tuple(kwargs.get("roots", ())),
                bool(kwargs.get("allow_media_fallback", False)),
                bool(kwargs.get("use_fallback_cache", False)),
                kwargs.get("fallback_cache") is not None,
                kwargs.get("stream_cache") is not None,
                kwargs.get("cache_writes") is not None,
                [(f, flags_fn(f)) for f in files] if flags_fn is not None else None,
                any(plex._valid_streams(p) for _, p in plex._accessible_media_parts(row)),
            )
        )
        return original(row, **kwargs)

    monkeypatch.setattr(plex.tiers, "_classify_item_versions", spy)
    return log


@pytest.fixture
def classify_log(monkeypatch):
    return install_classify_spy(monkeypatch)


def _full_read():
    watch = []
    works, counts, sections, cache_writes = plex._read_library_full(
        CONFIG,
        stream_cache=dict(STREAM_CACHE),
        fallback_cache=dict(FALLBACK_CACHE),
        watch=watch,
    )
    return works, counts, sections, cache_writes, watch


# Captured from the implementation before the refactor; any difference is a behavior change.
EXPECTED_WORKS = [{'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': ['tmdb:101'],
  'titles': ['Alpha', 'アルファ'],
  'year': '2001',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '101',
  'source_tier': 'bd',
  'source_reason': 'filename_bd',
  'movie_parts': [['/movies/Alpha (2001)/Alpha.2001.1080p.BluRay.x264.mkv', 'bd', 'filename_bd']]},
 {'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': ['tmdb:102'],
  'titles': ['Beta'],
  'year': '',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '102',
  'source_tier': 'bd',
  'source_reason': 'lossless_audio',
  'movie_parts': [['/movies/Beta/Beta.mkv', 'bd', 'lossless_audio']]},
 {'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': ['tmdb:104'],
  'titles': ['Delta'],
  'year': '2004',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '104',
  'source_tier': 'web',
  'source_reason': 'lossy_stream_web',
  'movie_parts': [['/movies/Delta/Delta.mp4', 'web', 'lossy_stream_web']]},
 {'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': [],
  'titles': ['Epsilon'],
  'year': '',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '105',
  'source_tier': 'web',
  'source_reason': 'tracking_root',
  'movie_parts': [['/track/Epsilon/Epsilon.mkv', 'web', 'tracking_root']]},
 {'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': [],
  'titles': ['Zeta'],
  'year': '',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '106',
  'source_tier': 'bd',
  'source_reason': 'pgs_subtitle',
  'movie_parts': [['/movies/Zeta/Zeta.mkv', 'bd', 'pgs_subtitle']]},
 {'kind': 'movie',
  'section_key': '1',
  'section_title': '电影',
  'section_locations': ['/movies'],
  'ids': [],
  'titles': ['Eta'],
  'year': '',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '107',
  'source_tier': 'web',
  'source_reason': 'mkv_softsub',
  'movie_parts': [['/movies/Eta/Eta.mkv', 'web', 'mkv_softsub']]},
 {'kind': 'movie',
  'section_key': '4',
  'section_title': '剧场版',
  'section_locations': ['/films'],
  'ids': [],
  'titles': ['Theta'],
  'year': '2020',
  'seasons': {},
  'episode_ids': {},
  'rating_key': '401',
  'source_tier': 'web',
  'source_reason': 'filename_web',
  'movie_parts': [['/films/Theta/Theta.2020.WEB-DL.1080p.mkv', 'web', 'filename_web']]},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': ['tvdb:5001'],
  'titles': ['Show A'],
  'year': '2010',
  'seasons': {'1': [1, 2, 3], '2': [1, 3]},
  'episode_ids': {},
  'rating_key': '201',
  'show_ordering': 'aired',
  'season_tiers': {'1': {'1': 'bd', '2': 'web', '3': 'web'}, '2': {'1': 'bd', '3': 'web'}},
  'season_reasons': {'1': {'bd': 'lossless_audio', 'web': 'mkv_softsub'},
                     '2': {'bd': 'pgs_subtitle', 'web': 'lossy_stream_web'}},
  'season_ep_parts': {'1': {'1': [['/tv/Show A [BDRip]/Season 1/Show A - 01.mkv', 'bd', 'lossless_audio']],
                            '2': [['/tv/Show A [BDRip]/Season 1/Show A - 02-03.mkv', 'web', 'mkv_softsub']],
                            '3': [['/tv/Show A [BDRip]/Season 1/Show A - 02-03.mkv', 'web', 'mkv_softsub']]},
                      '2': {'1': [['/tv/Show A [BDRip]/Season 2/Show A - S02E01.mkv', 'bd', 'pgs_subtitle']],
                            '3': [['/tv/Show A [BDRip]/Show A - S02E03.mkv', 'web', 'lossy_stream_web']]}},
  'multi_episodes': [[1, 2, 3]]},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': ['tvdb:5002'],
  'titles': ['Show B'],
  'year': '',
  'seasons': {'2': [1, 2]},
  'episode_ids': {},
  'rating_key': '202',
  'season_tiers': {'2': {'1': 'bd', '2': 'bd'}},
  'season_reasons': {'2': {'bd': 'filename_bd'}},
  'season_ep_parts': {'2': {'1': [['/tv/Show B [WEB-DL]/Show B - 01.mkv', 'bd', 'lossless_audio']],
                            '2': [['/tv/Show B Season 2 [BD]/Disc 1/Show B - 02.mkv', 'bd',
                                   'filename_bd']]}}},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': ['tvdb:5003'],
  'titles': ['Show C'],
  'year': '',
  'seasons': {'2': [1]},
  'episode_ids': {'tvdb:77031': [2, 1]},
  'rating_key': '203',
  'season_tiers': {'2': {'1': 'bd'}},
  'season_reasons': {'2': {'bd': 'filename_bd'}},
  'season_ep_parts': {'2': {'1': [['/tv/Show C S2 [BDRip]/Show C - 01.mkv', 'bd', 'filename_bd']]}}},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': [],
  'titles': ['Show E'],
  'year': '',
  'seasons': {'1': [1, 2, 3, 4]},
  'episode_ids': {},
  'rating_key': '205',
  'season_tiers': {'1': {'1': 'unknown', '2': 'web', '3': 'unknown', '4': 'web'}},
  'season_reasons': {'1': {'web': 'mp4_hardsub'}},
  'season_ep_parts': {'1': {'1': [['ep01.mkv', 'unknown', 'unknown']],
                            '2': [['/tv/Show E - 02.mp4', 'web', 'mp4_hardsub']],
                            '3': [['Season 1/Show E - 03', 'unknown', 'unknown']],
                            '4': [['', 'web', 'lossy_stream_web']]}}},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': ['tvdb:5006'],
  'titles': ['Show F'],
  'year': '',
  'seasons': {'2': [1]},
  'episode_ids': {},
  'rating_key': '206',
  'season_tiers': {'2': {'1': 'web'}},
  'season_reasons': {'2': {'web': 'lossy_stream_web'}},
  'season_ep_parts': {'2': {'1': [['/tv/Show F [BDRip]/Season 2/Show F - 01.mkv', 'web',
                                   'lossy_stream_web']]}}},
 {'kind': 'tv',
  'section_key': '2',
  'section_title': '动画',
  'section_locations': ['/tv'],
  'ids': ['tvdb:5007'],
  'titles': ['Show G'],
  'year': '',
  'seasons': {'1': [1], '2': [1]},
  'episode_ids': {},
  'rating_key': '207',
  'season_tiers': {'1': {'1': 'web'}, '2': {'1': 'web'}},
  'season_reasons': {'1': {'web': 'lossy_stream_web'}, '2': {'web': 'lossy_stream_web'}},
  'season_ep_parts': {'1': {'1': [['/tv/Show G [WEB]/Show G - 01.mkv', 'web', 'lossy_stream_web']]},
                      '2': {'1': [['/tv/Show G [WEB]/Show G - S2 01.mkv', 'web', 'lossy_stream_web']]}}},
 {'kind': 'tv',
  'section_key': '3',
  'section_title': '动画二',
  'section_locations': ['/tv2'],
  'ids': ['tvdb:5003'],
  'titles': ['Show C'],
  'year': '2012',
  'seasons': {'1': [1, 2]},
  'episode_ids': {},
  'rating_key': '301',
  'season_tiers': {'1': {'1': 'web', '2': 'unknown'}},
  'season_reasons': {'1': {'web': 'filename_web'}},
  'season_ep_parts': {'1': {'1': [['/tv2/Show C/Show C - 01 [WEB-DL].mkv', 'web', 'filename_web']],
                            '2': [['/tv2/Show C/Show C - 02.mp4', 'unknown', 'unknown']]}}}]

EXPECTED_COUNTS = {'sections': 4, 'works': 14, 'episodes': 17}

EXPECTED_SECTIONS = [{'key': '1', 'title': '电影', 'type': 'movie', 'locations': ['/movies']},
 {'key': '2', 'title': '动画', 'type': 'show', 'locations': ['/tv']},
 {'key': '3', 'title': '动画二', 'type': 'show', 'locations': ['/tv2']},
 {'key': '4', 'title': '剧场版', 'type': 'movie', 'locations': ['/films']}]

EXPECTED_CACHE_WRITES = [('/movies/Beta/Beta.mkv|1000|1700000000', ('bd', 'lossless_audio')),
 ('/tv/Show A [BDRip]/Season 1/Show A - 01.mkv|1000|1700000000', ('bd', 'lossless_audio')),
 ('/tv/Show B [WEB-DL]/Show B - 01.mkv|1000|1700000000', ('bd', 'lossless_audio')),
 ('/tv/Show A [BDRip]/Season 1/Show A - 02-03.mkv|1000|1700000000', ('web', 'mkv_softsub')),
 ('/tv/Show A [BDRip]/Season 2/Show A - S02E01.mkv|1000|1700000000', ('bd', 'pgs_subtitle')),
 ('/tv/Show E - 02.mp4|1000|1700000000', ('web', 'mp4_hardsub')),
 ('rk:2055:p:20551|500|1700000000', ('web', 'lossy_stream_web')),
 ('/tv/Show A [BDRip]/Show A - S02E03.mkv|1000|1700000000', ('web', 'lossy_stream_web')),
 ('/tv/Show F [BDRip]/Season 2/Show F - 01.mkv|1000|1700000000', ('web', 'lossy_stream_web')),
 ('/tv/Show G [WEB]/Show G - 01.mkv|1000|1700000000', ('web', 'lossy_stream_web')),
 ('/tv/Show G [WEB]/Show G - S2 01.mkv|1000|1700000000', ('web', 'lossy_stream_web'))]

EXPECTED_WATCH = [('101', '', 0, 0, 0, 2, 0, 6000, 1690000000), ('102', '', 0, 0, 0, 0, 0, 0, 0),
 ('104', '', 0, 0, 0, 0, 0, 0, 0), ('105', '', 0, 0, 0, 0, 0, 0, 0), ('106', '', 0, 0, 0, 0, 0, 0, 0),
 ('107', '', 0, 0, 0, 0, 1234, 0, 0), ('2011', '201', 1, 1, 1, 1, 0, 1400, 0),
 ('2021', '202', 2, 1, 1, 0, 0, 0, 0), ('2012', '201', 1, 2, 3, 0, 0, 0, 0),
 ('2013', '201', 2, 1, 1, 0, 0, 0, 0), ('2031', '203', 2, 1, 1, 0, 0, 0, 0),
 ('2051', '205', 1, 1, 1, 0, 0, 0, 0), ('2052', '205', 1, 2, 2, 0, 0, 0, 0),
 ('2053', '205', 1, 3, 3, 0, 0, 0, 0), ('2055', '205', 1, 4, 4, 0, 0, 0, 0),
 ('2016', '201', 2, 3, 3, 0, 0, 0, 0), ('2022', '202', 2, 2, 2, 0, 0, 0, 0),
 ('2061', '206', 2, 1, 1, 0, 0, 0, 0), ('2071', '207', 1, 1, 1, 0, 0, 0, 0),
 ('2072', '207', 2, 1, 1, 0, 0, 0, 0), ('3011', '301', 1, 1, 1, 0, 0, 0, 0),
 ('3012', '301', 1, 2, 2, 0, 0, 0, 0), ('401', '', 0, 0, 0, 0, 0, 0, 0)]

# Listing pages and metadata batches interleave; leftover movies join the first TV batch.
EXPECTED_CALLS = [('sections',), ('items', '1', 1, 0), ('items', '1', 1, 2), ('metadata', ('102', '104')),
 ('metadata', ('104',)), ('items', '1', 1, 4), ('items', '1', 1, 6), ('items', '2', 2, 0),
 ('items', '2', 2, 2), ('items', '2', 2, 4), ('items', '2', 2, 6), ('items', '2', 4, 0), ('items', '2', 4, 2),
 ('items', '2', 4, 4), ('items', '2', 4, 6), ('items', '2', 4, 8), ('items', '2', 4, 10),
 ('items', '2', 4, 12), ('items', '2', 4, 14), ('items', '2', 4, 16), ('items', '2', 4, 18),
 ('items', '3', 2, 0), ('items', '3', 4, 0), ('items', '4', 1, 0), ('metadata', ('107', '2021')),
 ('metadata', ('107',)), ('metadata', ('2013', '2051')), ('metadata', ('2051',)), ('metadata', ('2053',)),
 ('metadata', ('3012',))]

# (rating key, roots, allow_media_fallback, use_fallback_cache, fallback cache given,
#  stream cache given, cache_writes given, [(part file, (allow_parent, allow_grandparent))],
#  row carries stream details)
EXPECTED_CLASSIFY_LOG = [('101', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('102', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('104', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('102', ('/track', '/movies'), False, False, True, True, True, None, True),
 ('104', ('/track', '/movies'), True, True, True, True, True, None, False),
 ('105', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('106', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('107', ('/track', '/movies'), False, False, False, True, True, None, False),
 ('401', ('/track', '/films'), False, False, False, True, True, None, False),
 ('2011', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show A [BDRip]/Season 1/Show A - 01.mkv', (True, False))], True),
 ('2021', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show B [WEB-DL]/Show B - 01.mkv', (False, False))], False),
 ('107', ('/track', '/movies'), True, True, True, True, True, None, False),
 ('2021', ('/track', '/tv'), False, False, True, True, True,
  [('/tv/Show B [WEB-DL]/Show B - 01.mkv', (False, False))], True),
 ('2012', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show A [BDRip]/Season 1/Show A - 02-03.mkv', (True, False))], True),
 ('2013', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show A [BDRip]/Season 2/Show A - S02E01.mkv', (True, False))], False),
 ('2031', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show C S2 [BDRip]/Show C - 01.mkv', (True, False))], False),
 ('2051', ('/track', '/tv'), False, False, False, True, True, [('ep01.mkv', (False, False))], False),
 ('2013', ('/track', '/tv'), False, False, True, True, True,
  [('/tv/Show A [BDRip]/Season 2/Show A - S02E01.mkv', (True, False))], True),
 ('2051', ('/track', '/tv'), True, True, True, True, True, [('ep01.mkv', (False, False))], False),
 ('2052', ('/track', '/tv'), False, False, False, True, True, [('/tv/Show E - 02.mp4', (False, False))],
  True),
 ('2053', ('/track', '/tv'), False, False, False, True, True, [('Season 1/Show E - 03', (True, False))],
  False),
 ('2055', ('/track', '/tv'), False, False, False, True, True, [('', (False, False))], True),
 ('2016', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show A [BDRip]/Show A - S02E03.mkv', (False, False))], True),
 ('2022', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show B Season 2 [BD]/Disc 1/Show B - 02.mkv', (True, True))], False),
 ('2061', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show F [BDRip]/Season 2/Show F - 01.mkv', (True, False))], True),
 ('2071', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show G [WEB]/Show G - 01.mkv', (False, False))], True),
 ('2072', ('/track', '/tv'), False, False, False, True, True,
  [('/tv/Show G [WEB]/Show G - S2 01.mkv', (False, False))], True),
 ('2053', ('/track', '/tv'), True, True, True, True, True, [('Season 1/Show E - 03', (True, False))], False),
 ('3011', ('/track', '/tv2'), False, False, False, True, True,
  [('/tv2/Show C/Show C - 01 [WEB-DL].mkv', (False, False))], False),
 ('3012', ('/track', '/tv2'), False, False, False, True, True,
  [('/tv2/Show C/Show C - 02.mp4', (False, False))], False),
 ('3012', ('/track', '/tv2'), True, True, True, True, True, [('/tv2/Show C/Show C - 02.mp4', (False, False))],
  False)]


def test_full_read_pins_works_counts_sections_cache_and_watch(fake_plex):
    works, counts, sections, cache_writes, watch = _full_read()
    assert works == EXPECTED_WORKS
    # Key order is part of the stored JSON snapshot.
    assert [list(w) for w in works] == [list(w) for w in EXPECTED_WORKS]
    assert counts == EXPECTED_COUNTS
    assert sections == EXPECTED_SECTIONS
    assert list(cache_writes.items()) == EXPECTED_CACHE_WRITES
    assert watch == EXPECTED_WATCH


def test_full_read_interleaves_paging_with_metadata_batches_in_order(fake_plex):
    _full_read()
    assert fake_plex.calls == EXPECTED_CALLS


def test_full_read_classifies_in_order_with_folder_role_flags(fake_plex, classify_log):
    _full_read()
    assert classify_log == EXPECTED_CLASSIFY_LOG


def test_read_library_without_caches_or_watch(fake_plex, classify_log):
    works, counts = plex.read_library(CONFIG)
    assert counts == EXPECTED_COUNTS
    assert [w["rating_key"] for w in works] == [w["rating_key"] for w in EXPECTED_WORKS]
    # No caches: the cached Zeta and Eta verdicts are not reused.
    by_key = {w["rating_key"]: w for w in works}
    assert (by_key["106"]["source_tier"], by_key["106"]["source_reason"]) == ("unknown", "unknown")
    assert (by_key["107"]["source_tier"], by_key["107"]["source_reason"]) == ("unknown", "unknown")
    assert all(not entry[5] and entry[6] for entry in classify_log)


def test_full_read_propagates_plex_errors_from_listing(monkeypatch, fake_plex):
    def broken(session, base, path, params=None):
        if path == "/library/sections/3/all":
            raise plex.PlexError("Plex 媒体库分页发生变化，请重新同步")
        return fake_plex.read(session, base, path, params)

    monkeypatch.setattr(plex.client, "_read", broken)
    watch = []
    with pytest.raises(plex.PlexError, match="Plex 媒体库分页发生变化，请重新同步"):
        plex._read_library_full(CONFIG, watch=watch)
    # Rows read before the failure were already recorded.
    assert watch == EXPECTED_WATCH[:-3]


@pytest.mark.parametrize(
    ("folder", "season", "expected"),
    [
        ("", "2", False),
        ("Show S2", "", False),
        ("Show S2", "x", False),
        ("Show Specials", "0", True),
        ("Show SP", "0", True),
        ("Show S2", "0", False),
        ("Show S2 [BD]", "2", True),
        ("Show Season 02", "2", True),
        ("Show Part.2", "2", True),
        ("Show Cour 2", "2", True),
        ("Show 2nd Season", "2", True),
        ("Show S12", "2", False),
        ("Show 第二季", "2", True),
        ("Show 第2季", "2", True),
        ("Show 第02季", "2", True),
        ("Show 第十一季", "11", False),
        ("Show 第11季", "11", True),
        ("ShowS2", "2", False),
    ],
)
def test_season_folder_mentions_season(folder, season, expected):
    assert plex._season_folder_mentions_season(folder, season) is expected
