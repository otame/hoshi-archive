"""自动洗版：后台定期给已入库的片单找更好的 BD 发行包，找到就下载。

这里只负责「找到并提交下载」。下载完成后由平常的入库流程接手：BD 入库时本来就会
清除同一集的旧版本（WEB 或其他组的 BD），见 ``media/replace.py``。所以洗版不会先删
旧文件——新的没放进媒体库之前，旧的一直都在。

洗版提交的下载卡住了（做种的人走了）就换下一个发行包，见 ``_stalled`` 和 ``_replace``。
标题说不清的包（VCB 的「[Fin]」「[S1-S2 Fin]」）按种子的文件清单核对：有种子文件时
提交前就核对（``_submit``），只有磁力时等下载器拿到种子信息再核对（``_unverified``），
对不上就换下一个。只换洗版自己提交、星轨添加到下载器的任务；手动开始的下载一律不动。

和追更轮询一样是独立线程，不占用 ``Library.work``，只在提交下载时短暂持有
``Library.guard``。
"""

import json
import logging
import threading
import time
import uuid
from collections import defaultdict
from itertools import batched

from .. import release_seasons
from ..background import BackgroundService
from ..catalog import metadata
from ..catalog.common import CatalogError
from ..media.ledger import active_versions, collection_library_summaries, load_ledger_evidence
from ..release_groups import credited_groups, preferred_name
from ..settings import known_media_roots
from ..storage import dump
from ..transfers import controls, search, season_pack, service
from ..transfers.client import QBittorrent, fetch_torrents
from ..transfers.sources import digest
from ..transfers.store import db as transfer_db
from ..transfers.store import load
from ..transfers.torrents import TransferError
from . import rules

log = logging.getLogger(__name__)

TICK = 60                       # 后台线程多久醒一次
CHECK_INTERVAL = 24 * 3600      # 搜过一次之后，隔多久再搜这张片单
IDLE_INTERVAL = 3600            # 暂时不需要洗的片单，隔多久再看一眼（不联网）
ERROR_INTERVAL = 2 * 3600       # 片源站都连不上时的重试间隔
SEARCH_WAIT = 90                # 等一次搜索出结果的秒数
MAX_ACTIVE = 10                 # 同时进行的洗版下载上限
MAX_TRIES = 3                   # 一次检查里最多尝试提交几个候选
# 只搜公开站。私有站下载会计入分享率，不替用户自动下。
SOURCES = ("nyaa", "dmhy")
# 还在下载、等下载器处理的任务状态；有这样的整季包时不再另找新的。
_BUSY = frozenset(
    {
        "queued",
        "submitting",
        "uncertain",
        "metadata",
        "downloading",
        "paused_remote",
        "checking",
        "waiting_files",
        "bound",
    }
)
# 下载器里出了问题、要人去处理的任务。不能当成失败：处理好之后它还会接着下，
# 这时再提交一个新的，同一季就会有两个包。
_ATTENTION = frozenset({"blocked", "conflict"})
_FAILED = frozenset({"rejected"})
_RULE_LABELS = {"web": "WEB 换成 BD", "group": "BD 换成指定压制组"}
# 洗版下载卡住了就换下一个发行包。设置「卡住多久换下一个」（``upgrade_stall_hours``）是
# 观察窗口，按下载器里实际在下的时长算（qB 的 time_active：暂停、排队、下载器没开的时间
# 都不算）。一个窗口里涨的进度按这个速度算下去，剩下的部分要 STALL_FINISH 以上才能下完，
# 就算卡住——一点没涨自然也算。只看「完全没进度」不够：2026 年 12 月那几个只有 0–4 个做种
# 的包每两天还能涨几个百分点，照那个速度要一个月才下得完。
STALL_HOURS = 48
STALL_FINISH = 7 * 24 * 3600
# 卡住时下载器里的任务状态：在下载或者在等元数据。暂停了、在校验、出了错的不算。
_STALLABLE = frozenset({"downloading", "metadata"})
# 换掉洗版下载的两种原因：(记录里的动作, 一句话原因, 换上的新下载后面的说明)。卡住的只有
# 搜到做种更多的包才换，换不了就接着下；文件清单对不上片单的包留着没用，换不了也删掉。
_SWAPS = {
    "stalled": ("upgrade_stalled", "下载很慢", "换掉了下不动的"),
    "files": ("upgrade_mismatch", "文件清单对不上片单要的集", "换掉了文件清单对不上的"),
}


def stall_window(config):
    """设置里「卡住多久换下一个」，换算成秒；0 表示不自动换。"""
    try:
        hours = int(str(config.get("upgrade_stall_hours", STALL_HOURS)).strip())
    except ValueError:
        hours = STALL_HOURS
    return max(hours, 0) * 3600


class _Stop(Exception):
    """搜索期间情况变了（关掉了洗版、手动开始了下载），这次不再提交。"""


class _Unsearchable(Exception):
    """这次没法搜：查不到有没有同名作品，或者搜索本身失败了。"""

    def __init__(self, message, searched):
        super().__init__(message)
        self.message = message
        self.searched = searched


class UpgradeScanner(BackgroundService):
    thread_name = "upgrade-scanner"
    join_timeout = 5
    failure_message = "自动洗版检查失败"
    logger = log

    def __init__(self, library):
        self.library = library
        self.wake = threading.Event()
        BackgroundService.__init__(self, wake=self.wake)
        # 一次只检查一张片单：搜索要打外站，提交要改下载记录。
        self.checking = threading.Lock()

    # ---- 线程 ----

    def _step(self):
        results = self.run_once()
        if any(r.get("searched") for r in results):
            now = self.library.clock.now()
            queued = self.library.store.one(
                """SELECT 1 FROM upgrade_watches w
                   JOIN collections c ON c.id=w.collection_id
                   WHERE w.state='queued' AND w.disabled=0 AND w.next_check_at<=?
                     AND c.state<>'deleted' AND c.cancelled=0 LIMIT 1""",
                (now,),
            )
            if queued:
                return 5
        return TICK

    def _failure_delay(self, failures):
        # 连续出错时放慢，最多隔十分钟。
        return TICK * min(1 + failures, 10)

    # ---- 状态读写 ----

    def config(self):
        return {**self.library.config(), "data_dir": self.library.folder}

    def _watch(self, cid):
        row = self.library.store.one(
            "SELECT * FROM upgrade_watches WHERE collection_id=?", (cid,)
        )
        return self._watch_from_row(cid, row)

    @staticmethod
    def _watch_from_row(cid, row):
        watch = dict(row) if row else {
            "collection_id": cid,
            "disabled": 0,
            "state": "idle",
            "message": "",
            "next_check_at": 0.0,
            "last_checked_at": 0.0,
            "tried": "[]",
            "transfer_id": None,
            "target_collection": None,
            "release_title": "",
            "progress_mark": "{}",
        }
        try:
            tried = json.loads(watch["tried"] or "[]")
        except (TypeError, ValueError):
            tried = []
        watch["tried"] = [str(t) for t in tried] if isinstance(tried, list) else []
        try:
            mark = json.loads(watch.get("progress_mark") or "{}")
        except (TypeError, ValueError):
            mark = {}
        watch["progress_mark"] = mark if isinstance(mark, dict) else {}
        return watch

    def _bump_next_check(self, cid, next_check_at):
        """仅推后到期时间，避免对空闲片单反复重写整行 JSON。"""
        with self.library.store.tx() as run:
            updated = run(
                "UPDATE upgrade_watches SET next_check_at=? WHERE collection_id=?",
                (float(next_check_at), cid),
            )
        if not updated.rowcount:
            self._save(cid, next_check_at=next_check_at)

    def _save(self, cid, **fields):
        watch = {**self._watch(cid), **fields}
        with self.library.store.tx() as run:
            run(
                """INSERT INTO upgrade_watches(
                       collection_id, disabled, state, message, next_check_at,
                       last_checked_at, tried, transfer_id, target_collection,
                       release_title, progress_mark, updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(collection_id) DO UPDATE SET
                       disabled=excluded.disabled, state=excluded.state,
                       message=excluded.message, next_check_at=excluded.next_check_at,
                       last_checked_at=excluded.last_checked_at, tried=excluded.tried,
                       transfer_id=excluded.transfer_id,
                       target_collection=excluded.target_collection,
                       release_title=excluded.release_title,
                       progress_mark=excluded.progress_mark, updated=excluded.updated""",
                (
                    cid,
                    int(bool(watch["disabled"])),
                    watch["state"],
                    watch["message"],
                    float(watch["next_check_at"] or 0),
                    float(watch["last_checked_at"] or 0),
                    dump(watch["tried"][-200:]),
                    watch["transfer_id"],
                    watch["target_collection"],
                    watch["release_title"] or "",
                    dump(watch["progress_mark"] or {}),
                    self.library.utcnow(),
                ),
            )
        return watch

    def set_disabled(self, cid, disabled):
        self.library.collection(cid)
        self._save(cid, disabled=int(bool(disabled)), next_check_at=0.0)
        self.wake.set()

    def request(self, cid=None):
        """尽快重新检查一张片单（或全部片单）。"""
        if cid is None:
            with self.library.store.tx() as run:
                run("UPDATE upgrade_watches SET next_check_at=0 WHERE state<>'queued'")
        else:
            self.library.collection(cid)
            watch = self._watch(cid)
            if watch["state"] == "submitted":
                # 下载还在进行：只提前复查，不丢掉对这次下载的跟踪。
                self._save(cid, next_check_at=0.0)
            else:
                self._save(
                    cid, state="queued", message="已排队，马上检查", next_check_at=0.0
                )
        self.wake.set()

    # ---- 判断（不联网） ----

    def _transfers(self, config, cids):
        """这些片单名下的整季包和单集任务。"""
        found = {}
        for cid in cids:
            for row in service.list_transfers(self.library.folder, config, cid):
                found[row["id"]] = row
        return found

    def _overview_transfers(self, config, owners):
        """总览只读判断所需的字段，不把每个下载的种子文件读进内存。"""
        found = defaultdict(dict)
        if not owners:
            return found
        with transfer_db(self.library.folder, config.get("mode")) as conn:
            for chunk in batched(owners, 400, strict=False):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""SELECT l.collection, l.role AS link_role, l.target_keys AS link_target_keys,
                               t.id, t.title, t.status, t.message, t.client, j.kind AS cloud_kind,
                               h.transfer_id IS NOT NULL AS held,
                               CASE WHEN h.transfer_id IS NOT NULL THEN t.id IN (
                                   SELECT transfer_id FROM links GROUP BY transfer_id HAVING count(*) > 1
                               ) END AS shared
                        FROM links l JOIN transfers t ON t.id=l.transfer_id
                        LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
                        LEFT JOIN season_metadata_holds h ON h.transfer_id=t.id
                        WHERE l.collection IN ({marks}) AND l.role IN ('pack', 'episode')""",
                    chunk,
                )
                for row in rows:
                    found[row["collection"]][row["id"]] = dict(row)
        return found

    def _coverage(self, owners, installed=None):
        """各片单已入库的版本，以及每个下载任务换上了哪几集。"""
        versions = {
            owner: active_versions(self.library.folder, owner)
            if installed is None else installed.get(owner, {})
            for owner in owners
        }
        cover = defaultdict(set)
        for found in versions.values():
            for key, version in found.items():
                cover[str(version.get("transfer_id") or "")].add(key)
        return versions, cover

    def _held(self, config, ids):
        """因为文件清单对不上整季、停在下载器里等人核对的任务。"""
        ids = sorted(i for i in ids if i)
        if not ids:
            return set()
        marks = ",".join("?" for _ in ids)
        with transfer_db(self.library.folder, config.get("mode")) as conn:
            rows = conn.execute(
                f"SELECT transfer_id FROM season_metadata_holds WHERE transfer_id IN ({marks})",
                ids,
            ).fetchall()
        return {r["transfer_id"] for r in rows}

    @staticmethod
    def _pending(transfers, cover):
        """单集下载完成到入库之间也要等，避免 BD 和 WEB 同时写入。"""
        installed = set().union(*cover.values())
        return any(
            not cover.get(tid) and (
                row["status"] in _BUSY | _ATTENTION
                or (
                    row.get("link_role") == "episode"
                    and row["status"] == "ready"
                    and bool(set(load(row.get("link_target_keys") or "[]")) - installed)
                )
            )
            for tid, row in transfers.items()
        )

    def _selection(self, collection, work=None):
        work = work or collection["work"]
        return {
            "work": work,
            "order": collection["order"],
            "targets": collection["targets"],
            "policy": {
                **(collection.get("policy") or {}),
                "season_pack": work["kind"] == "tv",
            },
            "link_source": collection.get("link_source"),
        }

    def _still_tracking(self, cid, subscriptions):
        row = subscriptions.get(cid) if subscriptions is not None else self.library.store.one(
            "SELECT enabled, status FROM subscriptions WHERE collection_id=?", (cid,)
        )
        return bool(row and row["enabled"] and row["status"] in ("active", "error"))

    def _progress(self, config, watch, row, got, wanted, title):
        """上次洗版提交的下载还没换完：现在卡在哪一步。返回 (说明, 要不要人处理)。"""
        held = row["held"] if "held" in row else row["id"] in self._held(config, {row["id"]})
        if held:
            if row["status"] == "metadata":
                # 只有磁力的整季包先停在拿种子信息这一步，等核对文件清单；还不是要人处理的事。
                return f"洗版下载在等种子信息：{title}", False
            if self._verifiable(config, watch, row):
                return f"洗版下载在核对种子的文件清单，对不上片单的集就换下一个：{title}", False
            return f"洗版下载的发行包需要你核对文件：{title}", True
        if row["status"] in _ATTENTION:
            return "洗版下载需要你处理：" + (row.get("message") or title), True
        if got:
            return f"洗版的新版本已入库 {len(got)}/{len(wanted)} 集，其余的还在入库或等你处理", False
        if row["status"] == "paused_remote":
            return f"洗版下载已在下载器暂停：{title}", False
        note = self._note(watch)
        return f"洗版下载进行中：{title}" + (f"（{note}）" if note else ""), False

    @staticmethod
    def _note(watch):
        """洗版下载的补充说明：为什么换成了它，或者为什么慢也没换。"""
        mark = watch["progress_mark"]
        if mark.get("transfer") not in (None, watch.get("transfer_id")):
            return ""
        if mark.get("note"):
            return mark["note"]
        if mark.get("replaced"):
            swapped = _SWAPS.get(mark.get("swapped"), _SWAPS["stalled"])[2]
            return f"{swapped} {mark['replaced']}"
        return ""

    def assess(self, collection, config=None, watch=None, ignore=None):
        """这张片单现在的洗版状况。不联网，可以随页面刷新反复调用。

        ``ignore``：当这个下载已经不在了来判断（卡住的洗版下载换掉之前，先看换不换得了）。
        """
        config = config or self.config()
        watch = watch or self._watch(collection["id"])
        state, owners = self._prepare(collection, config, watch)
        if not owners:
            return state
        transfers = self._transfers(config, owners)
        transfers.pop(ignore, None)
        versions, cover = self._coverage(owners)
        return self._evaluate(collection, config, state, transfers, versions, cover, ignore=ignore)

    @staticmethod
    def _owners(collection, target):
        owners = {collection["id"]}
        if target:
            owners.add(target["id"])
        return owners

    def _prepare(self, collection, config, watch, *, subscriptions=None, index=None):
        """先排除不需要查下载与入库记录的片单，再确定接收 BD 的片单。"""
        result = {
            "want": None,
            "reason": "",
            "busy": False,
            "attention": False,
            "target": None,
            "watch": watch,
            "settled": None,
        }
        if not rules.enabled(config):
            result["reason"] = "自动洗版没有开启"
            return result, ()
        if watch["disabled"]:
            result["reason"] = "这张片单已关闭自动洗版"
            return result, ()
        if collection.get("cancelled") or collection.get("state") != "active":
            result["reason"] = "片单已停止或暂停"
            return result, ()
        try:
            rules.target_season(collection)
        except ValueError as exc:
            result["reason"] = str(exc)
            return result, ()
        if self._still_tracking(collection["id"], subscriptions):
            result["reason"] = "还在追更，完结后再洗版"
            return result, ()
        if watch["state"] == "partial":
            # 上次只换上了一部分：自动再下一个整季包会把刚换好的也换掉，等人处理。
            result["reason"], result["attention"] = watch["message"], True
            return result, ()

        target = self.library.find_equivalent(
            **self._selection(collection), config=config, index=index
        )
        result["target"] = target
        if target and (target.get("cancelled") or target.get("state") != "active"):
            result["reason"] = "接收 BD 的片单已停止或暂停"
            return result, ()
        return result, self._owners(collection, target)

    def _evaluate(
        self, collection, config, result, transfers, versions, cover, *, ignore=None, summary=None
    ):
        cid = collection["id"]
        watch = result["watch"]
        installed = versions[cid]
        wanted_keys = {t["key"] for t in collection["targets"]}

        # 上一次洗版提交的下载：换完了、败了，还是仍在进行。
        mine = watch.get("transfer_id")
        if watch["state"] == "submitted" and mine and mine != ignore:
            row = transfers.get(mine)
            got = cover.get(mine, set()) & wanted_keys
            title = watch["release_title"] or "BD 版"
            if row is None:
                # 在片单里移除了，或者片单删掉了：这个包不会再自动挑（记在 tried 里）。
                result["settled"] = ("error", "上次洗版的下载已经移除，没有换上新版本")
            elif row["status"] in _FAILED:
                result["settled"] = (
                    "error",
                    "上次洗版的下载没有成功：" + (row.get("message") or "下载器拒绝了任务"),
                )
            elif got >= wanted_keys:
                result["settled"] = ("done", "已换成 " + title)
            elif row["status"] == "retired":
                result["settled"] = (
                    (
                        "partial",
                        f"上次洗版的 {title} 只换上了 {len(got)}/{len(wanted_keys)} 集，"
                        "剩下的请在片单里处理，处理好后点「立即检查」",
                    )
                    if got
                    else ("error", "上次洗版的下载已经移除，没有换上新版本")
                )
            else:
                result["busy"] = True
                result["transfer"] = None if got else row
                result["reason"], result["attention"] = self._progress(
                    config, watch, row, got, wanted_keys, title,
                )
                return result
            if result["settled"][0] == "partial":
                result["reason"], result["attention"] = result["settled"][1], True
                return result
        if self._pending(transfers, cover):
            result["busy"] = True
            result["reason"] = "已有下载任务在进行或等待处理"
            return result

        if summary is None:
            summary = collection_library_summaries(
                self.library.folder, [collection], roots=known_media_roots(config)
            )[cid]
            result["known"] = {
                digest("p:" + h)
                for row in transfers.values()
                for h in load(row["hashes"] or "[]")
            }
        tiers = {
            key: tier
            for key, tier in (summary.get("episode_tiers") or {}).items()
            if key in wanted_keys
        }
        groups = {}
        for key in tiers:
            version = installed.get(key) or {}
            names = {version.get("release_group") or ""}
            row = transfers.get(str(version.get("transfer_id") or ""))
            if row:
                names.update(credited_groups(row["title"] or ""))
            groups[key] = {preferred_name(n) for n in names if n}
        result["want"], result["reason"] = rules.wanted(config, tiers, groups)
        return result

    def describe_all(self, config):
        """本次总览共用一次读取。检查、提交和替换下载始终另查实时状态。"""
        library = self.library
        index = library.listed_by_identity()
        watches = {r["collection_id"]: r for r in library.store.all("SELECT * FROM upgrade_watches")}
        subscriptions = {
            r["collection_id"]: r
            for r in library.store.all("SELECT collection_id, enabled, status FROM subscriptions")
        }
        states = []
        ready = []
        owners = set()
        for col in index.values():
            if col["cancelled"]:
                continue
            cid = col["id"]
            watch = self._watch_from_row(cid, watches.get(cid))
            state, ids = self._prepare(col, config, watch, subscriptions=subscriptions, index=index)
            states.append((col, state, ids))
            if ids:
                ready.append(col)
                owners.update(ids)

        transfers = self._overview_transfers(config, owners)
        evidence = load_ledger_evidence(library.folder, owners)
        summaries = collection_library_summaries(
            library.folder, ready, roots=known_media_roots(config), evidence=evidence
        )
        for col, state, ids in states:
            if ids:
                linked = {tid: row for cid in ids for tid, row in transfers[cid].items()}
                versions, cover = self._coverage(ids, evidence.installed)
                self._evaluate(col, config, state, linked, versions, cover, summary=summaries[col["id"]])
            yield col, self._description(config, state)

    def describe(self, collection, config=None):
        """片单页上显示的洗版状态。"""
        config = config or self.config()
        return self._description(config, self.assess(collection, config))

    def needing_attention(self):
        """洗版做到一半、要人处理的片单和原因。导航每隔十几秒问一次，只核对可能需要处理的那几张。"""
        config = self.config()
        if not rules.enabled(config):
            return []
        rows = self.library.store.all(
            "SELECT collection_id FROM upgrade_watches "
            "WHERE disabled=0 AND state IN ('submitted','partial')"
        )
        collections = {c["id"]: c for c in self.library.listed()} if rows else {}
        found = []
        for cid in (r["collection_id"] for r in rows):
            if cid in collections and not collections[cid]["cancelled"]:
                state = self.assess(collections[cid], config)
                if state["attention"]:
                    found.append((cid, state["reason"]))
        return found

    @staticmethod
    def _description(config, state):
        watch = state["watch"]
        want = state["want"]
        status, message = watch["state"], watch["message"]
        if state["settled"]:
            status, message = state["settled"]
        # 页面上的一句话：正在做什么，或者为什么现在不洗。
        if state["busy"] or not rules.enabled(config) or watch["disabled"]:
            text = state["reason"]
        elif want:
            label = _RULE_LABELS[want["rule"]]
            if status == "done" and message:
                # 上一轮已经换过一次（比如 WEB 换成了 BD），现在在等更靠前的压制组。
                text = f"{message}；{label}：等待下一次检查"
            else:
                text = message or f"{label}：等待下一次检查"
        else:
            text = message if status == "done" and message else state["reason"]
        return {
            "text": text,
            "enabled": rules.enabled(config),
            "disabled": bool(watch["disabled"]),
            "rule": want["rule"] if want else None,
            "rule_label": _RULE_LABELS.get(want["rule"]) if want else None,
            "accept": want["accept"] if want else None,
            "busy": state["busy"],
            "attention": state["attention"],
            "reason": state["reason"],
            "state": status,
            "message": message,
            "release_title": watch["release_title"] or "",
            "target_collection": watch["target_collection"],
            "last_checked_at": float(watch["last_checked_at"] or 0),
            "next_check_at": float(watch["next_check_at"] or 0),
        }

    # ---- 搜索与提交 ----

    def _work(self, collection, config):
        """补上最新的别名和英文名：标题核对靠它们。"""
        work = collection["work"]
        try:
            fresh = metadata.get_work(
                config, work["provider"], work["kind"], work["source_id"]
            )
        except (CatalogError, KeyError, ValueError):
            return work
        merged = {**work}
        for key in ("english_title", "romanized_titles", "aliases", "original_title"):
            if fresh.get(key) and not merged.get(key):
                merged[key] = fresh[key]
        if fresh.get("aliases"):
            merged["aliases"] = list(
                dict.fromkeys([*(work.get("aliases") or []), *fresh["aliases"]])
            )
        return merged

    def _has_namesake(self, work, config):
        """元数据里有没有和这部同名的另一部作品（重制版、同名旧作）；线上结果缓存 7 天。"""
        queries = list(dict.fromkeys(
            q for q in (work.get("original_title"), work.get("title")) if q
        ))
        if not queries:
            return False

        def compute():
            for query in queries:
                found = metadata.search_works(config, work["provider"], query, work["kind"])
                if any(rules.namesake(work, other) for other in found):
                    return True
            return False

        if config.get("mode") == "live" and config.get("data_dir"):
            key = [
                "upgrade:namesake-v1",
                work.get("provider"),
                work.get("kind"),
                str(work.get("source_id") or ""),
                queries,
            ]
            return bool(metadata.memo(config, key, compute, ttl=7 * 86400))
        return compute()

    def _season_size(self, collection, config):
        """这一季实际有几集；查不到时返回 ``None``。"""
        season = rules.target_season(collection)
        work = collection["work"]
        if season is None:
            return None
        try:
            episodes = metadata.get_episodes(
                config, work["provider"], work["kind"], work["source_id"], collection["order"]
            )
        except (CatalogError, ValueError):
            return None
        return sum(1 for e in episodes if e.get("season") == season) or None

    def _search(self, context, config):
        root = self.library.folder
        result = search.start(root, config, context, {"sources": list(SOURCES)})
        deadline = time.monotonic() + SEARCH_WAIT
        while result["status"] != "done" and time.monotonic() < deadline:
            if self.stopped.is_set():
                break
            remaining = max(0.0, deadline - time.monotonic())
            if search.wait(result["id"], timeout=min(0.5, remaining)):
                result = search.get(root, config, result["id"], context)
                if result["status"] == "done":
                    break
            elif not self.stopped.is_set():
                result = search.get(root, config, result["id"], context)
        failed = [
            s for s in result["sources"] if s["status"] not in {"ok", "empty", "partial"}
        ]
        return result["items"], len(failed) == len(result["sources"])

    def _submit(self, collection, selection, context, item, config, replace=None):
        """提交一个发行包。若需替换卡住的洗版下载，删除前后各核对一次片单。

        ``replace["removed"]`` 记着删没删：删掉之后提交失败，下一个候选不用再删。
        """
        root = self.library.folder
        cid = collection["id"]
        origins = [o for o in item["origins"] if o.get("source") in SOURCES]
        if item.get("verify_files"):
            # 要按文件核对的包先用种子文件：提交之前就看得到文件清单。
            origins.sort(key=lambda o: str(o.get("_download") or "").startswith("magnet:"))
        if not origins:
            raise TransferError("ORIGIN_MISSING", "没有可用的公开下载来源", 404)
        origin = origins[0]
        payload = {
            "release_id": item["id"],
            "origin_id": origin["id"],
            "idempotency_key": f"upgrade:{item['id']}:{origin['id']}",
            "confirm_season_pack": False,
        }
        # 取种子文件要联网，放在锁外面做。
        prepared = service.prepare(root, config, context, payload)
        torrent = prepared[0]
        if item.get("verify_files") and torrent.raw:
            if not rules.files_cover(torrent.video_paths, context, release=item["title"]):
                raise TransferError("FILES_MISMATCH", "种子的文件清单对不上片单要的集", 422)
            # 文件清单核对过了：替人确认整季，下载器拿到种子后不用再停下等人。
            payload["confirm_season_pack"] = True
            item["files_checked"] = True

        swap = replace if replace and not replace["removed"] else None

        def checked_target():
            fresh = self.library.collection(cid)
            if fresh.get("cancelled") or fresh.get("state") != "active":
                raise _Stop("片单已停止或暂停")
            # 搜索要等一会儿，这期间可能关掉了洗版，或者手动开始了下载。
            watch = self._watch(cid)
            if watch["disabled"] or not rules.enabled(self.config()):
                raise _Stop("自动洗版已关闭")
            if swap and (
                watch["state"] != "submitted" or watch["transfer_id"] != swap["id"]
            ):
                raise _Stop("洗版状态已经变了")
            target = self.library.find_equivalent(**selection)
            owners = self._owners(fresh, target)
            transfers = self._transfers(config, owners)
            if swap:
                transfers.pop(swap["id"], None)
            if self._pending(transfers, self._coverage(owners)[1]):
                raise _Stop("已有下载任务在进行或等待处理")
            return target

        if swap:
            with self.library.guard:
                checked_target()
            self._remove(swap)
        with self.library.guard:
            target = checked_target()
            if not target:
                target = self.library.create(**selection)
            transfer = service.submit(
                root, config, target, payload, search_scope=context, prepared=prepared
            )
        self.library.wake_transfer(target["id"], transfer.get("status"))
        return target, transfer

    def _remove(self, bad):
        """已核对洗版状态。等待下载器时让出片库锁。"""
        try:
            controls.remove(self.library, bad["target"], bad["id"])
        except TransferError as exc:
            raise _Stop("删除原来的下载时出错：" + exc.message) from exc
        bad["removed"] = True
        self.library.wake(bad["target"])

    def _drop(self, cid, bad):
        """只删掉要换掉的洗版下载，不提交新的（文件清单对不上、又没有别的包可换）。"""
        with self.library.guard:
            watch = self._watch(cid)
            if watch["disabled"] or not rules.enabled(self.config()):
                raise _Stop("自动洗版已关闭")
            if watch["state"] != "submitted" or watch["transfer_id"] != bad["id"]:
                raise _Stop("洗版状态已经变了")
        self._remove(bad)

    @staticmethod
    def _mark(transfer, item, **extra):
        """新提交的洗版下载的 ``progress_mark``：要不要等种子信息到了再核对文件清单。"""
        verify = bool(item.get("verify_files")) and not item.get("files_checked")
        return {"transfer": transfer["id"], **({"verify": True} if verify else {}), **extra}

    def _find(self, collection, config, want, skip):
        """搜一次，返回 ``(selection, context, items, unreachable, candidates)``。

        分不清有没有同名作品、或者搜索失败时抛 ``_Unsearchable``。
        """
        work = self._work(collection, config)
        try:
            require_year = self._has_namesake(work, config)
        except (CatalogError, ValueError) as exc:
            # 分不清有没有同名作品时不冒险下载。
            raise _Unsearchable("查不到有没有同名作品，稍后重试", False) from exc
        selection = self._selection(collection, work)
        # 元数据站把续作并进同一季时，发行包把后一段叫作「S2」。和手动搜索一样带上切好
        # 的几段：搜索会多搜「S2」「第二季」，规则认得出这样的包，下载完也按这一段对集。
        scope = release_seasons.with_parts(self.library.folder, config, selection)
        context = {**scope, "id": "upgrade-" + uuid.uuid4().hex}
        try:
            items, unreachable = self._search(context, config)
        except TransferError as exc:
            raise _Unsearchable("搜索失败：" + exc.message, True) from exc
        candidates = rules.pick(
            items,
            context,
            accept=want["accept"],
            prefer=want["prefer"],
            config=config,
            skip=skip,
            require_year=require_year,
            season_size=self._season_size(collection, config),
            files=True,
        )
        return selection, context, items, unreachable, candidates

    def check(self, cid):
        """检查一张片单：需要洗版就搜索，找到合适的发行包就提交下载。"""
        with self.checking:
            return self._check(cid)

    def _check(self, cid):
        collection = self.library.collection(cid)
        config = self.config()
        now = self.library.clock.now()
        watch = self._watch(cid)
        state = self.assess(collection, config, watch)
        if state["settled"]:
            status, message = state["settled"]
            watch = self._save(
                cid, state=status, message=message, transfer_id=None, progress_mark={}
            )
        if state.get("busy") and watch["state"] == "submitted":
            shared_torrent = None
            fetched_torrent = False
            row = state.get("transfer")
            if row is not None and self._verifiable(config, watch, row):
                try:
                    shared_torrent = self._torrent(config, row)
                    fetched_torrent = True
                except TransferError:
                    shared_torrent = None
                    fetched_torrent = True
            bad = self._unverified(
                cid, config, watch, state, found=shared_torrent, fetched=fetched_torrent
            )
            if not bad:
                # 核对通过时去掉了 ``verify``：重新读，免得计时又把它写回去。
                watch = self._watch(cid)
                bad = self._stalled(
                    cid, config, watch, state, found=shared_torrent, fetched=fetched_torrent
                )
            if bad:
                return self._replace(collection, config, watch, bad, now)
        want = state["want"]
        if not want:
            # 磁力正等待元数据以核对文件清单时 60s 复核，避免干等 1 小时或 24 小时。
            delay = (
                60
                if (
                    state.get("busy")
                    and watch["state"] == "submitted"
                    and watch["progress_mark"].get("verify")
                )
                else IDLE_INTERVAL
            )
            if watch["state"] == "queued":
                self._save(cid, state="idle", message=state["reason"], next_check_at=now + delay)
            else:
                self._bump_next_check(cid, now + delay)
            return {"collection_id": cid, "searched": False, "reason": state["reason"]}
        if self._active_count(config, exclude=cid) >= MAX_ACTIVE:
            reason = f"同时最多 {MAX_ACTIVE} 个洗版下载，排队等前面的下完"
            self._save(cid, state="waiting", message=reason, next_check_at=now + IDLE_INTERVAL)
            return {"collection_id": cid, "searched": False, "reason": reason}

        label = _RULE_LABELS[want["rule"]]
        try:
            selection, context, items, unreachable, candidates = self._find(
                collection, config, want, {*watch["tried"], *state.get("known", ())}
            )
        except _Unsearchable as exc:
            self._save(
                cid,
                state="error",
                message=exc.message,
                last_checked_at=now,
                next_check_at=now + ERROR_INTERVAL,
            )
            return {"collection_id": cid, "searched": exc.searched, "submitted": False}
        tried = list(watch["tried"])
        failure = ""
        for item in candidates[:MAX_TRIES]:
            try:
                target, transfer = self._submit(
                    collection, selection, context, item, config
                )
            except _Stop as exc:
                self._save(
                    cid,
                    state="idle",
                    message=str(exc),
                    tried=tried,
                    last_checked_at=now,
                    next_check_at=now + IDLE_INTERVAL,
                )
                return {"collection_id": cid, "searched": True, "submitted": False}
            except TransferError as exc:
                tried.append(item["id"])
                failure = exc.message
                continue
            tried.append(item["id"])
            mark = self._mark(transfer, item)
            next_due = now + (60 if mark.get("verify") else IDLE_INTERVAL)
            self._save(
                cid,
                state="submitted",
                message=f"{label}：已找到发行包并开始下载",
                tried=tried,
                transfer_id=transfer["id"],
                target_collection=target["id"],
                release_title=item["title"],
                progress_mark=mark,
                last_checked_at=now,
                next_check_at=next_due,
            )
            self.library.record_activity(
                "upgrade_hit", f"{label} · {item['title']}", cid
            )
            return {
                "collection_id": cid,
                "searched": True,
                "submitted": True,
                "transfer_id": transfer["id"],
                "target_collection": target["id"],
                "title": item["title"],
            }
        if failure:
            status, message = "error", "找到的发行包没能提交下载：" + failure
        elif unreachable and not items:
            status, message = "error", "片源站暂时连不上，稍后重试"
        else:
            status, message = "idle", f"{label}：还没有找到合适的发行包"
        self._save(
            cid,
            state=status,
            message=message,
            tried=tried,
            last_checked_at=now,
            next_check_at=now
            + (ERROR_INTERVAL if unreachable and not items else CHECK_INTERVAL),
        )
        return {"collection_id": cid, "searched": True, "submitted": False}

    # ---- 换掉洗版下载：卡住了，或者文件清单对不上 ----

    def _torrent(self, config, row):
        """洗版下载在 qB 里的任务。只认星轨添加的（带着这个下载的标签）；没有时返回 ``None``。"""
        if config.get("mode") != "live" or row["client"] != service.client_key(config):
            return None
        hashes = load(row["hashes"] or "[]")
        qb = QBittorrent(config)
        return controls.owned_remote(row, fetch_torrents(qb, hashes or None))

    def _files(self, config, found):
        """qB 里这个任务会下载的文件（优先级 0、不下载的不算），和轮询入库时同一套读法。"""
        return service._selected_names(QBittorrent(config).files(found["hash"]))

    def _shared(self, config, tid):
        """这个下载是不是还挂在别的片单上（别人也在用，不能删）。"""
        with transfer_db(self.library.folder, config.get("mode")) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM links WHERE transfer_id=?", (tid,)
            ).fetchone()[0]
        return count != 1

    def _mine(self, config, watch, row):
        """``row`` 是洗版自己提交、只挂在这张片单上、还在 qB 里的下载。"""
        return (
            row is not None
            and row["id"] == watch["transfer_id"]
            and not row.get("cloud_kind")
            and not (row["shared"] if "shared" in row else self._shared(config, row["id"]))
        )

    def _verifiable(self, config, watch, row):
        """这个洗版下载标着要核对文件清单，而且扫描器自己核对得了。

        和别的片单共用、转到 115、换了下载器的核对不了：那就照旧停着等人处理，
        状态里不能说扫描器在核对。
        """
        mark = watch["progress_mark"]
        return (
            bool(mark.get("verify"))
            and mark.get("transfer") in (None, watch["transfer_id"])
            and row["client"] == service.client_key(config)
            and self._mine(config, watch, row)
        )

    def _bad(self, kind, cid, watch, row, how, mark):
        return {
            "kind": kind,
            "id": row["id"],
            "target": watch["target_collection"] or cid,
            "hashes": load(row["hashes"] or "[]"),
            "title": watch["release_title"] or row["title"] or "上次的发行包",
            "how": how,
            "mark": mark,
            "removed": False,
        }

    def _unverified(self, cid, config, watch, state, *, found=None, fetched=False):
        """标题说不清、只有磁力的洗版下载：种子信息到了就核对文件清单。

        对得上片单要的每一集：替人确认整季，接着下。对不上：返回要换掉的下载。
        种子信息还没到、或者下载器连不上时返回 ``None``，下次再看。
        """
        mark = watch["progress_mark"]
        row = state.get("transfer")
        if row is None or not self._verifiable(config, watch, row):
            return None
        try:
            if not fetched:
                found = self._torrent(config, row)
            names = self._files(config, found) if found else []
        except TransferError:
            return None
        videos = [name for name in names if season_pack.is_video(name)]
        if not videos:
            return None
        target = self.library.collection(watch["target_collection"] or cid)
        scope = service._pack_scope(row, target)
        title = watch["release_title"] or row["title"] or ""
        checked = {k: v for k, v in mark.items() if k != "verify"}
        if rules.files_cover(videos, scope, release=title):
            try:
                service.confirm_manifest(self.library.folder, config, target, row["id"])
            except TransferError:
                pass  # 片单停了之类：确认不了也不要紧，文件清单对得上时下载器本来就会接着下
            self._save(cid, progress_mark=checked)
            self.library.wake(target["id"])
            return None
        wanted = {t["episode"] for t in scope.get("targets") or []}
        got = len(wanted & season_pack.covered_episodes(videos, scope, release=title))
        how = f"的文件清单只对得上片单 {got}/{len(wanted)} 集"
        return self._bad("files", cid, watch, row, how, mark)

    def _stalled(self, cid, config, watch, state, *, found=None, fetched=False):
        """上次洗版提交的下载是不是卡住了。卡住时返回要换掉的下载，没卡住返回 ``None``。

        每看一次就记下下载器里的进度和活动时长（``progress_mark``）；涨得够快就从现在起
        重新计时。只看洗版自己提交（``transfer_id``）、星轨添加到 qB、没有别的片单在用的
        任务：手动开始的下载、走网盘的下载、暂停的和等人处理的都不碰。
        """
        window = stall_window(config)
        row = state.get("transfer")
        if (
            not window
            or state["attention"]
            or not self._mine(config, watch, row)
            or row["status"] not in _STALLABLE
        ):
            return None
        try:
            if not fetched:
                found = self._torrent(config, row)
            if found is None:
                return None
            status, completed, total = service.remote_progress(found)
        except TransferError:
            return None  # 下载器连不上：这次不判断
        active = found.get("time_active")
        if (
            status not in _STALLABLE
            # 在 qB 里排队等别的任务下完：不算它下不动。
            or str(found.get("state", "")).startswith("queued")
            or not isinstance(active, int | float)
            or isinstance(active, bool)
        ):
            return None
        # 还没拿到元数据时 qB 报的大小是 0 或 -1。
        completed = max(completed, 0) if isinstance(completed, int) else 0
        mark = watch["progress_mark"]
        here = {
            "transfer": row["id"],
            "completed": completed,
            "active": float(active),
            **{key: mark[key] for key in ("replaced", "swapped", "verify") if mark.get(key)},
        }
        restart = (
            mark.get("transfer") not in (None, row["id"])
            or not isinstance(mark.get("active"), int | float)
            or not isinstance(mark.get("completed"), int)
            # 下载器重新添加或重新校验过这个任务：从现在起重新计时。
            or active < mark["active"]
            or completed < mark["completed"]
        )
        if restart:
            self._save(cid, progress_mark=here)
            return None
        elapsed = active - mark["active"]
        if elapsed < window:
            return None
        gained = completed - mark["completed"]
        left = total - completed if isinstance(total, int) and total > 0 else None
        if gained > 0 and (left is None or left * elapsed <= gained * STALL_FINISH):
            self._save(cid, progress_mark=here)  # 涨得够快，重新计时
            return None
        hours = round(elapsed / 3600)
        if left is None or not total:
            how = f"下载器里下了 {hours} 小时还没拿到数据"
        else:
            before, after = mark["completed"] / total, completed / total
            how = f"下载器里下了 {hours} 小时只从 {before:.1%} 到 {after:.1%}"
        return self._bad("stalled", cid, watch, row, how, here)

    def _replace(self, collection, config, watch, bad, now):
        """换掉洗版下载 ``bad``（见 ``_SWAPS``）：搜下一个发行包，删掉旧的、提交新的。

        卡住的只有搜到做种更多的包才换，换不了就接着下；文件清单对不上的包留着没用，
        搜不到别的也删掉。
        """
        cid = collection["id"]
        old, kind = bad["title"], bad["kind"]
        action, why, _ = _SWAPS[kind]
        result = {"collection_id": cid, "searched": False, "submitted": False}

        def wait(note, delay=IDLE_INTERVAL, restart=True):
            """先不换。``restart``：卡住的从现在起重新计时，过一个窗口再看。"""
            mark = bad["mark"] if restart else watch["progress_mark"]
            self._save(
                cid,
                progress_mark={**mark, "note": note},
                last_checked_at=now,
                next_check_at=now + delay,
            )
            return {**result, "reason": note}

        state = self.assess(collection, config, watch, ignore=bad["id"])
        want = state["want"]
        if not want:
            return wait(f"{why}，现在换不了：" + state["reason"])
        label = _RULE_LABELS[want["rule"]]
        mine = {digest("p:" + h) for h in bad["hashes"]}
        try:
            selection, context, items, _, candidates = self._find(
                collection, config, want, {*watch["tried"], *state.get("known", ()), *mine}
            )
        except _Unsearchable as exc:
            result["searched"] = exc.searched
            return wait(f"{why}，想换一个但{exc.message}", ERROR_INTERVAL, restart=False)
        result["searched"] = True
        if kind == "stalled":
            # 换过去的包要比卡住的这个做种多，而且自己不能也是做种太少的。
            seeded = max((i.get("seeders") or 0 for i in items if i["id"] in mine), default=0)
            floor = max(rules.FEW_SEEDERS, seeded + 1)
            candidates = [i for i in candidates if (i.get("seeders") or 0) >= floor]
            if not candidates:
                return wait("下载很慢，但没有找到做种更多的发行包，先接着下")
        tried = list(watch["tried"])
        failure = ""
        for item in candidates[:MAX_TRIES]:
            try:
                target, transfer = self._submit(
                    collection, selection, context, item, config, replace=bad
                )
            except _Stop as exc:
                if not bad["removed"]:
                    return wait(f"{why}，想换一个但{exc}", restart=False)
                failure = str(exc)
                break
            except TransferError as exc:
                tried.append(item["id"])
                failure = exc.message
                continue
            tried.append(item["id"])
            mark = self._mark(transfer, item, replaced=old, swapped=kind)
            next_due = now + (60 if mark.get("verify") else IDLE_INTERVAL)
            self._save(
                cid,
                state="submitted",
                message=f"{label}：{old} {why}，已换成这个发行包",
                tried=tried,
                transfer_id=transfer["id"],
                target_collection=target["id"],
                release_title=item["title"],
                progress_mark=mark,
                last_checked_at=now,
                next_check_at=next_due,
            )
            self.library.record_activity(
                action, f"{old} {bad['how']}，已删除 · 换成 {item['title']}", cid
            )
            return {
                **result,
                "submitted": True,
                "replaced": bad["id"],
                "transfer_id": transfer["id"],
                "target_collection": target["id"],
                "title": item["title"],
            }
        if not bad["removed"] and kind == "files":
            try:
                self._drop(cid, bad)
            except _Stop as exc:
                return wait(f"{why}，{exc}", restart=False)
        if not bad["removed"]:
            return wait(f"下载很慢，想换一个但找到的发行包没能提交下载：{failure}")
        if failure:
            status, message = "error", f"{old} {bad['how']}，已删除；找到的发行包没能提交下载：{failure}"
        else:
            status, message = "idle", f"{old} {bad['how']}，已删除；{label}：还没有找到其他合适的发行包"
        self._save(
            cid,
            state=status,
            message=message,
            tried=tried,
            transfer_id=None,
            progress_mark={},
            last_checked_at=now,
            next_check_at=now + (ERROR_INTERVAL if failure else CHECK_INTERVAL),
        )
        self.library.record_activity(action, message, cid)
        return result

    def _active_count(self, config, exclude=None):
        """洗版提交后还在下载的任务有几个。停下来等人处理的不占名额。"""
        rows = self.library.store.all(
            """SELECT collection_id, transfer_id FROM upgrade_watches
               WHERE state='submitted' AND transfer_id IS NOT NULL"""
        )
        wanted = {r["transfer_id"] for r in rows if r["collection_id"] != exclude}
        if not wanted:
            return 0
        marks = ",".join("?" for _ in wanted)
        with transfer_db(self.library.folder, config.get("mode")) as conn:
            found = conn.execute(
                f"SELECT id, status FROM transfers WHERE id IN ({marks})", sorted(wanted)
            ).fetchall()
        held = self._held(config, {r["id"] for r in found})
        return sum(
            1
            for r in found
            if r["status"] in _BUSY - {"paused_remote"} and r["id"] not in held
        )

    def run_once(self, limit=1):
        """处理到期的片单。每轮最多联网搜索 ``limit`` 张，其余只做本地判断。"""
        config = self.config()
        if not rules.enabled(config):
            return []
        now = self.library.clock.now()
        rows = self.library.store.all(
            """SELECT c.id FROM collections c
               LEFT JOIN upgrade_watches w ON w.collection_id=c.id
               WHERE c.state<>'deleted' AND c.cancelled=0
                 AND COALESCE(w.disabled,0)=0 AND COALESCE(w.next_check_at,0)<=?
               ORDER BY (COALESCE(w.state,'')='queued') DESC,
                        COALESCE(w.next_check_at,0), c.created""",
            (now,),
        )
        results, searched = [], 0
        for row in rows:
            if self.stopped.is_set() or searched >= limit:
                break
            try:
                result = self.check(row["id"])
            except Exception:  # 一张片单出错不影响其他片单
                log.exception("自动洗版检查片单 %s 失败", row["id"])
                fields = {"next_check_at": now + ERROR_INTERVAL}
                if self._watch(row["id"])["state"] != "submitted":
                    fields.update(state="error", message="检查时出错，稍后重试")
                self._save(row["id"], **fields)
                continue
            results.append(result)
            if result.get("searched"):
                searched += 1
        return results
