"""Independent background RSS polling thread (never acquires Library.work)."""

import base64
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import NamedTuple

from fastapi import HTTPException

from .. import uncounted
from ..background import BackgroundService
from ..clock import local_time
from ..media.ledger import classify_release_source, library_versions
from ..settings import mask_feed_url
from ..storage import dump
from ..transfers import controls as transfer_controls
from ..transfers import service as transfer_service
from ..transfers.torrents import TransferError
from . import feeds as feed_mod
from . import rules as rule_mod
from . import service as tracking_service

log = logging.getLogger(__name__)

AIR_DAY_INTERVAL = 15 * 60       # 15 minutes within ±12h of air_weekday
OFF_DAY_INTERVAL = 2 * 3600      # 2 hours outside broadcast window
WEEK_SECONDS = 7 * 86400
WINDOW_HALF = 12 * 3600


def next_poll_interval(air_weekday: int | None, now_epoch: float) -> float:
    """Return 15m within ±12h of the airing weekday (in local timezone), else up to 2h
    clamped so polling never overshoots the start of the upcoming airing window."""
    if air_weekday is None or not (0 <= int(air_weekday) <= 6):
        return float(AIR_DAY_INTERVAL)
    dt = local_time(now_epoch)
    sec_in_week = (
        dt.weekday() * 86400 + dt.hour * 3600 + dt.minute * 60 + dt.second
    )
    day_start = int(air_weekday) * 86400
    day_end = day_start + 86400
    dist = WEEK_SECONDS
    until_window = WEEK_SECONDS
    for shift in (-WEEK_SECONDS, 0, WEEK_SECONDS):
        s, e = day_start + shift, day_end + shift
        if s <= sec_in_week <= e:
            dist = 0
            break
        dist = min(dist, abs(sec_in_week - s), abs(sec_in_week - e))
        win_start = s - WINDOW_HALF
        if win_start > sec_in_week:
            until_window = min(until_window, win_start - sec_in_week)
    if dist <= WINDOW_HALF:
        return float(AIR_DAY_INTERVAL)
    return float(min(OFF_DAY_INTERVAL, max(60, until_window)))


def backoff_seconds(consecutive_errors: int) -> float:
    n = max(0, int(consecutive_errors) - 1)
    return float(min(3600, 120 * (2 ** min(n, 6))))


class _Superseded(Exception):
    """抓取期间订阅已改动或取消。"""


class _PollRound(NamedTuple):
    """一轮轮询所针对的订阅、片单（已收编新集）、配置和时间戳。"""

    collection_id: str
    sub: dict
    collection: dict
    config: dict
    now: float
    stamp: str


class _RuleInputs(NamedTuple):
    """规则引擎比对条目时参照的片库现状。

    ``in_flight`` 与 ``seen_hashes`` 在本轮提交成功后会被就地补记。
    """

    installed: dict
    in_flight: dict
    seen_hashes: set[str]
    global_exclude: str
    allow_global_v2: bool


@dataclass
class _FetchedFeeds:
    """逐个拉取订阅源的结果。"""

    collected: list[tuple[dict, dict]] = field(default_factory=list)  # (源副本, 条目)
    pending_validators: list[tuple[dict, dict]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    succeeded: int = 0
    not_modified: int = 0


@dataclass
class _SubmitTally:
    """按规则判定提交条目时累计的计数和错误。"""

    last_item_at: float
    submitted: int = 0
    submitted_v2: int = 0
    submitted_primary: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def count_submit(self, verdict: str, now: float) -> None:
        if verdict == "submit_v2":
            self.submitted_v2 += 1
        elif verdict == "submit_primary":
            self.submitted_primary += 1
        else:
            self.submitted += 1
        self.last_item_at = max(self.last_item_at, now)

    @property
    def total_submitted(self) -> int:
        return self.submitted + self.submitted_v2 + self.submitted_primary


def _skips_unforced_poll(sub: dict, collection: dict) -> bool:
    """非强制轮询只处理已启用、状态为 active/error、且片单仍在进行的订阅。"""
    return bool(
        not sub["enabled"]
        or sub["status"] not in {"active", "error"}
        or collection.get("cancelled")
        or collection.get("state") != "active"
    )


def _not_polled_result(collection_id: str, status: str) -> dict:
    return {
        "collection_id": collection_id,
        "polled": False,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": 0,
        "status": status,
    }


def _failed_poll_result(
    collection_id: str, status: str, error: str, *, skipped: int = 0, not_modified: int = 0
) -> dict:
    return {
        "collection_id": collection_id,
        "polled": True,
        "submitted": 0,
        "submitted_v2": 0,
        "submitted_primary": 0,
        "skipped": skipped,
        "not_modified": not_modified,
        "status": status,
        "error": error,
    }


def _partial_error_message(errors: list[str]) -> str:
    """部分源或部分提交失败时写入 last_error 的摘要；没有错误时为空串。"""
    if not errors:
        return ""
    return "部分源异常：" + "；".join(dict.fromkeys(errors))[:240]


def _status_after_round(sub: dict) -> str:
    # Never silently flip a disabled/paused/completed subscription back to 'active'.
    if sub.get("enabled"):
        return "active"
    return sub["status"] if sub.get("status") in {"paused", "completed"} else "paused"


def _note_submission(inputs: _RuleInputs, item: dict, decision: dict, transfer: dict) -> None:
    """把刚提交的条目记入本轮的已见哈希和在途任务表。"""
    if item.get("infohash"):
        inputs.seen_hashes.add(item["infohash"].lower())
    tkey = decision["parsed"].get("target_key") or ""
    if tkey:
        inputs.in_flight[tkey] = {
            "transfer_id": transfer["id"],
            "tier": "web",
            "revision": int(decision["parsed"].get("revision") or 1),
            "release_group": str(decision["parsed"].get("group") or ""),
            "status": str(transfer.get("status") or "queued"),
            "backup": bool(decision["parsed"].get("backup")),
        }


def _refetch_deferred(collected: list[tuple[dict, dict]], decisions: list[dict]) -> None:
    """等待备用版入库或提交失败：清掉该源的缓存标记，下一轮完整重读再判定。

    不清的话源没更新时只会拿到 304，这一集要等到下周出新集才会再看一眼。
    """
    for (feed_copy, _), decision in zip(collected, decisions, strict=False):
        if decision["verdict"] in {"deferred_primary", "submit_error"}:
            feed_copy["etag"] = ""
            feed_copy["last_modified"] = ""


class RssPoller(BackgroundService):
    """Isolated RSS polling daemon thread that never competes for Library.work."""

    thread_name = "rss-poller"
    join_timeout = 5
    failure_message = "RSS 追番轮询循环发生异常"
    logger = log

    def __init__(self, library, mode: str):
        self.library = library
        self.mode = mode
        self.wake = threading.Event()
        BackgroundService.__init__(self, wake=self.wake)
        self.guard = threading.Lock()
        self._sub_locks: dict[str, threading.Lock] = {}
        self._error_counts: dict[str, int] = {}

    def _lock_for(self, collection_id: str) -> threading.Lock:
        with self.guard:
            lock = self._sub_locks.get(collection_id)
            if lock is None:
                lock = threading.Lock()
                self._sub_locks[collection_id] = lock
            return lock

    @contextmanager
    def _commit(self, sub):
        """网络抓取在锁外，按订阅的配置版本检查后才可提交副作用。"""
        cid = sub["collection_id"]
        with tracking_service.subscription_lock(self.library, cid):
            current = self.library.store.one(
                "SELECT id, config_revision, status FROM subscriptions WHERE collection_id=?",
                (cid,),
            )
            if not current or (current["id"], current["config_revision"]) != (
                sub["id"], sub["config_revision"]
            ):
                raise _Superseded(current["status"] if current else "deleted")
            yield

    def _submit_episode(
        self,
        collection: dict,
        sub: dict,
        feed_spec: dict,
        item: dict,
        decision: dict,
        config: dict,
    ) -> dict:
        parsed = decision["parsed"]
        target_key = parsed["target_key"]
        download_url = item["download_url"]
        if classify_release_source(item.get("title") or "", explicit_only=True) in {
            "bd",
            "disc",
        }:
            raise TransferError(
                "BD_SOURCE_BLOCKED",
                "已阻止将 BD/Remux/原盘条目作为新番追更自动提交",
                422,
            )
        body = {
            "idempotency_key": f"rss:{sub['id']}:{item['guid']}",
            "role": "episode",
            "target_keys": [target_key],
            "tier": "web",
            "retention_mode": "retire_on_publish",
            "qb_category": config.get("rss_default_category", ""),
            "episode_offset": int(sub.get("episode_offset") or 0),
            "revision": int(parsed.get("revision") or 1),
            "release_group": str(parsed.get("group") or ""),
            "title": item["title"],
            "season_fixed": (sub.get("rules") or {}).get("season") is not None,
        }
        if self.mode == "demo":
            body["magnet"] = download_url
            body["demo_recipe"] = (
                item.get("demo_recipe")
                or f"rss_ep:{parsed['season']}:{parsed['raw_episode']}:{parsed['revision']}"
            )
        elif download_url.lower().startswith("magnet:"):
            body["magnet"] = download_url
        else:
            raw_torrent = feed_mod.fetch_torrent_bytes(download_url, feed_spec, config)
            body["torrent_base64"] = base64.b64encode(raw_torrent).decode("ascii")

        # Never acquire library.work; briefly hold library.guard only for transfer intent creation.
        with self._commit(sub):
            with self.library.guard:
                fresh = self.library.collection(collection["id"])
                if fresh.get("cancelled") or fresh.get("state") != "active":
                    raise TransferError("INACTIVE", "片单已停止或暂停", 409)
                transfer = transfer_service.submit(self.library.folder, config, fresh, body)
            # 先记住命中及其主备来源，避免下一次提交中断或规则变化后丢失关联。
            self._record_feed_items_batch(
                sub["id"], self.library.clock.now(),
                [(item, decision, decision["verdict"], decision["reason"], transfer["id"])],
            )
            return transfer

    def _record_sub_error(
        self,
        collection_id: str,
        sub: dict,
        updated_feeds: list[dict],
        err_msg: str,
        now: float,
        stamp: str,
    ) -> tuple[str, float]:
        err_count = self._error_counts.get(sub["id"], 0) + 1
        delay = backoff_seconds(err_count)
        # Preserve paused/completed status if manually force-polled while disabled.
        next_status = (
            "error"
            if sub.get("enabled")
            else (sub.get("status") if sub.get("status") in {"paused", "completed"} else "paused")
        )
        with self._commit(sub), self.library.store.tx() as run:
            self._error_counts[sub["id"]] = err_count
            run(
                """UPDATE subscriptions
                   SET feeds=?, status=?, last_polled_at=?, next_poll_at=?,
                       last_error=?, updated=?
                   WHERE id=?""",
                (
                    dump(updated_feeds),
                    next_status,
                    now,
                    now + delay,
                    err_msg,
                    stamp,
                    sub["id"],
                ),
            )
            if sub.get("last_error") != err_msg:
                self.library.log(
                    run, collection_id, "tracking_error", err_msg, now=stamp
                )
        return next_status, delay

    def poll_subscription(
        self, collection_id: str, *, force: bool = False, use_feed_cache: bool | None = None
    ) -> dict:
        """Poll all feeds for one subscription safely under a per-subscription mutex."""
        with self._lock_for(collection_id):
            tally = _SubmitTally(last_item_at=0.0)
            try:
                return self._poll_subscription_locked(
                    collection_id, tally, force=force, use_feed_cache=use_feed_cache
                )
            except _Superseded as exc:
                return {
                    "collection_id": collection_id,
                    "polled": True,
                    "submitted": tally.submitted,
                    "submitted_v2": tally.submitted_v2,
                    "submitted_primary": tally.submitted_primary,
                    "skipped": tally.skipped,
                    "status": str(exc),
                }

    def _poll_subscription_locked(
        self, collection_id: str, tally: _SubmitTally, *, force: bool, use_feed_cache: bool | None
    ) -> dict:
        sub = tracking_service.get_subscription(
            self.library, collection_id, include_items=False, include_secrets=True
        )
        if not sub:
            raise HTTPException(404, "该片单未配置追番订阅")
        collection = self.library.collection(collection_id)
        if not force and _skips_unforced_poll(sub, collection):
            return _not_polled_result(collection_id, sub["status"])

        now = self.library.clock.now()
        stamp = self.library.utcnow()
        # 中途异常也会写回订阅，始终保留出错和尚未拉取的源。
        updated_feeds = [dict(f) for f in sub["feeds"]]
        cache_ttl = 60.0 if (
            self.mode == "live" and (not force if use_feed_cache is None else use_feed_cache)
        ) else 0.0
        try:
            collection = self._adopt_new_targets(collection_id, collection)
            config = self.library.config()
            poll = _PollRound(collection_id, sub, collection, config, now, stamp)
            fetched = self._fetch_feeds(poll, updated_feeds, cache_ttl=cache_ttl)
            inputs = None
            tally.last_item_at = float(sub.get("last_item_at") or 0.0)
            if fetched.collected:
                inputs = self._load_rule_inputs(poll)
                # Evaluate all fetched items together so each target_key picks at most ONE winner.
                decisions = rule_mod.evaluate_batch(
                    [item for _, item in fetched.collected],
                    sub,
                    collection,
                    installed_versions=inputs.installed,
                    in_flight=inputs.in_flight,
                    seen_hashes=inputs.seen_hashes,
                    global_exclude=inputs.global_exclude,
                    allow_global_v2=inputs.allow_global_v2,
                )
                self._act_on_decisions(poll, fetched.collected, decisions, inputs, tally)
            # 所有源的条目一起判定。处理完成前若中断，必须用旧标记重读本轮内容。
            for feed, validators in fetched.pending_validators:
                feed.update(validators)
            if fetched.collected:
                _refetch_deferred(fetched.collected, decisions)
            try:
                self._drop_replaced_downloads(poll, inputs)
            except _Superseded:
                raise
            except Exception:
                # 只是清理：出错不影响这一轮的结果，下一轮再试。
                log.exception("清理订阅 %s 被主字幕组取代的下载时出错", collection_id)
            errors = fetched.errors + tally.errors

            # All feeds failed (zero feeds succeeded and nothing submitted).
            if errors and fetched.succeeded == 0 and tally.total_submitted == 0:
                err_msg = errors[0]
                next_status, _ = self._record_sub_error(
                    collection_id, sub, updated_feeds, err_msg, now, stamp
                )
                return _failed_poll_result(
                    collection_id,
                    next_status,
                    err_msg,
                    skipped=tally.skipped,
                    not_modified=fetched.not_modified,
                )
            with self._commit(sub):
                return self._finish_round(poll, updated_feeds, fetched, tally, errors)
        except _Superseded:
            raise
        except Exception as exc:
            log.exception("轮询订阅 %s 发生未预期异常", collection_id)
            err_msg = mask_feed_url(f"轮询异常：{exc}")[:300]
            next_status, _ = self._record_sub_error(
                collection_id, sub, updated_feeds, err_msg, now, stamp
            )
            return _failed_poll_result(collection_id, next_status, err_msg)

    def _adopt_new_targets(self, collection_id: str, collection: dict) -> dict:
        """动态片单在评估规则前先收编同季新播出的尾集，移出占位集；返回本轮应使用的片单。"""
        if collection.get("target_mode") == "dynamic":
            tracking_service.adopt_appended_targets(self.library, collection)
            return self.library.collection(collection_id)
        return collection

    def _load_rule_inputs(self, poll: _PollRound) -> _RuleInputs:
        """读取已入库版本、在途任务和本订阅已提交过的哈希。"""
        sub_id = poll.sub["id"]
        config = {"feeds": poll.sub["feeds"], "rules": poll.sub.get("rules") or {}}
        installed = tracking_service.marked_versions(
            self.library,
            sub_id,
            library_versions(self.library.folder, poll.collection_id),
            **config,
        )
        in_flight = tracking_service.collect_in_flight(
            self.library, sub_id, poll.collection_id, **config
        )
        seen_rows = self.library.store.all(
            f"""SELECT infohash FROM feed_items
                WHERE subscription_id=? AND verdict IN {rule_mod.SUBMIT_VERDICTS_SQL}
                  AND infohash<>''""",
            (sub_id,),
        )
        return _RuleInputs(
            installed=installed,
            in_flight=in_flight,
            seen_hashes={str(r["infohash"]).lower() for r in seen_rows},
            global_exclude=str(poll.config.get("rss_global_exclude") or ""),
            allow_global_v2=bool(poll.config.get("rss_v2_enabled", False)),
        )

    def _fetch_feeds(
        self, poll: _PollRound, updated_feeds: list[dict], *, cache_ttl: float = 0.0
    ) -> _FetchedFeeds:
        """逐个拉取订阅源，只有 304 响应可以立即更新缓存标记。"""
        result = _FetchedFeeds()
        for feed_copy in updated_feeds:
            try:
                kwargs = dict(
                    mode=self.mode,
                    data_dir=self.library.folder,
                    work=poll.collection["work"],
                    etag=str(feed_copy.get("etag") or ""),
                    last_modified=str(feed_copy.get("last_modified") or ""),
                    collection=poll.collection,
                )
                if cache_ttl > 0:
                    kwargs["cache_ttl"] = cache_ttl
                fetched = feed_mod.fetch_feed(feed_copy, poll.config, **kwargs)
            except (TransferError, ValueError, OSError) as exc:
                result.errors.append(mask_feed_url(getattr(exc, "message", str(exc))))
                continue

            result.succeeded += 1
            validators = {k: fetched[k] for k in ("etag", "last_modified") if fetched.get(k)}
            if fetched["status"] == 304:
                feed_copy.update(validators)
                result.not_modified += 1
                continue

            result.pending_validators.append((feed_copy, validators))
            tags = {
                "backup": bool(feed_copy.get("backup")),
                "feed_key": rule_mod.feed_key(feed_copy),
            }
            for item in fetched["items"]:
                result.collected.append((feed_copy, {**item, **tags}))
        result.collected = rule_mod.without_backup_copies(result.collected)
        return result

    def _act_on_decisions(
        self,
        poll: _PollRound,
        collected: list[tuple[dict, dict]],
        decisions: list[dict],
        inputs: _RuleInputs,
        tally: _SubmitTally,
    ) -> None:
        """按判定逐条提交命中的条目，并把每个条目连同最终判定写入 feed_items。"""
        # 自动移出的占位集真的有了发布：先加回目标集，下载完才入得了库。
        aired = uncounted.entries(poll.collection).keys() & {
            (d.get("parsed") or {}).get("target_key")
            for d in decisions if d["verdict"] in rule_mod.SUBMIT_VERDICTS
        }
        if aired:
            with self._commit(poll.sub):
                uncounted.restore(self.library, poll.collection_id, aired, "订阅源里有了这一集的发布")
            poll = poll._replace(collection=self.library.collection(poll.collection_id))
        pending_items = []
        wake_status = None
        try:
            for (feed_copy, item), decision in zip(collected, decisions, strict=False):
                verdict = decision["verdict"]
                reason = decision["reason"]
                if verdict not in rule_mod.SUBMIT_VERDICTS:
                    tally.skipped += 1
                    pending_items.append((item, decision, verdict, reason, None))
                    continue
                try:
                    transfer = self._submit_episode(
                        poll.collection, poll.sub, feed_copy, item, decision, poll.config
                    )
                except TransferError as exc:
                    reason = mask_feed_url(exc.message)
                    tally.errors.append(reason)
                    decision["verdict"] = "submit_error"
                    pending_items.append((item, decision, "submit_error", reason, None))
                    continue
                tally.count_submit(verdict, poll.now)
                if wake_status not in {"ready", "waiting_files"}:
                    wake_status = transfer.get("status")
                _note_submission(inputs, item, decision, transfer)
                self._announce_hit(poll.collection_id, verdict, decision, item)
            if pending_items:
                with self._commit(poll.sub):
                    self._record_feed_items_batch(poll.sub["id"], poll.now, pending_items)
        finally:
            if tally.total_submitted > 0 and self.mode != "demo":
                self.library.wake_transfer(poll.collection_id, wake_status)

    def _drop_replaced_downloads(self, poll: _PollRound, inputs: _RuleInputs | None) -> None:
        """同一集主字幕组的版本已在下载或已入库时，删掉其他字幕组还没入库的下载。

        卡住的备用下载在主字幕组发布后靠这一步删掉；下载器正忙、这一轮删不掉的，
        下一轮再试。已入库的不删，主字幕组的版本下好后由入库流程替换。
        """
        roles = tracking_service.transfer_roles(
            self.library,
            poll.sub["id"],
            feeds=poll.sub["feeds"],
            rules=poll.sub.get("rules") or {},
        )
        if not any(roles.values()):
            return
        if inputs is None:
            inputs = self._load_rule_inputs(poll)
        published = {str(v.get("transfer_id") or "") for v in inputs.installed.values()}
        covered = {k for k, v in inputs.installed.items() if not v.get("backup")} | {
            k for k, v in inputs.in_flight.items() if not v.get("backup")
        }
        for transfer in transfer_service.list_transfers(
            self.library.folder, poll.config, poll.collection_id, compact=True
        ):
            tid = str(transfer["id"])
            keys = tracking_service.link_keys(transfer)
            if (
                not roles.get(tid)
                or tid in published
                or transfer.get("status") in {"retiring", "retired"}
                or not keys
                or not set(keys) <= covered
            ):
                continue
            try:
                with self._commit(poll.sub):
                    title, note = transfer_controls.remove(
                        self.library, poll.collection_id, tid
                    )
            except TransferError as exc:
                log.info("删除被主字幕组取代的下载 %s 暂未成功：%s", tid, exc.message)
                continue
            with self.library.store.tx() as run:
                run(
                    "UPDATE feed_items SET reason=? WHERE subscription_id=? AND transfer_id=?",
                    (
                        "主字幕组的版本已在下载或已入库，这个没下完的下载已删除",
                        poll.sub["id"],
                        tid,
                    ),
                )
            self.library.wake(
                poll.collection_id,
                audit=(
                    "transfer_removed",
                    f"{'、'.join(keys)} 改下主字幕组的版本，删掉了没下完的其他字幕组下载："
                    f"{title}（{note}）",
                ),
            )

    def _announce_hit(self, collection_id: str, verdict: str, decision: dict, item: dict) -> None:
        """记一条追番命中动态；演示模式按原约定逐条唤醒，线上模式在本轮提交结束时合并唤醒下载器。"""
        tkey = decision["parsed"].get("target_key") or ""
        action_name = {
            "submit_v2": "tracking_v2",
            "submit_primary": "tracking_primary",
        }.get(verdict, "tracking_hit")
        self.library.record_activity(action_name, f"{tkey} · {item['title']}", collection_id)
        if self.mode == "demo":
            self.library.wake(collection_id)

    def _record_feed_items_batch(self, sub_id: str, now: float, entries: list) -> None:
        """单事务批量写入或更新 feed_items；已成功提交或未变化的跳过条目避免无谓重写。"""
        guids = [item["guid"] for item, *_ in entries]
        existing = {}
        if guids:
            marks = ",".join("?" for _ in guids)
            for r in self.library.store.all(
                f"""SELECT guid, infohash, title, parsed, verdict, reason, transfer_id
                    FROM feed_items WHERE subscription_id=? AND guid IN ({marks})""",
                (sub_id, *guids),
            ):
                existing[r["guid"]] = r
        params = []
        for item, decision, verdict, reason, transfer_id in entries:
            parsed_json = dump(decision["parsed"])
            infohash = item.get("infohash") or ""
            prev = existing.get(item["guid"])
            if (
                prev is not None
                and verdict not in rule_mod.SUBMIT_VERDICTS
                and prev["verdict"] == verdict
                and prev["reason"] == reason
                and prev["infohash"] == infohash
                and prev["title"] == item["title"]
                and prev["parsed"] == parsed_json
                and prev["transfer_id"] is None
            ):
                continue
            params.append(
                (
                    sub_id,
                    item["guid"],
                    infohash,
                    item["title"],
                    mask_feed_url(item.get("download_url") or ""),
                    mask_feed_url(item.get("detail_url") or ""),
                    item.get("size_bytes"),
                    item.get("published_at"),
                    parsed_json,
                    verdict,
                    reason,
                    transfer_id,
                    now,
                )
            )
        if not params:
            return
        submitted = (
            f"feed_items.verdict IN {rule_mod.SUBMIT_VERDICTS_SQL}"
            " AND feed_items.transfer_id IS NOT NULL"
        )
        sql = f"""INSERT INTO feed_items(
                       subscription_id, guid, infohash, title, download_url,
                       detail_url, size_bytes, published_at, parsed, verdict,
                       reason, transfer_id, seen_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(subscription_id, guid) DO UPDATE SET
                       infohash=excluded.infohash,
                       title=excluded.title,
                       download_url=excluded.download_url,
                       detail_url=excluded.detail_url,
                       size_bytes=excluded.size_bytes,
                       published_at=excluded.published_at,
                       parsed=excluded.parsed,
                       verdict=CASE
                           WHEN {submitted}
                           THEN feed_items.verdict
                           ELSE excluded.verdict
                       END,
                       reason=CASE
                           WHEN {submitted}
                           THEN feed_items.reason
                           ELSE excluded.reason
                       END,
                       transfer_id=COALESCE(feed_items.transfer_id, excluded.transfer_id),
                       seen_at=CASE
                           WHEN {submitted}
                           THEN feed_items.seen_at
                           ELSE excluded.seen_at
                       END"""
        with self.library.store.tx() as run:
            for row_params in params:
                run(sql, row_params)

    def _finish_round(
        self,
        poll: _PollRound,
        updated_feeds: list[dict],
        fetched: _FetchedFeeds,
        tally: _SubmitTally,
        errors: list[str],
    ) -> dict:
        """至少一个源有响应（或有提交）时收尾：保存订阅状态、判断是否完结并汇总结果。"""
        sub_id = poll.sub["id"]
        # Partial error (some feeds succeeded or submitted, while at least one feed/submit failed).
        # 只要至少一个源成功响应，就不污染全局指数退避计数。
        partial_err = _partial_error_message(errors)
        self._error_counts.pop(sub_id, None)

        interval = next_poll_interval(poll.sub.get("air_weekday"), poll.now)
        next_status = _status_after_round(poll.sub)
        self._save_round(
            poll, updated_feeds, next_status, interval, tally.last_item_at, partial_err
        )
        refreshed_sub = tracking_service.get_subscription(
            self.library, poll.collection_id, include_items=False, include_secrets=False
        )
        completion = tracking_service.evaluate_completion(
            self.library, refreshed_sub, self.library.collection(poll.collection_id)
        )
        out = {
            "collection_id": poll.collection_id,
            "polled": True,
            "submitted": tally.submitted,
            "submitted_v2": tally.submitted_v2,
            "submitted_primary": tally.submitted_primary,
            "skipped": tally.skipped,
            "not_modified": fetched.not_modified,
            "completed": completion["completed"],
            "status": "completed" if completion["completed"] else next_status,
        }
        if partial_err:
            out["error"] = partial_err
        return out

    def _save_round(
        self,
        poll: _PollRound,
        updated_feeds: list[dict],
        next_status: str,
        interval: float,
        last_item_at: float,
        partial_err: str,
    ) -> None:
        """在一个事务里写回订阅的轮询结果；部分源异常有变化时记一条审计。"""
        with self.library.store.tx() as run:
            run(
                """UPDATE subscriptions
                   SET feeds=?, status=?, last_polled_at=?, next_poll_at=?,
                       last_item_at=?, last_error=?, updated=?
                   WHERE id=?""",
                (
                    dump(updated_feeds),
                    next_status,
                    poll.now,
                    poll.now + interval,
                    last_item_at,
                    partial_err,
                    poll.stamp,
                    poll.sub["id"],
                ),
            )
            if partial_err and poll.sub.get("last_error") != partial_err:
                self.library.log(
                    run, poll.collection_id, "tracking_error", partial_err, now=poll.stamp
                )

    def poll_now(self, collection_id: str | None = None) -> dict:
        if collection_id is not None:
            return self.poll_subscription(collection_id, force=True, use_feed_cache=False)
        rows = self.library.store.all(
            """SELECT s.collection_id
               FROM subscriptions s
               JOIN collections c ON c.id = s.collection_id
               WHERE s.enabled=1 AND s.status IN ('active','error')
                 AND c.state='active' AND c.cancelled=0
               ORDER BY s.next_poll_at ASC"""
        )
        cids = [row["collection_id"] for row in rows]
        if self.mode == "live" and len(cids) > 1:
            workers = min(4, len(cids))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rss-poll") as pool:
                results = list(
                    pool.map(
                        lambda cid: self.poll_subscription(cid, force=True, use_feed_cache=True),
                        cids,
                    )
                )
        else:
            results = [self.poll_subscription(cid, force=True, use_feed_cache=False) for cid in cids]
        return {"total": len(results), "results": results}

    def _step(self) -> float:
        now = self.library.clock.now()
        limit = 4 if self.mode == "live" else 1
        due_rows = self.library.store.all(
            """SELECT s.collection_id
               FROM subscriptions s
               JOIN collections c ON c.id = s.collection_id
               WHERE s.enabled=1 AND s.status IN ('active','error')
                 AND c.state='active' AND c.cancelled=0
                 AND s.next_poll_at <= ?
               ORDER BY s.next_poll_at ASC
               LIMIT ?""",
            (now, limit),
        )
        if due_rows:
            cids = [r["collection_id"] for r in due_rows]
            if len(cids) > 1:
                with ThreadPoolExecutor(max_workers=len(cids), thread_name_prefix="rss-due") as pool:
                    list(pool.map(self.poll_subscription, cids))
            else:
                self.poll_subscription(cids[0])
            return 0.0
        upcoming = self.library.store.one(
            """SELECT MIN(s.next_poll_at) AS due_at
               FROM subscriptions s
               JOIN collections c ON c.id = s.collection_id
               WHERE s.enabled=1 AND s.status IN ('active','error')
                 AND c.state='active' AND c.cancelled=0"""
        )
        if upcoming and upcoming["due_at"] is not None:
            return max(0.5, min(30.0, float(upcoming["due_at"]) - now))
        return 30.0

    def _failure_delay(self, failures: int) -> float:
        return min(300.0, 15.0 * failures)
