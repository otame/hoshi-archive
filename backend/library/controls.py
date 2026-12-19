"""片单的暂停、继续、删除：先记下要做什么，再让下载器照办，中途失败由后台接着做完。"""

from fastapi import HTTPException


class Controls:
    def control_download(self, cid, action):
        transitions = {
            "pause": ("pausing", "paused"),
            "resume": ("resuming", "active"),
            "delete": ("deleting", "deleted"),
        }
        pending, final = transitions[action]
        with self.guard:
            row = self.store.one(
                "SELECT state,cancelled,control_note FROM collections WHERE id=?",
                (cid,),
            )
            if not row or (row["state"] == "deleted" and action != "delete"):
                raise HTTPException(404, "找不到片单")
            if action == "resume" and row["cancelled"] and row["state"] != "deleting":
                stamp = self.utcnow()
                with self.store.tx() as run:
                    run(
                        "UPDATE collections SET cancelled=0,failure=NULL,next_run=0,lease=NULL,lease_until=0,updated=? WHERE id=?",
                        (stamp, cid),
                    )
                    self.log(run, cid, "active", "已恢复跟踪", now=stamp)
                self.changed.set()
                row = {**row, "cancelled": 0}
            if row["state"] == final:
                return {"id": cid, "state": final, "note": row["control_note"]}
            if action in {"delete", "pause"}:
                from ..transfers.cloud_jobs import LOCKED
                from ..transfers.service import list_transfers

                linked = list_transfers(self.folder, self.config(), cid)
                if any(t.get("cloud_phase") in LOCKED for t in linked):
                    raise HTTPException(409, "正在交接文件或等待 qB 校验，请稍后重试")
                if any(
                    t["status"] == "retiring"
                    for t in linked
                ):
                    raise HTTPException(409, "片库正在清理下载源文件，请稍后重试")
            if (
                row["state"] == "deleting"
                and action != "delete"
                or row["cancelled"]
                and action != "delete"
            ):
                raise HTTPException(409, "当前片单不能执行此操作")
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET state=?,control_note='',lease=NULL,lease_until=0,failure=NULL,next_run=0 WHERE id=?",
                    (pending, cid),
                )
            note = self._finish_control(cid, pending)
            return {"id": cid, "state": final, "note": note}

    def _finish_control(self, cid, pending):
        from ..transfers import controls
        from ..transfers.torrents import TransferError

        try:
            note = controls.apply(self, cid, pending)
        except TransferError as exc:
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET failure=?,next_run=?,lease=NULL,lease_until=0 WHERE id=?",
                    (exc.message, self.now() + 20, cid),
                )
            if exc.field:
                raise
            raise HTTPException(exc.status, exc.message) from None
        state, detail = {
            "pausing": ("paused", "已暂停片单"),
            "resuming": ("active", "已继续片单"),
            "deleting": ("deleted", "已删除下载任务，保留磁盘上的文件"),
        }[pending]
        stamp = self.utcnow()
        with self.store.tx() as run:
            run(
                """UPDATE collections SET state=?,control_note=?,updated=?,next_run=0,lease=NULL,lease_until=0,
                   failure=NULL,
                   identity=CASE WHEN ?='deleted' THEN 'deleted:'||id ELSE identity END,
                   owner_key=CASE WHEN ?='deleted' THEN NULL ELSE owner_key END
                   WHERE id=?""",
                (state, note, stamp, state, state, cid),
            )
            self.log(run, cid, state, "。".join(s for s in (detail, note) if s), now=stamp)
        self.changed.set()
        return note
