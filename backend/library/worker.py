"""后台 worker 的一轮：领一张到期的片单，入库、补字幕、清理下载源，再定下一次什么时候看。"""

import logging
import uuid
from pathlib import Path

from ..activity import log_changes
from ..storage import dump, fingerprint
from .planning import Interrupted

log = logging.getLogger(__package__)  # 日志来源保持「backend.library」

# The next run of an order that has nothing to do until it is woken (see `wake`).
UNTIL_WOKEN = 1e15
# How often a complete collection with no downloads is looked at again.
SETTLED_REFRESH = 6 * 3600
# How often finished subscriptions are checked for 季度完结处理 (see tracking.season_end).
SEASON_END_INTERVAL = 600
# A pass that changes nothing waits twice as long as the one before, up to these (see `_pace`).
QUIET_REFRESH = 1800
QUIET_DOWNLOAD = 60  # While a download is on its way: its progress comes from these passes.
# Transfer states that change only when the user or this app acts (or, while retiring,
# when seeding ends). Any other state is a download on its way.
_SETTLED_TRANSFERS = {
    "ready",
    "retiring",
    "retired",
    "conflict",
    "rejected",
    "blocked",
    "demo_manual",
    "pack_review",
    "pack_incomplete",
}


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
    def _show_manual_matches(self, c, token, batch, plan, issues):
        """Show the verified matches while a large file is still being copied or muxed."""
        if not plan.get("swaps") and all(f.get("mode") == "existing" for f in plan["files"]):
            return
        previous = c["report"]
        if _manual_mappings(previous) == _manual_mappings(plan):
            return
        report, _ = self._record(c, batch, plan, issues)
        # Keep the last cleanup results until publication. In particular, cleanup_extras
        # reads the previous release's extras from this report to verify ownership.
        for field in ("extras", "source_cleanup", "fonts"):
            if field in previous:
                report[field] = previous[field]
        with self.store.tx() as run:
            updated = run(
                """UPDATE collections SET report=?,updated=?
                   WHERE id=? AND lease=? AND next_run<>0""",
                (dump(report), self.utcnow(), c["id"], token),
            )
            if not updated.rowcount:
                # A new decision during planning takes precedence. Release only our lease.
                run(
                    "UPDATE collections SET lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                    (c["id"], token),
                )
        if not updated.rowcount:
            raise Interrupted

    def _publish_ready(self, c, config, batch, plan, issues, *, token=None):
        from ..media import apply_plan, build_plan

        cid = c["id"]
        preview_only = bool(c["policy"].get("preview"))
        order_conflict = any(i.get("code") == "ORDER_CONFLICT" for i in issues)
        if not preview_only and not order_conflict:
            if token is not None:
                self._show_manual_matches(c, token, batch, plan, issues)
            result = apply_plan(
                self.folder,
                config,
                c,
                plan,
                lambda: self.runnable(cid),
                clock=self.clock,
            )
            if not self.runnable(cid):
                raise Interrupted
            issues.extend(result.get("issues", []))
            self._note_replaced(c, result)
            self._rename_film(c, config)
            self._ask_plex_to_scan(c, config, plan, result)
            if (
                result.get("published")
                or result.get("ancillary")
                or result.get("swapped")
                or result.get("replaced")
            ):
                enriched = self._with_subscription_meta(c)
                plan = build_plan(
                    self.folder, config, enriched, batch.get("assets", []), c["decisions"]
                )
        report, done = self._record(c, batch, plan, issues)
        if config["mode"] == "live":
            from ..media.fonts import collect
            from ..media.retirement import process, restore_report

            assets = batch.get("assets", [])
            restore_report(self.folder, cid, report)
            fonts = None
            if not order_conflict and (report["complete"] or not preview_only):
                fonts = collect(self.folder, config, c, assets)
                if fonts["covered"] or fonts["problems"]:
                    report["fonts"] = {
                        "files": len(fonts["outputs"]),
                        "problems": fonts["problems"],
                    }
                if fonts["added"]:
                    self.record_activity(
                        "fonts", f"已收集 {fonts['added']} 个字体到字体目录", cid
                    )
            with self.guard:
                # Removing sources must not overlap pausing, deleting or a new download.
                if not self.runnable(cid):
                    raise Interrupted
                cleanup = process(self, config, c, assets, plan, report, fonts)
            if cleanup:
                report["source_cleanup"] = cleanup
            done = report["complete"]
        return report, done

    def _fill_from_plex(self, c, batch, report):
        """Register in place the episodes Plex already has and this order has no file for
        (see `plex_import.fill`). Returns whether any were registered."""
        try:
            return self._plex_fill(c, batch, report)
        except Exception:  # A hint from Plex must never undo a finished publish.
            log.exception("未能登记 Plex 里已有的集")
            return False

    def _plex_fill(self, c, batch, report):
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
            or c["policy"].get("preview")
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
            self._refresh(cid, token)
        except Interrupted:
            pass  # The command that changed the state has already released the lease.

    def _refresh(self, cid, token):
        from ..media import MediaError, search_online
        from ..media.library_roots import ensure_root

        with self.work:
            with self.guard:
                c = self.collection(cid)
                previous_report = c["report"]
                if c["state"] in {"pausing", "resuming", "deleting"}:
                    self._finish_control(cid, c["state"])
                    return
                if c["cancelled"] or c["state"] != "active":
                    return
            try:
                c = self._settle_library(c)
            except MediaError as exc:
                # Keep the last verified rows visible and withhold new writes until the
                # existing files can be reconciled without a collision.
                self._withhold(
                    cid,
                    token,
                    previous_report,
                    exc,
                    stage="storage" if exc.code == "LIBRARY_UNMOUNTED" else "layout",
                    replaces={"layout", "storage"},
                    announce=True,
                )
                return
            config, batch, plan, issues = self.compute(c)
            report, done = self._publish_ready(c, config, batch, plan, issues, token=token)
            needs_search = self._wants_subtitle_search(c, config, report)
            if needs_search and dump(report) != dump(previous_report):
                # Publish playable episodes and expose progress before contacting subtitle providers.
                with self.store.tx() as run:
                    run(
                        "UPDATE collections SET report=?,updated=? WHERE id=? AND lease=?",
                        (dump(report), self.utcnow(), cid, token),
                    )
        if needs_search:
            from ..media.network import online_routes

            with online_routes(config):
                found = search_online(
                    self.folder,
                    config,
                    c,
                    [a for a in batch.get("assets", []) if Path(a["path"]).is_file()],
                    c["decisions"],
                )
        with self.work:
            if needs_search:
                row = self.store.one("SELECT * FROM collections WHERE id=?", (cid,))
                if not row or row["state"] != "active" or row["cancelled"]:
                    return
                c = self.from_row(row)
                try:
                    ensure_root(
                        self.folder,
                        c["library_root"],
                        demo=self._config_for(c)["mode"] == "demo",
                        register=False,
                    )
                except MediaError as exc:
                    self._withhold(
                        cid, token, previous_report, exc, stage="storage", replaces={"storage"}
                    )
                    return
                config, batch, plan, issues = self.compute(c)
                issues.extend(found.get("issues", []))
                report, done = self._publish_ready(c, config, batch, plan, issues, token=token)
            filled = self._fill_from_plex(c, batch, report)
            next_run = None
            if filled:
                next_run = self.now()  # Plan again at once with the episodes just registered.
            elif c.get("kind") == "tracking" and waits_for_rss(report, needs_search):
                # Counting finished downloads and unaired episodes, the rules below
                # took a mid-season subscription for a running download and checked
                # it every 5 seconds until the season ended.
                next_run = UNTIL_WOKEN
            else:
                delay = self._refresh_delay(config, batch, report, done)
            next_lifecycle = c.get("lifecycle", "collecting")
            if c.get("kind", "archive") == "archive" and next_lifecycle in {
                "collecting",
                "archived",
            }:
                next_lifecycle = "archived" if done else "collecting"
            quiet = (
                not filled
                and next_lifecycle == c.get("lifecycle")
                and dump(report) == dump(previous_report)
            )
            if next_run is None:
                moving = any(
                    t.get("status") not in _SETTLED_TRANSFERS for t in batch.get("transfers") or ()
                )
                next_run = self.now() + self._pace(cid, delay, quiet, moving)
            else:
                self._quiet.pop(cid, None)
            self._save_refresh(
                cid, token, report, previous_report, next_lifecycle, next_run, quiet
            )

    def _settle_library(self, c):
        """Put the files already in the library where this pass expects them, before planning.

        Returns the collection as it stands afterwards. Raises MediaError when the library
        folder is away or the existing files cannot be reconciled.
        """
        from ..media import MediaError
        from ..media.layout_migration import migrate_layout
        from ..media.library_roots import ensure_root

        if self._resume_relocation(c):
            # Finished an interrupted move to another library folder (see relocate).
            c = self.collection(c["id"])
        preview_only = bool(c["policy"].get("preview"))
        config = self._config_for(c)
        # Check the volume first: on an unmounted library every published file
        # looks missing, and the last verified report must not be overwritten.
        ensure_root(
            self.folder,
            c["library_root"],
            demo=config["mode"] == "demo",
            register=False,
        )
        self._follow_film(c, config)
        if not preview_only:
            self._reunite_film(c, config)
            self._rename_film(c, config)
        layout = migrate_layout(self.folder, config, c, apply=not preview_only)
        if layout.get("resumed_previous") and not preview_only:
            # Finish an interrupted earlier upgrade before planning the season extras.
            layout = migrate_layout(self.folder, config, c, apply=True)
        if layout["count"] and preview_only:
            raise MediaError(
                "LAYOUT_PREVIEW",
                f"有 {layout['count']} 个已入库文件可更新命名，请在入库预览中确认。",
            )
        return c

    def _withhold(self, cid, token, previous_report, exc, *, stage, replaces, announce=False):
        """Keep the last verified report, note what stopped this pass, and look again in a minute."""
        issue = exc.issue(stage=stage)
        issue["id"] = cid + "." + fingerprint(issue)[:16]
        other = [i for i in previous_report.get("issues", []) if i.get("stage") not in replaces]
        report = {
            **previous_report,
            "complete": False,
            "issues": [*other, issue],
        }
        with self.store.tx() as run:
            updated = run(
                "UPDATE collections SET report=?,updated=?,failure=NULL,next_run=?,lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                (dump(report), self.utcnow(), self.now() + 60, cid, token),
            )
            if announce and updated.rowcount and issue not in previous_report.get("issues", []):
                self.log(run, cid, "issue", exc.message, now=self.utcnow())

    @staticmethod
    def _wants_subtitle_search(c, config, report):
        """Whether a target still lacks a subtitle that an online search could bring."""
        is_tracking = c.get("kind") == "tracking"
        needs_search = any(
            r.get("source")
            and not (is_tracking and r.get("tier") == "web")
            and not (r["subtitle_satisfied"] or r["waived"])
            for r in report["rows"]
        )
        return needs_search and (
            config["mode"] == "demo" or bool(config.get("opensubtitles_key"))
        )

    @staticmethod
    def _refresh_delay(config, batch, report, done):
        """Seconds until the next pass, before _pace stretches it for a collection at rest."""
        if done and (report.get("source_cleanup") or {}).get("status") in {
            "completed",
            "legacy",
        }:
            return 1800  # Only watches for library files that disappear later.
        if done and not batch.get("transfers"):
            # Complete with nothing downloading, as adopted Plex seasons are from
            # the start. A library of several thousand such episodes re-probed
            # every five minutes would never let the disks rest.
            return SETTLED_REFRESH
        if done or not batch.get("transfers"):
            return 300
        if report["progress"]["downloaded"] == report["progress"]["total"]:
            return 60
        return 5 if config["mode"] == "live" else 2

    def _save_refresh(self, cid, token, report, previous_report, lifecycle, next_run, quiet):
        """Release the lease with the outcome of this pass and log what changed."""
        with self.store.tx() as run:
            if quiet:
                # Nothing to show: leave the report, and the time it last changed, alone.
                run(
                    """UPDATE collections SET failure=NULL,
                           next_run=CASE WHEN next_run=0 THEN 0 ELSE ? END,lease=NULL,
                           lease_until=0 WHERE id=? AND lease=?""",
                    (next_run, cid, token),
                )
                return
            updated = run(
                """UPDATE collections SET report=?,lifecycle=?,updated=?,failure=NULL,
                       next_run=CASE WHEN next_run=0 THEN 0 ELSE ? END,lease=NULL,
                       lease_until=0 WHERE id=? AND lease=?""",
                (
                    dump(report),
                    lifecycle,
                    self.utcnow(),
                    next_run,
                    cid,
                    token,
                ),
            )
            if updated.rowcount:
                log_changes(self.log, run, cid, previous_report, report)

    def _pace(self, cid, delay, quiet, moving):
        """Seconds until the next pass of an order. A pass that changed nothing waits twice as
        long as the one before, up to half an hour; a running download is still looked at
        every minute, since its progress comes from these passes. Any change, or the user
        waking the order, starts again from `delay`.

        An order that is not complete and has nothing on its way (the last episodes of a
        season pack nobody is downloading, a season pack waiting to be confirmed) used to be
        planned again every five seconds: the downloader asked, every file looked at and the
        whole report written back, around the clock, with nothing ever changing.
        """
        cap = QUIET_DOWNLOAD if moving else QUIET_REFRESH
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
                """SELECT id,next_run FROM collections WHERE ((NOT cancelled AND state='active')
                OR state IN ('pausing','resuming','deleting')) AND next_run<=? AND lease_until<?
                ORDER BY next_run LIMIT 1""",
                (now, now),
            ).first()
            if due is None:
                return None
            run(
                "UPDATE collections SET lease=?,lease_until=?,next_run=-1 WHERE id=?",
                (token, now + 120, due[0]),
            )
        if due[1] <= 0:
            self._quiet.pop(due[0], None)  # Woken (see `wake`): start again from the shortest wait.
        return due[0]

    def _work_once(self):
        """Process one due order. Returns whether there was anything to do."""
        token = uuid.uuid4().hex
        cid = self._claim(token)
        if not cid:
            return False
        try:
            self.refresh(cid, token)
        except Exception as exc:
            # Only domain codes and exception types are safe to persist; network exceptions can contain tokens.
            reason = getattr(exc, "code", None) or type(exc).__name__
            with self.store.tx() as run:
                previous_failure = run(
                    "SELECT failure FROM collections WHERE id=? AND lease=?",
                    (cid, token),
                ).scalar()
                updated = run(
                    "UPDATE collections SET failure=?,next_run=?,lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                    (str(reason), self.now() + 20, cid, token),
                )
                if updated.rowcount and previous_failure != str(reason):
                    self.log(
                        run,
                        cid,
                        "worker_error",
                        "后台处理未完成，稍后会重试",
                        now=self.utcnow(),
                    )
        return True

    def _maintain(self):
        if self.clock.monotonic() < self.maintained:
            return
        from ..maintenance import prune

        prune(self.folder, self.store, self.default["mode"])
        self.maintained = self.clock.monotonic() + 24 * 3600

    def _season_end(self):
        """Hand one finished subscription to 季度完结处理 when it is due (at most every 10 minutes)."""
        if self.clock.monotonic() < self.season_checked:
            return False
        from ..tracking import season_end

        try:
            done = season_end.step(self)
        except Exception as exc:
            log.error("季度完结处理检查失败：%s", type(exc).__name__)
            done = False
        if not done:
            self.season_checked = self.clock.monotonic() + SEASON_END_INTERVAL
        return done

    def _step(self):
        busy = self._work_once() or self._season_end()
        if not busy:
            self._maintain()
        return 0 if busy else 0.6

    def _failure_delay(self, failures):
        # A locked or full database must not end the only worker thread. The
        # order stays leased for at most two minutes and is then retried.
        return min(30, 2 * failures)

    def _before_start(self):
        try:
            from ..media.supersede import recover_pending_swaps

            recover_pending_swaps(self.folder, clock=self.clock)
        except Exception as exc:
            log.error("启动恢复未完成洗集事务失败：%s", type(exc).__name__)
        try:
            self.record_activity("startup", "片库已启动，开始检查下载任务")
        except Exception as exc:
            log.error("无法写入启动记录：%s", type(exc).__name__)

    def close(self, timeout=None):
        # 线程真的停了才释放数据库连接；还在处理文件时交给进程退出收尾。
        if super().close(timeout):
            self.store.engine.dispose()
