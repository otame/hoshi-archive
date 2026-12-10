"""自动洗版：后台定期给已入库的片单找更好的 BD 发行包，找到就下载。

这里只负责「找到并提交下载」。下载完成后由平常的入库流程接手：BD 入库时本来就会
清除同一集的旧版本（WEB 或其他组的 BD），见 ``media/replace.py``。所以洗版不会先删
旧文件——新的没放进媒体库之前，旧的一直都在。

和追更轮询一样是独立线程，不占用 ``Library.work``，只在提交下载时短暂持有
``Library.guard``。
"""

import json
import logging
import threading
import uuid

from ..catalog import metadata
from ..catalog.common import CatalogError
from ..library import dump
from ..media.ledger import active_versions, collection_library_summaries
from ..release_groups import credited_groups, preferred_name
from ..settings import known_media_roots
from ..transfers import search, service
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
MAX_ACTIVE = 2                  # 同时进行的洗版下载上限
MAX_TRIES = 3                   # 一次检查里最多尝试提交几个候选
# 只搜公开站。私有站下载会计入分享率，不替用户自动下。
SOURCES = ("nyaa", "dmhy")
# 还在下载或等人处理的任务状态；有这样的整季包时不再另找新的。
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
        "pack_review",
        "pack_incomplete",
        "bound",
    }
)
_FAILED = frozenset({"rejected", "blocked", "conflict"})
_RULE_LABELS = {"web": "WEB 换成 BD", "group": "BD 换成指定压制组"}


class UpgradeScanner:
    def __init__(self, library, mode):
        self.library = library
        self.mode = mode
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        # 一次只检查一张片单：搜索要打外站，提交要改下载记录。
        self.checking = threading.Lock()
        self.thread = None
        self.failures = 0

    # ---- 线程 ----

    def health(self):
        if self.thread is None:
            return "disabled"
        if not self.thread.is_alive():
            return "stopped"
        return "failing" if self.failures >= 3 else "running"

    def start(self):
        with self.guard:
            if self.stopped.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.thread = threading.Thread(
                target=self._loop, daemon=True, name="upgrade-scanner"
            )
            self.thread.start()

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                self.run_once()
                self.failures = 0
            except Exception:  # noqa: BLE001 - 后台线程不能因为一张片单出错就停
                self.failures += 1
                log.exception("自动洗版检查失败")
            self.wake.wait(TICK)

    # ---- 状态读写 ----

    def _config(self):
        return {**self.library.config(), "data_dir": self.library.folder}

    def _watch(self, cid):
        row = self.library.store.one(
            "SELECT * FROM upgrade_watches WHERE collection_id=?", (cid,)
        )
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
        }
        try:
            tried = json.loads(watch["tried"] or "[]")
        except (TypeError, ValueError):
            tried = []
        watch["tried"] = [str(t) for t in tried] if isinstance(tried, list) else []
        return watch

    def _save(self, cid, **fields):
        watch = {**self._watch(cid), **fields}
        with self.library.store.tx() as run:
            run(
                """INSERT INTO upgrade_watches(
                       collection_id, disabled, state, message, next_check_at,
                       last_checked_at, tried, transfer_id, target_collection,
                       release_title, updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(collection_id) DO UPDATE SET
                       disabled=excluded.disabled, state=excluded.state,
                       message=excluded.message, next_check_at=excluded.next_check_at,
                       last_checked_at=excluded.last_checked_at, tried=excluded.tried,
                       transfer_id=excluded.transfer_id,
                       target_collection=excluded.target_collection,
                       release_title=excluded.release_title, updated=excluded.updated""",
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
        """这些片单名下的整季包任务。"""
        found = {}
        for cid in cids:
            for row in service.list_transfers(self.library.folder, config, cid):
                if (row.get("link_role") or "pack") == "pack":
                    found[row["id"]] = row
        return found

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

    def _still_tracking(self, cid):
        row = self.library.store.one(
            "SELECT enabled, status FROM subscriptions WHERE collection_id=?", (cid,)
        )
        return bool(row and row["enabled"] and row["status"] in ("active", "error"))

    def assess(self, collection, config=None, watch=None):
        """这张片单现在的洗版状况。不联网，可以随页面刷新反复调用。"""
        config = config or self._config()
        cid = collection["id"]
        watch = watch or self._watch(cid)
        result = {
            "want": None,
            "reason": "",
            "busy": False,
            "target": None,
            "watch": watch,
            "settled": None,
        }
        if not rules.enabled(config):
            result["reason"] = "自动洗版没有开启"
            return result
        if watch["disabled"]:
            result["reason"] = "这张片单已关闭自动洗版"
            return result
        if collection.get("cancelled") or collection.get("state") != "active":
            result["reason"] = "片单已停止或暂停"
            return result
        try:
            rules.target_season(collection)
        except ValueError as exc:
            result["reason"] = str(exc)
            return result
        if self._still_tracking(cid):
            result["reason"] = "还在追更，完结后再洗版"
            return result

        root = self.library.folder
        target = self.library.find_equivalent(**self._selection(collection))
        result["target"] = target
        if target and (target.get("cancelled") or target.get("state") != "active"):
            result["reason"] = "接收 BD 的片单已停止或暂停"
            return result
        owners = {cid, *([target["id"]] if target else [])}
        transfers = self._transfers(config, owners)
        installed = active_versions(root, cid)
        used = {
            str(v.get("transfer_id") or "")
            for owner in owners
            for v in (installed if owner == cid else active_versions(root, owner)).values()
        }

        # 上一次洗版提交的下载：成了、败了，还是仍在进行。
        mine = watch.get("transfer_id")
        if watch["state"] == "submitted" and mine:
            row = transfers.get(mine)
            if row is None or row["status"] in _FAILED:
                result["settled"] = (
                    "error",
                    "上次洗版的下载没有成功："
                    + ((row or {}).get("message") or "任务已不存在"),
                )
            elif mine in used or row["status"] == "retired":
                result["settled"] = ("done", "已换成 " + (watch["release_title"] or "BD 版"))
            else:
                result["busy"] = True
                result["reason"] = "洗版下载进行中：" + (watch["release_title"] or "")
                return result
        if any(
            row["status"] in _BUSY and tid not in used for tid, row in transfers.items()
        ):
            result["busy"] = True
            result["reason"] = "已有整季包在下载或等待处理"
            return result

        summary = collection_library_summaries(
            root, [collection], roots=known_media_roots(config)
        ).get(cid) or {}
        wanted_keys = {t["key"] for t in collection["targets"]}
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
        result["known"] = {
            digest("p:" + h)
            for row in transfers.values()
            for h in load(row["hashes"] or "[]")
        }
        return result

    def describe(self, collection, config=None):
        """片单页上显示的洗版状态。"""
        config = config or self._config()
        state = self.assess(collection, config)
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

    def _search(self, context, config):
        root = self.library.folder
        result = search.start(root, config, context, {"sources": list(SOURCES)})
        waited = 0.0
        while result["status"] != "done" and waited < SEARCH_WAIT:
            if self.stopped.wait(1.0):
                break
            waited += 1.0
            result = search.get(root, config, result["id"], context)
        failed = [
            s for s in result["sources"] if s["status"] not in {"ok", "empty", "partial"}
        ]
        return result["items"], len(failed) == len(result["sources"])

    def _submit(self, collection, selection, context, item, config):
        root = self.library.folder
        origin = next(
            (o for o in item["origins"] if o.get("source") in SOURCES), None
        )
        if origin is None:
            raise TransferError("ORIGIN_MISSING", "没有可用的公开下载来源", 404)
        payload = {
            "release_id": item["id"],
            "origin_id": origin["id"],
            "idempotency_key": f"upgrade:{item['id']}:{origin['id']}",
            "confirm_season_pack": False,
        }
        # 取种子文件要联网，放在锁外面做。
        prepared = service.prepare(root, config, context, payload)
        with self.library.guard:
            fresh = self.library.collection(collection["id"])
            if fresh.get("cancelled") or fresh.get("state") != "active":
                raise TransferError("INACTIVE", "片单已停止或暂停", 409)
            target = self.library.find_equivalent(**selection)
            if not target:
                target = self.library.create(**selection)
            transfer = service.submit(
                root, config, target, payload, search_scope=context, prepared=prepared
            )
        self.library.wake(target["id"])
        return target, transfer

    def check(self, cid, *, force=False):
        """检查一张片单：需要洗版就搜索，找到合适的发行包就提交下载。"""
        with self.checking:
            return self._check(cid, force=force)

    def _check(self, cid, *, force=False):
        collection = self.library.collection(cid)
        config = self._config()
        now = self.library.clock.now()
        watch = self._watch(cid)
        state = self.assess(collection, config, watch)
        if state["settled"]:
            status, message = state["settled"]
            watch = self._save(cid, state=status, message=message, transfer_id=None)
        want = state["want"]
        if not want:
            # 不改上一次的结果说明，只把下次查看的时间往后推。
            fields = {"next_check_at": now + IDLE_INTERVAL}
            if watch["state"] == "queued":
                fields.update(state="idle", message=state["reason"])
            self._save(cid, **fields)
            return {"collection_id": cid, "searched": False, "reason": state["reason"]}
        if not force and self._active_count(config, exclude=cid) >= MAX_ACTIVE:
            self._save(cid, next_check_at=now + IDLE_INTERVAL)
            return {
                "collection_id": cid,
                "searched": False,
                "reason": "已有洗版下载在进行，稍后再查",
            }

        work = self._work(collection, config)
        selection = self._selection(collection, work)
        context = {**selection, "id": "upgrade-" + uuid.uuid4().hex}
        label = _RULE_LABELS[want["rule"]]
        try:
            items, unreachable = self._search(context, config)
        except TransferError as exc:
            self._save(
                cid,
                state="error",
                message="搜索失败：" + exc.message,
                last_checked_at=now,
                next_check_at=now + ERROR_INTERVAL,
            )
            return {"collection_id": cid, "searched": True, "submitted": False}
        skip = {*watch["tried"], *state.get("known", ())}
        candidates = rules.pick(
            items,
            context,
            accept=want["accept"],
            prefer=want["prefer"],
            config=config,
            skip=skip,
        )
        tried = list(watch["tried"])
        failure = ""
        for item in candidates[:MAX_TRIES]:
            tried.append(item["id"])
            try:
                target, transfer = self._submit(
                    collection, selection, context, item, config
                )
            except TransferError as exc:
                failure = exc.message
                continue
            self._save(
                cid,
                state="submitted",
                message=f"{label}：已找到发行包并开始下载",
                tried=tried,
                transfer_id=transfer["id"],
                target_collection=target["id"],
                release_title=item["title"],
                last_checked_at=now,
                next_check_at=now + CHECK_INTERVAL,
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

    def _active_count(self, config, exclude=None):
        """洗版提交后还没入库的下载有几个。"""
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
                f"SELECT status FROM transfers WHERE id IN ({marks})", sorted(wanted)
            ).fetchall()
        return sum(1 for r in found if r["status"] not in _FAILED | {"retired"})

    def run_once(self, limit=1):
        """处理到期的片单。每轮最多联网搜索 ``limit`` 张，其余只做本地判断。"""
        config = self._config()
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
            except Exception:  # noqa: BLE001 - 一张片单出错不影响其他片单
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
