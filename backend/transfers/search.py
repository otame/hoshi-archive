import re
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from ..catalog import metadata
from ..catalog.common import CatalogError
from ..release_groups import preferred_name
from . import demo, season_pack, web
from .sources import SOURCES, merge_items, mikan_items, query_source
from .store import db, dumps, load
from .torrents import TransferError

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="bd-search")


def unique_terms(values, limit=4):
    terms = {}
    for value in values:
        if isinstance(value, str) and (term := " ".join(value.split())[:195]):
            terms.setdefault(term.casefold(), term)
    return list(terms.values())[:limit]


def latin_title(title):
    if not isinstance(title, str):
        return False
    letters = [c for c in title if c.isalpha()]
    return len(letters) >= 2 and all(
        "LATIN" in unicodedata.name(c, "") for c in letters
    )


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
    names = [work["title"], work.get("original_title"), *work.get("aliases", [])]
    if source == "nyaa":
        titles = unique_terms(
            filter(
                latin_title,
                [
                    work.get("english_title"),
                    *work.get("romanized_titles", []),
                    *names,
                ],
            )
        )
        if not titles:
            return []
        primary = titles[0]
        short = re.split(r"[:：]", primary, maxsplit=1)[0].strip()
        base = short if len(short) >= 4 else primary
        focused = [f"{base} S{season:02d}"] if season is not None else []
        # Nyaa 把「S2」和「S02」当成两个词，各有一批发布组在用：一次都搜。
        focused += [
            f"{base} (S{n}|S{n:02d})" if n < 10 else f"{base} S{n}" for n in later
        ]
        return unique_terms(
            [*focused, base + (" WebRip" if target == "web" else " BDRip"), base, *titles], 5 + len(later)
        )
    if source == "dmhy":
        focused = [f"{work['title']} S{season:02d}"] if season is not None else []
        focused += [
            f"{work['title']} 第{_CJK_ORDINALS[n]}季" for n in later if n <= 10
        ]
        return unique_terms(
            [*focused, work["title"] + (" 合集" if target == "web" else " BDRip"), *names], 3 + len(later)
        )
    focused = [f"{work['title']} S{season:02d}"] if season is not None else []
    focused += [f"{work['title']} S{n:02d}" for n in later]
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
):
    mode = config.get("mode", "demo")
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
    for index, q in enumerate(queries):
        try:
            if mode == "demo":
                fixture = demo.web_search if target == "web" else demo.search
                items, has_more = fixture(collection, source, q, page)
            elif source == "mikan":
                items, has_more = mikan_items(*q.split(":"), config), False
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
                    bool(
                        more
                        or errors
                        and errors[0].code
                        not in {"CONFIG_REQUIRED", "KEYWORD_REQUIRED"}
                    ),
                    ident,
                    source,
                ),
            )


def start(root, config, collection, body):
    target = body.get("target", "bd")
    if target not in ("bd", "web"):
        raise TransferError("INVALID_INPUT", "请选择 BD 收藏或 WEB 完结", 422)
    if target == "web":
        web.require_archive(collection, config)
    enabled = body.get("sources", ["dmhy"] if target == "web" else list(SOURCES))
    allowed = ("nyaa", "dmhy") if target == "web" else SOURCES
    if target == "web" and enabled == ["mikan"]:
        allowed = ("mikan",)
    if (
        not isinstance(enabled, list)
        or not enabled
        or len(enabled) > 3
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
    if enabled == ["mikan"]:
        ids = [body.get("bangumi_id"), body.get("subgroup_id")]
        if not all(isinstance(v, str) and re.fullmatch(r"[0-9]{1,16}", v) for v in ids):
            raise TransferError("INVALID_INPUT", "请选择蜜柑番剧和字幕组", 422)
        queries = {"mikan": [":".join(ids)]}
    else:
        queries = {s: source_terms(s, work, q, season, later, target=target) for s in enabled}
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
            _pool.submit(_fetch, *args)
    return get(root, config, ident, collection)


def get(root, config, ident, collection=None):
    with db(root, config.get("mode")) as conn:
        conn.execute(
            "UPDATE results SET busy=0,has_more=1,status='interrupted',message='搜索已中断，可重试此来源' WHERE search_id=? AND busy>0 AND busy<?",
            (ident, int(time.time()) - 180),
        )
        # Read per-source queries and completion state in the transaction opened by the update.
        # Enrichment can replace a legacy title while other sources finish in parallel.
        search = conn.execute("SELECT * FROM searches WHERE id=?", (ident,)).fetchone()
        if not search:
            raise TransferError("NOT_FOUND", "搜索记录不存在", 404)
        rows = conn.execute(
            "SELECT * FROM results WHERE search_id=? ORDER BY source", (ident,)
        ).fetchall()
    plans = load(search["queries"])
    is_web = isinstance(plans, dict) and plans.get("_target") == "web"
    found = merge_items([x for r in rows for x in load(r["items"])])
    priorities = {"bdrip": 0, "remux": 1, "unknown": 2, "disc": 3, "web": 4}
    targets = (collection or {}).get("targets", [])
    if is_web and collection:
        for item in found:
            item.update(web.analyze(item, collection))
    elif (collection or {}).get("policy", {}).get("season_pack"):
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
            elif item["type"] == "web" and item["pack_status"] == "season":
                item["web_role"] = "pack"
        found = [item for item in found if item["pack_status"] != "incompatible"]

    def estimated_coverage(i):
        span = i.get("coverage")
        coverage = 0
        if span:
            a, b = map(int, span.split("–"))
            title_s = re.search(r"\bS(\d{1,2})\b", i["title"], re.I)
            seasons = {t.get("season") for t in targets}
            if len(seasons) > 1 and not title_s:
                # A bare range alone does not also cover the same numbers in
                # every other season or in the specials.
                regular = seasons - {0}
                if len(regular) != 1:
                    return 0
                seasons = regular
            coverage = sum(
                1
                for t in targets
                if isinstance(t.get("episode"), int)
                and t.get("season") in seasons
                and a <= t["episode"] <= b
                and (not title_s or int(title_s[1]) == t.get("season"))
            )
        return coverage

    group = preferred_name(config.get("release_group", ""))
    resolution = config.get("release_resolution", "")
    preferred = "web" if is_web else config.get("release_type", "bdrip")
    for item in found:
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
    return {
        "id": ident,
        "target": "web" if is_web else "bd",
        "collection_id": search["collection"],
        "items": found,
        "sources": states,
        "status": "searching" if any(r["busy"] for r in rows) else "done",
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
            _pool.submit(_fetch, *args)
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
