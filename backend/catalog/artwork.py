"""Title logos and backdrops: scraped from TMDB/TVDB, overridable per work.

A *title logo* is the transparent wordmark streaming apps show instead of plain text
(TMDB calls it a logo, TheTVDB and Plex a clear logo). Candidates are cached; which one
is shown is decided on every read, so a changed language preference or a manual pick
takes effect at once.

A season of a series can look different from the series: it has its own poster where the
source lists one, and its own logo and backdrop when someone picked them for that season.
The sources file logos and backdrops under the series only, so those are never told
apart by season automatically; a season without a pick of its own follows the series.

Posters come in languages too. The poster language setting picks which one a work (or a
season) shows; where the source has none in that language the default poster stays.
"""

import base64
import binascii
import hashlib
import logging
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlsplit

from . import fixtures, metadata
from .common import CatalogError, db_at, namespace, numeric_id

log = logging.getLogger(__name__)

LANGUAGES = ("zh", "ja", "en")
_TMDB_IMAGE = "https://image.tmdb.org/t/p/"
_TMDB_PATH = re.compile(r"/[A-Za-z0-9_-]{1,64}\.(?:png|jpe?g|svg|webp)")
# TheTVDB artwork type ids: series/movie posters, backgrounds and clear logos.
_TVDB_TYPES = {
    "tv": {"logo": 23, "backdrop": 3, "poster": 2},
    "movie": {"logo": 25, "backdrop": 15, "poster": 14},
}
_TVDB_SLOTS = {"logo": "logos", "backdrop": "backdrops", "poster": "posters"}
_TVDB_LANGUAGES = {
    "zho": "zh",
    "zhs": "zh",
    "zht": "zh",
    "zhtw": "zh",
    "yue": "zh",
    "jpn": "ja",
    "eng": "en",
}
_UPLOAD_TYPES = (
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
)
_UPLOAD_NAME = re.compile(r"[a-f0-9]{32}\.(?:png|jpg|webp)")
_WORK_DEFAULT = dict(logo_mode="auto", logo_url="", backdrop_url="")
# A season follows the series until it gets a pick of its own.
_SEASON_DEFAULT = dict(logo_mode="inherit", logo_url="", backdrop_url="")
UPLOAD_LIMIT = 4 * 1024 * 1024
_CUSTOM_PREFIX = "/api/artwork/custom/"


def _language(value):
    value = (value or "").strip().lower() if isinstance(value, str) else ""
    return value[:2] if re.fullmatch(r"[a-z]{2}", value) else ""


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _tmdb_candidates(raw):
    def rows(name, size, large):
        out = []
        for item in raw.get(name) or []:
            path = item.get("file_path") if isinstance(item, dict) else None
            if not isinstance(path, str) or not _TMDB_PATH.fullmatch(path):
                continue
            # Vector logos are served rasterised under the sized paths.
            sized = path[:-4] + ".png" if path.endswith(".svg") else path
            out.append(
                dict(
                    url=_TMDB_IMAGE + size + sized,
                    full=_TMDB_IMAGE + large + sized,
                    language=_language(item.get("iso_639_1")),
                    region=str(item.get("iso_3166_1") or "").upper()[:2],
                    width=int(_number(item.get("width"))),
                    height=int(_number(item.get("height"))),
                    score=round(float(_number(item.get("vote_average"))), 3),
                    source="tmdb",
                )
            )
        return out

    return dict(
        logos=rows("logos", "w500", "original"),
        backdrops=rows("backdrops", "w1280", "original"),
        # The same size the scraped poster has always been shown at.
        posters=rows("posters", "w342", "w780"),
    )


def _tvdb_candidates(kind, raw):
    slots = {type_id: _TVDB_SLOTS[name] for name, type_id in _TVDB_TYPES[kind].items()}
    found = dict(logos=[], backdrops=[], posters=[])
    for item in raw.get("artworks") or []:
        if not isinstance(item, dict):
            continue
        url = metadata._tvdb_artwork(item.get("image"))
        slot = slots.get(item.get("type"))
        if not url or not slot:
            continue
        found[slot].append(
            dict(
                url=url,
                full=url,
                language=_TVDB_LANGUAGES.get(str(item.get("language") or "").lower(), ""),
                region="",
                width=int(_number(item.get("width"))),
                height=int(_number(item.get("height"))),
                score=round(float(_number(item.get("score"))), 3),
                source="tvdb",
            )
        )
    return found


def _fetch(config, provider, kind, source_id):
    if provider == "tmdb":
        raw = metadata.tmdb(
            config,
            f"/{kind}/{source_id}/images",
            include_image_language="zh,ja,en,null",
        )
        return _tmdb_candidates(raw if isinstance(raw, dict) else {})
    part = "series" if kind == "tv" else "movies"
    raw = metadata.tvdb(config, f"/{part}/{source_id}/extended").get("data")
    return _tvdb_candidates(kind, raw if isinstance(raw, dict) else {})


# After a source refuses or cannot be reached, batch lookups stop asking it for a while:
# a home page must not wait on twenty timeouts.
_PAUSE_SECONDS = 300
_paused_until = {}
_paused_lock = threading.Lock()


def _ask(provider, patient, call):
    if not patient:
        with _paused_lock:
            until = _paused_until.get(provider, 0)
        if time.monotonic() < until:
            raise CatalogError("元数据源暂不可用", 503)
    try:
        found = call()
    except CatalogError as exc:
        if exc.status in (401, 403, 409, 429, 502, 503):
            with _paused_lock:
                _paused_until[provider] = time.monotonic() + _PAUSE_SECONDS
        raise
    with _paused_lock:
        _paused_until.pop(provider, None)
    return found


def _scrape(config, provider, kind, source_id, patient):
    return _ask(provider, patient, lambda: _fetch(config, provider, kind, source_id))


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _fetch_season_posters(config, provider, source_id):
    found = {}
    if provider == "tmdb":
        raw = metadata.tmdb(config, f"/tv/{source_id}")
        for item in (raw.get("seasons") if isinstance(raw, dict) else None) or []:
            if not isinstance(item, dict):
                continue
            number, path = item.get("season_number"), item.get("poster_path")
            if _whole(number) and isinstance(path, str) and _TMDB_PATH.fullmatch(path):
                found[str(number)] = _TMDB_IMAGE + "w342" + path
        return found
    raw = metadata.tvdb(config, f"/series/{source_id}/extended").get("data")
    for item in (raw.get("seasons") if isinstance(raw, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        # TheTVDB lists every ordering's seasons together; collections follow the aired one.
        order = item.get("type")
        if not isinstance(order, dict) or order.get("type") != "official":
            continue
        number, url = item.get("number"), metadata._tvdb_artwork(item.get("image"))
        if _whole(number) and url:
            found.setdefault(str(number), url)
    return found


def season_posters(config, provider, kind, source_id, *, patient=True):
    """Each season's own poster, ``{"2": url}``; seasons the source has none for are absent."""
    metadata.validate(provider, kind)
    if kind != "tv":
        return {}
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        return fixtures.season_posters(provider, source_id)
    return metadata.memo(
        config,
        ["work:season-posters-v1", provider, source_id],
        lambda: _ask(provider, patient, lambda: _fetch_season_posters(config, provider, source_id)),
        ttl=24 * 3600,
    )


_CANDIDATES_TTL = 24 * 3600


def _candidates_key(provider, kind, source_id):
    return ["work:artwork-v2", provider, kind, numeric_id(source_id)]


def candidates(config, provider, kind, source_id, *, patient=True):
    """Every logo and backdrop the metadata source offers for one work."""
    metadata.validate(provider, kind)
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        return fixtures.artwork(provider, kind, source_id)

    def fetch():
        found = _scrape(config, provider, kind, source_id, patient)
        if found["logos"] or provider == "tmdb" or not config.get("tmdb_token"):
            return found
        # TheTVDB has few clear logos for anime; TMDB usually does.
        try:
            other = metadata.get_work(config, provider, kind, source_id)["external_ids"].get("tmdb")
            if other:
                extra = _scrape(config, "tmdb", kind, numeric_id(other), patient)
                found["logos"] = extra["logos"]
                found["backdrops"] = found["backdrops"] or extra["backdrops"]
        except (CatalogError, KeyError, TypeError):
            pass
        return found

    return metadata.memo(
        config, _candidates_key(provider, kind, source_id), fetch, ttl=_CANDIDATES_TTL
    )


def _fetch_season_images(config, source_id, season):
    try:
        raw = metadata.tmdb(
            config,
            f"/tv/{source_id}/season/{season}/images",
            include_image_language="zh,ja,en,null",
        )
    except CatalogError as exc:
        if exc.status != 404:
            raise
        raw = None  # A season TMDB does not list (yet) has no posters of its own.
    return _tmdb_candidates(raw if isinstance(raw, dict) else {})["posters"]


def season_poster_candidates(config, provider, kind, source_id, season, *, patient=True):
    """The posters one season of a series has, in every language the source lists.

    Only TMDB files posters by season and language; for TheTVDB this is always empty.
    """
    metadata.validate(provider, kind)
    if provider != "tmdb" or kind != "tv" or not _whole(season):
        return []
    source_id = numeric_id(source_id)
    if namespace(config) == "demo":
        return []
    return metadata.memo(
        config,
        ["work:season-images-v1", source_id, season],
        lambda: _ask(provider, patient, lambda: _fetch_season_images(config, source_id, season)),
        ttl=24 * 3600,
    )


def preference(config):
    value = config.get("title_logo", "zh")
    return value if value in (*LANGUAGES, "off") else "zh"


def poster_preference(config):
    value = config.get("poster_language", "zh")
    return value if value in LANGUAGES else "zh"


def pick_poster(posters, language):
    """The best poster in ``language``, or None when the source has none in it."""

    def key(item):
        # Simplified Chinese art first when both scripts exist.
        mainland = 0 if item.get("region") in ("CN", "SG", "") else 1
        return (mainland, -item.get("score", 0), -item.get("width", 0))

    found = sorted((item for item in posters or [] if item.get("language") == language), key=key)
    return found[0]["url"] if found else None


def _ranked_logos(logos, preferred):
    order = [preferred, *(lang for lang in LANGUAGES if lang != preferred), ""]

    def key(item):
        language = item.get("language", "")
        rank = order.index(language) if language in order else len(order)
        # Simplified Chinese art first when both scripts exist.
        mainland = 0 if item.get("region") in ("CN", "SG", "") else 1
        return (rank, mainland, -item.get("score", 0), -item.get("width", 0))

    return sorted(logos, key=key)


def _ranked_backdrops(backdrops):
    # Textless art leaves room for the title logo.
    return sorted(
        backdrops,
        key=lambda item: (
            1 if item.get("language") else 0,
            -item.get("score", 0),
            -item.get("width", 0),
        ),
    )


def _work_key(config, provider, kind, source_id):
    return (namespace(config), provider, kind, str(numeric_id(source_id)))


def _override(root, key):
    with db_at(root) as con:
        row = con.execute(
            """SELECT logo_mode, logo_url, backdrop_url FROM artwork_overrides
               WHERE namespace=? AND provider=? AND kind=? AND work_id=?""",
            key,
        ).fetchone()
    return dict(row) if row else dict(_WORK_DEFAULT)


def _season_override(root, key, season):
    with db_at(root) as con:
        row = con.execute(
            """SELECT logo_mode, logo_url, backdrop_url FROM artwork_season_overrides
               WHERE namespace=? AND provider=? AND kind=? AND work_id=? AND season=?""",
            (*key, season),
        ).fetchone()
    return dict(row) if row else dict(_SEASON_DEFAULT)


def resolve(
    root,
    config,
    provider,
    kind,
    source_id,
    *,
    detail=False,
    patient=True,
    season=None,
    cached_only=False,
):
    """The artwork to show for one work: the override if there is one, else the best match.

    With ``season``, the artwork for that season of a series: its own poster, and its own
    logo and backdrop where they were picked for it; the rest follows the series.
    """
    metadata.validate(provider, kind)
    if kind != "tv":
        season = None  # A film has no seasons to tell apart.
    notice = ""
    if cached_only and namespace(config) != "demo":
        # Whatever is kept, however old: ``resolve_many`` refreshes it behind the scenes.
        found = metadata.memo_peek(
            config, _candidates_key(provider, kind, source_id), float("inf")
        )
        if found is None:
            key = _work_key(config, provider, kind, source_id)
            chosen = _override(root, key)
            own = _season_override(root, key, season) if season is not None else _SEASON_DEFAULT
            if own["logo_mode"] != "inherit":
                chosen.update(logo_mode=own["logo_mode"], logo_url=own["logo_url"])
            if own["backdrop_url"]:
                chosen["backdrop_url"] = own["backdrop_url"]
            if not (chosen["logo_mode"] == "image" and chosen["logo_url"]) and not chosen["backdrop_url"]:
                return None
            found = dict(logos=[], backdrops=[])
    else:
        try:
            found = candidates(config, provider, kind, source_id, patient=patient)
        except CatalogError as exc:
            found, notice = dict(logos=[], backdrops=[]), str(exc)
    preferred = preference(config)
    logos = _ranked_logos(found.get("logos") or [], "zh" if preferred == "off" else preferred)
    backdrops = _ranked_backdrops(found.get("backdrops") or [])
    key = _work_key(config, provider, kind, source_id)
    chosen = _override(root, key)
    own = _season_override(root, key, season) if season is not None else _SEASON_DEFAULT
    own_logo, own_backdrop = own["logo_mode"] != "inherit", bool(own["backdrop_url"])
    if own_logo:
        chosen.update(logo_mode=own["logo_mode"], logo_url=own["logo_url"])
    if own_backdrop:
        chosen["backdrop_url"] = own["backdrop_url"]
    mode = chosen["logo_mode"]
    if mode == "image" and chosen["logo_url"]:
        logo = chosen["logo_url"]
    elif mode == "text" or (mode == "auto" and preferred == "off"):
        logo = None
    else:
        mode, logo = "auto", logos[0]["url"] if logos else None
    backdrop = next(
        (item for item in backdrops if item["url"] == chosen["backdrop_url"]),
        None,
    )
    if chosen["backdrop_url"] and not backdrop:
        backdrop = dict(url=chosen["backdrop_url"], full=chosen["backdrop_url"])
    backdrop = backdrop or (backdrops[0] if backdrops else None)
    result = dict(
        logo=logo,
        logo_mode=mode,
        backdrop=backdrop["url"] if backdrop else None,
        backdrop_full=backdrop["full"] if backdrop else None,
        backdrop_custom=bool(chosen["backdrop_url"]),
    )
    language = poster_preference(config)
    poster = pick_poster(found.get("posters"), language)
    if season is not None:
        try:
            posters = season_posters(config, provider, kind, source_id, patient=patient)
        except CatalogError:
            posters = {}  # The series poster does until the source answers again.
        try:
            own_posters = season_poster_candidates(
                config, provider, kind, source_id, season, patient=patient
            )
        except CatalogError:
            own_posters = []
        # The season's own art comes first, in the preferred language where there is one;
        # the series poster only stands in for a season that has none of its own.
        poster = (
            pick_poster(own_posters, language) or posters.get(str(season)) or poster
        )
        result.update(season=season, own_logo=own_logo, own_backdrop=own_backdrop)
    result["poster"] = poster
    if detail:
        result.update(
            logos=logos[:18],
            backdrops=backdrops[:12],
            notice=notice,
            preference=preferred,
        )
    return result


def _allowed_url(value):
    if not isinstance(value, str) or len(value) > 2000:
        return False
    if value.startswith(_CUSTOM_PREFIX):
        return bool(_UPLOAD_NAME.fullmatch(value[len(_CUSTOM_PREFIX) :]))
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return bool(
        url.scheme == "https"
        and url.hostname
        and not url.username
        and not url.password
        and not any(ch.isspace() or ord(ch) < 32 for ch in value)
    )


def choose(
    root,
    config,
    provider,
    kind,
    source_id,
    *,
    logo_mode=None,
    logo_url=None,
    backdrop_url=None,
    season=None,
):
    """Save a manual pick. Arguments left as None keep what was chosen before.

    With ``season`` the pick is that season's own and leaves the series alone; a logo mode
    of ``inherit`` or an empty backdrop hands that part back to the series.
    """
    metadata.validate(provider, kind)
    if kind != "tv":
        season = None
    key = _work_key(config, provider, kind, source_id)
    scoped = season is not None
    current = _season_override(root, key, season) if scoped else _override(root, key)
    if logo_mode is not None:
        if logo_mode not in ("auto", "image", "text", *(("inherit",) if scoped else ())):
            raise CatalogError("标题样式无效")
        if logo_mode == "image":
            if not _allowed_url(logo_url):
                raise CatalogError("标题 Logo 需要 https 图片地址或已上传的图片")
            current["logo_url"] = logo_url
        else:
            current["logo_url"] = ""
        current["logo_mode"] = logo_mode
    if backdrop_url is not None:
        if backdrop_url and not _allowed_url(backdrop_url):
            raise CatalogError("横幅背景需要 https 图片地址或已上传的图片")
        current["backdrop_url"] = backdrop_url
    with db_at(root) as con:
        if scoped:
            if current == _SEASON_DEFAULT:
                con.execute(
                    """DELETE FROM artwork_season_overrides
                       WHERE namespace=? AND provider=? AND kind=? AND work_id=? AND season=?""",
                    (*key, season),
                )
            else:
                con.execute(
                    "INSERT OR REPLACE INTO artwork_season_overrides VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        *key,
                        season,
                        current["logo_mode"],
                        current["logo_url"],
                        current["backdrop_url"],
                        time.time(),
                    ),
                )
        elif current == _WORK_DEFAULT:
            con.execute(
                """DELETE FROM artwork_overrides
                   WHERE namespace=? AND provider=? AND kind=? AND work_id=?""",
                key,
            )
        else:
            con.execute(
                "INSERT OR REPLACE INTO artwork_overrides VALUES(?,?,?,?,?,?,?,?)",
                (
                    *key,
                    current["logo_mode"],
                    current["logo_url"],
                    current["backdrop_url"],
                    time.time(),
                ),
            )
    return resolve(root, config, provider, kind, source_id, detail=True, season=season)


def _upload_dir(root):
    return Path(root) / "artwork"


def save_upload(root, content):
    """Keep an uploaded logo or backdrop; returns the address it is served at.

    ``content`` is the image as uploaded (multipart/form-data bytes). Pages opened before
    uploads moved to multipart still send base64 text, which is accepted but deprecated.
    """
    if isinstance(content, bytes):
        # 接口最多读上限多一个字节，超出即与旧的 base64 上传一样返回 413。
        if len(content) > UPLOAD_LIMIT:
            raise CatalogError("图片不能超过 4 MiB", 413)
        raw = content
    else:
        if not isinstance(content, str) or len(content) > UPLOAD_LIMIT * 4 // 3 + 8:
            raise CatalogError("图片不能超过 4 MiB", 413)
        try:
            raw = base64.b64decode(content, validate=True)
        except (ValueError, binascii.Error):
            raise CatalogError("图片内容编码无效", 422) from None
    kind = next(
        ((ext, mime) for magic, ext, mime in _UPLOAD_TYPES if raw.startswith(magic)),
        ("webp", "image/webp") if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None,
    )
    if not kind or len(raw) > UPLOAD_LIMIT:
        raise CatalogError("仅支持 4 MiB 以内的 PNG、WebP 或 JPEG 图片", 422)
    folder = _upload_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(raw).hexdigest()[:32] + "." + kind[0]
    target = folder / name
    if not target.exists():
        partial = folder / (name + ".part")
        partial.write_bytes(raw)
        partial.replace(target)
    return dict(url=_CUSTOM_PREFIX + name)


def upload_path(root, name):
    if not _UPLOAD_NAME.fullmatch(name):
        raise CatalogError("图片不存在", 404)
    path = _upload_dir(root) / name
    if not path.is_file():
        raise CatalogError("图片不存在", 404)
    media = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
    return path, media[name.rsplit(".", 1)[1]]


# How long a page waits for artwork it has never had before showing the poster instead.
_FIRST_WAIT_SECONDS = 4
_warm_lock = threading.Lock()
_warming: dict[tuple[str, str, str, str], Future] = {}


def _warm(root, config, refs):
    """Look these works up in the background; one future per work, shared while it runs."""
    mine, futures = [], {}
    with _warm_lock:
        for ref in refs:
            key = (str(root), *ref)
            if key not in _warming:
                _warming[key] = Future()
                mine.append(ref)
            futures[ref] = _warming[key]

    def one(ref):
        try:
            resolve(root, config, *ref, patient=False)
        except (CatalogError, KeyError, TypeError, ValueError):
            log.debug("首页主视觉更新失败：%s", ref, exc_info=True)
        finally:
            with _warm_lock:
                done = _warming.pop((str(root), *ref))
            done.set_result(None)

    def run():
        with ThreadPoolExecutor(max_workers=min(6, len(mine)), thread_name_prefix="artwork-warm") as pool:
            list(pool.map(one, mine))

    if mine:
        threading.Thread(target=run, daemon=True, name="artwork-warm-coord").start()
    return futures


def _resolve_kept(root, config, refs):
    """What the page can show at once: kept artwork, however old, and manual picks."""
    found = {}
    for ref in refs:
        try:
            art = resolve(root, config, *ref, patient=False, cached_only=True)
        except (CatalogError, KeyError, TypeError, ValueError):
            log.warning("读取已缓存的主视觉失败：%s", ref, exc_info=True)
            continue
        if art is not None:
            found[ref] = art
    return found


def resolve_many(root, config, refs, *, workers=6, nonblocking=False):
    """Artwork for several works at once; a work whose lookup fails is simply left out.

    When ``nonblocking=True`` in live mode, kept artwork and manual picks return
    immediately, with anything out of date refreshed in the background. Only works never
    looked up before are waited for, and not for long.
    """
    unique = list(dict.fromkeys((p, k, str(i)) for p, k, i in refs))
    if not unique:
        return {}
    if nonblocking and namespace(config) != "demo":
        found = _resolve_kept(root, config, unique)
        fresh = metadata.memo_peek_many(
            config, [_candidates_key(*ref) for ref in unique], _CANDIDATES_TTL
        )
        warming = _warm(
            root, dict(config), [ref for index, ref in enumerate(unique) if index not in fresh]
        )
        missing = [ref for ref in unique if ref not in found]
        if missing:
            wait([warming[ref] for ref in missing if ref in warming], timeout=_FIRST_WAIT_SECONDS)
            found.update(_resolve_kept(root, config, missing))
        return found

    def one(ref):
        try:
            return ref, resolve(root, config, *ref, patient=False)
        except (CatalogError, KeyError, TypeError, ValueError):
            return ref, None

    with ThreadPoolExecutor(max_workers=min(workers, len(unique)), thread_name_prefix="artwork") as pool:
        return {ref: art for ref, art in pool.map(one, unique) if art}
