import logging
import re
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from ..background import track_writer
from ..bd_structure import seasons_in
from ..catalog import metadata
from ..catalog.common import CatalogError
from ..logging_setup import log_swallowed
from ..release_groups import preferred_name
from ..release_titles import published_before_airing, release_revision, year_conflicts
from . import demo, release_match, season_pack, u2, web
from .sources import SOURCES, dmhy_keyword, merge_items, mikan_items, query_source
from .store import db, dumps, load
from .torrents import TransferError

log = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="bd-search")
_search_events_lock = threading.Lock()
_search_events: dict[str, list] = {}


def _register_search_wait(ident: str, count: int) -> None:
    if count <= 0:
        return
    with _search_events_lock:
        _search_events[ident] = [threading.Event(), count]


def _finish_search_source(ident: str) -> None:
    with _search_events_lock:
        entry = _search_events.get(ident)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            entry[0].set()
            _search_events.pop(ident, None)


def wait(ident: str, timeout: float | None = None) -> bool:
    """Wait until all background sources of search `ident` finish (True if done)."""
    with _search_events_lock:
        entry = _search_events.get(ident)
        ev = entry[0] if entry is not None else None
    if ev is None:
        return True
    return ev.wait(timeout)

TERM_LIMIT = 195
# dmhy 的关键词超过 60 个字符就回 HTTP 400（2026-12-17 实测，61 个字符即报错）。
DMHY_LIMIT = 60
# 罗马字和英文片名里不算数的小词：核心词不能以它们结尾，也不计入字母数。
_PARTICLES = frozenset(
    "a an and e ga he in mo na ni no o of on the to wa wo ya".split()
)
# 核心词至少要有这么多字母（不算小词）。「Boku no」「Isekai」这种开头太常见，
# 加上 BDRip 也会搜出一堆别的番。
_CORE_LETTERS = 7
# dmhy 的「|」只连它两边各一个词，所以能并进同一个搜索词的名字里不能有空格；
# 引号和括号在 dmhy 上时灵时不灵（会回 400 或空结果），也不用。
_DMHY_WORD = re.compile(r'[^\s|"()]+')


def unique_terms(values, limit=4):
    terms = {}
    for value in values:
        if isinstance(value, str) and (term := " ".join(value.split())[:TERM_LIMIT]):
            terms.setdefault(term.casefold(), term)
    return list(terms.values())[:limit]


def latin_title(title):
    if not isinstance(title, str):
        return False
    letters = [c for c in title if c.isalpha()]
    return len(letters) >= 2 and all(
        "LATIN" in unicodedata.name(c, "") for c in letters
    )


def _script(title, *names):
    return any(
        any(name in unicodedata.name(c, "") for name in names) for c in title
    )


def _chinese(title):
    """有汉字、没有假名和谚文：多半是中文译名（全汉字的日文原名也算，无妨）。"""
    return (
        isinstance(title, str)
        and _script(title, "CJK UNIFIED")
        and not _script(title, "HIRAGANA", "KATAKANA", "HANGUL")
    )


def _words(title):
    """不分大小写的词，连同每个词在原名里结束的位置。"""
    return [(m.group().casefold(), m.end()) for m in re.finditer(r"[^\W_]+", title)]


def _contains(words, part):
    n = len(part)
    return any(words[i : i + n] == part for i in range(len(words) - n + 1))


def _distinct(names, *, precise=False):
    """宽搜用能覆盖其他写法的短名。精准查询反过来，保留副标题和章节。"""
    rows = []
    for name in names:
        words = [w for w, _ in _words(name)]
        if words and all(words != w for _, w in rows):
            rows.append((name, words))
    kept = []
    for name, words in sorted(rows, key=lambda row: len(row[1]), reverse=precise):
        if not any(
            _contains(other, words) if precise else _contains(words, other)
            for _, other in kept
        ):
            kept.append((name, words))
    return [name for name, words in rows if (name, words) in kept]


def title_cores(titles, *, partial):
    """同一片名几种写法共有的开头，比如「Dosanko Gal wa Namaramenkoi」
    「Dosanko Gyaru wa Namara Menkoi」等几种写法都以「Dosanko」开头。
    发行组不管照哪种写法起名，用它都搜得到。

    ``partial``：Nyaa 按词的开头匹配，「Namara」也搜得到「Namaramenkoi」。
    分歧处最短的那个词若是其他写法同一位置的词的开头，就把它也算进核心词。
    dmhy 只认整词，所以不这样算。
    """
    groups = {}
    for title in titles:
        words = _words(title)
        if words:
            key = tuple(w for w, _ in words)
            groups.setdefault(key[0], {}).setdefault(key, (title, words))
    cores = []
    for spellings in groups.values():
        rows = list(spellings.values())
        if len(rows) < 2:
            continue
        k = 0
        while all(len(w) > k for _, w in rows) and len({w[k][0] for _, w in rows}) == 1:
            k += 1
        title, words = rows[0]
        if partial and all(len(w) > k for _, w in rows):
            shortest = min(rows, key=lambda row: len(row[1][k][0]))
            if all(w[k][0].startswith(shortest[1][k][0]) for _, w in rows):
                (title, words), k = shortest, k + 1
        while k and words[k - 1][0] in _PARTICLES:
            k -= 1
        letters = sum(len(w) for w, _ in words[:k] if w not in _PARTICLES)
        if letters >= _CORE_LETTERS:
            cores.append(title[: words[k - 1][1]].strip())
    return cores


def nyaa_plain(term):
    """Nyaa 把词前面的「-」当成排除：「Re:ZERO -Starting Life」会排除所有含 Starting 的结果。"""
    return " ".join(re.sub(r"(?<!\S)-+", "", term).split())


def nyaa_any(names, suffix="", *, precise=False):
    """几种写法合成一个搜索词：「"A"|"B"」。每个写法都要加引号，
    带引号和不带引号的写法混在一组里时，Nyaa 的结果会少一大截。"""
    names = _distinct(names, precise=precise)
    quoted = []
    for name in names:
        alt = '"' + " ".join(name.replace('"', " ").split()) + '"'
        body = "|".join([*quoted, alt])
        if len(f"({body}){suffix}" if suffix else body) > TERM_LIMIT:
            if precise:
                continue
            break
        quoted.append(alt)
    if len(quoted) < 2:
        return nyaa_plain(names[0]) + suffix if names else None
    body = "|".join(quoted)
    return f"({body}){suffix}" if suffix else body


def dmhy_words(names, suffix=""):
    """dmhy 上能并成「A|B 后缀」的名字：没有空格，合起来不超过 60 个字符。"""
    alts = []
    for name in names:
        alt = dmhy_keyword(name) if isinstance(name, str) else ""
        if (
            _DMHY_WORD.fullmatch(alt)
            and alt.casefold() not in {a.casefold() for a in alts}
            and len("|".join([*alts, alt]) + suffix) <= DMHY_LIMIT
        ):
            alts.append(alt)
    return alts


_CJK_ORDINALS = "零一二三四五六七八九十"


def later_seasons(collection):
    """这张片单里，发行包会另叫作第几季的那几段（最多取最后两段）。"""
    labels = [p["label"] for p in collection.get("parts") or [] if p.get("label")]
    return tuple(labels[-2:])


def source_terms(source, work, query="", season=None, later=(), *, target="bd"):
    """``later`` 是并进这一季的续作在发行包里的季号：各加一个带季号的关键词，
    不然只写「S2」「第二季」的续作包排不进前几页。"""
    if query and query.strip():
        return [query.strip()]
    original = work.get("original_title")
    names = [work["title"], original, *work.get("aliases", [])]
    titles = unique_terms(
        filter(
            latin_title,
            [work.get("english_title"), *work.get("romanized_titles", []), *names],
        ),
        limit=None,
    )
    # 日文原名：不少字幕组发到 Nyaa 的标题里带着它，只搜原名往往正好是那几个包。
    native = original if isinstance(original, str) and not latin_title(original) else None
    movie = work.get("kind") == "movie"
    suffix = " BDRip"
    if target == "web":
        suffix = " WEB" if movie else (" WebRip" if source == "nyaa" else " 合集")
    if source == "nyaa":
        if not titles:
            return unique_terms([native and nyaa_plain(native)])
        primary = titles[0]
        short = re.split(r"[:：]", primary, maxsplit=1)[0].strip()
        base = nyaa_plain(short if len(short) >= 4 else primary)
        focused = [f"{base} S{season:02d}"] if season is not None else []
        # Nyaa 把「S2」和「S02」当成两个词，各有一批发布组在用：一次都搜。
        focused += [
            f"{base} (S{n}|S{n:02d})" if n < 10 else f"{base} S{n}" for n in later
        ]
        cores = title_cores(titles, partial=True)
        # _fetch 按顺序查询，逐次保存结果。完整片名和原名先出，后续宽搜即使有命中也照跑。
        if movie:
            numbered = [t for t in titles if release_match.has_part(t)]
            focused += [nyaa_any(numbered or titles, precise=True), native and nyaa_plain(native)]
        return unique_terms(
            [
                *focused,
                nyaa_any([base, *cores], suffix),
                nyaa_any([base, *titles]),
                native and nyaa_plain(native),
            ],
            4 + len(later),
        )
    if source == "dmhy":
        title = work["title"]
        focused = [f"{title} S{season:02d}"] if season is not None else []
        focused += [f"{title} 第{_CJK_ORDINALS[n]}季" for n in later if n <= 10]
        # 字幕组的中文译名常常各不相同（「北海道辣妹贼拉可爱」「北海道辣妹金古锥」），
        # 标题里一般还跟着罗马字名，所以把罗马字的核心词也并进去。
        cores = title_cores(titles, partial=False)
        merged = [title, *cores, *filter(_chinese, work.get("aliases", []))]
        bd = dmhy_words(merged, suffix)
        plain = dmhy_words([*merged, native])
        if dmhy_keyword(title) not in bd:
            # 片名本身有空格或太长，没法和别的名字并在一起：照旧单独搜片名。
            bd, plain = [], []
        # 并不进去的核心词（有空格，或超了长度）单独搜。
        alone = [f"{c}{suffix}" for c in cores if dmhy_keyword(c) not in bd]
        broad = [
            "|".join(bd) + suffix if bd else title + suffix,
            *alone,
            "|".join(plain) if plain else title,
        ]
        if movie:
            # 空格会使名字无法并入 | 查询。过长的核心词也不能发送，否则该站返回 400，
            # 同一轮排在后面的搜索就都得不到结果。
            # 章号通常在末尾，超长时保留片尾，留给后面的核心词补搜系列名。
            full = [dmhy_keyword(name)[-DMHY_LIMIT:] for name in (title, native) if name]
            terms = [q for q in [*full, *broad] if len(dmhy_keyword(q)) <= DMHY_LIMIT]
            return unique_terms(terms, limit=None)
        return unique_terms([*focused, *broad], 3 + len(later) + len(alone))
    focused = [f"{work['title']} S{season:02d}"] if season is not None else []
    focused += [f"{work['title']} S{n:02d}" for n in later]
    if movie:
        # U2 不支持这里的合并语法。保留原来的名额，另给一个完整的外文片名。
        full = next((t for t in titles if release_match.has_part(t)), work.get("english_title"))
        return unique_terms([work["title"], original, full, *names], 5)
    return unique_terms([*focused, *names], 4 + len(later))


def saved_terms(stored, source):
    # Searches saved before per-source keywords contain a single shared list.
    return stored.get(source, []) if isinstance(stored, dict) else stored


def _fetch(
    root,
    config,
    collection,
    ident,
    source,
    queries,
    page,
    target="bd",
    enrich=False,
    season=None,
    later=(),
    previous_u2="",
):
    try:
        _fetch_inner(
            root,
            config,
            collection,
            ident,
            source,
            queries,
            page,
            target=target,
            enrich=enrich,
            season=season,
            later=later,
            previous_u2=previous_u2,
        )
    finally:
        _finish_search_source(ident)


def _fetch_inner(
    root,
    config,
    collection,
    ident,
    source,
    queries,
    page,
    target="bd",
    enrich=False,
    season=None,
    later=(),
    previous_u2="",
):
    mode = config.get("mode", "live")
    if enrich:
        work = collection["work"]
        try:
            current = metadata.get_work(
                {**config, "data_dir": root},
                work["provider"],
                work["kind"],
                work["source_id"],
            )
            queries = source_terms(source, current, season=season, later=later, target=target)
            with db(root, mode) as conn:
                conn.execute("BEGIN IMMEDIATE")
                saved = load(
                    conn.execute(
                        "SELECT queries FROM searches WHERE id=?", (ident,)
                    ).fetchone()["queries"]
                )
                saved[source] = queries
                if target == "bd" or work.get("kind") == "movie":
                    # 老片单缺少英文名，轮询和翻页时也用搜索所依据的别名来核对标题。
                    saved["_names"] = {
                        key: current[key]
                        for key in ("english_title", "romanized_titles", "aliases")
                        if current.get(key)
                    }
                conn.execute(
                    "UPDATE searches SET queries=? WHERE id=?", (dumps(saved), ident)
                )
        except CatalogError:
            pass  # Previously stored aliases remain usable during metadata outages.
    found = []
    more = False
    errors = []
    if not queries:
        errors.append(
            TransferError(
                "KEYWORD_REQUIRED", "Nyaa 缺少英文或罗马字片名，请填写搜索词后再搜索"
            )
        )
    u2_session = None
    for index, q in enumerate(queries):
        try:
            if source == "u2" and mode != "demo" and index == 0:
                u2_session = u2.connection(root, config, previous_u2)
            if mode == "demo":
                fixture = demo.web_search if target == "web" else demo.search
                items, has_more = fixture(collection, source, q, page)
            elif source == "mikan":
                items, has_more = mikan_items(*q.split(":"), config), False
            elif u2_session:
                items, has_more = u2.query(u2_session, q, page, config)
            else:
                items, has_more = query_source(source, q, config, page)
            found.extend(items)
            more |= has_more
            if items and index + 1 < len(queries) and mode != "demo":
                with db(root, mode) as conn:
                    previous = conn.execute(
                        "SELECT items FROM results WHERE search_id=? AND source=?",
                        (ident, source),
                    ).fetchone()
                    if previous:
                        conn.execute(
                            "UPDATE results SET items=? WHERE search_id=? AND source=?",
                            (
                                dumps(merge_items(load(previous["items"]) + items)),
                                ident,
                                source,
                            ),
                        )
        except (TransferError, ValueError, OSError) as exc:
            errors.append(
                exc
                if isinstance(exc, TransferError)
                else TransferError("PARSE_FAILED", "来源内容解析失败", 502)
            )
            break
    status = "ok" if found else "empty"
    message = "已返回当前查询范围" if found else "当前查询范围为空"
    if errors:
        status = "partial" if found else errors[0].code.lower()
        message = errors[0].message
        more = more or errors[0].code not in {"CONFIG_REQUIRED", "KEYWORD_REQUIRED"}
        if source == "u2" and errors[0].code in {
            "AUTH_REQUIRED", "CONFIG_CHANGED", "ACCESS_DENIED", "RATE_LIMITED",
        }:
            status = errors[0].code.lower()
            more = False
    with db(root, mode) as conn:
        old = conn.execute(
            "SELECT items FROM results WHERE search_id=? AND source=?", (ident, source)
        ).fetchone()
        if old:
            previous = load(old["items"])
            conn.execute(
                "UPDATE results SET items=?,status=?,message=?,page=?,has_more=?,busy=0 WHERE search_id=? AND source=?",
                (
                    dumps(merge_items(previous + found)),
                    status,
                    message,
                    page - 1 if errors else page,
                    bool(more),
                    ident,
                    source,
                ),
            )


def start(root, config, collection, body):
    target = body.get("target", "bd")
    if target not in ("bd", "web"):
        raise TransferError("INVALID_INPUT", "请选择 BD 或 WEB 片源", 422)
    if target == "web":
        web.require_archive(collection, config)
    enabled = body.get("sources", ["dmhy"] if target == "web" else list(SOURCES))
    allowed = web.SOURCES if target == "web" else SOURCES
    if (
        not isinstance(enabled, list)
        or not enabled
        or len(enabled) > len(allowed)
        or any(s not in allowed for s in enabled)
    ):
        raise TransferError("INVALID_SOURCES", "请选择有效片源", 422)
    enabled = list(dict.fromkeys(enabled))
    q = body.get("query")
    if q is not None and (not isinstance(q, str) or len(q) > 200):
        raise TransferError("INVALID_QUERY", "搜索词须为不超过 200 字的文本", 422)
    work = collection["work"]
    seasons = {
        t.get("season")
        for t in collection.get("targets", [])
        if isinstance(t.get("season"), int)
    }
    season = next(iter(seasons)) if len(seasons) == 1 else None
    later = later_seasons(collection)
    queries = {
        s: source_terms(s, work, q, season, later, target=target)
        for s in enabled if s != "mikan"
    }
    if "mikan" in enabled:
        ids = [body.get("bangumi_id"), body.get("subgroup_id")]
        if not all(isinstance(v, str) and re.fullmatch(r"[0-9]{1,16}", v) for v in ids):
            raise TransferError("INVALID_INPUT", "请选择蜜柑作品和字幕组", 422)
        queries["mikan"] = [":".join(ids)]
    if target == "web":
        queries["_target"] = target
    ident = uuid.uuid4().hex
    with db(root, config.get("mode")) as conn:
        conn.execute(
            "INSERT INTO searches VALUES(?,?,?,?)",
            (ident, collection["id"], dumps(queries), time.time()),
        )
        conn.executemany(
            "INSERT INTO results VALUES(?,?,?,'searching','正在搜索',-1,0,?)",
            [(ident, s, "[]", int(time.time())) for s in enabled],
        )
    if config.get("mode") != "demo":
        _register_search_wait(ident, len(enabled))
    for s in enabled:
        enrich = (
            s == "nyaa"
            and not (q or "").strip()
            and "english_title" not in work
            and work.get("provider") in {"tmdb", "tvdb"}
            and work.get("kind")
            and work.get("source_id")
            and config.get("mode") == "live"
        )
        args = (
            root, config, collection, ident, s, queries[s], 0, target, enrich, season, later
        )
        if config.get("mode") == "demo":
            _fetch(*args)
        else:
            track_writer(root, _pool.submit(_fetch, *args))
    return get(root, config, ident, collection)


def get(root, config, ident, collection=None):
    cutoff = int(time.time()) - 180
    with db(root, config.get("mode")) as conn:
        # BEGIN 开启只读 WAL 快照，确保 searches 与 results 读自同一提交视图且不获取写锁。
        conn.execute("BEGIN", ())
        search = conn.execute("SELECT * FROM searches WHERE id=?", (ident,)).fetchone()
        if not search:
            raise TransferError("NOT_FOUND", "搜索记录不存在", 404)
        rows = conn.execute(
            "SELECT * FROM results WHERE search_id=? ORDER BY source", (ident,)
        ).fetchall()
        if any(r["busy"] > 0 and r["busy"] < cutoff for r in rows):
            conn.execute(
                "UPDATE results SET busy=0,has_more=1,status='interrupted',message='搜索已中断，可重试此来源' WHERE search_id=? AND busy>0 AND busy<?",
                (ident, cutoff),
            )
            search = conn.execute("SELECT * FROM searches WHERE id=?", (ident,)).fetchone()
            rows = conn.execute(
                "SELECT * FROM results WHERE search_id=? ORDER BY source", (ident,)
            ).fetchall()
    plans = load(search["queries"])
    is_web = isinstance(plans, dict) and plans.get("_target") == "web"
    found = merge_items([x for r in rows for x in load(r["items"])])
    priorities = {"bdrip": 0, "remux": 1, "unknown": 2, "disc": 3, "dvd": 4, "web": 5, "cam": 6, "audio": 7}
    targets = (collection or {}).get("targets", [])
    work = (collection or {}).get("work") or {}
    movie = work.get("kind") == "movie"
    omitted = []
    if is_web and collection:
        for item in found:
            item.update(web.preview(item, collection))
    elif movie:
        # BD 搜索也能命中公开 WEB 电影，可直接选字幕下载。
        for item in found:
            if item["type"] in ("web", "unknown") and item["sources"] != ["u2"]:
                match = web.analyze(item, collection)
                if match.get("web_role"):
                    item.update(match)
    elif (collection or {}).get("policy", {}).get("season_pack"):
        kept = []
        for item in found:
            item["pack_status"] = season_pack.status(item["title"], collection)
            # 只覆盖这一季其中一段的包（并进来的续作、分割放送的后半）：写明是哪几集。
            part = season_pack.title_part(item["title"], collection)
            if part:
                item["pack_part"] = {
                    "first": part["first"],
                    "last": part["last"],
                    "label": part.get("label"),
                }
            if item["type"] == "web" and item["pack_status"] == "season":
                item["web_role"] = "pack"
            if item["pack_status"] == "incompatible" and collection.get("list_partial"):
                if keys := season_pack.partial_keys(item["title"], collection):
                    item.update(pack_status="partial", partial_keys=keys)
            if item["pack_status"] == "incompatible":
                if raw_eps := season_pack.special_offset_candidate(item["title"], collection):
                    ep_txt = (
                        f"{raw_eps[0]:02d}"
                        if len(raw_eps) == 1
                        else f"{raw_eps[0]:02d}–{raw_eps[-1]:02d}"
                    )
                    item.update(
                        pack_status="review",
                        raw_episodes=raw_eps,
                        pack_note=f"原始集号 {ep_txt}，核对标题与日期后可指定偏移或手动映射",
                    )
            if item["pack_status"] == "incompatible":
                detail = season_pack.omission_detail(item["title"], collection)
                omitted.append(
                    {
                        "id": item["id"],
                        "title": item["title"],
                        "type": item.get("type", "unknown"),
                        "reason": detail["reason"],
                        "raw_episodes": detail["raw_episodes"],
                        "seasons": detail["seasons"],
                    }
                )
            else:
                kept.append(item)
        found = kept

    def estimated_coverage(i):
        if not targets or movie:
            return 0
        if i.get("match_level") == "conflict":
            return 0
        if collection and not i.get("pack_part"):
            if published_before_airing(i, collection) or year_conflicts(i["title"], collection):
                return 0
        if part := i.get("pack_part"):
            return sum(
                1
                for t in targets
                if isinstance(t.get("episode"), int)
                and part["first"] <= t["episode"] <= part["last"]
            )
        spans = season_pack.episode_spans(i["title"])
        if dual := season_pack._dual_span(spans):
            spans = [dual[0]]
        if not spans and (span := i.get("coverage")):
            a, b = map(int, span.split("–"))
            spans = [(a, b)]
        if len(spans) != 1:
            return 0
        a, b = spans[0]
        if not i.get("coverage"):
            i["coverage"] = f"{a}–{b}"
        title_seasons = seasons_in(i["title"])
        seasons = {t.get("season") for t in targets}
        if len(seasons) > 1 and not title_seasons:
            # A bare range alone does not also cover the same numbers in
            # every other season or in the specials.
            regular = seasons - {0}
            if len(regular) != 1:
                return 0
            seasons = regular
        return sum(
            1
            for t in targets
            if isinstance(t.get("episode"), int)
            and t.get("season") in seasons
            and a <= t["episode"] <= b
            and (not title_seasons or t.get("season") in title_seasons)
        )

    group = preferred_name(config.get("release_group", ""))
    matcher = None
    if (not is_web or movie) and work and found:
        names = plans.get("_names", {}) if isinstance(plans, dict) else {}
        if names:
            work = {**work, **names, "aliases": [*work.get("aliases", []), *names.get("aliases", [])]}
        matcher = release_match.Matcher({**collection, "work": work})
    resolution = config.get("release_resolution", "")
    preferred = "web" if is_web else config.get("release_type", "bdrip")
    for item in found:
        if matcher:
            level, reason, fragment = matcher.match_detail(item)
            item["match_level"], item["match_reason"] = level, reason
            if fragment:
                item["match_fragment"] = fragment
            if rev := release_revision(item["title"], work):
                item["release_revision"] = rev
            fields = matcher.match_fields(item)
            if fields:
                item["match_fields"] = fields
        item["estimated_targets"] = estimated_coverage(item)
        item["preference_matches"] = [
            label
            for label, matched in (
                ("片源类型", item["type"] == preferred),
                ("分辨率", resolution and item.get("resolution") == resolution),
                ("发行组", group and any(preferred_name(g) == group for g in item["groups"])),
            )
            if matched
        ]

    def rank(i):
        try:
            published = datetime.fromisoformat(i.get("published") or "").timestamp()
        except (ValueError, OSError, OverflowError):
            published = float("-inf")
        labels = i["preference_matches"]
        return (
            ({"pack": 0, "episode": 1}.get(i.get("web_role"), 2) if is_web else 0),
            i.get("pack_status") == "partial",
            i["type"] in ("cam", "audio"),
            release_match.ORDER.get(i.get("match_level"), 0),
            i.get("pack_status") == "review",
            -i["estimated_targets"],
            "片源类型" not in labels,
            priorities.get(i["type"], 5),
            "分辨率" not in labels,
            "发行组" not in labels,
            -(i["seeders"] if i["seeders"] is not None else -1),
            -published,
            i["id"],
        )

    found.sort(key=rank)
    for i in found:
        for key in list(i):
            if key.startswith("_"):
                i.pop(key)
        i["origins"] = [
            {k: v for k, v in o.items() if not k.startswith("_")} for o in i["origins"]
        ]
    states = [
        {
            "source": r["source"],
            "queries": [] if r["source"] == "mikan" else saved_terms(plans, r["source"]),
            "status": r["status"],
            "message": r["message"],
            "has_more": bool(r["has_more"]),
        }
        for r in rows
    ]
    result = {
        "id": ident,
        "target": "web" if is_web else "bd",
        "collection_id": search["collection"],
        "items": found,
        "sources": states,
        "status": "searching" if any(r["busy"] for r in rows) else "done",
    }
    if omitted:
        result["omitted"] = omitted[:50]
    if cross := _cross_type_hint(root, config, collection):
        result["cross_type"] = cross
    return result


def _part_path(part):
    if isinstance(part, str):
        return part
    if isinstance(part, (list, tuple)) and part and isinstance(part[0], str):
        return part[0]
    return ""


def _cross_type_hint(root, config, collection):
    """当电影与特别篇（S00）对应同一故事时，汇总另一类型已有归档与 Plex 文件。"""
    if not collection:
        return None
    work = collection.get("work") or {}
    kind = work.get("kind")
    targets = collection.get("targets") or []
    target_seasons = {t.get("season") for t in targets}
    if kind != "movie" and target_seasons != {0}:
        return None
    from .. import plex
    from ..bd_structure import fold_title

    names = {
        fold_title(n)
        for n in (
            work.get("title"),
            work.get("original_title"),
            work.get("english_title"),
            *(work.get("aliases") or ()),
            *(t.get("title") for t in targets if t.get("title")),
        )
        if isinstance(n, str) and len(fold_title(n)) >= 2
    }
    if not names:
        return None
    years = set()
    if work.get("year"):
        years.add(str(work["year"])[:4])
    for t in targets:
        if d := str(t.get("date") or t.get("air_date") or "")[:4]:
            if d.isdecimal():
                years.add(d)

    try:
        status, plex_works = plex.snapshot(root, config, with_works=True)
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return None
    if status.get("state") != "ready" or not plex_works:
        return None
    other_kind = "tv" if kind == "movie" else "movie"
    related_works = []
    existing_files = []
    episode_keys = []
    for pw in plex_works:
        if pw.get("kind") != other_kind:
            continue
        if other_kind == "movie":
            pw_names = {fold_title(t) for t in (pw.get("titles") or ()) if t}
            pw_year = str(pw.get("year") or "")[:4]
            if (pw_names & names) and (not years or not pw_year or pw_year in years):
                title = (pw.get("titles") or [""])[0]
                if title and title not in related_works:
                    related_works.append(title)
                for p in pw.get("movie_parts") or ():
                    fp = _part_path(p)
                    if fp and fp not in existing_files:
                        existing_files.append(fp)
        else:
            s0_meta = (pw.get("season_ep_meta") or {}).get("0") or {}
            s0_parts = (pw.get("season_ep_parts") or {}).get("0") or {}
            for ep_str, meta in s0_meta.items():
                ep_title = fold_title(meta.get("title") or "")
                ep_year = str(meta.get("date") or "")[:4]
                if not ep_title or ep_title not in names:
                    continue
                if years and ep_year and ep_year not in years:
                    continue
                key = f"S00E{int(ep_str):02d}"
                if key not in episode_keys:
                    episode_keys.append(key)
                show_name = (pw.get("titles") or [""])[0]
                if show_name and show_name not in related_works:
                    related_works.append(show_name)
                for p in s0_parts.get(ep_str) or ():
                    fp = _part_path(p)
                    if fp and fp not in existing_files:
                        existing_files.append(fp)
    if not related_works and not existing_files:
        return None
    label = "特别篇" if other_kind == "tv" else "电影"
    ep_txt = f"（{'、'.join(episode_keys)}）" if episode_keys else ""
    hint = (
        f"同一故事在{label}库中已收录{ep_txt}，请先核对已有文件再决定是否另行下载"
        if existing_files
        else f"可同时核对{label}条目下的检索结果，确认后只选择一个归档位置"
    )
    return {
        "other_kind": other_kind,
        "related_works": related_works[:5],
        "episode_keys": episode_keys,
        "existing_files": existing_files[:20],
        "already_collected": bool(existing_files),
        "hint": hint,
    }


def more(root, config, ident, source, collection):
    with db(root, config.get("mode")) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT r.*,s.queries FROM results r JOIN searches s ON s.id=r.search_id WHERE r.search_id=? AND r.source=?",
            (ident, source),
        ).fetchone()
        if not row:
            raise TransferError("NOT_FOUND", "未找到该搜索或来源", 404)
        run = bool(row["has_more"] and not row["busy"])
        if run:
            conn.execute(
                "UPDATE results SET busy=?,status='searching' WHERE search_id=? AND source=?",
                (int(time.time()), ident, source),
            )
    if run:
        plans = load(row["queries"])
        # Reject a page requested under a different U2 account or access method.
        previous_u2 = ""
        if source == "u2" and (items := load(row["items"])):
            previous_u2 = items[0]["origins"][0]["_download"]
        args = (
            root,
            config,
            collection,
            ident,
            source,
            saved_terms(plans, source),
            row["page"] + 1,
            plans.get("_target", "bd") if isinstance(plans, dict) else "bd",
        )
        if config.get("mode") == "demo":
            _fetch(*args)
        else:
            track_writer(root, _pool.submit(_fetch, *args, previous_u2=previous_u2))
    return get(root, config, ident, collection)


def resolve_item(root, config, cid, ident, origin_id):
    with db(root, config.get("mode")) as conn:
        rows = conn.execute(
            "SELECT r.items FROM results r JOIN searches s ON s.id=r.search_id WHERE s.collection=? ORDER BY s.created DESC",
            (cid,),
        )
        for row in rows:
            for item in load(row["items"]):
                if item["id"] == ident:
                    orig = next(
                        (
                            o
                            for o in item["origins"]
                            if not origin_id or o["id"] == origin_id
                        ),
                        None,
                    )
                    if orig:
                        return item, orig
    raise TransferError(
        "ORIGIN_MISSING", "片源不属于这张片单或已失效，请重新搜索", 404
    )
