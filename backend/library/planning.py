"""入库计划：读下载进度、算计划和问题、写成报告，以及人工的入库预览和确认。"""

import json
import logging
from pathlib import Path

from fastapi import HTTPException

from ..settings import known_media_roots
from ..storage import dump, fingerprint, json_dict

log = logging.getLogger(__package__)  # 日志来源保持「backend.library」


class Interrupted(Exception):
    """The order was paused, deleted or stopped while its files were being processed."""


class Planning:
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
        rows = self.store.all(
            "SELECT work, ordering, report, state, library_root FROM collections WHERE id<>?",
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
            report = json_dict(r["report"])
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
        from ..transfers import poll_assets

        config = self._config_for(c)
        transfer_config = config
        if config["mode"] == "live":
            transfer_config = {
                **config,
                "stop_completed": not self.store.one(
                    "SELECT 1 FROM retained_downloads WHERE collection=?", (c["id"],)
                ),
            }
        with self.guard:
            # Polling may start or stop torrents, so it must not overlap a user command.
            if not self.runnable(c["id"]):
                raise Interrupted
            batch = poll_assets(self.folder, transfer_config, c)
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
        issues = [*issues, *plan.get("issues", [])]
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
        config, _, plan, issues = self.compute(c)
        return config, plan, issues

    def preview(self, cid):
        with self.working():
            c = self.collection(cid)
            if c["state"] != "active" or c["cancelled"]:
                raise HTTPException(409, "请先恢复片单")
            try:
                _, plan, issues = self._manual_plan(c)
            except Interrupted:
                raise HTTPException(409, "片单状态已变化，请重新预览") from None
            pid = fingerprint([cid, plan["plan_version"], c["decisions"], c["policy"]])
            with self.store.tx() as run:
                run("DELETE FROM plans WHERE collection_id=? AND id<>?", (cid, pid))
                run(
                    "INSERT OR REPLACE INTO plans VALUES(?,?,?,?)",
                    (pid, cid, plan["plan_version"], dump(plan)),
                )
            return {**plan, "id": pid, "issues": [*plan.get("issues", []), *issues]}

    def apply(self, pid, version):
        from ..media import apply_plan

        with self.working():
            record = self.store.one("SELECT * FROM plans WHERE id=?", (pid,))
            if not record:
                raise HTTPException(404, "计划不存在")
            c = self.collection(record["collection_id"])
            if c["cancelled"] or c["state"] != "active":
                raise HTTPException(409, "片单已停止跟踪")
            try:
                config, plan, issues = self._manual_plan(c)
            except Interrupted:
                raise HTTPException(409, "片单状态已变化，请重新预览") from None
            current_id = fingerprint(
                [c["id"], plan["plan_version"], c["decisions"], c["policy"]]
            )
            if (
                version != plan["plan_version"]
                or pid != current_id
                or any(i.get("code") == "ORDER_CONFLICT" for i in issues)
            ):
                raise HTTPException(409, "计划或集序已变化，请重新预览")
            if plan.get("layout_changes"):
                from ..media.layout_migration import migrate_layout

                layout = migrate_layout(self.folder, config, c, apply=True)
                result = {
                    "renamed": layout["count"],
                    "published": [],
                    "ancillary": [],
                    "issues": [],
                }
            else:
                result = apply_plan(
                    self.folder,
                    config,
                    c,
                    plan,
                    lambda: self.runnable(c["id"]),
                    clock=self.clock,
                )
                self._note_replaced(c, result)
                self._rename_film(c, config)
            self.wake(c["id"])
            return result

    def _note_replaced(self, c, result):
        """Log BD replacements and refresh the collections that lost episodes.

        A WEB release replacing a WEB one is the primary subgroup taking the place of
        another subgroup's episode (a backup one, or the primary before it changed),
        logged on its own."""
        done = result.get("replaced") or []
        if not done:
            return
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
        for other in sorted({x for r in done for x in r.get("collections", ())}):
            if other != c["id"] and self.store.one(
                "SELECT 1 FROM collections WHERE id=?", (other,)
            ):
                self.wake(other)
