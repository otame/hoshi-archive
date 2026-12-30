"""片库列表里的一项：片单本身，加上片源、下载进度、订阅和 Plex 就绪状态，不带逐集明细。

片库页一次要全部片单，订阅页只要它提到的那几张。两边用这里的同一套算法，
同一部作品在两页上的数字才对得上。
"""

import json

from . import readiness, uncounted
from .media import approval
from .media.decisions import effective_keys
from .media.ledger import collection_source_tiers
from .settings import known_media_roots
from .storage import needs_preview
from .transfers import service
from .transfers.store import public_transfer

# 列表不画逐集明细：这几项按集、按文件或按任务展开，占了片单数据的大半，只在详情里给。
_DETAIL_ONLY_REPORT = ("rows", "transfers", "extras", "videos", "subtitle_candidates")


def current_transfers(library, cfg, collection):
    """下载状态来自当前关联，只有本地核验结论来自入库报告。"""
    reported = {t["id"]: t for t in collection["report"].get("transfers", [])}
    rows = service.list_transfers(library.folder, cfg, collection["id"], compact=True)
    tasks = []
    for row in rows:
        task = public_transfer(row)
        previous = reported.get(task["id"], {})
        if "target_keys" in task or "selected_keys" in task:
            task["effective_keys"] = effective_keys(row, collection)
        if "verified_keys" in previous:
            task["verified_keys"] = previous["verified_keys"]
        if task["status"] == "ready" and previous.get("status") == "waiting_files":
            task.update(status="waiting_files", message=previous.get("message", "等待文件"))
        tasks.append(task)
    return tasks


def _awaiting_preview(col):
    """入库前要预览、有整理好但还没放进媒体库的集：要有人来核对。"""
    if not needs_preview(col):
        return False
    rows = (col.get("report") or {}).get("rows") or []
    return any(
        isinstance(r, dict) and r.get("status") == "ready" and not r.get("published")
        for r in rows
    )


def _subscriptions(library, rows):
    if rows is None:
        rows = library.store.all(
            "SELECT collection_id, enabled, status, feeds, air_weekday, last_polled_at, last_error"
            " FROM subscriptions"
        )
    found = {}
    for row in rows:
        feeds = json.loads(row["feeds"] or "[]")
        subgroup = next(
            (
                f.get("subgroup_name") or f.get("keyword") or f.get("type")
                for f in feeds
                if isinstance(f, dict) and not f.get("backup")
            ),
            "",
        )
        found[row["collection_id"]] = {
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "subgroup": subgroup,
            "air_weekday": row["air_weekday"],
            "last_polled_at": float(row["last_polled_at"] or 0),
            "last_error": row["last_error"] or "",
        }
    return found


def following(subscriptions):
    """订阅还在的片单编号：开着、出错了或只是暂停（paused）都算。完结停订（completed）
    和取消订阅（删掉订阅那一行）才算停了。

    `subscriptions` 是带 collection_id、status 的行。
    """
    return {
        s["collection_id"]
        for s in subscriptions
        if s["status"] in ("active", "error", "paused")
    }


def merged_in(library, cols):
    """merged_into()，订阅情况现查。给手里只有片单、没读过订阅的地方用（首页片架）。"""
    rows = library.store.all("SELECT collection_id, status FROM subscriptions")
    return merged_into(cols, following(rows))


def _combined_tier(own, absorbed):
    """BD 片单和并进来的追更片单合起来的片源：两边不一样就是 BD/WEB 混合。

    追更片单被 BD 换掉的集不再算它的（见 ledger），所以全换完以后只剩 BD 片单自己的。
    """
    known = {t for t in (own, absorbed) if t and t != "unknown"}
    if len(known) > 1:
        return "mixed"
    return known.pop() if known else own or absorbed


def _target_keys(col):
    return {
        t["key"] for t in col.get("targets") or () if isinstance(t, dict) and t.get("key")
    }


def merged_into(cols, followed):
    """追更片单并进了哪张收藏片单：{追更片单编号: 收藏片单编号}。

    番播完以后收 BD，不管是在作品页下整季还是自动洗版，都会在追更片单旁边另建一张收藏片单，
    BD 入库时把追更的 WEB 版换掉，追更片单就只剩记录了。界面上把这样的两张当成一页：
    收藏片单按同一种集序把追更片单的每一集都列为目标集（不必等 BD 下完）、订阅已经停了、
    收藏片单没被停止或删除，追更片单就并进它。符合的有几张时，并进最新建的那张。

    只在给出的这批片单之间找：片库页给的是全部片单，订阅页只给它提到的那几张。
    `followed` 见 following()。
    """
    works = {}
    for col in cols:
        work = col.get("work") or {}
        key = (work.get("provider"), work.get("kind"), str(work.get("source_id")))
        works.setdefault(key, []).append(col)
    found = {}
    for members in works.values():
        if len(members) < 2:
            continue
        hosts = sorted(
            (
                c
                for c in members
                if c.get("kind") == "archive"
                and not c.get("cancelled")
                # 暂停、继续的过渡状态（pausing / resuming）照样算：只是暂停，片单还在。
                and c.get("state") not in ("deleting", "deleted")
            ),
            key=lambda c: c.get("created") or "",
            reverse=True,
        )
        for col in members:
            if col.get("kind") != "tracking" or col["id"] in followed:
                continue
            keys = _target_keys(col)
            host = keys and next(
                (
                    h
                    for h in hosts
                    if h.get("order") == col.get("order")
                    and keys <= _target_keys(h) | uncounted.entries(h).keys()
                ),
                None,
            )
            if host:
                found[col["id"]] = host["id"]
    return found


def entries(library, mode, cols, *, config=None, sub_rows=None):
    """`cols` 来自 library.listed() 或 from_row()；只读它们，不改。"""
    cols = list(cols)
    if not cols:
        return []
    cfg = config if config is not None else library.config()
    subs = _subscriptions(library, sub_rows)
    tiers = collection_source_tiers(library.folder, cols, roots=known_media_roots(cfg))
    merged = merged_into(
        cols, following({"collection_id": cid, **s} for cid, s in subs.items())
    )
    items = [
        {
            **col,
            "source_tier": tiers.get(col["id"]),
            "subscription": subs.get(col["id"]),
            "merged_into": merged.get(col["id"]),
        }
        for col in cols
    ]
    # 片库只列 BD 那张：它的片源标签要算上还没换掉的追更 WEB 版。
    by_id = {item["id"]: item for item in items}
    for web, host in merged.items():
        by_id[host]["source_tier"] = _combined_tier(
            by_id[host]["source_tier"], by_id[web]["source_tier"]
        )
    readiness.annotate(library.folder, cfg, items, mode=mode, activity=library.record_activity)
    confirmed = approval.active(library.folder)
    for item in items:
        report = item.get("report") or {}
        item["awaiting_preview"] = item["id"] not in confirmed and _awaiting_preview(item)
        item["report"] = {k: v for k, v in report.items() if k not in _DETAIL_ONLY_REPORT}
        del item["decisions"]  # 逐个文件的手动决定，只有片单页用得上。
    return items


def scope(targets):
    """片单收的是哪几季；只收一季时再说从第几集到第几集（分割放送的后半是 13–24）。

    界面用它拼「第 2 季」「第 1 季 13–24 集」这样的叫法。0 是特别篇，电影没有季。
    """
    targets = [t for t in targets or () if isinstance(t, dict)]
    seasons = sorted({int(t["season"]) for t in targets if t.get("season") is not None})
    first = last = None
    if len(seasons) == 1:
        episodes = [int(t["episode"]) for t in targets if t.get("episode") is not None]
        if episodes:
            first, last = min(episodes), max(episodes)
    return {"seasons": seasons, "first_episode": first, "last_episode": last}


def _work_owner(work):
    return work.get("provider"), work.get("kind"), str(work.get("source_id"))


def siblings(library, col):
    """同一部作品的全部片单（含这一张），按季排好；只有这一张时为空。

    片单按季建，片库的海报墙把同一部作品的几季合成一张海报，片单页就靠这个在几季之间切换。
    已经并进收藏片单的追更片单（见 merged_into()）也在里面，带着并进了哪张：界面不把它
    当成单独的一季。并进去的追更片单另外数出换掉了几集。
    """
    work = col["work"]
    owner = _work_owner(work)
    # 和片库列表共用解析好的片单：直接查库要翻遍每一行，片单多、磁盘忙时要等好几秒。
    cols = sorted(
        (c for c in library.listed() if _work_owner(c["work"]) == owner), key=lambda c: c["created"]
    )
    if len(cols) < 2:
        return []
    reports = {c["id"]: c["report"] for c in cols}
    found = [
        {
            "id": c["id"],
            "kind": c["kind"],
            "order": c["order"] or "aired",
            "created": c["created"],
            "work": work,
            "targets": c["targets"],
            "cancelled": c["cancelled"],
            "state": c["state"],
            **scope(c["targets"]),
        }
        for c in cols
    ]
    marks = ",".join("?" for _ in found)
    followed = following(
        library.store.all(
            f"SELECT collection_id,status FROM subscriptions WHERE collection_id IN ({marks})",
            tuple(item["id"] for item in found),
        )
    )
    merged = merged_into(found, followed)
    for item in found:
        item["merged_into"] = merged.get(item["id"])
        item["episodes"] = len(item["targets"])
        # 并进去的追更片单：几集已经换成 BD、哪几集在库里还是 WEB 版。BD 那一页的
        # 逐集状态里，这几集照 WEB 版本身的片源、字幕和入库情况显示，不算缺片。
        item["replaced"], item["web_episodes"] = (
            _web_record(reports[item["id"]]) if item["merged_into"] else (None, None)
        )

    def position(item):
        # 正片季在前，只有特别篇的排最后；同一季里先播的在前，再按建片单的先后。
        regular = [s for s in item["seasons"] if s > 0]
        return (
            regular[0] if regular else float("inf"),
            item["first_episode"] or 0,
            item["created"],
        )

    found.sort(key=position)
    hidden = ("created", "work", "targets", "cancelled", "state")
    return [{k: v for k, v in item.items() if k not in hidden} for item in found]


# BD 那一页显示 WEB 版那几集时用得上的字段：片源、字幕、入库位置。
_WEB_FIELDS = (
    "key", "tier", "revision", "release_group", "downloaded", "published", "destination",
    "subtitle_satisfied", "subtitle_published", "local_simplified", "subtitle_assumed",
    "subtitle_assumption", "subtitle_pending", "subtitle_review", "waived",
)


def _web_record(report):
    """追更片单的 (换成 BD 的集数, 还是 WEB 版、在库里的那几集)，按集号排。"""
    rows = report.get("rows")
    rows = [r for r in rows or () if isinstance(r, dict)]
    # 用户手动选了另一个 WEB 版的集也算被换掉，但那不是 BD。
    replaced = sum(
        1 for r in rows if r.get("replaced") and r.get("tier") not in {"web", "tv", "dvd", "unknown"}
    )
    on_web = []
    for row in rows:
        if not row.get("published") or row.get("replaced") or not row.get("key"):
            continue
        shown = {k: row[k] for k in _WEB_FIELDS if row.get(k) is not None}
        # 逐集标签只用选中项的来源和语言。分段视频的选中项只代表第一段。
        sub = row.get("subtitle")
        if isinstance(sub, dict) and sub.get("id") and not row.get("parts"):
            shown["subtitle"] = {k: sub[k] for k in ("id", "source", "language") if k in sub}
        on_web.append(shown)
    return replaced, sorted(on_web, key=lambda r: r["key"])
