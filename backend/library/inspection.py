"""归档后只读轮查目录。文件变化交由入库工作线程重新核验和处理。"""

from pathlib import Path

from ..background import BackgroundService
from ..media.core import MediaError, confined, source_matches
from ..media.library_roots import ensure_root
from ..media.publish import source_roots
from ..storage import dump, fingerprint, json_dict
from .worker import SETTLED_REFRESH, UNTIL_WOKEN

DEEP_REFRESH = 7 * 86400


def _settled(library, c, report):
    from ..transfers.cloud_jobs import FINISHED
    from ..transfers.service import list_transfers

    cleanup = (report.get("source_cleanup") or {}).get("status")
    if (
        c["kind"] != "archive"
        or not report.get("complete")
        or report.get("scope_candidates")
        or cleanup not in {None, "completed", "legacy", "seeding"}
        or (report.get("fonts") or {}).get("problems")
    ):
        return False
    # 字幕服务有自己的重试时间。保种到期仍须清理，永久保种和明确保留的任务才可休眠。
    transfers = list_transfers(library.folder, library.default, c["id"], compact=True)
    recorded = {t["id"]: t["status"] for t in report.get("transfers") or ()}
    if recorded != {t["id"]: t["status"] for t in transfers}:
        return False
    for t in transfers:
        if t["cloud_phase"] and t["cloud_phase"] not in FINISHED:
            return False
        if t["status"] == "retired":
            continue
        if t["status"] != "ready" or not (
            cleanup == "legacy" or t["retention_mode"] == "keep_seeding"
            or library.default["mode"] == "demo"
        ):
            return False
    return True


def _inventory(library, c, report):
    """只取目录项和文件身份，不读视频内容，也不跟随库外链接或遍历整座媒体库。"""
    root = Path(c["library_root"]).resolve()
    ensure_root(library.folder, root, demo=library.default["mode"] == "demo", register=False)
    destinations = {
        Path(item["destination"])
        for item in (*report["rows"], *report.get("extras", ()))
        if item.get("published") and item.get("destination")
    }
    parents = {p.parent for p in destinations}
    for parent in parents:
        confined(parent, [root])
    sources = {Path(r["source"]) for r in report["rows"] if r.get("source")}
    if sources - destinations:
        roots = source_roots(library.folder, library.config())
        for path in sources - destinations:
            confined(path, roots)
            parents.add(path.parent)
    folders = set(parents)
    for parent in parents:
        for name in ("Subs", "Subtitles", "Other"):
            child = parent / name
            if child.is_dir() and child.resolve().parent == parent.resolve():
                folders.add(child)

    entries = {}
    for folder in folders:
        for path in folder.iterdir():
            st = path.stat(follow_symlinks=False)
            entries[str(path)] = (
                st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns
            )
    if any(str(path) not in entries for path in destinations):
        raise FileNotFoundError
    # 不能把刚刚被替换的视频记作旧报告的基线。
    if any(r.get("source") and not source_matches(r) for r in report["rows"]):
        raise MediaError("SOURCE_CHANGED", "巡检时源文件已变化")
    return fingerprint(entries)


class Inspection(BackgroundService):
    thread_name = "archive-inspection"
    failure_message = "归档巡检失败"

    def __init__(self, library):
        super().__init__()
        self.library = library

    def schedule(self, c, report, lease):
        """报告已提交。建立基线期间若有新输入，租约检查会保留新的入库请求。"""
        if not _settled(self.library, c, report):
            with lease.write() as run:
                run(
                    """UPDATE collections SET inspect_at=NULL,inspect_snapshot=NULL
                       WHERE id=? AND inspect_at IS NOT NULL""",
                    (lease.cid,),
                )
            return
        try:
            inventory = _inventory(self.library, c, report)
        except (MediaError, OSError):
            # 发布与建基线之间丢失了挂载或文件。尽快重查，不能把缺失当成基线。
            with lease.write() as run:
                run(
                    """UPDATE collections SET inspect_at=NULL,inspect_snapshot=NULL,next_run=?
                       WHERE id=?""",
                    (self.library.now() + 60, lease.cid),
                )
            return
        now = self.library.now()
        snapshot = dump({"inventory": inventory, "deep": now + DEEP_REFRESH})
        with lease.write() as run:
            run(
                """UPDATE collections SET inspect_at=?,inspect_snapshot=?,next_run=?
                   WHERE id=? AND lifecycle='archived' AND next_run>?""",
                (now + SETTLED_REFRESH, snapshot, UNTIL_WOKEN, lease.cid, now),
            )

    def _step(self):
        """每轮取最早到期的一张，积压时也让磁盘有间歇。"""
        lib = self.library
        now = lib.now()
        row = lib.store.one(
            """SELECT * FROM collections WHERE inspect_at<=? AND next_run=?
               AND state='active' AND cancelled=0 AND lifecycle='archived' AND lease_until<=?
               ORDER BY inspect_at,id LIMIT 1""",
            (now, UNTIL_WOKEN, now),
        )
        if not row:
            return 60
        c = lib.from_row(row)
        snapshot = json_dict(row["inspect_snapshot"])
        try:
            changed = (
                snapshot.get("deep", 0) <= now
                or _inventory(lib, c, c["report"]) != snapshot.get("inventory")
            )
        except (MediaError, OSError):
            changed = True
        # 文件系统检查在事务外。并发入库、暂停、修改或下载通知均优先。
        now = lib.now()
        with lib.store.tx() as run:
            updated = run(
                """UPDATE collections SET inspect_at=?,inspect_snapshot=?,next_run=?,
                          media_revision=media_revision+?
                   WHERE id=? AND inspect_at=? AND next_run=? AND media_revision=?
                     AND state='active' AND cancelled=0 AND lease_until<=?""",
                (
                    None if changed else now + SETTLED_REFRESH,
                    None if changed else row["inspect_snapshot"],
                    now if changed else UNTIL_WOKEN,
                    int(changed),
                    row["id"], row["inspect_at"], UNTIL_WOKEN, row["media_revision"], now,
                ),
            )
        if updated.rowcount and changed:
            lib.changed.set()
        return 1
