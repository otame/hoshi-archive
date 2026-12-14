"""Posters in the language chosen under 设置 → 元数据 → 海报语言.

Collections keep the poster scraped when they were made, and the poster wall shows
Bangumi's covers, which are the Japanese key visuals. Where pages show them, they are
swapped for a TMDB / TheTVDB poster in the preferred language when the source has one;
where it has none, the poster that was there stays. On the poster wall Japanese means
Bangumi's own covers, so nothing is looked up for it there.

Finding a poster costs the metadata source a request, so a page only reads what is already
known and the rest is looked up in the background: the library polls and picks them up a
few seconds later, and the poster wall asks again while ``posters_pending`` is set.
"""

import logging
import threading
import time
from queue import Queue

from . import artwork, metadata
from .common import CatalogError, namespace
from .spotlight import subject_works

log = logging.getLogger(__name__)

_TTL = 7 * 24 * 3600
_RETRY_SECONDS = 600
_WORKERS = 4
# The test suite turns this off: nothing may reach a metadata source behind a test's back.
BACKGROUND = True

_lock = threading.Lock()
_queue = Queue()
_threads = []
_inflight = set()
_failed = {}


def _ref(provider, kind, source_id, season=None):
    return (provider, kind, str(source_id), season if kind == "tv" else None)


def _key(ref):
    return ["work:posters-v1", *ref]


def lookup(config, provider, kind, source_id, season=None, *, patient=True):
    """``{"zh": url, "ja": url, "en": url}`` for a work, or for one season of a series.

    A language the source has no poster in is None. A season uses its own posters; only the
    first season falls back to the series', which usually show it. Later seasons do not:
    the series poster would show the wrong season.
    """
    ref = _ref(provider, kind, source_id, season)

    def fetch():
        own = (
            artwork.season_poster_candidates(config, *ref, patient=patient)
            if ref[3] is not None
            else []
        )
        whole = []
        if ref[3] in (None, 1):
            whole = artwork.candidates(config, *ref[:3], patient=patient).get("posters") or []
        return {
            language: artwork.pick_poster(own, language) or artwork.pick_poster(whole, language)
            for language in artwork.LANGUAGES
        }

    return metadata.memo(config, _key(ref), fetch, ttl=_TTL)


def _configured(config, provider):
    return bool(str(config.get("tmdb_token" if provider == "tmdb" else "tvdb_key") or "").strip())


def _work():
    while True:
        config, job = _queue.get()
        try:
            lookup(config, *job[1], patient=False)
        except (CatalogError, KeyError, TypeError, ValueError):
            with _lock:
                _failed[job] = time.monotonic() + _RETRY_SECONDS
        except Exception:  # A background lookup must never take its thread down.
            log.exception("海报语言查询失败")
            with _lock:
                _failed[job] = time.monotonic() + _RETRY_SECONDS
        finally:
            with _lock:
                _inflight.discard(job)


def _warm(config, refs):
    """Look ``refs`` up in the background; True while any of them is still being looked up."""
    if not BACKGROUND or not refs:
        return False
    scope = (str(config.get("data_dir") or ""), namespace(config))
    now = time.monotonic()
    with _lock:
        for job in [job for job, until in _failed.items() if until <= now]:
            del _failed[job]
        for ref in refs:
            job = (scope, ref)
            if job in _inflight or _failed.get(job, 0) > now or not _configured(config, ref[0]):
                continue
            _inflight.add(job)
            _queue.put((config, job))
        while len(_threads) < _WORKERS and len(_threads) < len(_inflight):
            thread = threading.Thread(target=_work, daemon=True, name="posters")
            thread.start()
            _threads.append(thread)
        return any((scope, ref) in _inflight for ref in refs)


def _known(config, refs):
    """What is already known about ``refs``, and whether the rest is still being looked up."""
    refs = list(dict.fromkeys(refs))
    if namespace(config) == "demo":
        # The demo's artwork is bundled: nothing to wait for.
        found = {}
        for ref in refs:
            try:
                found[ref] = lookup(config, *ref)
            except (CatalogError, KeyError, TypeError, ValueError):
                pass
        return found, False
    cached = metadata.memo_peek_many(config, [_key(ref) for ref in refs], _TTL)
    found = {refs[index]: value for index, value in cached.items() if isinstance(value, dict)}
    return found, _warm(config, [ref for ref in refs if ref not in found])


def _swap(item, url):
    """Show ``url`` on ``item``; the poster it had becomes the one to fall back to."""
    if url and url != item.get("poster"):
        item["poster_fallback"] = item.get("poster") or item.get("poster_fallback")
        item["poster"] = url


def _work_ref(work):
    try:
        metadata.validate(work.get("provider"), work.get("kind"))
    except CatalogError:
        return None
    source_id = str(work.get("source_id") or "")
    return _ref(work["provider"], work["kind"], source_id) if source_id.isdigit() else None


def apply_collections(config, items):
    """Library entries (``GET /collections``): each work's poster in the preferred language."""
    language = artwork.poster_preference(config)
    refs = [_work_ref(item.get("work") or {}) for item in items]
    found, _ = _known(config, [ref for ref in refs if ref])
    for item, ref in zip(items, refs):
        url = (found.get(ref) or {}).get(language) if ref else None
        if url:
            item["work"] = dict(item["work"])
            _swap(item["work"], url)
    return items


def apply_cards(root, config, cards):
    """Poster wall cards and home shelf items.

    Bangumi subjects (``subject_id``) follow the work and season they are matched to;
    library items without one (``work`` only) follow their work. Returns True while some
    of them are still being looked up.
    """
    language = artwork.poster_preference(config)
    subjects = [card for card in cards if card.get("subject_id") is not None]
    # Bangumi's covers are the Japanese originals already.
    if language == "ja":
        subjects = []
    matched, seasons = subject_works(root, config, subjects) if subjects else ({}, {})
    refs = []
    for card in cards:
        sid = card.get("subject_id")
        if sid is not None:
            ref = matched.get(sid)
            ref = _ref(*ref, seasons.get(sid)) if ref else None
        else:
            ref = _work_ref(card.get("work") or {})
        refs.append(ref)
    found, pending = _known(config, [ref for ref in refs if ref])
    for card, ref in zip(cards, refs):
        url = (found.get(ref) or {}).get(language) if ref else None
        if url:
            _swap(card, url)
    return pending


def apply_spotlight(root, config, page):
    """The home page's hero and shelves, like the poster wall below them."""
    items = [*page.get("hero", []), *(i for s in page.get("shelves", []) for i in s["items"])]
    apply_cards(root, config, items)
    return page
