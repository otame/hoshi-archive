"""片单的读写：片库配置、片单行与解析结果、去重身份、新建、活动日志和唤醒。"""

import json
import uuid

from fastapi import HTTPException

from ..activity import repeated_error
from ..db import change_stamp, library_path
from ..schemas.errors import SettingsError
from ..settings import READ_ONLY, RETIRED, library_root_for, validated
from ..storage import (
    compute_collection_identity,
    compute_owner_key,
    dump,
    entry_mode,
    json_dict,
    json_optional,
)

_SETTINGS = "SELECT value FROM settings WHERE id=1"
# 默认让新设置触发复核，只跳过确定不影响媒体和下载清单的选项。
_NON_MEDIA_SETTINGS = {"poster_language", "title_logo", "update_channel", "update_mirror", "plex_web_url"}


def progress(total):
    return dict(total=total, downloaded=0, subtitled=0, published=0, waived=0)


def _entered(tid, report):
    """这个下载对上的集都已入库，也没有还等着处理的文件。"""
    rows = [r for r in report.get("rows") or () if tid in (r.get("covering_transfers") or ())]
    files = {v["relative"] for v in report.get("videos") or () if v.get("transfer_id") == tid}
    return (
        bool(rows)
        and all(r.get("published") for r in rows)
        and not any(
            tid in dump(i) or i.get("relative") in files for i in report.get("issues") or ()
        )
    )


class Records:
    def config(self):
        seen = change_stamp(library_path(self.folder))
        last, cached = getattr(self, "_saved_config", (None, None))
        if seen is not None and seen == last and cached is not None:
            saved = cached
        else:
            row = self.store.one(_SETTINGS)
            saved = json.loads(row["value"]) if row else {}
            self._saved_config = (seen, saved)
        return self._merged_config(saved)

    def _merged_config(self, saved):
        if not isinstance(saved, dict):
            saved = {}
        allowed = self.default.keys() - READ_ONLY
        filtered = {k: v for k, v in saved.items() if k in allowed}
        if "plex_section_tiers" in filtered and not isinstance(
            filtered["plex_section_tiers"], dict
        ):
            filtered.pop("plex_section_tiers", None)
        merged = {**self.default, **filtered}
        merged["plex_section_tiers"] = dict(merged.get("plex_section_tiers") or {})
        for k, v in list(merged.items()):
            if isinstance(v, list):
                merged[k] = list(v)
        return merged

    def forget_retired_settings(self):
        """抹掉已移除的设置项留在库里的值（其中有密钥和密码）。返回抹掉了哪几项。"""
        with self.store.tx() as run:
            row = run("SELECT value FROM settings WHERE id=1").mappings().first()
            try:
                saved = json.loads(row["value"]) if row else {}
            except ValueError:
                return []
            gone = sorted(RETIRED & saved.keys()) if isinstance(saved, dict) else []
            if gone:
                run(
                    "UPDATE settings SET value=? WHERE id=1",
                    (dump({k: v for k, v in saved.items() if k not in RETIRED}),),
                )
        return gone

    def configure(self, patch):
        # 校验可能访问挂载目录，在写事务之外进行。有人先保存时按最新设置重新合并和校验。
        row = self.store.one(_SETTINGS)
        saved = row["value"] if row else None
        while True:
            current = self._merged_config(json.loads(saved) if saved else {})
            result = validated(current, patch)
            refresh_media = any(
                result[k] != current[k] for k in result.keys() - _NON_MEDIA_SETTINGS
            )
            with self.store.tx() as run:
                latest = run(_SETTINGS).scalar()
                if latest != saved:
                    saved = latest
                    continue
                for root in set(current["extra_tv_roots"]) - set(result["extra_tv_roots"]):
                    if run(
                        "SELECT 1 FROM collections WHERE library_root=? AND state<>'deleted' LIMIT 1",
                        (root,),
                    ).first():
                        raise SettingsError(f"{root} 仍有片单在使用，不能移除", "extra_tv_roots")
                run(
                    "INSERT OR REPLACE INTO settings VALUES (1,?)",
                    (dump({k: result[k] for k in result if k not in READ_ONLY}),),
                )
                if refresh_media:
                    run("UPDATE collections SET media_revision=media_revision+1,next_run=0 WHERE cancelled=0")
                self.log(run, None, "settings", "已保存片库配置")
                break
        self.downloads.login.clear()  # 用户可能刚换好了下载器的 API Key。
        self.season_checked = 0.0  # 刚打开季度完结处理时马上看一次。
        self.season_end.wake_event.set()
        if refresh_media:
            self.changed.set()
            self.invalidate_reviews()
        return result

    def collection(self, cid):
        row = self.store.one("SELECT * FROM collections WHERE id=?", (cid,))
        if not row or row["state"] == "deleted":
            raise HTTPException(404, "找不到片单")
        return self.from_row(row)

    def listed(self, order="created"):
        """所有没删除的片单，新的在前，给只读不改的列表视图用（片库、订阅页、导航角标）。

        这些页面每隔几秒就把所有片单读一遍。片单有几百张时，把每一行的 JSON 重新解析一遍
        是其中最慢的一步，而两次读取之间绝大多数片单一个字都没变。所以这里按片单记住
        上次的解析结果，这一行的内容和上次完全一样就直接用。

        返回的每一项是新的 dict，可以往上加字段；里面的 work、targets、report 等对象
        在多次调用之间共用，只能读，不能改。要改片单请用 collection() 或 from_row()。
        """
        return list(self.listed_by_identity(order).values())

    def listed_by_identity(self, order="created"):
        """按入库目录、作品与选集的唯一标识索引，含已停用但未删除的接收片单。"""
        if order not in ("created", "updated"):
            raise ValueError(order)
        # 库里没有新的提交时，连读都不用读（见 db.change_stamp）。
        seen = change_stamp(library_path(self.folder))
        last, kept = self._listing
        if seen is None or seen != last:
            kept = self._read_listing()
            self._listing = (seen, kept)
        items = sorted(kept.values(), key=lambda item: item[1][order], reverse=True)
        return {identity: dict(parsed) for _, parsed, identity in items}

    def _read_listing(self):
        """按录入顺序读出所有没删除的片单：编号 → (这一行的原始内容, 解析结果, 唯一标识)。"""
        # 在内存里排序。交给 SQLite 排，整行 JSON 会一起进临时表，片单多时每次都要写临时文件。
        rows = self.store.all("SELECT * FROM collections WHERE state<>'deleted' ORDER BY rowid")
        known = self._parsed
        fresh = {}
        for row in rows:
            stamp = tuple(row.values())
            kept = known.get(row["id"])
            if kept is None or kept[0] != stamp:
                kept = (stamp, self.from_row(row), row["identity"])
            fresh[row["id"]] = kept
        # 整个换掉：删掉的片单不留在内存里，同时在读的其他请求也不会看到改了一半的表。
        self._parsed = fresh
        return fresh

    @staticmethod
    def from_row(row):
        base = {
            k: row[k]
            for k in (
                "id",
                "created",
                "updated",
                "library_root",
                "failure",
                "state",
                "control_note",
            )
        }
        base["work"] = json_dict(row["work"])
        raw_targets = json_optional(row["targets"], [])
        base["targets"] = raw_targets if isinstance(raw_targets, list) else []
        base["policy"] = json_dict(row["policy"])
        base["decisions"] = json_dict(row["decisions"])
        report = json_dict(row["report"])
        row_keys = row.keys()
        raw_progress = report.get("progress")
        return {
            **base,
            "entry": entry_mode(base),
            "order": row["ordering"],
            "link_source": json_optional(row["link_source"], None),
            "cancelled": bool(row["cancelled"]),
            "kind": row["kind"] if "kind" in row_keys else "archive",
            "lifecycle": row["lifecycle"] if "lifecycle" in row_keys else "collecting",
            "target_mode": row["target_mode"] if "target_mode" in row_keys else "frozen",
            "owner_key": row["owner_key"] if "owner_key" in row_keys else None,
            "report": report,
            "source_tier": report.get("source_tier"),
            "progress": (
                raw_progress
                if isinstance(raw_progress, dict)
                else progress(len(base["targets"]))
            ),
        }

    def find_equivalent(
        self, work, order, targets, policy, link_source=None, *, config=None, index=None
    ):
        root = library_root_for(config or self.config(), work["kind"])
        identity = compute_collection_identity(root, work, order, targets, policy)
        if index is not None:
            return index.get(identity)
        row = self.store.one("SELECT * FROM collections WHERE identity=?", (identity,))
        return self.from_row(row) if row and row["state"] != "deleted" else None

    def find_by_owner(self, work, order, targets):
        root = library_root_for(self.config(), work["kind"])
        owner_key = compute_owner_key(root, work, order, targets)
        row = self.store.one(
            "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
            (owner_key,),
        )
        return self.collection(row["id"]) if row else None

    def create(
        self,
        work,
        order,
        targets,
        policy,
        link_source=None,
        *,
        kind="archive",
        lifecycle=None,
        target_mode="frozen",
        reuse_owner=False,
        root=None,
        preserve_tv_layout=False,
    ):
        if root is None:
            root = library_root_for(self.config(), work["kind"], tracking=kind == "tracking")
        identity = compute_collection_identity(root, work, order, targets, policy)
        owner_key = compute_owner_key(root, work, order, targets)
        resolved_lifecycle = lifecycle or (
            "tracking" if kind == "tracking" else "collecting"
        )
        cid, stamp = uuid.uuid4().hex, self.utcnow()
        with self.store.tx() as run:
            if reuse_owner:
                existing_owner = run(
                    "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
                    (owner_key,),
                ).scalar()
                if existing_owner:
                    self.changed.set()
                    return self.collection(existing_owner)
            owner_taken = run(
                "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
                (owner_key,),
            ).scalar()
            insert_owner_key = None if owner_taken else owner_key
            result = run(
                """INSERT INTO collections(
                       id, identity, work, ordering, targets, policy, library_root,
                       link_source, created, updated, kind, lifecycle, target_mode,
                       owner_key
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(identity) DO NOTHING""",
                (
                    cid,
                    identity,
                    dump(work),
                    order,
                    dump(targets),
                    dump(policy),
                    root,
                    dump(link_source),
                    stamp,
                    stamp,
                    kind,
                    resolved_lifecycle,
                    target_mode,
                    insert_owner_key,
                ),
            )
            if result.rowcount == 0:
                cid = run(
                    "SELECT id FROM collections WHERE identity=?", (identity,)
                ).scalar_one()
            else:
                # 与片单一起提交，避免扫描器在认领过程中抢先洗版。
                if preserve_tv_layout:
                    run("UPDATE collections SET decisions=? WHERE id=?", (dump({"keep_layout": True}), cid))
                    run(
                        "INSERT INTO upgrade_watches(collection_id,disabled,updated) VALUES(?,1,?)",
                        (cid, stamp),
                    )
                self.log(run, cid, "created", "已保存目标和集序", now=stamp)
        self.changed.set()
        return self.collection(cid)

    def log(self, run, cid, action, detail, *, now=None, entity=""):
        if repeated_error(run, action, detail, entity):
            return
        run(
            "INSERT INTO audit(collection_id,time,action,detail,entity) VALUES(?,?,?,?,?)",
            (cid, now or self.utcnow(), action, detail, entity),
        )

    def record_activity(self, action, detail, cid=None, *, entity=""):
        with self.store.tx() as run:
            self.log(run, cid, action, detail, entity=entity)

    def wake(self, cid, audit=None, *, lease=None):
        with (lease.write() if lease else self.store.tx()) as run:
            run(
                "UPDATE collections SET media_revision=media_revision+1,next_run=0,failure=NULL WHERE id=?",
                (cid,),
            )
            if audit:
                self.log(run, cid, *audit)
        self.changed.set()
        self.downloads.wake()

    def wake_transfer(self, cid, status=None):
        """新提交尚未就绪的下载只唤醒下载/云线程，避免无谓触发 archive-worker 重规划。"""
        if status in {None, "ready", "waiting_files"}:
            self.wake(cid)
        else:
            self.downloads.wake()

    def set_web_subtitles(self, cid, assumption):
        """WEB 的字幕决定跟随片单，不参与片单去重或 BD 洗版匹配。"""
        with self.guard, self.store.tx() as run:
            decisions = json_dict(run("SELECT decisions FROM collections WHERE id=?", (cid,)).scalar_one())
            decisions["web_subtitle_assumption"] = assumption
            run("UPDATE collections SET decisions=?,updated=? WHERE id=?", (dump(decisions), self.utcnow(), cid))

    def hold_for_preview(self, cid, tid):
        """这个下载要求先预览：片单自己是自动入库时，记下一次性预览，设置不变。

        在下载关联提交之前调用（见 transfers.service.submit），后台看得到这个下载时
        一定也看得到这次预览。确认并入库以后由 _end_previews 取消。"""
        with self.guard, self.store.tx() as run:
            row = run("SELECT policy,decisions FROM collections WHERE id=?", (cid,)).first()
            decisions = json_dict(row[1])
            held = decisions.get("preview_once") or []
            if json_dict(row[0]).get("preview") or tid in held:
                return
            decisions["preview_once"] = [*held, tid]
            run("UPDATE collections SET decisions=?,updated=? WHERE id=?", (dump(decisions), self.utcnow(), cid))
            self.log(run, cid, "preview_once", "这次下载入库前先预览，片单的自动入库设置不变")

    def _end_previews(self, c, batch, report):
        """取消已经办完的一次性预览：确认的文件都进了媒体库，或者那个下载已经不在。"""
        from ..transfers import service

        if not c["decisions"].get("preview_once"):
            return
        # 提交下载时先记预览、再提交关联，整段都拿着 guard。等它做完再判断下载还在不在。
        with self.guard, self.store.tx() as run:
            row = run("SELECT decisions FROM collections WHERE id=?", (c["id"],)).first()
            decisions = json_dict(row[0])
            held = decisions.get("preview_once") or []
            linked = {
                t["id"]: t["status"]
                for t in service.list_transfers(self.folder, self.config(), c["id"], compact=True)
            }
            ready = {t["id"] for t in batch.get("transfers") or () if t.get("status") == "ready"}
            left = [
                tid
                for tid in held
                if linked.get(tid) not in (None, "retiring", "retired")
                and not (tid in ready and batch.get("plan_finished") and _entered(tid, report))
            ]
            if left == held:
                return
            if left:
                decisions["preview_once"] = left
            else:
                del decisions["preview_once"]
            run(
                "UPDATE collections SET decisions=?,next_run=0 WHERE id=?",
                (dump(decisions), c["id"]),
            )
        self.changed.set()

    def runnable(self, cid):
        row = self.store.one(
            "SELECT state,cancelled FROM collections WHERE id=?", (cid,)
        )
        return bool(row) and row["state"] == "active" and not row["cancelled"]

    def stop_collection(self, cid):
        stamp = self.utcnow()
        with self.guard, self.store.tx() as run:
            if (
                run(
                    "UPDATE collections SET cancelled=1,lease=NULL,lease_until=0,updated=? WHERE id=?",
                    (stamp, cid),
                ).rowcount
                != 1
            ):
                raise HTTPException(404, "片单不存在")
            self.log(run, cid, "cancelled", "已停止应用跟踪", now=stamp)
