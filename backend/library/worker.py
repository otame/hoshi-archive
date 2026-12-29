"""串行规划和发布。文件就绪、编辑或恢复时领取片单，向独立服务交付处理结果。"""

import logging
import time
import uuid
from pathlib import Path

from ..activity import REASONS, log_changes, log_issues, publication_message
from ..storage import dump, fingerprint, needs_preview
from .planning import LEASE_SECONDS, Interrupted

log = logging.getLogger(__package__)  # 日志来源保持「backend.library」

# The next run of an order that has nothing to do until it is woken (see `wake`).
UNTIL_WOKEN = 1e15
# How often a complete collection with no downloads is looked at again.
SETTLED_REFRESH = 6 * 3600
# How often finished subscriptions are checked for 季度完结处理 (see tracking.season_end).
SEASON_END_INTERVAL = 600
# A pass that changes nothing waits twice as long as the one before, up to these (see `_pace`).
QUIET_REFRESH = 1800
QUIET_DOWNLOAD = 60  # 远端已就绪但本地还看不到文件时的重试上限。


def waits_for_rss(report, needs_search=False):
    """A subscription with nothing in motion: every episode that has a file is in the
    library and every download is finished and cleaned up. Only the RSS poller (which
    wakes the order when it submits the next episode), the user or a restart brings
    anything new, so it is not checked on a timer."""
    return (
        not needs_search
        and all(row.get("published") for row in report["rows"] if row.get("source"))
        and all(t.get("status") == "retired" for t in report.get("transfers") or ())
    )


def _manual_mappings(report):
    return {
        v["asset_id"]: (v["keys"], bool(v.get("extra")))
        for v in report.get("videos", [])
        if v.get("mapping") == "manual"
    }


class Worker:
    def _show_manual_matches(self, c, lease, batch, plan, issues):
        """Show the verified matches before anything is published."""
        if not plan.get("swaps") and all(f.get("mode") == "existing" for f in plan["files"]):
            return
        previous = c["report"]
        if _manual_mappings(previous) == _manual_mappings(plan):
            return
        report, _ = self._record(c, batch, plan, issues)
        self._keep_results(previous, report)
        self._publication(c, report, staging=True)
        with lease.write() as run:
            run(
                "UPDATE collections SET report=?,updated=? WHERE id=?",
                (dump(report), self.utcnow(), c["id"]),
            )

    @staticmethod
    def _keep_results(previous, report):
        """Keep the last cleanup results until publication. In particular, cleanup_extras
        reads the previous release's extras from this report to verify ownership."""
        for field in ("extras", "source_cleanup", "fonts", "publishing"):
            if field in previous:
                report[field] = previous[field]

    def _publication(self, c, report, *, staging):
        """文件先于报告落盘。中断后即使这轮没写文件，也能从报告差集找回尚未通知的集。"""
        from ..media.subtitles import database

        previous = c["report"]
        known = {r["key"] for r in previous.get("rows", []) if r.get("published")}
        current = {r["key"] for r in report["rows"] if r["published"] and not r.get("replaced")}
        added = current - known
        if added:
            # 认领和 Plex 自动补齐都由 adopt 原样登记。下载源清理后报告也可能
            # 以成品作为 source，只有台账保留真正的原始来源。
            with database(self.folder) as db:
                added.difference_update(r["target"] for r in db.execute(
                    "SELECT target FROM published WHERE collection=? AND source=dest", (c["id"],)
                ))
        pending = added | (set(previous.get("publishing", [])) & current)
        if staging:
            if pending:
                report["publishing"] = sorted(pending)
            else:
                report.pop("publishing", None)
            return None
        report.pop("publishing", None)
        return publication_message(pending, report) if pending else None

    def _publish_ready(self, c, config, batch, plan, issues, *, lease=None):
        """Write what is ready. Returns the report and whether the order is done. Files that
        take long are left to the staging thread, which wakes the order when one is ready."""
        from ..media import apply_plan, approval, build_plan
        from ..media.staging import Stager

        cid = c["id"]
        staging = False
        proceed = lease.current if lease else lambda: self.runnable(cid)
        preview_only = needs_preview(c)
        order_conflict = any(i.get("code") == "ORDER_CONFLICT" for i in issues)
        stager = Stager(self.folder, config, c, self.staging)
        writing = not order_conflict and (not preview_only or self._approved(cid, plan, issues))
        if writing:
            if lease:
                self._show_manual_matches(c, lease, batch, plan, issues)
                lease.check()
            try:
                result = apply_plan(
                    self.folder, config, c, plan, proceed, clock=self.clock, stager=stager
                )
            finally:
                self.staging.notified.set()  # 共用的成品可能已入库，等它的其他片单也要唤醒。
            self._after_publish(c, config, plan, result, proceed)
            staging = bool(result.get("staging"))
            issues.extend(result.get("issues", []))
            if (
                result.get("written")
                or result.get("recorded")
                or result.get("swapped")
                or result.get("replaced")
            ):
                enriched = self._with_subscription_meta(c)
                plan = build_plan(
                    self.folder, config, enriched, batch.get("assets", []), c["decisions"]
                )
                if preview_only and approval.finished(plan):
                    approval.withdraw(self.folder, cid)
            elif preview_only and approval.finished(plan):
                approval.withdraw(self.folder, cid)
        if proceed():
            stager.settle()
        report, done = self._record(c, batch, plan, issues)
        batch["plan_finished"] = not staging and approval.finished(plan)
        if config["mode"] == "live":
            from ..media.fonts import collect, report_summary
            from ..media.retirement import finished_assets, prepare, restore_report

            assets = batch.get("assets", [])
            restore_report(self.folder, cid, report)
        if staging:
            # The rest of the season is still to be written. Fonts and the evidence for
            # removing download sources wait for the pass that finishes it.
            self._keep_results(c["report"], report)
        batch["publication"] = self._publication(c, report, staging=staging)
        if staging:
            return report, False
        if config["mode"] == "live":
            fonts = None
            if not proceed():
                raise Interrupted
            if not order_conflict:
                ready = assets
                if preview_only and not report["complete"]:
                    # 需要预览的片单还没收齐时，只收已经确认入库的那几个下载里的字体：
                    # 清理下载源按单个下载判断，字体也要跟着，否则清理一直说字体没收集。
                    ready = finished_assets(self.folder, c, assets, plan, report)
                fonts = collect(self.folder, config, c, ready)
                if fonts["packages"]:
                    # 已清理的下载收集过的字体也算在内（见 restore_report）。
                    kept = (report.get("fonts") or {}).get("files", 0)
                    report["fonts"] = report_summary(fonts)
                    report["fonts"]["files"] = max(kept, report["fonts"]["files"])
                if fonts["added"]:
                    self.record_activity(
                        "fonts", f"已收集 {fonts['added']} 个字体到字体目录", cid
                    )
            if not proceed():
                raise Interrupted
            cleanup = prepare(self, config, c, assets, plan, report, fonts, lease)
            if cleanup:
                report["source_cleanup"] = cleanup
            done = report["complete"]
        return report, done

    def _fill_from_plex(self, c, batch, report, *, lease=None):
        """Register in place the episodes Plex already has and this order has no file for
        (see `plex_import.fill`). Returns whether any were registered."""
        try:
            return self._plex_fill(c, batch, report, lease=lease)
        except Interrupted:
            raise
        except Exception:  # A hint from Plex must never undo a finished publish.
            log.exception("未能登记 Plex 里已有的集")
            return False

    def _plex_fill(self, c, batch, report, *, lease=None):
        from .. import plex
        from ..media import MediaError
        from ..plex_import import _span, fill

        cid = c["id"]
        missing = sorted(
            row["key"]
            for row in report["rows"]
            if not (row.get("published") or row.get("downloaded") or row.get("covering_transfers"))
        )
        # A download still running may bring these episodes itself; a preview order
        # writes nothing until the user confirms.
        if (
            not missing
            or needs_preview(c)
            # Downloaded files whose episodes were not recognised may be these very ones.
            or any(i.get("code") == "PACK_OUTSIDE" for i in report.get("issues") or ())
            or any(
                t.get("status") not in {"ready", "retiring", "retired"}
                for t in batch.get("transfers") or ()
            )
        ):
            self._plex_filled.pop(cid, None)
            return False
        config = self.config()
        if not config.get("plex_url"):
            return False
        status, _ = plex.snapshot(self.folder, config, activity=self.record_activity)
        if status.get("state") != "ready":
            return False
        # Each Plex snapshot is read once per set of missing episodes: an order whose
        # last episodes never come is planned again every few seconds.
        seen = (status.get("updated"), tuple(missing))
        last = self._plex_filled.get(cid)
        if last and last[:2] == seen:
            return False
        with self.guard:
            if lease:
                lease.check()
            if not self.runnable(cid):
                return False
            try:
                added, reason = fill(self, c, missing)
            except MediaError as exc:
                added, reason = [], exc.message
        told = last[2] if last else ""
        self._plex_filled[cid] = (*seen, reason)
        if added:
            detail = f"Plex 里已有 {_span(added)}，原样登记进片单，文件保持原样"
            if reason:
                detail += f"；{reason}"
            self.record_activity("adopted", detail, cid)
        elif reason and reason != told:
            self.record_activity("adopted", f"Plex 里已有的集没有登记：{reason}", cid)
        return bool(added)

    def _ask_plex_to_scan(self, c, config, plan, result):
        """Hand the work folders this publish wrote to or deleted from to Plex."""
        try:
            self._plex_scan_folders(c, config, plan, result)
        except Exception:  # A hint to Plex must never undo a finished publish.
            log.exception("未能安排 Plex 扫描")

    def _plex_scan_folders(self, c, config, plan, result):
        from .. import plex
        from ..media.publish import library_root

        # Each pass applies the plan again; files that were already in place are no news
        # to Plex. Asking anyway would scan the library every few seconds while a season
        # downloads, and every scan is followed by a full read of the library.
        written = set(result.get("written") or ())
        swapped = set(result.get("swapped") or ())
        paths = [f["destination"] for f in plan.get("files") or () if f["key"] in written]
        paths += [
            s["destination"] for s in plan.get("swaps") or () if s.get("key") in swapped
        ]
        for entry in result.get("replaced") or ():
            paths.extend(entry.get("removed") or ())
        if not paths:
            return
        settings = self.config()
        roots = {library_root(config, c)}
        for name in ("tv_root", "movie_root", "tracking_root"):
            if settings.get(name):
                roots.add(Path(settings[name]).resolve())
        roots.update(Path(p).resolve() for p in settings.get("extra_tv_roots", []))
        folders = set()
        for raw in paths:
            path = Path(raw)
            for root in sorted(roots, key=lambda r: len(r.parts), reverse=True):
                if path.is_relative_to(root):
                    rel = path.relative_to(root)
                    # The work's own folder: the season, its extras and any deleted
                    # old versions all sit under it.
                    folders.add(str(root / rel.parts[0]) if len(rel.parts) > 1 else str(root))
                    break
        plex.request_scan(self.folder, settings, sorted(folders), self.record_activity)

    def refresh(self, cid, token):
        try:
            with self._media_session(cid, token) as (c, lease):
                try:
                    self._refresh(c, lease)
                except Interrupted:
                    raise
                except Exception as exc:
                    # 错误原文可能包含凭据，只保存领域错误码或异常类型。
                    reason = str(getattr(exc, "code", None) or type(exc).__name__)
                    self.record_error(reason)
                    with lease.write() as run:
                        run(
                            "UPDATE collections SET failure=?,next_run=? WHERE id=?",
                            (reason, self.now() + 20, cid),
                        )
                        if c["failure"] != reason:
                            summary = REASONS.get(reason, "后台处理未完成")
                            self.log(run, cid, "worker_error", f"{summary}，稍后会重试")
            if self.default["mode"] == "live":
                self.cleanup.wake_event.set()
        except Interrupted:
            pass  # 唤醒、停止或租约失效。保留当前排期。

    def _refresh(self, c, lease):
        from ..media import MediaError
        from ..media.core import watching_probes

        cid = c["id"]
        previous_report = c["report"]
        title = (c.get("work") or {}).get("title") or ""
        total_targets = len(c.get("targets") or ())
        with self.working(
            cid=cid,
            action="organize",
            title=title,
            pending_files=total_targets,
            archive_review=c.get("lifecycle") == "archived",
            timeout=None,
        ):
            lease.check()
            try:
                self._settle_library(c, lease)
            except MediaError as exc:
                # Keep the last verified rows visible and withhold new writes until the
                # existing files can be reconciled without a collision.
                self._withhold(
                    cid,
                    lease,
                    previous_report,
                    exc,
                    stage="storage" if exc.code == "LIBRARY_UNMOUNTED" else "layout",
                    replaces={"layout", "storage"},
                    announce=True,
                )
                return
            self.update_work_progress(cid, stage="identifying", pending_files=total_targets)
            seen = set()

            def probed(path):
                # 同一个文件会读几遍，只算一次；多集合一或带特典时文件数和集数不等，剩余数不减到零。
                if path not in seen:
                    seen.add(path)
                    self.update_work_progress(
                        cid, pending_files=max(1, total_targets - len(seen))
                    )

            with watching_probes(probed):
                config, batch, plan, issues = self.compute(c)
            recognized = int((plan.get("progress") or {}).get("downloaded") or 0)
            self.update_work_progress(
                cid,
                stage="organizing",
                pending_files=max(0, total_targets - recognized),
            )
            if left := self._remapping(c, batch):
                # 上一份报告原样保留，什么都不写。核对完成的通知会马上再唤醒一次。
                with lease.write() as run:
                    run("UPDATE collections SET failure=NULL,next_run=? WHERE id=?", (self.now() + left, cid))
                return
            report, done = self._publish_ready(c, config, batch, plan, issues, lease=lease)
            lease.check()
            filled = self._fill_from_plex(c, batch, report, lease=lease)
            next_lifecycle = c.get("lifecycle", "collecting")
            if c.get("kind", "archive") == "archive" and next_lifecycle in {
                "collecting",
                "archived",
            }:
                next_lifecycle = "archived" if done else "collecting"
            quiet = (
                not filled
                and not batch["publication"]
                and next_lifecycle == c.get("lifecycle")
                and dump(report) == dump(previous_report)
            )
            next_run = self._next_media_run(c, batch, report, done, quiet, filled)
            self._save_refresh(
                c, config, lease, report, batch["publication"], next_lifecycle, next_run, quiet
            )
            self._end_previews(c, batch, report)
            self.online.wake_event.set()
            filler = getattr(self, "subtitle_autofill", None)
            if filler is not None and not quiet and any(
                row.get("published") and not row.get("subtitle_satisfied") and not row.get("waived")
                for row in report.get("rows") or ()
            ):
                filler.wake.set()
        if batch.get("verify_local"):
            from ..transfers import cloud_jobs

            cloud_jobs.request_local_check(self, batch["verify_local"])
        self.inspection.schedule(c, report, lease)

    def _settle_library(self, c, lease):
        """Put the files already in the library where this pass expects them, before planning.

        Raises MediaError when the library folder is away or the existing files cannot
        be reconciled. A resumed relocation may itself change the inputs and wake us.
        """
        from ..media import MediaError
        from ..media.inventory_reorg import check_pending
        from ..media.layout_migration import migrate_layout
        from ..media.library_roots import ensure_root

        check_pending(self.folder, c["id"])
        self._resume_relocation(c)
        lease.check()
        preview_only = needs_preview(c)
        config = self._config_for(c)
        # Check the volume first: on an unmounted library every published file
        # looks missing, and the last verified report must not be overwritten.
        ensure_root(
            self.folder,
            c["library_root"],
            register=False,
        )
        lease.check()
        self._follow_film(c, config)
        if not preview_only:
            lease.check()
            self._reunite_film(c, config)
            lease.check()
            self._rename_film(c, config)
        lease.check()
        layout = migrate_layout(self.folder, config, c, apply=not preview_only)
        if layout.get("resumed_previous") and not preview_only:
            # Finish an interrupted earlier upgrade before planning the season extras.
            lease.check()
            layout = migrate_layout(self.folder, config, c, apply=True)
        if layout["count"] and preview_only:
            raise MediaError(
                "LAYOUT_PREVIEW",
                f"有 {layout['count']} 个已入库文件可更新命名，请在入库预览中确认。",
            )
        lease.check()

    def _withhold(self, cid, lease, previous_report, exc, *, stage, replaces, announce=False):
        """Keep the last verified report, note what stopped this pass, and look again in a minute."""
        issue = exc.issue(stage=stage)
        issue["id"] = cid + "." + fingerprint(issue)[:16]
        other = [i for i in previous_report.get("issues", []) if i.get("stage") not in replaces]
        report = {
            **previous_report,
            "complete": False,
            "issues": [*other, issue],
        }
        with lease.write() as run:
            run(
                "UPDATE collections SET report=?,updated=?,failure=NULL,next_run=? WHERE id=?",
                (dump(report), self.utcnow(), self.now() + 60, cid),
            )
            if announce:
                log_issues(self.log, run, cid, previous_report, report)

    def _next_media_run(self, c, batch, report, done, quiet, filled):
        """下载中的文件等待持久通知。已到达但暂时无法读取的文件由入库独立重试。"""
        cid = c["id"]
        states = {t["status"] for t in batch.get("transfers") or ()}
        if filled:
            self._quiet.pop(cid, None)
            return self.now()
        if "waiting_files" in states:
            return self.now() + self._pace(cid, 5, quiet, True)
        if (c.get("kind") == "tracking" and waits_for_rss(report)) or (
            states - {"ready", "retiring", "retired"} and not report.get("issues")
        ):
            self._quiet.pop(cid, None)
            return UNTIL_WOKEN
        if done and (report.get("source_cleanup") or {}).get("status") in {"completed", "legacy"}:
            delay = 1800
        elif done and not states:
            delay = SETTLED_REFRESH
        elif not done and batch.get("assets") and not needs_preview(c):
            delay = 60
        else:
            delay = 300
        return self.now() + self._pace(cid, delay, quiet, False)

    def _save_refresh(self, c, config, lease, report, publication, lifecycle, next_run, quiet):
        """Save the outcome of this pass and log what changed."""
        cid = lease.cid
        with lease.write() as run:
            self.online.schedule(c, report, lease, run, config)
            if quiet:
                # Nothing to show: leave the report, and the time it last changed, alone.
                run(
                    "UPDATE collections SET failure=NULL,next_run=? WHERE id=?",
                    (next_run, cid),
                )
                return
            run(
                """UPDATE collections SET report=?,lifecycle=?,updated=?,failure=NULL,next_run=?
                   WHERE id=?""",
                (dump(report), lifecycle, self.utcnow(), next_run, cid),
            )
            log_changes(self.log, run, cid, c["report"], report)
            if publication:
                self.log(run, cid, "published", publication)

    def _pace(self, cid, delay, quiet, waiting_files):
        """没有变化就延长本地复核间隔，收到新的输入或人工请求时从头计时。"""
        cap = QUIET_DOWNLOAD if waiting_files else QUIET_REFRESH
        if not quiet or delay >= cap:
            self._quiet.pop(cid, None)
            return delay
        delay = min(cap, max(delay, 2 * self._quiet.get(cid, 0)))
        self._quiet[cid] = delay
        return delay

    def _claim(self, token):
        now = self.now()
        with self.store.tx() as run:
            due = run(
                """SELECT id,next_run FROM collections WHERE cancelled=0 AND state='active'
                AND next_run<=? AND lease_until<=?
                ORDER BY next_run>0, lifecycle='archived', next_run, rowid LIMIT 1""",
                (now, now),
            ).first()
            if due is None:
                return None
            run(
                "UPDATE collections SET lease=?,lease_until=?,next_run=-1 WHERE id=?",
                (token, now + LEASE_SECONDS, due[0]),
            )
        if due[1] <= 0:
            self._quiet.pop(due[0], None)  # Woken (see `wake`): start again from the shortest wait.
        return due[0]

    def _work_once(self):
        """Process one due order. Returns whether there was anything to do."""
        if self.thread is None:
            self.downloads.step()
            while self.download_events._step() == 0:
                pass
            self.staging.step()
        self._wake_prepared()
        token = uuid.uuid4().hex
        cid = self._claim(token)
        if not cid:
            return False
        self.refresh(cid, token)
        return True

    def refresh_collection(self, cid):
        """只立即刷新当前这一张片单，避免刚认领后干等队列；已被占用或整理繁忙时立即返回并提前排期。"""
        if not self.work.acquire(blocking=False):
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET next_run=0 WHERE id=? AND cancelled=0 AND state='active'",
                    (cid,),
                )
            self.changed.set()
            return False
        try:
            now = self.now()
            token = uuid.uuid4().hex
            with self.store.tx() as run:
                updated = run(
                    """UPDATE collections SET lease=?,lease_until=?,next_run=-1
                       WHERE id=? AND cancelled=0 AND state='active' AND lease_until<=?""",
                    (token, now + LEASE_SECONDS, cid, now),
                )
                if not updated.rowcount:
                    run(
                        "UPDATE collections SET next_run=0 WHERE id=? AND cancelled=0 AND state='active'",
                        (cid,),
                    )
                    self.changed.set()
                    return False
            self._quiet.pop(cid, None)
            self.refresh(cid, token)
            return True
        finally:
            self.work.release()
        return True

    def _wake_prepared(self):
        """唤醒等暂存文件的片单。通知先落盘，交付后才删掉：文件写好时片单可能正在整理，
        结束时会改写排期，所以等租约放开再唤醒。不推进输入版本，用户手里的预览仍然有效。"""
        from ..media import staging

        if not self.staging.notified.is_set():
            return
        self.staging.notified.clear()
        now, delivered = self.now(), []
        rows = staging.notices(self.folder)
        for row in rows:
            key = (row["collection"], now)
            with self.store.tx() as run:
                run("UPDATE collections SET next_run=0 WHERE id=? AND lease_until<=?", key)
                leased = run("SELECT 1 FROM collections WHERE id=? AND lease_until>?", key).first()
            if not leased:
                delivered.append(row)
        if delivered:
            staging.delivered(self.folder, delivered)
        if len(delivered) < len(rows):
            self.staging.notified.set()

    def _sweep_staging(self):
        """启动后清一次上次中断留下的暂存文件。入库线程是这些名字的唯一写入者。"""
        from ..media import staging

        config = self.config()
        roots = {config.get(name) for name in ("tv_root", "movie_root", "tracking_root")}
        roots |= {r["library_root"] for r in self.store.all("SELECT DISTINCT library_root FROM collections")}
        folders = {Path(root) / ".anime-bd-staging" for root in roots if root}
        if config.get("staging_root"):
            folders.add(Path(config["staging_root"]))
        with self.work:
            for folder in folders:
                try:
                    staging.sweep(self.folder, folder)
                except OSError as exc:
                    log.warning("无法清理暂存目录：%s", type(exc).__name__)

    def _season_end(self):
        """Hand one finished subscription to 季度完结处理 when it is due (at most every 10 minutes)."""
        if self.clock.monotonic() < self.season_checked:
            return False
        from ..tracking import season_end

        done = season_end.step(self)
        if not done:
            self.season_checked = self.clock.monotonic() + SEASON_END_INTERVAL
        return done

    def _step(self):
        if not self._swept:
            self._swept = True
            self._sweep_staging()
        return 0 if self._work_once() else 0.6

    def _failure_delay(self, failures):
        # A locked or full database must not end the only worker thread. The
        # order stays leased for at most two minutes and is then retried.
        return min(30, 2 * failures)

    def _before_start(self):
        try:
            from ..media.publish import load_verified
            from ..media.supersede import recover_pending_swaps

            recover_pending_swaps(self.folder, clock=self.clock)
            load_verified(self.folder)
        except Exception as exc:
            log.error("启动恢复未完成洗集事务失败：%s", type(exc).__name__)
        try:
            self.record_activity("startup", "片库已启动，开始检查下载任务")
        except Exception as exc:
            log.error("无法写入启动记录：%s", type(exc).__name__)

    def signal_stop(self):
        super().signal_stop()
        for service in self.services:
            service.signal_stop()

    def close(self, timeout=None):
        """``timeout`` 是所有线程合计的时限；不传时各线程按自己的 join_timeout 等。"""
        deadline = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        self.signal_stop()
        for service in self.services:
            service.close(left())
        self.plan_jobs.close(self.join_timeout if deadline is None else left())
        # 线程真的停了才释放数据库连接；还在处理文件时交给进程退出收尾。
        if super().close(left()) and all(
            w.thread is None or not w.thread.is_alive() for w in (*self.services, self)
        ):
            self.store.engine.dispose()
