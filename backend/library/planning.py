"""基于已核对的本地快照规划入库、生成报告、人工预览和确认。"""

import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from ..schemas.errors import CodedError, inactive
from ..settings import known_media_roots
from ..storage import dump, fingerprint, json_dict, needs_preview
from .plan_jobs import Busy

log = logging.getLogger(__package__)  # 日志来源保持「backend.library」
LEASE_SECONDS = 120
#: 确认入库时等片库这么久，等不到就排队。
CONFIRM_WAIT = 1.0
#: 改过集号以后，最多等这么久的重新核对；期间保留上一份结果。
REMAP_GRACE = 60


class Interrupted(Exception):
    """处理期间片单输入、状态或租约已经变化。"""


@dataclass(frozen=True)
class MediaLease:
    library: object
    cid: str
    token: str
    revision: int

    def current(self):
        return bool(self.library.store.one(
            """SELECT 1 FROM collections WHERE id=? AND lease=? AND media_revision=?
               AND state='active' AND cancelled=0 AND lease_until>?""",
            (self.cid, self.token, self.revision, self.library.now()),
        ))

    def check(self):
        if not self.current():
            raise Interrupted

    @contextmanager
    def write(self):
        """先取得短写事务，再核实所有权，检查和写回期间不能插入新唤醒。"""
        with self.library.store.tx() as run:
            valid = run(
                """SELECT 1 FROM collections WHERE id=? AND lease=? AND media_revision=?
                   AND state='active' AND cancelled=0 AND lease_until>?""",
                (self.cid, self.token, self.revision, self.library.now()),
            ).first()
            if not valid:
                raise Interrupted
            yield run

    def renew(self, stop):
        while not stop.wait(LEASE_SECONDS / 3):
            try:
                with self.write() as run:
                    run("UPDATE collections SET lease_until=? WHERE id=?",
                        (self.library.now() + LEASE_SECONDS, self.cid))
            except Interrupted:
                return
            except Exception as exc:
                log.error("片单续租失败：%s", type(exc).__name__)


class Planning:
    @contextmanager
    def _media_session(self, cid, token=None):
        """后台使用已领的租约。人工操作只借用租约，不改动原有入库时间。"""
        from ..transfers.commands import publication_slot

        manual = token is None
        if manual:
            token = uuid.uuid4().hex
            with self.store.tx() as run:
                now = self.now()
                row = run("SELECT * FROM collections WHERE id=?", (cid,)).mappings().first()
                if not row or row["state"] == "deleted":
                    raise HTTPException(404, "找不到片单")
                if row["cancelled"] or row["state"] != "active":
                    raise inactive()
                if row["lease_until"] > now:
                    raise Busy("后台正在整理这张片单，请稍后再试")
                run("UPDATE collections SET lease=?,lease_until=? WHERE id=?",
                    (token, now + LEASE_SECONDS, cid))
        else:
            row = self.store.one("SELECT * FROM collections WHERE id=? AND lease=?", (cid, token))
            if not row:
                raise Interrupted
        lease = MediaLease(self, cid, token, row["media_revision"])
        stop = threading.Event()
        keeper = threading.Thread(target=lease.renew, args=(stop,), name="media-lease", daemon=True)
        try:
            keeper.start()
            with publication_slot(self, cid) as available:
                if not available:
                    if manual:
                        raise HTTPException(409, "正在移除下载，请稍后再试")
                    with lease.write() as run:
                        run("UPDATE collections SET next_run=? WHERE id=? AND next_run=-1",
                            (self.now() + 2, cid))
                    raise Interrupted
                lease.check()
                yield self.from_row(row), lease
        except Interrupted:
            if manual:
                raise HTTPException(409, "片单状态已变化，请重新预览") from None
            raise
        finally:
            stop.set()
            keeper.join()
            # 过期后可能已有新的执行者。只释放自己的租约，不动任何排期或报告。
            with self.store.tx() as run:
                run("UPDATE collections SET lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                    (cid, token))

    def _config_for(self, c):
        config = self.config()
        config["movie_root" if c["work"]["kind"] == "movie" else "tv_root"] = c[
            "library_root"
        ]
        return config

    def _order_conflict(self, c):
        if c["work"]["kind"] != "tv":
            return False
        own = c["work"]
        own_root = Path(c["library_root"]).resolve()
        own_seasons = {t.get("season") for t in c.get("targets") or []}
        rows = self.store.all(
            "SELECT id, work, ordering, targets, state, library_root FROM collections WHERE id<>?",
            (c["id"],),
        )
        for r in rows:
            if Path(r["library_root"]).resolve() != own_root:
                continue
            other = json.loads(r["work"])
            same = (own["provider"], str(own["source_id"])) == (
                other["provider"],
                str(other["source_id"]),
            )
            same_name = (own["title"], own["year"]) == (other["title"], other["year"])
            incompatible = (c["order"], own["provider"]) != (
                r["ordering"],
                other["provider"],
            )
            if not incompatible or not (same or same_name):
                continue
            # H74：剧集组不包含 S00 特别篇时，S00（aired）可与同库正篇剧集组共存，不切换整剧排序。
            other_seasons = {t.get("season") for t in json.loads(r["targets"] or "[]")}
            if own["provider"] == other.get("provider"):
                if (
                    own_seasons == {0}
                    and c["order"] == "aired"
                    and str(r["ordering"]).startswith("group:")
                    and 0 not in other_seasons
                ) or (
                    other_seasons == {0}
                    and r["ordering"] == "aired"
                    and str(c["order"]).startswith("group:")
                    and 0 not in own_seasons
                ):
                    continue
            rep_row = self.store.one("SELECT report FROM collections WHERE id=?", (r["id"],))
            report = json_dict(rep_row["report"]) if rep_row else {}
            if r["state"] == "deleted" and not any(
                row.get("destination") and Path(row["destination"]).exists()
                for row in report.get("rows", [])
                if isinstance(row, dict)
            ):
                continue  # Nothing of the deleted order is left in this library.
            raw_prog = report.get("progress")
            if isinstance(raw_prog, dict) and raw_prog.get("published", 0):
                return True
        return False

    def _film_neighbours(self, c):
        """Other movie collections using this one's downloads, by transfer: a pack with
        two films is shared by both, and each takes its own."""
        from ..transfers.service import sharing

        found = {}
        for tid, others in sharing(self.folder, self.config()["mode"], c["id"]).items():
            for cid in others:
                row = self.store.one(
                    """SELECT id,work,decisions FROM collections WHERE id=?
                       AND cancelled=0 AND state NOT IN ('deleting','deleted')""",
                    (cid,),
                )
                work = json_dict(row["work"]) if row else {}
                if work.get("kind") == "movie":
                    mappings = json_dict(row["decisions"]).get("mappings") or {}
                    found.setdefault(tid, []).append({"work": work, "mappings": mappings})
        return found

    def _plex_files(self, c):
        from ..plex_import import work_files

        try:
            return work_files(self, c)
        except Exception:  # Only a hint where the work already is.
            log.exception("未能从 Plex 查找这部作品现有的文件")
            return []

    def _with_subscription_meta(self, c):
        from ..tracking.service import transfer_roles

        if c["work"].get("kind") == "movie":
            c = {
                **c,
                "film_neighbours": self._film_neighbours(c),
                "plex_files": self._plex_files(c),
            }
        elif not any(r.get("published") for r in c["report"].get("rows") or ()):
            # Where the show is in Plex decides the folder of its first files here.
            c = {**c, "plex_files": self._plex_files(c)}
        row = self.store.one(
            "SELECT id, subtitle_assumption, allow_v2_replace FROM subscriptions WHERE collection_id=?",
            (c["id"],),
        )
        if not row:
            return c
        return {
            **c,
            "subtitle_assumption": row["subtitle_assumption"] or "hardsub_zh_hans",
            "allow_v2_replace": bool(row["allow_v2_replace"]),
            # 追番下过的每个下载是不是备用字幕组的：主字幕组的版本下好后替换备用版。
            "transfer_roles": transfer_roles(self, row["id"]),
        }

    def compute(self, c):
        from .. import archive_scope
        from ..media import build_plan
        from ..transfers.service import load_assets

        config = self._config_for(c)
        batch = load_assets(self.folder, config, c)
        archive_scope.prepare(c, batch)
        assets = batch.get("assets", [])
        enriched = self._with_subscription_meta(c)
        plan = build_plan(self.folder, config, enriched, assets, c["decisions"])
        issues = list(batch.get("issues", []))
        if self._order_conflict(c):
            issues.append(
                {
                    "code": "ORDER_CONFLICT",
                    "message": "该 Plex 库中的同一剧已使用其他集序，请选择独立媒体库或保留既有顺序",
                }
            )
        return config, batch, plan, issues

    def _later_episodes(self, c, batch, rows):
        """Targets of later parts of the season that nothing has been downloaded for yet
        (see `release_seasons.uncollected`); they do not hold the collection open. Any
        download still on its way may be such a part, so nothing is set aside then."""
        from ..release_seasons import uncollected

        if c.get("kind", "archive") != "archive" or any(
            t.get("status") not in {"ready", "retiring", "retired"}
            for t in batch.get("transfers") or ()
        ):
            return set()
        numbers = {t["key"]: t.get("episode") for t in c["targets"] if t.get("season")}
        held = {
            numbers.get(row["key"])
            for row in rows
            if row.get("published") or row.get("downloaded") or row.get("covering_transfers")
        }
        later = uncollected(c, held - {None})
        return {key for key, number in numbers.items() if number in later}

    def _record(self, c, batch, plan, issues):
        from ..media.decisions import mapping_stamp

        issues = [*issues, *self.online.issues(c, plan["rows"]), *plan.get("issues", [])]
        for row in plan["rows"]:
            for item in row.get("issues", []):
                issues.append({**item, "key": row["key"]})
        unique = {}
        for i in issues:
            issue = (
                dict(i)
                if isinstance(i, dict)
                else {"code": "REVIEW", "message": str(i)}
            )
            issue["id"] = c["id"] + "." + fingerprint(issue)[:16]
            unique[issue["id"]] = issue
        report = dict(
            progress=plan["progress"],
            rows=plan["rows"],
            extras=plan.get("extras", []),
            videos=plan.get("videos", []),
            issues=list(unique.values()),
            transfers=batch.get("transfers", []),
            plan_version=plan["plan_version"],
            mapping_stamp=mapping_stamp(c["decisions"]),
        )
        for transfer in report["transfers"]:
            transfer["verified_keys"] = [
                row["key"]
                for row in plan["rows"]
                if transfer["id"] in row.get("covering_transfers", [])
            ]
        report["subtitles_pending"] = [
            row["key"]
            for row in plan["rows"]
            if not (row["subtitle_satisfied"] or row["waived"])
        ]
        if batch.get("scope_candidates"):
            report["scope_candidates"] = batch["scope_candidates"]
        if plan.get("arc_mappings"):
            report["arc_mappings"] = plan["arc_mappings"]
        if plan.get("subtitle_candidates"):
            report["subtitle_candidates"] = plan["subtitle_candidates"]
        later = self._later_episodes(c, batch, plan["rows"])
        if later:
            report["later"] = sorted(later)
        report["complete"] = (
            not report.get("scope_candidates")
            and bool(plan["rows"])
            and all(row["published"] or row["key"] in later for row in plan["rows"])
            and all(f.get("mode") == "existing" for f in plan["files"])
            and not plan.get("swaps")
            and not plan.get("extra_cleanup")
            and not plan.get("outside_extras")
            and not any(f.get("replaces") for f in plan["files"])
            and not any(
                i.get("code")
                not in {
                    "SUBTITLE_REQUIRED",
                    "SUBTITLE_AUTH",
                    "SUBTITLE_QUOTA",
                    "SUBTITLE_RATE_LIMIT",
                }
                for i in unique.values()
            )
        )
        from ..media.ledger import collection_source_tiers

        cfg = self.config()
        known_roots = known_media_roots(cfg)
        report["source_tier"] = collection_source_tiers(
            self.folder, [{**c, "report": report}], roots=known_roots
        ).get(c["id"])
        return report, report["complete"]

    def _manual_plan(self, c):
        from ..media.layout_migration import migrate_layout
        from ..media.library_roots import ensure_root

        config = self._config_for(c)
        ensure_root(
            self.folder,
            c["library_root"],
            demo=config["mode"] == "demo",
            register=False,
        )
        layout = migrate_layout(self.folder, config, c)
        if layout["count"]:
            # Present old and new paths before changing the names in a preview-only order.
            return (
                config,
                {
                    "layout_changes": layout["files"],
                    "files": [],
                    "issues": [],
                    "plan_version": fingerprint(
                        ["tv-layout", c["library_root"], layout["files"]]
                    ),
                },
                [],
            )
        config, batch, plan, issues = self.compute(c)
        if self._remapping(c, batch):
            raise Busy("新的集号已保存，正在重新核对下载文件，请稍后再试")
        return config, plan, issues

    def _remapping(self, c, batch):
        """刚改过集号，下载清单还没按新的对应核对完：这时算出来的计划缺文件，不能拿来
        入库，也不该把已有的进度换成 0。核对迟迟没有完成的照常报告等待的原因。"""
        if not batch.get("rechecking") or not c["report"].get("rows"):
            return 0
        changed = datetime.fromisoformat(c["updated"]).timestamp()
        left = changed + REMAP_GRACE - self.now()
        return left if 0 < left <= REMAP_GRACE else 0

    def preview(self, cid, *, started=None, timeout=None):
        """生成入库预览。拿到片库、真正开始时调用 ``started``。"""
        from ..media.conflicts import library_files
        from ..media.plan_summary import summarize

        kw = {"timeout": timeout} if timeout is not None else {}
        with self.working(cid=cid, action="preview", **kw), self._media_session(cid) as (c, lease):
            if started:
                started()
            config, plan, issues = self._manual_plan(c)
            pid = fingerprint([cid, lease.revision, plan["plan_version"]])
            with lease.write() as run:
                run("DELETE FROM plans WHERE collection_id=? AND id<>?", (cid, pid))
                run(
                    "INSERT OR REPLACE INTO plans VALUES(?,?,?,?)",
                    (pid, cid, plan["plan_version"], dump(plan)),
                )
            if not plan.get("layout_changes"):
                summary = summarize(plan, config)
                summary["library_files"] = library_files(
                    self.folder, config, {**c, "plex_files": self._plex_files(c)}, plan
                )
                plan = {**plan, "summary": summary}
            return {**plan, "id": pid, "issues": [*plan.get("issues", []), *issues]}

    def apply(self, pid, version):
        """确认预览。只记下用户同意的内容并安排入库，写入由后台完成。

        片库正在整理别的片单时，这次确认按原计划版本排队，轮到时再核对一遍。"""
        record = self.store.one("SELECT collection_id,version FROM plans WHERE id=?", (pid,))
        if not record:
            raise HTTPException(404, "计划不存在")
        if version != record["version"]:
            raise CodedError(409, "PLAN_STALE", "计划或集序已变化，请重新预览")
        cid = record["collection_id"]
        try:
            return self.confirm_plan(cid, pid, version, timeout=CONFIRM_WAIT)
        except Busy:
            job = self.plan_jobs.submit(cid, (pid, version))
        if job.error is not None:
            raise job.error
        if job.finished.is_set():
            return job.plan
        return {"scheduled": False, "renamed": 0, "queued": self.plan_jobs.describe(job)}

    def confirm_plan(self, cid, pid, version, *, started=None, timeout=None):
        from ..media import approval

        with self.working(cid=cid, action="apply", timeout=timeout), self._media_session(cid) as (c, lease):
            if started:
                started()
            config, plan, issues = self._manual_plan(c)
            current_id = fingerprint([cid, lease.revision, plan["plan_version"]])
            if (
                version != plan["plan_version"]
                or pid != current_id
                or any(i.get("code") == "ORDER_CONFLICT" for i in issues)
            ):
                raise CodedError(409, "PLAN_STALE", "计划或集序已变化，请重新预览")
            lease.check()
            if plan.get("layout_changes"):
                from ..media.layout_migration import migrate_layout

                layout = migrate_layout(self.folder, config, c, apply=True)
                self.wake(cid, lease=lease)
                return {"scheduled": False, "renamed": layout["count"]}
            if needs_preview(c):
                approval.confirm(self.folder, cid, plan)
            try:
                self.wake(cid, lease=lease)
            except Interrupted:
                approval.withdraw(self.folder, cid)  # 接口会要求重新预览，这次确认不能生效。
                raise
            return {"scheduled": True, "renamed": 0}

    def _approved(self, cid, plan, issues):
        """需要预览的片单，现在的计划是否还是用户确认过的那一份。"""
        from ..media import approval

        if approval.finished(plan):
            approval.withdraw(self.folder, cid)
            return False
        state = approval.check(self.folder, cid, plan)
        if state == "stale":
            issues.append({
                "code": "PREVIEW_CHANGED",
                "message": "确认入库后，文件、选集或设置有变化，其余文件没有写入。请重新生成预览并确认",
            })
        return state == "active"

    def _after_publish(self, c, config, plan, result, proceed):
        # 复制或替换期间租约可能已失效。通知已经落盘的变更，下一轮复用成品时不会再写。
        try:
            self._note_replaced(c, result)
            if not proceed():
                raise Interrupted
            self._rename_film(c, config)
        finally:
            self._ask_plex_to_scan(c, config, plan, result)

    def _note_replaced(self, c, result):
        """Log BD replacements and refresh the collections that lost episodes.

        A WEB release replacing a WEB one is the primary subgroup taking the place of
        another subgroup's episode (a backup one, or the primary before it changed),
        logged on its own."""
        if revisions := result.get("swapped"):
            names = "、".join(revisions)
            self.record_activity("swapped", f"{names} 已换成修订版", c["id"])
        done = result.get("replaced") or []
        if not done:
            return
        chosen = [r for r in done if r.get("chosen")]
        if chosen:
            files = sum(len(r["removed"]) for r in chosen)
            names = "、".join("电影" if r["key"] == "movie" else r["key"] for r in chosen)
            self.record_activity(
                "version_chosen", f"{names} 换成了新下载的版本，删除 {files} 个旧文件", c["id"]
            )
            self._wake_replaced(c, chosen)
            done = [r for r in done if r not in chosen]
        swapped = [
            r for r in done if r["key"] != "extras" and r.get("tier") == "web"
        ]
        if swapped:
            files = sum(len(r["removed"]) for r in swapped)
            self.record_activity(
                "group_swapped",
                f"{len(swapped)} 集换成了主字幕组的版本"
                + (f"，删除 {files} 个其他字幕组的旧文件" if files else ""),
                c["id"],
            )
            done = [r for r in done if r not in swapped]
        if not done:
            return
        episodes = [r for r in done if r["key"] != "extras"]
        files = sum(len(r["removed"]) for r in done)
        tiers = sorted({t for r in episodes for t in r.get("from", ())})
        names = {
            "web": "WEB",
            "tv": "TV",
            "bdrip": "BD",
            "remux": "BD Remux",
            "outside": "外部放入的",
        }
        old = "、".join(dict.fromkeys(names.get(t, "旧") for t in tiers)) or "旧"
        parts = []
        if episodes:
            count = "" if c["work"].get("kind") == "movie" else f" {len(episodes)} 集"
            parts.append(f"已用 BD 版替换{count}{old}版本")
        if files:
            parts.append(f"删除 {files} 个旧文件")
        if any(r["key"] == "extras" for r in done):
            parts.append("清理旧版特典")
        self.record_activity("replaced", "，".join(parts), c["id"])
        self._wake_replaced(c, done)

    def _wake_replaced(self, c, done):
        """Plan the other orders again whose files were replaced."""
        for other in sorted({x for r in done for x in r.get("collections", ())}):
            if other != c["id"] and self.store.one(
                "SELECT 1 FROM collections WHERE id=?", (other,)
            ):
                self.wake(other)
