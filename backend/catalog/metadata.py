"""Metadata adapters. Episode keys always belong to the requested provider/order."""

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from ..orders import GROUP_ORDER, group_of
from ..settings_ui import settings_path
from . import fixtures
from .common import CatalogError, compact, db_at, http_json, namespace, numeric_id

_tokens = {}
_lock = threading.Lock()
_tmdb = "https://api.themoviedb.org/3"
_tvdb = "https://api4.thetvdb.com/v4"


def order_supported(provider, kind, order):
    if order == "aired":
        return True
    if order == "dvd":
        return provider == "tvdb" and kind == "tv"
    return provider == "tmdb" and kind == "tv" and group_of(order) is not None


def validate(provider, kind=None, order=None):
    if provider not in ("tmdb", "tvdb") or kind not in (None, "", "tv", "movie"):
        raise CatalogError("不支持的元数据来源或作品类型")
    if order and not order_supported(provider, kind, order):
        raise CatalogError("当前来源或类型不支持该集序")


def _cache_scope(config):
    """The cache table and namespace for this profile, or None when nothing is cached."""
    path = config.get("data_dir")
    if not path or namespace(config) == "demo":
        return None
    # Credentials scope cache entries so newly removed credentials cannot read a previous profile.
    credential_hash = hashlib.sha256(
        compact(
            [config.get(k) for k in ("tmdb_token", "tvdb_key", "tvdb_pin")]
        ).encode()
    ).hexdigest()[:24]
    return path, credential_hash


def _peek(config, key, max_age):
    scope = _cache_scope(config)
    if scope is None:
        return False, None
    path, credential_hash = scope
    with db_at(path) as con:
        row = con.execute(
            "SELECT value,updated FROM metadata_cache WHERE namespace=? AND cache_key=?",
            (credential_hash, compact(key)),
        ).fetchone()
    if row and row["updated"] + max_age > time.time():
        return True, json.loads(row["value"])
    return False, None


def memo_peek(config, key, max_age):
    """A cached value written less than ``max_age`` seconds ago, else None."""
    return _peek(config, key, max_age)[1]


def memo_peek_many(config, keys, max_age):
    """Several cached values at once: ``{index: value}`` for the keys that are fresh."""
    scope = _cache_scope(config)
    if scope is None or not keys:
        return {}
    path, credential_hash = scope
    wanted = {}
    for index, key in enumerate(keys):
        wanted.setdefault(compact(key), []).append(index)
    found, oldest = {}, time.time() - max_age
    names = list(wanted)
    with db_at(path) as con:
        for start in range(0, len(names), 400):
            chunk = names[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for row in con.execute(
                f"""SELECT cache_key, value, updated FROM metadata_cache
                    WHERE namespace=? AND cache_key IN ({marks})""",
                (credential_hash, *chunk),
            ):
                if row["updated"] > oldest:
                    value = json.loads(row["value"])
                    for index in wanted[row["cache_key"]]:
                        found[index] = value
    return found


def memo_put(config, key, value):
    scope = _cache_scope(config)
    if scope is None:
        return
    path, credential_hash = scope
    with db_at(path) as con:
        con.execute(
            "INSERT OR REPLACE INTO metadata_cache VALUES(?,?,?,?)",
            (credential_hash, compact(key), compact(value), time.time()),
        )


def memo(config, key, fetch, ttl=6 * 3600):
    if _cache_scope(config) is None:
        return fetch()
    found, cached = _peek(config, key, ttl)
    if found:
        return cached
    result = fetch()
    memo_put(config, key, result)
    return result


def tmdb(config, path, **params):
    token = (config.get("tmdb_token") or "").strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    if not token:
        raise CatalogError(
            f"请在{settings_path('tmdb_token')}填写 TMDB API Key 或 Read Access Token",
            409, field="tmdb_token",
        )
    if (
        not token.isascii()
        or not token.isprintable()
        or any(c.isspace() for c in token)
    ):
        raise CatalogError(
            f"TMDB 凭据含有无效字符，请在{settings_path('tmdb_token')}重新粘贴完整 Key 或 Token",
            422, field="tmdb_token",
        )
    headers = {}
    if re.fullmatch(r"[a-fA-F0-9]{32}", token):
        params["api_key"] = token
    else:
        headers["Authorization"] = "Bearer " + token
    return http_json(
        _tmdb + path,
        {"language": "zh-CN", **params},
        headers=headers,
        config=config,
        timeout=config.get("probe_timeout", 15),
    )


def tvdb(config, path, **params):
    key = config.get("tvdb_key")
    if not key:
        raise CatalogError(
            f"请在{settings_path('tvdb_key')}配置 TVDB API Key 及适用的 PIN", 409, field="tvdb_key"
        )
    pin = config.get("tvdb_pin")
    cred = hashlib.sha256(compact([key, pin]).encode()).hexdigest()
    for attempt in range(2):
        with _lock:
            token, expires = _tokens.get(cred, ("", 0))
            if not token or expires <= time.time():
                login = {"apikey": key}
                if pin:
                    login["pin"] = pin
                resp = http_json(
                    _tvdb + "/login",
                    data=login,
                    config=config,
                    timeout=config.get("probe_timeout", 15),
                )
                token = (resp.get("data") or {}).get("token")
                if not token:
                    raise CatalogError(
                        f"TVDB 登录失败，请在{settings_path('tvdb_key')}检查授权", 401, field="tvdb_key"
                    )
                _tokens[cred] = (token, time.time() + 24 * 3600)
        try:
            return http_json(
                _tvdb + path,
                params,
                headers={"Authorization": "Bearer " + token},
                config=config,
                timeout=config.get("probe_timeout", 15),
            )
        except CatalogError as exc:
            if exc.status != 401 or attempt:
                raise
            with _lock:
                if _tokens.get(cred, ("",))[0] == token:
                    _tokens.pop(cred, None)


def _tvdb_artwork(value):
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith(("/banners/", "banners/")):
        return "https://artworks.thetvdb.com/" + value.lstrip("/")
    if value.startswith(("v4/", "posters/")):
        return "https://artworks.thetvdb.com/banners/" + value
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (
        url.scheme in {"http", "https"}
        and url.hostname
        and not url.username
        and not url.password
    ):
        return (
            value if url.scheme == "https" else "https://" + value.partition("://")[2]
        )
    return None


def metadata_row(provider, kind, raw):
    fallback = None
    overview = raw.get("overview") or ""
    english_title = ""
    romanized = []
    if provider == "tmdb":
        source_id = raw["id"]
        title = raw.get("title") or raw.get("name") or ""
        original = raw.get("original_title") or raw.get("original_name") or title
        published = raw.get("release_date") or raw.get("first_air_date") or ""
        alternatives = (
            (raw.get("alternative_titles") or {}).get(
                "titles" if kind == "movie" else "results"
            )
            or []
        )
        aliases = [e.get("title", "") for e in alternatives if isinstance(e, dict)]
        translations = (raw.get("translations") or {}).get("translations") or []
        for translation in translations:
            if translation.get("iso_639_1") == "en":
                data = translation.get("data") or {}
                title_en = data.get("title") or data.get("name")
                if title_en and (
                    not english_title or translation.get("iso_3166_1") == "US"
                ):
                    english_title = title_en
        if not english_title:
            english_title = next(
                (
                    e["title"]
                    for e in alternatives
                    if e.get("title") and e.get("iso_3166_1") in {"US", "GB"}
                ),
                "",
            )
        romanized = [
            e["title"]
            for e in alternatives
            if e.get("title") and e.get("iso_3166_1") == "JP"
        ]
        image = raw.get("poster_path")
        poster = (
            f"https://image.tmdb.org/t/p/w342{image}"
            if image and image.startswith("/")
            else None
        )
        ids = {
            k.replace("_id", ""): str(v)
            for k, v in (raw.get("external_ids") or {}).items()
            if k in ("tvdb_id", "imdb_id") and v
        }
        orders = ["aired"]
    else:
        source_id = raw.get("tvdb_id") or raw.get("id")
        if isinstance(source_id, str):
            source_id = source_id.removeprefix("series-" if kind == "tv" else "movie-")
        original = raw.get("name") or ""
        translated = raw.get("translations") or {}
        # Search and expanded detail endpoints use different translation shapes.
        names = dict(translated) if isinstance(translated, dict) else {}
        for tr in names.get("nameTranslations") or (
            translated if isinstance(translated, list) else []
        ):
            if isinstance(tr, dict) and tr.get("name") and tr.get("language"):
                names.setdefault(tr["language"], tr["name"])
        english_title = names.get("eng") or ""
        title = names.get("zho") or names.get("zhs") or original
        overviews = raw.get("overviews")
        if isinstance(overviews, dict):
            overview = (
                overviews.get("zho")
                or overviews.get("zhs")
                or overview
                or overviews.get("eng")
                or ""
            )
        published = (
            raw.get("firstAired")
            or raw.get("first_air_time")
            or raw.get("releaseDate")
            or ""
        )
        if not published and raw.get("releases"):
            published = min(
                (
                    r["date"]
                    for r in (raw.get("releases") or [])
                    if isinstance(r, dict) and r.get("date")
                ),
                default="",
            )
        if not published:
            published = raw.get("year") or ""
        aliases = [
            a.get("name", "") if isinstance(a, dict) else a
            for a in (raw.get("aliases") or [])
        ]
        posters = raw.get("posters")
        images = (
            raw.get("image_url"),
            raw.get("image"),
            raw.get("thumbnail"),
            *(posters if isinstance(posters, list) else []),
        )
        artwork = list(
            dict.fromkeys(link for value in images if (link := _tvdb_artwork(value)))
        )
        poster = artwork[0] if artwork else None
        fallback = artwork[1] if len(artwork) > 1 else None
        ids = {}
        for external in raw.get("remoteIds") or []:
            if not isinstance(external, dict) or not external.get("id"):
                continue
            source = (external.get("sourceName") or "").lower()
            if (
                "imdb" in source
                or "themoviedb" in source.replace(" ", "")
                or "tmdb" in source
            ):
                ids["imdb" if "imdb" in source else "tmdb"] = str(external["id"])
        types = {
            str((s.get("type") or {}).get("type", "")).lower()
            for s in (raw.get("seasons") or [])
            if isinstance(s, dict) and isinstance(s.get("type"), dict)
        }
        orders = ["aired"] + (["dvd"] if "dvd" in types else [])
    published = str(published)
    # 电影片长（分钟），核对没认出来的文件是不是这部电影时用。
    runtime = raw.get("runtime") if kind == "movie" else None
    length = {"runtime": runtime} if isinstance(runtime, int) and runtime > 0 else {}
    return dict(
        provider=provider,
        kind=kind,
        source_id=numeric_id(source_id),
        title=title,
        original_title=original,
        english_title=english_title,
        romanized_titles=romanized,
        year=int(published[:4]) if published[:4].isdigit() else None,
        date=published,
        aliases=list(dict.fromkeys(a for a in aliases if isinstance(a, str) and a)),
        poster=poster,
        poster_fallback=fallback,
        overview=overview if isinstance(overview, str) else "",
        orders=orders,
        external_ids=ids,
        **length,
    )


def get_work(config, provider, kind, source_id):
    validate(provider, kind)
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        for row in fixtures.works(provider):
            if row["kind"] == kind and row["source_id"] == source_id:
                return row
        raise CatalogError("演示目录中没有此作品", 404)

    def fetch():
        if provider == "tmdb":
            raw = tmdb(
                config,
                f"/{kind}/{source_id}",
                append_to_response="external_ids,alternative_titles,translations",
            )
            if kind == "tv":
                # 这次的回复里已经有季的列表，读集表时直接用，不必再问一遍 TMDB。
                memo_put(config, _season_list_key(source_id), _season_numbers(raw))
        else:
            part = "series" if kind == "tv" else "movies"
            raw = tvdb(config, f"/{part}/{source_id}/extended", meta="translations")[
                "data"
            ]
        return metadata_row(provider, kind, raw)

    return memo(config, ["work:titles-art-v3", provider, kind, source_id], fetch)


def search_page(config, provider, query, kind=None, year=None, page=1):
    validate(provider, kind)
    query = query.strip()
    if not query:
        return {"items": [], "has_more": False, "page": page}
    if namespace(config) == "demo":
        items = fixtures.find_works(provider, query, kind, year) if page == 1 else []
        return {"items": items, "has_more": False, "page": page}
    kinds = [kind] if kind else ["tv", "movie"]
    if re.fullmatch(r"[1-9][0-9]{0,14}", query):
        if page != 1:
            return {"items": [], "has_more": False, "page": page}
        found = []
        for k in kinds:
            try:
                found.append(get_work(config, provider, k, query))
            except CatalogError as exc:
                if exc.status != 404:
                    raise
        return {"items": found, "has_more": False, "page": page}

    def fetch():
        items = []
        more = False
        for k in kinds:
            if provider == "tmdb":
                key = "first_air_date_year" if k == "tv" else "primary_release_year"
                response = tmdb(
                    config, f"/search/{k}", query=query, page=page, **{key: year}
                )
                rows = response.get("results") or []
                more = more or page < min(response.get("total_pages", 0), 500)
            else:
                response = tvdb(
                    config,
                    "/search",
                    query=query,
                    type="series" if k == "tv" else "movie",
                    year=year,
                    offset=(page - 1) * 20,
                    limit=20,
                )
                rows = response.get("data") or []
                links = response.get("links") or {}
                more = more or (
                    bool(links.get("next")) if "next" in links else len(rows) == 20
                )
            items.extend(metadata_row(provider, k, r) for r in rows)
        return {"items": items, "has_more": more, "page": page}

    return memo(
        config,
        ["search:page-art-v2", provider, query, kind, year, page],
        fetch,
        ttl=1800,
    )


def search_works(config, provider, query, kind=None, year=None, page=1):
    return search_page(config, provider, query, kind, year, page)["items"]


def episode_row(season, number, epid, title, aired, runtime=None, finale=False):
    row = dict(
        key=f"S{season:02}E{number:02}",
        season=season,
        episode=number,
        provider_episode_id=str(epid),
        title=title or f"第 {number} 集",
        date=aired or "",
    )
    try:
        minutes = int(runtime) if runtime not in (None, "", False) else 0
    except (TypeError, ValueError):
        minutes = 0
    if minutes > 0:
        row["runtime"] = minutes
    if finale:
        row["finale"] = True
    return row


def _season_list_key(source_id):
    return ["tv-seasons-v1", "tmdb", str(source_id)]


def _season_numbers(raw):
    return [int(season["season_number"]) for season in raw.get("seasons") or []]


# 作品资料刚取回时顺带记下的季列表，这么久之内读集表都直接用它。
_SEASON_LIST_FRESH = 600
# TMDB 一次请求最多能附带 20 份附加内容。
_APPEND_LIMIT = 20


def _tmdb_season_rows(config, source_id, seasons):
    """Every listed season's episodes, up to 20 seasons per TMDB request."""

    def season_rows(number, season):
        return [
            episode_row(
                number,
                int(e["episode_number"]),
                e["id"],
                e.get("name"),
                e.get("air_date"),
                e.get("runtime"),
                # 季终，不含分割放送的前半（mid_season）。见 uncounted.placeholders。
                e.get("episode_type") == "finale",
            )
            for e in season.get("episodes") or []
        ]

    def load(chunk):
        try:
            raw = tmdb(
                config,
                f"/tv/{source_id}",
                append_to_response=",".join(f"season/{n}" for n in chunk),
            )
        except CatalogError as exc:
            if exc.status != 404:
                raise
            raw = {}
        rows = []
        for number in chunk:
            season = raw.get(f"season/{number}")
            if not isinstance(season, dict):
                # 附带的那一季没跟着回来，就单独再问这一季，不能少算集数。
                season = tmdb(config, f"/tv/{source_id}/season/{number}")
            rows.extend(season_rows(number, season))
        return rows

    chunks = [
        seasons[start : start + _APPEND_LIMIT]
        for start in range(0, len(seasons), _APPEND_LIMIT)
    ]
    result = []
    if len(chunks) == 1:
        return load(chunks[0])
    with ThreadPoolExecutor(max_workers=3) as pool:
        for rows in pool.map(load, chunks):
            result.extend(rows)
    return result


def get_episodes(config, provider, kind, source_id, order="aired"):
    validate(provider, kind, order)
    if group := group_of(order):
        return _group_episodes(config, source_id, group)
    work = get_work(config, provider, kind, source_id)
    if namespace(config) == "demo":
        return fixtures.targets(work, order)
    if kind == "movie":
        return [
            dict(
                key="movie",
                title=work["title"],
                season=None,
                episode=None,
                provider_episode_id=str(source_id),
                date=work["date"],
                **({"runtime": work["runtime"]} if work.get("runtime") else {}),
            )
        ]

    def fetch():
        result = []
        if provider == "tmdb":
            seasons = memo_peek(config, _season_list_key(source_id), _SEASON_LIST_FRESH)
            if seasons is None:
                seasons = _season_numbers(tmdb(config, f"/tv/{source_id}"))
            if seasons:
                result.extend(_tmdb_season_rows(config, source_id, seasons))
        else:
            season_type = {"aired": "official", "dvd": "dvd"}[order]
            if order not in work["orders"]:
                raise CatalogError("该剧未提供所选 TVDB 集序", 409)
            page = 0
            previous = set()
            while page < 200:
                response = tvdb(
                    config, f"/series/{source_id}/episodes/{season_type}", page=page
                )
                rows = (response.get("data") or {}).get("episodes") or []
                if not rows:
                    break
                page_key = tuple(e["id"] for e in rows)
                if page_key in previous:
                    raise CatalogError("TVDB 重复返回相同页，集表未完成", 502)
                previous.add(page_key)
                for e in rows:
                    result.append(
                        episode_row(
                            int(e["seasonNumber"]),
                            int(e["number"]),
                            e["id"],
                            e.get("name"),
                            e.get("aired"),
                            e.get("runtime"),
                        )
                    )
                if not (response.get("links") or {}).get("next"):
                    break
                page += 1
        if len({r["key"] for r in result}) != len(result):
            raise CatalogError("所选集序包含重复季集号，请复核来源", 409)
        return sorted(result, key=lambda r: (r["season"], r["episode"]))

    return memo(config, ["episodes", provider, kind, str(source_id), order], fetch)


_GROUP_TYPES = {
    1: "首播日期",
    2: "绝对集序",
    3: "DVD",
    4: "数字发行",
    5: "故事篇章",
    6: "制作季",
    7: "电视播出",
}


def _number(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _group_summary(raw):
    kind = _number(raw.get("type"))
    return dict(
        id=str(raw["id"]),
        name=str(raw.get("name") or ""),
        type=kind,
        type_label=_GROUP_TYPES.get(kind, ""),
        description=str(raw.get("description") or ""),
        group_count=_number(raw.get("group_count")),
        episode_count=_number(raw.get("episode_count")),
    )


def episode_groups(config, provider, kind, source_id):
    """The TMDB episode groups of a series; other sources and films have none."""
    validate(provider, kind)
    if provider != "tmdb" or kind != "tv":
        return []
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        rows = fixtures.episode_groups(source_id)
    else:
        rows = memo(
            config,
            ["episode-groups-v1", "tmdb", str(source_id)],
            lambda: tmdb(config, f"/tv/{source_id}/episode_groups").get("results") or [],
        )
    return [
        _group_summary(g)
        for g in rows
        if isinstance(g, dict) and isinstance(g.get("id"), str) and group_of(GROUP_ORDER + g["id"])
    ]


def _group_layout(raw):
    """What the episode list needs from a TMDB episode group: each of its seasons with
    the TMDB episodes in it, as ``[episode id, order]``."""
    seasons = [
        dict(
            name=str(piece.get("name") or ""),
            order=_number(piece.get("order")),
            episodes=[
                [str(e["id"]), _number(e.get("order"))]
                for e in piece.get("episodes") or []
                if isinstance(e, dict) and e.get("id")
            ],
        )
        for piece in raw.get("groups") or []
        if isinstance(piece, dict)
    ]
    shows = {
        str(e["show_id"])
        for piece in raw.get("groups") or []
        if isinstance(piece, dict)
        for e in piece.get("episodes") or []
        if isinstance(e, dict) and e.get("show_id")
    }
    return dict(summary=_group_summary(raw), seasons=seasons, shows=sorted(shows))


def episode_group(config, source_id, group):
    """One episode group of a series. Raises 404 when the group belongs to another series."""
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        raw = fixtures.episode_group(source_id, group)
        layout = _group_layout(raw) if raw else None
    else:
        layout = memo(
            config,
            ["episode-group-v1", group],
            lambda: _group_layout(tmdb(config, f"/tv/episode_group/{group}")),
        )
    if not layout or (layout["shows"] and layout["shows"] != [str(source_id)]):
        raise CatalogError("这部剧没有所选的 TMDB 剧集组", 404)
    return layout


def season_names(config, source_id, order):
    """Season titles of an episode-group order (the group's own names), by season number."""
    group = group_of(order)
    if not group:
        return {}
    return {
        str(season["order"]): season["name"]
        for season in episode_group(config, source_id, group)["seasons"]
        if season["name"]
    }


def _group_episodes(config, source_id, group):
    """The series numbered the way Plex numbers an episode group: each of the group's
    seasons is season ``order``, its episodes ``order + 1`` (the same as Plex's TMDB
    example provider). Titles and air dates come from the aired list."""
    aired = {
        e["provider_episode_id"]: e
        for e in get_episodes(config, "tmdb", "tv", source_id, "aired")
    }
    result = []
    for season in episode_group(config, source_id, group)["seasons"]:
        for episode_id, order in season["episodes"]:
            source = aired.get(episode_id)
            if source is None:
                # 剧集组比集表新：等集表更新后再出现，不凭空编一集。
                continue
            row = episode_row(
                season["order"],
                order + 1,
                episode_id,
                source["title"],
                source["date"],
                source.get("runtime"),
            )
            # 同一集在播出集序里的集号：按播出顺序数的集号（发行包、字幕包）靠它对回来。
            result.append({**row, "aired_key": source["key"]})
    if len({r["key"] for r in result}) != len(result):
        raise CatalogError("所选剧集组包含重复季集号，请在 TMDB 复核", 409)
    if not result:
        raise CatalogError("所选剧集组里还没有这部剧的集", 404)
    return sorted(result, key=lambda r: (r["season"], r["episode"]))
