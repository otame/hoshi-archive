"""片单的读写：片库配置、片单行与解析结果、去重身份、新建、活动日志和唤醒。"""

import json
import uuid

from fastapi import HTTPException

from ..settings import library_root_for, validated
from ..storage import compute_collection_identity, compute_owner_key, dump, json_dict, json_optional


def progress(total):
    return dict(total=total, downloaded=0, subtitled=0, published=0, waived=0)


class Records:
    def config(self):
        row = self.store.one("SELECT value FROM settings WHERE id=1")
        saved = json.loads(row["value"]) if row else {}
        if not isinstance(saved, dict):
            saved = {}
        allowed = self.default.keys() - {"mode", "ffprobe"}
        saved = {k: v for k, v in saved.items() if k in allowed}
        if "plex_section_tiers" in saved and not isinstance(
            saved["plex_section_tiers"], dict
        ):
            saved.pop("plex_section_tiers", None)
        merged = {**self.default, **saved}
        # 老版本只支持 Prowlarr，保留已有索引器，直到用户主动切换到直连。
        if "u2_mode" not in saved and saved.get("prowlarr_url"):
            merged["u2_mode"] = "prowlarr"
        merged["plex_section_tiers"] = dict(merged.get("plex_section_tiers") or {})
        return merged

    def configure(self, patch):
        result = validated(self.config(), patch)
        with self.store.tx() as run:
            run(
                "INSERT OR REPLACE INTO settings VALUES (1,?)",
                (dump({k: result[k] for k in result if k not in {"mode", "ffprobe"}}),),
            )
            run("UPDATE collections SET media_revision=media_revision+1,next_run=0 WHERE cancelled=0")
            self.log(run, None, "settings", "已保存片库配置")
        self.season_checked = 0.0  # 刚打开季度完结处理时马上看一次。
        self.season_end.wake_event.set()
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
        rows = self.store.all(
            f"SELECT * FROM collections WHERE state<>'deleted' ORDER BY {order} DESC"
        )
        known = self._parsed
        fresh = {}
        found = {}
        for row in rows:
            stamp = tuple(row.values())
            kept = known.get(row["id"])
            if kept is None or kept[0] != stamp:
                kept = (stamp, self.from_row(row))
            fresh[row["id"]] = kept
            found[row["identity"]] = dict(kept[1])
        # 整个换掉：删掉的片单不留在内存里，同时在读的其他请求也不会看到改了一半的表。
        self._parsed = fresh
        return found

    @staticmethod
    def from_row(row):
        base = {
            k: row[k]
            for k in (
                "id",
                "created",
                "updated",
                "favorited_at",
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
                self.log(run, cid, "created", "已保存目标和集序", now=stamp)
        self.changed.set()
        return self.collection(cid)

    def log(self, run, cid, action, detail, *, now=None):
        run(
            "INSERT INTO audit(collection_id,time,action,detail) VALUES(?,?,?,?)",
            (cid, now or self.utcnow(), action, detail),
        )

    def record_activity(self, action, detail, cid=None):
        with self.store.tx() as run:
            self.log(run, cid, action, detail)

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

    def set_favorite(self, cid: str, favorite: bool):
        """本地收藏只改本行的收藏时间，不参与媒体调度或活动日志。"""
        with self.guard, self.store.tx() as run:
            row = run(
                "SELECT state,favorited_at FROM collections WHERE id=?", (cid,)
            ).mappings().first()
            if not row or row["state"] == "deleted":
                raise HTTPException(404, "找不到片单")
            if row["state"] == "deleting":
                raise HTTPException(409, "片单正在删除")
            stamp = row["favorited_at"]
            if favorite != (stamp is not None):
                stamp = self.utcnow() if favorite else None
                run("UPDATE collections SET favorited_at=? WHERE id=?", (stamp, cid))
            return {"id": cid, "favorited_at": stamp}

    def set_web_subtitles(self, cid, assumption):
        """WEB 的字幕决定跟随片单，不参与片单去重或 BD 洗版匹配。"""
        with self.guard, self.store.tx() as run:
            decisions = json_dict(run("SELECT decisions FROM collections WHERE id=?", (cid,)).scalar_one())
            decisions["web_subtitle_assumption"] = assumption
            run("UPDATE collections SET decisions=?,updated=? WHERE id=?", (dump(decisions), self.utcnow(), cid))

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
