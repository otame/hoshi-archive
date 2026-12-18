"""The home page's opening: a few featured shows with key art, then shelves.

The home page is where things are found and acquired, so it leads with what is airing
and not collected yet. Every card says where it stands: not collected, on its way, or
ready in Plex (and, when Plex is connected, how far it has been watched). Everything is
assembled from what the app already knows; artwork is added where a work is matched.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import listing, readiness
from . import artwork, discovery, fixtures, metadata
from .common import CatalogError, db_at, namespace

_HERO = 6
_SHELF = 14
_SCOUT = 12


def _chunks(values, size=400):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def subject_works(root, config, cards):
    """Bangumi subject → the metadata work it belongs to, where that is known."""
    ns = namespace(config)
    ids = [card["subject_id"] for card in cards]
    found = {}
    with db_at(root) as con:
        for chunk in _chunks(ids):
            marks = ",".join("?" * len(chunk))
            if ns != "demo":
                for row in con.execute(
                    f"SELECT subject, payload FROM community WHERE subject IN ({marks})",
                    chunk,
                ):
                    try:
                        targets = json.loads(row["payload"]).get("targets") or []
                    except (ValueError, AttributeError):
                        continue
                    found[row["subject"]] = targets
            # A match the user confirmed by hand outranks the shared mapping.
            for row in con.execute(
                f"""SELECT subject, provider, kind, work_id FROM decisions
                    WHERE namespace=? AND action='confirm' AND subject IN ({marks})
                    ORDER BY provider DESC""",
                (ns, *chunk),
            ):
                found[row["subject"]] = (row["provider"], row["kind"], row["work_id"])
    if ns == "demo":
        for card in cards:
            found.setdefault(card["subject_id"], fixtures.fixture_map(card))
    works, seasons = {}, {}
    for subject, value in found.items():
        if isinstance(value, tuple):
            works[subject] = value
            continue
        for target in value if isinstance(value, list) else []:
            if (
                isinstance(target, dict)
                and target.get("type") in ("tv", "movie")
                and str(target.get("id") or "").isdigit()
            ):
                works[subject] = ("tmdb", target["type"], str(target["id"]))
                if isinstance(target.get("season"), int):
                    seasons[subject] = target["season"]
                break
    return works, seasons


def _overview(root, config, card, ref):
    if ref:
        try:
            text = metadata.get_work(config, *ref).get("overview") or ""
            if text.strip():
                return text.strip()
        except (CatalogError, KeyError, TypeError):
            pass
    try:
        return (discovery.subject(root, config, card["subject_id"], offline=True).get("summary") or "").strip()
    except (CatalogError, KeyError, TypeError):
        return ""


def _owner(card, ref, season, collections):
    """The collection that is acquiring this card's season, if there is one."""
    badge = card.get("archive_badge") or {}
    for collection in collections:
        if collection["id"] == badge.get("collection_id"):
            return collection
    if not ref:
        return None
    same = [
        c
        for c in collections
        if (c["work"]["provider"], c["work"]["kind"], str(c["work"]["source_id"])) == ref
    ]
    if season is not None:
        same = [c for c in same if any(t.get("season") == season for t in c["targets"])]
    # Without a season, only an unambiguous match counts.
    return same[0] if same and (season is not None or len(same) == 1) else None


def _card_status(card, owner):
    """Where an airing card stands: `new`, `progress` or `ready`."""
    if owner:
        return _collection_status(owner)
    if card.get("in_library"):
        # Already in the library without a collection here, e.g. added to Plex by hand.
        count = int(card.get("plex_count") or card.get("library_source_count") or 0)
        watched = int(card.get("plex_watched") or 0)
        return dict(
            state="ready",
            collection_id=None,
            total=count,
            ready=count,
            settled=count,
            plex="listed" if card.get("plex_downloaded") else "off",
            watch=dict(
                state="watching" if watched else "unwatched",
                watched=watched,
                available=count,
                next=None,
            )
            if card.get("plex_downloaded")
            else None,
            open_url=card.get("plex_open") or "",
        )
    return dict(state="new", collection_id=None)


def _collection_status(collection):
    state = collection["readiness"]
    return dict(
        readiness.brief(state),
        state="ready" if state["done"] else "progress",
        collection_id=collection["id"],
        airing=collection.get("lifecycle") == "tracking",
    )


def _watched_out(status):
    return (status.get("watch") or {}).get("state") == "watched"


def _subject_item(card, ref, art, status):
    art = art or {}
    return dict(
        status=status,
        key=f"subject:{card['subject_id']}",
        href=f"#/subjects/{card['subject_id']}",
        subject_id=card["subject_id"],
        work=dict(provider=ref[0], kind=ref[1], source_id=ref[2]) if ref else None,
        title=card.get("title") or card.get("original_title") or "",
        original_title=card.get("original_title") or "",
        date=card.get("date") or "",
        type=card.get("type") or "",
        score=card.get("score"),
        votes=card.get("votes") or 0,
        weekday=card.get("weekday"),
        in_library=bool(card.get("in_library")),
        poster=card.get("poster"),
        logo=art.get("logo"),
        backdrop=art.get("backdrop"),
        backdrop_full=art.get("backdrop_full"),
    )


def _collection_item(collection, art):
    work, art = collection["work"], art or {}
    return dict(
        key=f"collection:{collection['id']}",
        href=f"#/collections/{collection['id']}",
        subject_id=None,
        work=dict(
            provider=work.get("provider"),
            kind=work.get("kind"),
            source_id=str(work.get("source_id")),
        ),
        title=work.get("title") or "",
        original_title=work.get("original_title") or "",
        date=work.get("date") or (str(work["year"]) if work.get("year") else ""),
        type="剧场版" if work.get("kind") == "movie" else "TV",
        score=None,
        votes=0,
        weekday=None,
        in_library=True,
        status=_collection_status(collection),
        poster=work.get("poster"),
        poster_fallback=work.get("poster_fallback"),
        overview=(work.get("overview") or "").strip(),
        logo=art.get("logo"),
        backdrop=art.get("backdrop"),
        backdrop_full=art.get("backdrop_full"),
    )


def _collections(library):
    if library is None:
        return []
    found = readiness.collections(library)
    # 并进 BD 收藏片单的追更片单只是记录，和片库一样不单列：片架上同一季只出现 BD 那张。
    merged = listing.merged_in(library, found)
    out = []
    for collection in found:
        if collection["id"] in merged:
            continue
        work = collection.get("work") or {}
        if work.get("provider") in ("tmdb", "tvdb") and work.get("kind") in ("tv", "movie"):
            if str(work.get("source_id") or "").isdigit():
                out.append(collection)
    return out


def _watching(root, config, collections, *, library=None, activity=None):
    """What the linked Bangumi account is watching, with where each one stands here."""
    from .. import bangumi
    from .plex_matches import annotate

    cards = bangumi.collected_cards(root, config, limit=40)
    if not cards:
        return []
    _, cards = annotate(root, config, cards, activity)
    cards = discovery._attach_library_state(root, cards, config, library)
    works, seasons = subject_works(root, config, cards)
    items = []
    for card in cards:
        ref = works.get(card["subject_id"])
        owner = _owner(card, ref, seasons.get(card["subject_id"]), collections)
        items.append(_subject_item(card, ref, None, _card_status(card, owner)))
    return items


_FACES_TTL = 60
_faces_memo = {}
_faces_lock = threading.Lock()


def season_faces(root, config, wanted, *, library=None):
    """订阅页每部追番的门面：和首页「今日更新」一样用 Bangumi 当季条目的片名、评分和海报。

    ``wanted``：片单 ID → (provider, kind, source_id, 这张片单收的季)。返回片单 ID →
    ``{title, score, poster, poster_fallback}``；放送表里找不到的只给作品海报（按海报语言），
    片名和评分留空，由页面退回作品名。放送表只读已经缓存的（见 ``discovery.airing_now``）。
    """
    from . import discovery, posters

    cards = discovery.airing_now(root, config, library=library)
    memo_key = (
        str(root),
        namespace(config),
        id(cards) if cards else 0,
        config.get("poster_language"),
        tuple(sorted((cid, ref[:3], tuple(sorted(ref[3]))) for cid, ref in wanted.items())),
    )
    now = time.monotonic()
    with _faces_lock:
        hit = _faces_memo.get(memo_key)
        if hit and hit[0] > now:
            return hit[1]
    works, seasons = subject_works(root, config, cards) if cards else ({}, {})
    by_work = {}
    for card in cards:
        ref = works.get(card["subject_id"])
        if ref:
            by_work.setdefault(tuple(ref), []).append(card)
    items, owners = [], []
    for cid, (provider, kind, source_id, wanted_seasons) in wanted.items():
        found = by_work.get((provider, kind, str(source_id))) or []
        # 映射里写明了季的，要和片单收的季对上；没写季的，只认唯一的一个。
        sure = [c for c in found if seasons.get(c["subject_id"]) in wanted_seasons]
        loose = [c for c in found if c["subject_id"] not in seasons]
        pool = sure or (loose if len(loose) == 1 else [])
        # 同一季分了几个 Bangumi 条目（分割放送）时，用最近开播的那个。
        card = max(pool, key=lambda c: c.get("date") or "") if pool else None
        if card:
            items.append(dict(subject_id=card["subject_id"], poster=card.get("poster")))
            owners.append((cid, card))
        else:
            work = dict(provider=provider, kind=kind, source_id=str(source_id))
            items.append(dict(work=work, poster=None))
            owners.append((cid, None))
    posters.apply_cards(root, config, items)
    faces = {}
    for (cid, card), item in zip(owners, items):
        faces[cid] = dict(
            title=(card.get("title") or card.get("original_title") or "") if card else "",
            score=card.get("score") if card else None,
            poster=item.get("poster"),
            poster_fallback=item.get("poster_fallback"),
        )
    with _faces_lock:
        if len(_faces_memo) > 32:
            _faces_memo.clear()
        _faces_memo[memo_key] = (now + _FACES_TTL, faces)
    return faces


def build(root, config, *, library=None, activity=None):
    try:
        page = discovery.airing(
            root,
            config,
            types="TV,WEB",
            region="ALL",
            score_min=None,
            score_max=None,
            votes_min=0,
            sort="votes_desc",
            limit=100,
            library=library,
            activity=activity,
        )
    except CatalogError:
        page = dict(items=[], today_weekday=None)
    cards = page.get("items") or []
    today = page.get("today_weekday")
    works, seasons = subject_works(root, config, cards) if cards else ({}, {})
    collections = _collections(library)

    # Only the shows that can lead the page are looked up; the rest keep their posters.
    scouted = [card for card in cards if card["subject_id"] in works][:_SCOUT]
    refs = [works[card["subject_id"]] for card in scouted]
    refs += [
        (c["work"]["provider"], c["work"]["kind"], str(c["work"]["source_id"]))
        for c in [c for c in collections if c["readiness"]["done"]][:_SHELF]
    ]
    art = artwork.resolve_many(root, config, refs)

    def subject_item(card):
        ref = works.get(card["subject_id"])
        owner = _owner(card, ref, seasons.get(card["subject_id"]), collections)
        return _subject_item(
            card, ref, art.get(ref) if ref else None, _card_status(card, owner)
        )

    def collection_item(collection):
        work = collection["work"]
        return _collection_item(
            collection, art.get((work["provider"], work["kind"], str(work["source_id"])))
        )

    # The hero is for acquiring: real key art first, and within that what is not
    # collected yet, then what is on its way. Something already watched has no place here.
    seen_works, hero = set(), []
    pool = [(subject_item(card), card) for card in cards[:40]]
    pool = [pair for pair in pool if not _watched_out(pair[0]["status"])]
    order = {"new": 0, "progress": 1, "ready": 2}
    pool.sort(
        key=lambda pair: (0 if pair[0]["backdrop"] else 1, order[pair[0]["status"]["state"]])
    )
    for item, card in pool:
        ref = works.get(card["subject_id"])
        if ref and ref in seen_works:
            continue
        if ref:
            seen_works.add(ref)
        hero.append((item, card, ref))
        if len(hero) >= _HERO:
            break
    # A synopsis is only fetched where the source just answered for the artwork.
    def described(entry):
        item, card, ref = entry
        known = ref if ref and (item["logo"] or item["backdrop"]) else None
        return {**item, "overview": _overview(root, config, card, known), "label": "当季在播"}

    ready = [c for c in collections if c["readiness"]["done"]]

    with ThreadPoolExecutor(max_workers=_HERO, thread_name_prefix="spotlight") as readers:
        featured = list(readers.map(described, hero))
    # Off season there may be nothing airing; what is ready to watch leads instead.
    for collection in ready:
        if len(featured) >= 3:
            break
        item = collection_item(collection)
        ref = tuple(item["work"].values())
        if ref in seen_works or _watched_out(item["status"]):
            continue
        if not (item["backdrop"] or not featured):
            continue
        seen_works.add(ref)
        featured.append({**item, "label": "已就绪"})

    shelves = []
    todays = [subject_item(card) for card in cards if today and card.get("weekday") == today]
    if todays:
        shelves.append(
            dict(key="today", title="今日更新", href="#/wall?view=airing", style="poster", items=todays[:_SHELF])
        )
    watching = _watching(root, config, collections, library=library, activity=activity)
    if watching:
        shelves.append(
            dict(
                key="bangumi",
                title="Bangumi 在看",
                href="#/wall?view=airing&bangumi=watching",
                style="poster",
                items=watching[:_SHELF],
            )
        )
    if ready:
        shelves.append(
            dict(
                key="ready",
                title="已就绪，去 Plex 看",
                href="#/collections",
                style="lockup",
                items=[collection_item(c) for c in ready[:_SHELF]],
            )
        )
    # A handful of early votes should not outrank the season's favourites.
    settled = [card for card in cards if card.get("score") and card["votes"] >= 50]
    rated = sorted(
        settled if len(settled) >= 5 else (card for card in cards if card.get("score")),
        key=lambda card: (-card["score"], -card["votes"], card["subject_id"]),
    )
    if len(rated) >= 3:
        shelves.append(
            dict(
                key="top",
                title="本季口碑榜",
                href="#/wall?view=airing",
                style="ranked",
                items=[subject_item(card) for card in rated[:10]],
            )
        )
    return dict(hero=featured, shelves=shelves, today_weekday=today)
