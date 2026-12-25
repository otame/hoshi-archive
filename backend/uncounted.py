"""不计入片单的集：元数据站多列了一集、实际没有播出时，把它移出目标集。

TMDB 常在季终之后留一条没有日期、标题和片长的占位集（《弹珠汽水瓶里的千岁同学》播到
第 24 集完结，仍列着第 25 集）。留在目标集里，片单就永远差一集：片库不算就绪，追番不算
下完，自动洗版也因为 BD 包「缺集」而不收。

移出的集记在 ``decisions["uncounted"]``：``{集号: {"target": 原来的目标集, "by": "auto" | "user"}}``，
随时可以加回来。加回来过的集记在 ``decisions["counted"]``，不会再被自动移出。
片单的 ``identity`` 和 ``owner_key`` 仍按包括这些集的范围算（见 ``whole``），
在作品页再选整季时还是这一张片单。
"""

import logging

from fastapi import HTTPException

from .clock import local_time
from .release_seasons import air_date
from .storage import dump

log = logging.getLogger(__name__)


def entries(collection):
    """``{集号: {"target", "by"}}``，读不懂的旧数据当作没有。"""
    found = (collection.get("decisions") or {}).get("uncounted")
    return {
        key: entry
        for key, entry in (found if isinstance(found, dict) else {}).items()
        if isinstance(entry, dict) and isinstance(entry.get("target"), dict)
    }


def _ordered(targets):
    return sorted(targets, key=lambda t: (t.get("season") or 0, t.get("episode") or 0))


def whole(collection):
    """目标集加上不计入的集：片单当初选定的完整范围。"""
    left = entries(collection)
    targets = list(collection.get("targets") or ())
    if not left:
        return targets
    keys = {t.get("key") for t in targets}
    return _ordered([*targets, *(e["target"] for k, e in left.items() if k not in keys)])


def forget(decisions, targets):
    """这些集重新成为目标集：去掉不计入的记录，以后也不再自动移出。"""
    left = decisions.get("uncounted")
    if not isinstance(left, dict):
        return
    back = left.keys() & {t["key"] for t in targets}
    if not back:
        return
    decisions["counted"] = sorted({*(decisions.get("counted") or ()), *back})
    left = {k: v for k, v in left.items() if k not in back}
    if left:
        decisions["uncounted"] = left
    else:
        del decisions["uncounted"]


def placeholders(available, today):
    """季终已经播出、后面却还列着的集，``{集号, ...}``。

    只认 TMDB 标出的季终（``finale``）。后面有一集定了播出日期，就说明这一季还没完，
    一集都不算；没标季终时也不猜，连载中的番后面几集没有日期很常见。
    """
    seasons = {}
    for e in available or ():
        if e.get("season") and isinstance(e.get("episode"), int):
            seasons.setdefault(e["season"], []).append(e)
    found = set()
    for episodes in seasons.values():
        last = max((e["episode"] for e in episodes if e.get("finale")), default=None)
        if last is None:
            continue
        finale = next(e for e in episodes if e["episode"] == last)
        aired = air_date(finale.get("date"))
        after = [e for e in episodes if e["episode"] > last]
        if aired and aired < today and not any(e.get("date") for e in after):
            found.update(e["key"] for e in after)
    return found


def _held(library, collection):
    """已经有文件，或者正由某个下载带来的集：不能移出。"""
    from .media.ledger import library_versions
    from .tracking.service import link_keys
    from .transfers.service import list_transfers

    cid = collection["id"]
    held = {
        r["key"]
        for r in (collection.get("report") or {}).get("rows") or ()
        if any(r.get(f) for f in ("source", "downloaded", "published", "covering_transfers", "conflict"))
    }
    held.update(library_versions(library.folder, cid))
    for keys in ((collection.get("decisions") or {}).get("mappings") or {}).values():
        held.update([keys] if isinstance(keys, str) else keys)
    for transfer in list_transfers(library.folder, library.config(), cid, compact=True):
        held.update(link_keys(transfer))
    return held


def _save(library, run, collection, targets, detail):
    """写回目标集。报告里的逐集状态同时改好，页面不用等后台下一轮。"""
    from .library import progress

    cid, stamp = collection["id"], library.utcnow()
    before, total = len(collection["targets"]), len(targets)
    report = collection["report"]
    if report.get("rows"):
        rows = {r["key"]: r for r in report["rows"]}
        report["rows"] = [
            rows.get(t["key"], {"key": t["key"], "title": t.get("title"), "status": "missing"})
            for t in targets
        ]
    if report:
        report["complete"] = False  # 由后台重新核对后再定。
        report["progress"] = {**progress(total), **collection["progress"], "total": total}
    run(
        "UPDATE collections SET targets=?,decisions=?,report=?,updated=?,next_run=0 WHERE id=?",
        (dump(targets), dump(collection["decisions"]), dump(report), stamp, cid),
    )
    # 总集数是按目标集推断出来的才跟着变，用户自己填的别的数不动。
    run(
        "UPDATE subscriptions SET expected_total=?,updated=? WHERE collection_id=? AND expected_total=?",
        (total, stamp, cid, before),
    )
    library.log(run, cid, "uncounted", detail, now=stamp)


def _fresh(library, run, cid):
    row = run("SELECT * FROM collections WHERE id=? AND state<>'deleted'", (cid,)).mappings().first()
    return library.from_row(row) if row else None


def _changed(library, cid):
    library.changed.set()
    library.invalidate_reviews(cid)  # 等着核对的整季包可能就差这一集。


def _take_out(collection, keys, by):
    """把这些集移出目标集，返回剩下的目标集。"""
    left = entries(collection)
    for t in collection["targets"]:
        if t["key"] in keys:
            left[t["key"]] = {"target": t, "by": by}
    collection["decisions"]["uncounted"] = left
    return [t for t in collection["targets"] if t["key"] not in keys]


def _put_back(collection, keys, latest=None):
    """把这些集放回目标集，返回放回后的目标集。``latest`` 是元数据站现在的集表。"""
    left = entries(collection)
    back = [(latest or {}).get(k) or left[k]["target"] for k in keys]
    collection["decisions"]["uncounted"] = {k: v for k, v in left.items() if k not in keys}
    if not collection["decisions"]["uncounted"]:
        del collection["decisions"]["uncounted"]
    return _ordered([*collection["targets"], *back])


def leave_out(library, cid, key):
    """用户说这一集不存在：不再计入片单。"""
    with library.guard, library.store.tx() as run:
        c = _fresh(library, run, cid)
        if not c or c["work"].get("kind") != "tv" or key not in {t["key"] for t in c["targets"]}:
            raise HTTPException(422, "请指定该单内的目标集")
        if len(c["targets"]) < 2:
            raise HTTPException(422, "片单至少要留一集；整张不要时请删除片单")
        if key in _held(library, c):
            raise HTTPException(409, f"{key} 已有文件或下载任务，不能标为不计入")
        targets = _take_out(c, {key}, "user")
        c["decisions"]["counted"] = [k for k in c["decisions"].get("counted") or () if k != key]
        if not c["decisions"]["counted"]:
            del c["decisions"]["counted"]
        _save(library, run, c, targets, f"{key} 不再计入片单")
    _changed(library, cid)


def restore(library, cid, keys, reason=""):
    """把不计入的集加回来，以后不再自动移出。"""
    with library.guard, library.store.tx() as run:
        c = _fresh(library, run, cid)
        keys = sorted(set(keys) & entries(c).keys()) if c else []
        if not keys:
            raise HTTPException(409, "这一集已经计入片单，请刷新后查看")
        c["decisions"]["counted"] = sorted({*(c["decisions"].get("counted") or ()), *keys})
        targets = _put_back(c, keys)
        _save(library, run, c, targets, f"{'、'.join(keys)} 重新计入片单" + (f"：{reason}" if reason else ""))
    _changed(library, cid)


def reconcile(library, cid, available):
    """按元数据站最新的集表自动移出占位集；补上播出日期后自动加回来。返回加回来的集号。"""
    latest = {e["key"]: e for e in available or ()}
    empty = placeholders(available, local_time(library.clock.now()).date())
    # 先只读判断是否存在可移出/可恢复的集，无变更时不占 guard 与写事务。
    snap = library.store.one(
        "SELECT * FROM collections WHERE id=? AND state<>'deleted'", (cid,)
    )
    if not snap:
        return []
    preview = library.from_row(snap)
    if (
        preview["cancelled"]
        or preview["state"] != "active"
        or preview["work"].get("kind") != "tv"
    ):
        return []
    preview_back = [
        k for k, e in entries(preview).items()
        if e.get("by") == "auto" and k in latest and k not in empty
    ]
    if not preview_back:
        kept = set(preview["decisions"].get("counted") or ())
        if not any(
            t["key"] in empty and t["key"] not in kept for t in preview["targets"]
        ):
            return []

    with library.guard, library.store.tx() as run:
        c = _fresh(library, run, cid)
        if not c or c["cancelled"] or c["state"] != "active" or c["work"].get("kind") != "tv":
            return []
        # 站上已经删掉的集不加回来；用户自己标的由用户决定。
        back = sorted(
            k for k, e in entries(c).items()
            if e.get("by") == "auto" and k in latest and k not in empty
        )
        if back:
            _save(
                library, run, c, _put_back(c, back, latest),
                f"{'、'.join(back)} 重新计入片单：元数据站更新了这一季的播出信息",
            )
        else:
            kept = set(c["decisions"].get("counted") or ())
            tail = [t for t in c["targets"] if t["key"] in empty]
            held = _held(library, c) if tail else set()
            # 季终后面有一集真的有了文件，说明季终标错了：这一季后面的集都不动。
            wrong = {t["season"] for t in tail if t["key"] in held}
            out = {t["key"] for t in tail if t["season"] not in wrong} - kept
            if not out or len(out) == len(c["targets"]):
                return []
            _save(
                library, run, c, _take_out(c, out, "auto"),
                f"{'、'.join(sorted(out))} 不计入片单：TMDB 标出的季终已经播出，后面的集没有播出日期",
            )
    _changed(library, cid)
    return back


def _worth_checking(collection):
    """要不要为它读一次集表：有自动移出的集，或者还有没播出日期、也没入库的正片。"""
    work = collection["work"]
    if work.get("provider") != "tmdb" or work.get("kind") != "tv":
        return False
    if any(e.get("by") == "auto" for e in entries(collection).values()):
        return True
    rows = (collection.get("report") or {}).get("rows") or ()
    published = {r["key"] for r in rows if r.get("published")}
    return any(
        t.get("season") and not t.get("date") and t["key"] not in published
        for t in collection["targets"]
    )


def sweep(library, stopped):
    """逐张核对没有订阅在跑的片单；正在追更的每次轮询时已经核对过。"""
    from . import catalog  # catalog 会反过来用到下载模块。

    config = {**library.config(), "data_dir": library.folder}
    rows = library.store.all(
        """SELECT * FROM collections WHERE cancelled=0 AND state='active'
           AND id NOT IN (SELECT collection_id FROM subscriptions WHERE enabled=1)"""
    )
    for row in rows:
        if stopped.is_set():
            return
        try:
            c = library.from_row(row)
            if not _worth_checking(c):
                continue
            work = c["work"]
            available = catalog.get_episodes(
                config, work["provider"], work["kind"], str(work["source_id"]), c["order"]
            )
            reconcile(library, c["id"], available)
        except Exception as exc:  # noqa: BLE001 — 一部读不到不能挡住其他的，下一轮再试。
            log.warning("核对占位集失败（%s）：%s", type(exc).__name__, row["id"])
