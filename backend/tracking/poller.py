"""Independent background RSS polling thread (never acquires Library.work)."""

import base64
from datetime import datetime
import logging
import threading

from fastapi import HTTPException

from ..library import dump
from ..media.ledger import classify_release_source, library_versions
from ..settings import mask_feed_url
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
    """Return 15m within ±12h of the airing weekday (in local timezone), else 2h."""
    if air_weekday is None or not (0 <= int(air_weekday) <= 6):
        return float(AIR_DAY_INTERVAL)
    dt = datetime.fromtimestamp(float(now_epoch)).astimezone()
    sec_in_week = (
        dt.weekday() * 86400 + dt.hour * 3600 + dt.minute * 60 + dt.second
    )
    day_start = int(air_weekday) * 86400
    day_end = day_start + 86400
    dist = WEEK_SECONDS
    for shift in (-WEEK_SECONDS, 0, WEEK_SECONDS):
        s, e = day_start + shift, day_end + shift
        if s <= sec_in_week <= e:
            dist = 0
            break
        dist = min(dist, abs(sec_in_week - s), abs(sec_in_week - e))
    return float(AIR_DAY_INTERVAL if dist <= WINDOW_HALF else OFF_DAY_INTERVAL)


def backoff_seconds(consecutive_errors: int) -> float:
    n = max(0, int(consecutive_errors) - 1)
    return float(min(3600, 120 * (2 ** min(n, 6))))


class RssPoller:
    """Isolated RSS polling daemon thread that never competes for Library.work."""

    def __init__(self, library, mode: str):
        self.library = library
        self.mode = mode
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self._sub_locks: dict[str, threading.Lock] = {}
        self.thread: threading.Thread | None = None
        self.failures = 0
        self._error_counts: dict[str, int] = {}

    def _lock_for(self, collection_id: str) -> threading.Lock:
        with self.guard:
            lock = self._sub_locks.get(collection_id)
            if lock is None:
                lock = threading.Lock()
                self._sub_locks[collection_id] = lock
            return lock

    def health(self) -> str:
        if self.thread is None:
            return "disabled"
        if not self.thread.is_alive():
            return "stopped"
        return "failing" if self.failures >= 3 else "running"

    def start(self) -> None:
        with self.guard:
            if self.stopped.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.thread = threading.Thread(
                target=self._loop, daemon=True, name="rss-poller"
            )
            self.thread.start()

    def close(self) -> None:
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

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
        with self.library.guard:
            fresh = self.library.collection(collection["id"])
            if fresh.get("cancelled") or fresh.get("state") != "active":
                raise TransferError("INACTIVE", "片单已停止或暂停", 409)
            return transfer_service.submit(self.library.folder, config, fresh, body)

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
        self._error_counts[sub["id"]] = err_count
        delay = backoff_seconds(err_count)
        # Preserve paused/completed status if manually force-polled while disabled.
        next_status = (
            "error"
            if sub.get("enabled")
            else (sub.get("status") if sub.get("status") in {"paused", "completed"} else "paused")
        )
        with self.library.store.tx() as run:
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

    def poll_subscription(self, collection_id: str, *, force: bool = False) -> dict:
        """Poll all feeds for one subscription safely under a per-subscription mutex."""
        with self._lock_for(collection_id):
            return self._poll_subscription_locked(collection_id, force=force)

    def _poll_subscription_locked(self, collection_id: str, *, force: bool = False) -> dict:
        sub = tracking_service.get_subscription(
            self.library, collection_id, include_items=False, include_secrets=True
        )
        if not sub:
            raise HTTPException(404, "该片单未配置追番订阅")
        collection = self.library.collection(collection_id)
        if not force and (
            not sub["enabled"]
            or sub["status"] not in {"active", "error"}
            or collection.get("cancelled")
            or collection.get("state") != "active"
        ):
            return {
                "collection_id": collection_id,
                "polled": False,
                "submitted": 0,
                "submitted_v2": 0,
                "skipped": 0,
                "status": sub["status"],
            }

        now = self.library.clock.now()
        stamp = self.library.utcnow()
        updated_feeds = [dict(f) for f in sub["feeds"]]
        try:
            # Adopt newly aired same-season tail episodes before rule evaluation.
            if collection.get("target_mode") == "dynamic":
                if tracking_service.adopt_appended_targets(self.library, collection):
                    collection = self.library.collection(collection_id)

            config = self.library.config()
            installed = library_versions(self.library.folder, collection_id)
            in_flight = tracking_service.collect_in_flight(
                self.library, sub["id"], collection_id
            )
            seen_rows = self.library.store.all(
                """SELECT infohash FROM feed_items
                   WHERE subscription_id=? AND verdict IN ('submit','submit_v2') AND infohash<>''""",
                (sub["id"],),
            )
            seen_hashes = {str(r["infohash"]).lower() for r in seen_rows}
            global_exclude = str(config.get("rss_global_exclude") or "")
            allow_global_v2 = bool(config.get("rss_v2_enabled", False))

            submitted = 0
            submitted_v2 = 0
            skipped = 0
            not_modified = 0
            succeeded_feeds = 0
            last_item_at = float(sub.get("last_item_at") or 0.0)
            updated_feeds = []
            errors: list[str] = []
            collected: list[tuple[dict, dict]] = []

            for feed_spec in sub["feeds"]:
                feed_copy = dict(feed_spec)
                try:
                    fetched = feed_mod.fetch_feed(
                        feed_copy,
                        config,
                        mode=self.mode,
                        data_dir=self.library.folder,
                        work=collection["work"],
                        etag=str(feed_copy.get("etag") or ""),
                        last_modified=str(feed_copy.get("last_modified") or ""),
                        collection=collection,
                    )
                except (TransferError, ValueError, OSError) as exc:
                    msg = mask_feed_url(getattr(exc, "message", str(exc)))
                    errors.append(msg)
                    updated_feeds.append(feed_copy)
                    continue

                succeeded_feeds += 1
                if fetched.get("etag"):
                    feed_copy["etag"] = fetched["etag"]
                if fetched.get("last_modified"):
                    feed_copy["last_modified"] = fetched["last_modified"]
                updated_feeds.append(feed_copy)

                if fetched["status"] == 304:
                    not_modified += 1
                    continue

                for item in fetched["items"]:
                    collected.append((feed_copy, item))

            # Evaluate all fetched items together so each target_key picks at most ONE winner.
            items_only = [item for _, item in collected]
            decisions = rule_mod.evaluate_batch(
                items_only,
                sub,
                collection,
                installed_versions=installed,
                in_flight=in_flight,
                seen_hashes=seen_hashes,
                global_exclude=global_exclude,
                allow_global_v2=allow_global_v2,
            )

            for (feed_copy, item), decision in zip(collected, decisions):
                verdict = decision["verdict"]
                reason = decision["reason"]
                transfer_id = None
                if verdict in ("submit", "submit_v2"):
                    try:
                        transfer = self._submit_episode(
                            collection, sub, feed_copy, item, decision, config
                        )
                        transfer_id = transfer["id"]
                        if verdict == "submit_v2":
                            submitted_v2 += 1
                        else:
                            submitted += 1
                        last_item_at = max(last_item_at, now)
                        if item.get("infohash"):
                            seen_hashes.add(item["infohash"].lower())
                        tkey = decision["parsed"].get("target_key") or ""
                        if tkey:
                            in_flight[tkey] = {
                                "transfer_id": transfer_id,
                                "tier": "web",
                                "revision": int(decision["parsed"].get("revision") or 1),
                                "release_group": str(decision["parsed"].get("group") or ""),
                                "status": str(transfer.get("status") or "queued"),
                            }
                        action_name = (
                            "tracking_v2" if verdict == "submit_v2" else "tracking_hit"
                        )
                        self.library.record_activity(
                            action_name,
                            f"{tkey} · {item['title']}",
                            collection_id,
                        )
                        self.library.wake(collection_id)
                    except TransferError as exc:
                        verdict = "submit_error"
                        reason = mask_feed_url(exc.message)
                        errors.append(reason)
                else:
                    skipped += 1

                with self.library.store.tx() as run:
                    run(
                        """INSERT INTO feed_items(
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
                                   WHEN feed_items.verdict IN ('submit','submit_v2') AND feed_items.transfer_id IS NOT NULL
                                   THEN feed_items.verdict
                                   ELSE excluded.verdict
                               END,
                               reason=CASE
                                   WHEN feed_items.verdict IN ('submit','submit_v2') AND feed_items.transfer_id IS NOT NULL
                                   THEN feed_items.reason
                                   ELSE excluded.reason
                               END,
                               transfer_id=COALESCE(feed_items.transfer_id, excluded.transfer_id),
                               seen_at=CASE
                                   WHEN feed_items.verdict IN ('submit','submit_v2') AND feed_items.transfer_id IS NOT NULL
                                   THEN feed_items.seen_at
                                   ELSE excluded.seen_at
                               END""",
                        (
                            sub["id"],
                            item["guid"],
                            item.get("infohash") or "",
                            item["title"],
                            mask_feed_url(item.get("download_url") or ""),
                            mask_feed_url(item.get("detail_url") or ""),
                            item.get("size_bytes"),
                            item.get("published_at"),
                            dump(decision["parsed"]),
                            verdict,
                            reason,
                            transfer_id,
                            now,
                        ),
                    )

            # All feeds failed (zero feeds succeeded and nothing submitted).
            if errors and succeeded_feeds == 0 and submitted == 0 and submitted_v2 == 0:
                err_msg = errors[0]
                next_status, _ = self._record_sub_error(
                    collection_id, sub, updated_feeds, err_msg, now, stamp
                )
                return {
                    "collection_id": collection_id,
                    "polled": True,
                    "submitted": 0,
                    "submitted_v2": 0,
                    "skipped": skipped,
                    "not_modified": not_modified,
                    "status": next_status,
                    "error": err_msg,
                }

            # Partial error (some feeds succeeded or submitted, while at least one feed/submit failed).
            partial_err = ""
            if errors:
                partial_err = "部分源异常：" + "；".join(dict.fromkeys(errors))[:240]
                err_count = self._error_counts.get(sub["id"], 0) + 1
                self._error_counts[sub["id"]] = err_count
            else:
                self._error_counts.pop(sub["id"], None)

            interval = next_poll_interval(sub.get("air_weekday"), now)
            # Never silently flip a disabled/paused/completed subscription back to 'active'.
            if sub.get("enabled"):
                next_status = "active"
            else:
                next_status = (
                    sub["status"] if sub.get("status") in {"paused", "completed"} else "paused"
                )
            with self.library.store.tx() as run:
                run(
                    """UPDATE subscriptions
                       SET feeds=?, status=?, last_polled_at=?, next_poll_at=?,
                           last_item_at=?, last_error=?, updated=?
                       WHERE id=?""",
                    (
                        dump(updated_feeds),
                        next_status,
                        now,
                        now + interval,
                        last_item_at,
                        partial_err,
                        stamp,
                        sub["id"],
                    ),
                )
                if partial_err and sub.get("last_error") != partial_err:
                    self.library.log(
                        run, collection_id, "tracking_error", partial_err, now=stamp
                    )
            refreshed_sub = tracking_service.get_subscription(
                self.library, collection_id, include_items=False, include_secrets=False
            )
            completion = tracking_service.evaluate_completion(
                self.library, refreshed_sub, self.library.collection(collection_id)
            )
            out = {
                "collection_id": collection_id,
                "polled": True,
                "submitted": submitted,
                "submitted_v2": submitted_v2,
                "skipped": skipped,
                "not_modified": not_modified,
                "completed": completion["completed"],
                "status": "completed" if completion["completed"] else next_status,
            }
            if partial_err:
                out["error"] = partial_err
            return out
        except Exception as exc:
            log.exception("轮询订阅 %s 发生未预期异常", collection_id)
            err_msg = mask_feed_url(f"轮询异常：{exc}")[:300]
            next_status, _ = self._record_sub_error(
                collection_id, sub, updated_feeds, err_msg, now, stamp
            )
            return {
                "collection_id": collection_id,
                "polled": True,
                "submitted": 0,
                "submitted_v2": 0,
                "skipped": 0,
                "not_modified": 0,
                "status": next_status,
                "error": err_msg,
            }

    def poll_now(self, collection_id: str | None = None) -> dict:
        if collection_id is not None:
            return self.poll_subscription(collection_id, force=True)
        rows = self.library.store.all(
            """SELECT s.collection_id
               FROM subscriptions s
               JOIN collections c ON c.id = s.collection_id
               WHERE s.enabled=1 AND s.status IN ('active','error')
                 AND c.state='active' AND c.cancelled=0
               ORDER BY s.next_poll_at ASC"""
        )
        results = []
        for row in rows:
            results.append(self.poll_subscription(row["collection_id"], force=True))
        return {"total": len(results), "results": results}

    def _step(self) -> float:
        now = self.library.clock.now()
        due = self.library.store.one(
            """SELECT s.collection_id
               FROM subscriptions s
               JOIN collections c ON c.id = s.collection_id
               WHERE s.enabled=1 AND s.status IN ('active','error')
                 AND c.state='active' AND c.cancelled=0
                 AND s.next_poll_at <= ?
               ORDER BY s.next_poll_at ASC
               LIMIT 1""",
            (now,),
        )
        if due:
            self.poll_subscription(due["collection_id"])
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

    def _loop(self) -> None:
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                delay = self._step()
                self.failures = 0
            except Exception:
                self.failures += 1
                log.exception("RSS 追番轮询循环发生异常")
                delay = min(300.0, 15.0 * self.failures)
            if delay > 0:
                self.wake.wait(delay)
