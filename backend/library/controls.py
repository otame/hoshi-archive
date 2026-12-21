"""片单的暂停、继续、删除：先记下要做什么，再让下载器照办，中途失败由后台接着做完。"""

from fastapi import HTTPException

from ..transfers.commands import command, protect_links
from ..transfers.torrents import TransferError

_PENDING = "state IN ('pausing','resuming','deleting')"
_RETRY = 20


class Controls:
    def _wake_downloads(self):
        downloads = getattr(self, "downloads", None)
        if downloads:
            downloads.wake()

    def control_download(self, cid, action):
        transitions = {
            "pause": ("pausing", "paused"),
            "resume": ("resuming", "active"),
            "delete": ("deleting", "deleted"),
        }
        pending, final = transitions[action]
        with self.guard:
            row = self.store.one(
                "SELECT state,cancelled,control_note,control_version FROM collections WHERE id=?",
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
                self._wake_downloads()
                row = {**row, "cancelled": 0}
            if row["state"] == final:
                return {"id": cid, "state": final, "note": row["control_note"]}
            if action in {"delete", "pause"}:
                from ..transfers.cloud_jobs import LOCKED
                from ..transfers.service import list_transfers

                linked = list_transfers(self.folder, self.config(), cid)
                if any(t.get("cloud_phase") in LOCKED for t in linked):
                    raise HTTPException(409, "正在交接文件或等待 qB 校验，请稍后重试")
                if any(t["status"] == "retiring" for t in linked):
                    raise HTTPException(409, "片库正在清理下载源文件，请稍后重试")
            if (
                row["state"] == "deleting"
                and action != "delete"
                or row["cancelled"]
                and action != "delete"
            ):
                raise HTTPException(409, "当前片单不能执行此操作")
            # 相同的并发请求共享结果。先提交新意图，再去等在途的指令。
            version = row["control_version"] + int(row["state"] != pending)
            with self.store.tx() as run:
                run(
                    """UPDATE collections SET state=?,control_note='',lease=NULL,lease_until=0,
                       failure=NULL,control_version=?,control_due=? WHERE id=?""",
                    (pending, version, self.now() + _RETRY, cid),
                )
        note = self._finish_control(cid, pending, version)
        return {"id": cid, "state": final, "note": note}

    def control_delay(self):
        due = self.store.one(
            f"SELECT MIN(control_due) AS due FROM collections WHERE {_PENDING}"
        )["due"]
        return 60 if due is None else max(0, min(60, due - self.now()))

    def retry_control(self):
        """下载指令线程领取一条到期操作。进程中断后到期即可再领。"""
        now = self.now()
        row = self.store.one(
            f"""SELECT id,state,control_version FROM collections
                WHERE {_PENDING} AND control_due<=? ORDER BY control_due LIMIT 1""",
            (now,),
        )
        if not row:
            return False
        cid, state, version = row["id"], row["state"], row["control_version"]
        with self.store.tx() as run:
            claimed = run(
                """UPDATE collections SET control_due=?
                   WHERE id=? AND state=? AND control_version=? AND control_due<=?""",
                (now + _RETRY, cid, state, version, now),
            )
            if not claimed.rowcount:
                return False
        try:
            self._finish_control(cid, state, version)
        except (TransferError, HTTPException):
            # 调用方已收到同步错误。后续失败已记入当前意图，其他任务照常处理。
            pass
        return True

    def _finish_control(self, cid, pending, version):
        from ..transfers import service

        # 空片单和最后一条关联已经移除的重试仍要按片单去重。
        with command(self, ("collection", cid)):
            tids = [t["id"] for t in service.list_transfers(self.folder, self.config(), cid)]
            with command(self, *tids), protect_links(self, *tids):
                return self._apply_control(cid, pending, version)

    def _apply_control(self, cid, pending, version):
        from ..transfers import controls

        state, detail = {
            "pausing": ("paused", "已暂停片单"),
            "resuming": ("active", "已继续片单"),
            "deleting": ("deleted", "已删除片单，保留磁盘上的文件"),
        }[pending]
        row = self.store.one(
            "SELECT state,control_version,control_note FROM collections WHERE id=?", (cid,)
        )
        if row and row["state"] == state and row["control_version"] == version:
            return row["control_note"]
        if not row or row["state"] != pending or row["control_version"] != version:
            raise HTTPException(409, "片单已有新的控制操作")
        try:
            note = controls.apply(self, cid, pending, version)
        except TransferError as exc:
            with self.store.tx() as run:
                run(
                    """UPDATE collections SET failure=?,control_due=?
                       WHERE id=? AND state=? AND control_version=?""",
                    (exc.message, self.now() + _RETRY, cid, pending, version),
                )
            self._wake_downloads()
            if exc.field:
                raise
            raise HTTPException(exc.status, exc.message) from None
        stamp = self.utcnow()
        with self.guard, self.store.tx() as run:
            updated = run(
                """UPDATE collections SET state=?,control_note=?,updated=?,next_run=0,lease=NULL,lease_until=0,
                   failure=NULL,control_due=0,
                   identity=CASE WHEN ?='deleted' THEN 'deleted:'||id ELSE identity END,
                   owner_key=CASE WHEN ?='deleted' THEN NULL ELSE owner_key END,
                   favorited_at=CASE WHEN ?='deleted' THEN NULL ELSE favorited_at END
                   WHERE id=? AND state=? AND control_version=?""",
                (state, note, stamp, state, state, state, cid, pending, version),
            )
            if not updated.rowcount:
                raise HTTPException(409, "片单已有新的控制操作")
            self.log(run, cid, state, "。".join(s for s in (detail, note) if s), now=stamp)
        self.changed.set()
        self._wake_downloads()
        return note
