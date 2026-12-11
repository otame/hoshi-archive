"""Title logos and backdrops: scraped from TMDB/TVDB, overridable per work.

A *title logo* is the transparent wordmark streaming apps show instead of plain text
(TMDB calls it a logo, TheTVDB and Plex a clear logo). Candidates are cached; which one
is shown is decided on every read, so a changed language preference or a manual pick
takes effect at once.
"""

import base64
import binascii
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from . import fixtures, metadata
from .common import CatalogError, db_at, namespace, numeric_id

LANGUAGES = ("zh", "ja", "en")
_TMDB_IMAGE = "https://image.tmdb.org/t/p/"
_TMDB_PATH = re.compile(r"/[A-Za-z0-9_-]{1,64}\.(?:png|jpe?g|svg|webp)")
# TheTVDB artwork type ids: series/movie backgrounds and clear logos.
_TVDB_TYPES = {"tv": {"logo": 23, "backdrop": 3}, "movie": {"logo": 25, "backdrop": 15}}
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
    )


def _tvdb_candidates(kind, raw):
    wanted = _TVDB_TYPES[kind]
    found = dict(logos=[], backdrops=[])
    for item in raw.get("artworks") or []:
        if not isinstance(item, dict):
            continue
        url = metadata._tvdb_artwork(item.get("image"))
        if not url:
            continue
        slot = (
            "logos"
            if item.get("type") == wanted["logo"]
            else "backdrops"
            if item.get("type") == wanted["backdrop"]
            else None
        )
        if not slot:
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


def _scrape(config, provider, kind, source_id, patient):
    if not patient and time.monotonic() < _paused_until.get(provider, 0):
        raise CatalogError("元数据源暂不可用", 503)
    try:
        found = _fetch(config, provider, kind, source_id)
    except CatalogError as exc:
        if exc.status in (401, 403, 409, 429, 502, 503):
            _paused_until[provider] = time.monotonic() + _PAUSE_SECONDS
        raise
    _paused_until.pop(provider, None)
    return found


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
        config, ["work:artwork-v1", provider, kind, source_id], fetch, ttl=24 * 3600
    )


def preference(config):
    value = config.get("title_logo", "zh")
    return value if value in (*LANGUAGES, "off") else "zh"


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
    return dict(row) if row else dict(logo_mode="auto", logo_url="", backdrop_url="")


def resolve(root, config, provider, kind, source_id, *, detail=False, patient=True):
    """The artwork to show for one work: the override if there is one, else the best match."""
    metadata.validate(provider, kind)
    notice = ""
    try:
        found = candidates(config, provider, kind, source_id, patient=patient)
    except CatalogError as exc:
        found, notice = dict(logos=[], backdrops=[]), str(exc)
    preferred = preference(config)
    logos = _ranked_logos(found.get("logos") or [], "zh" if preferred == "off" else preferred)
    backdrops = _ranked_backdrops(found.get("backdrops") or [])
    chosen = _override(root, _work_key(config, provider, kind, source_id))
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


def choose(root, config, provider, kind, source_id, *, logo_mode=None, logo_url=None, backdrop_url=None):
    """Save a manual pick. Arguments left as None keep what was chosen before."""
    metadata.validate(provider, kind)
    key = _work_key(config, provider, kind, source_id)
    current = _override(root, key)
    if logo_mode is not None:
        if logo_mode not in ("auto", "image", "text"):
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
        if current == dict(logo_mode="auto", logo_url="", backdrop_url=""):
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
    return resolve(root, config, provider, kind, source_id, detail=True)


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


def resolve_many(root, config, refs, *, workers=6):
    """Artwork for several works at once; a work whose lookup fails is simply left out."""
    unique = list(dict.fromkeys((p, k, str(i)) for p, k, i in refs))

    def one(ref):
        try:
            return ref, resolve(root, config, *ref, patient=False)
        except (CatalogError, KeyError, TypeError, ValueError):
            return ref, None

    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=min(workers, len(unique)), thread_name_prefix="artwork") as pool:
        return {ref: art for ref, art in pool.map(one, unique) if art}
