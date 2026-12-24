"""逐个查询已核验但缺字幕的视频。只有入库执行者能写完整报告。"""

from ..background import BackgroundService
from ..media import network
from ..media.core import source_matches
from ..media.decisions import chosen_subtitle_id
from ..storage import dump, json_optional


def _pending(c, rows):
    return {
        row["key"]: row for row in rows
        if row.get("source") and row.get("source_identity") and row.get("version_id")
        and row.get("status") in {"ready", "published"}
        and not (row["subtitle_satisfied"] or row["waived"] or row.get("parts"))
        and not (c.get("kind") == "tracking" and row.get("tier") == "web")
    }


def _same_video(job, row):
    return (
        row and job["source_identity"] == row["source_identity"]
        and job["version_id"] == row["version_id"]
    )


class OnlineSubtitles(BackgroundService):
    thread_name = "online-subtitles"
    failure_message = "在线字幕查询失败，将稍后重试"
    join_timeout = 30

    def __init__(self, library):
        super().__init__()
        self.library = library

    def issues(self, c, rows):
        pending = _pending(c, rows)
        if not pending:
            return []
        jobs = self.library.store.all(
            """SELECT s.* FROM online_subtitles s JOIN collections c ON s.collection_id=c.id
               WHERE c.id=? AND s.media_revision=c.media_revision AND s.issues<>'[]'""", (c["id"],)
        )
        return [
            issue for job in jobs if _same_video(job, pending.get(job["episode"]))
            for issue in json_optional(job["issues"], [])
        ]

    def schedule(self, c, report, lease, run, config):
        """随完整报告提交。重复入库保留未到期的重试，人工改选候选后立即核对。"""
        cid = c["id"]
        enabled = config["mode"] == "demo" or config.get("opensubtitles_key")
        pending = _pending(c, report["rows"]) if enabled else {}
        jobs = run("SELECT * FROM online_subtitles WHERE collection_id=?", (cid,)).mappings().all()
        for job in jobs:
            key = job["episode"]
            if key not in pending:
                run("DELETE FROM online_subtitles WHERE collection_id=? AND episode=?", (cid, key))
            elif _same_video(job, pending[key]):
                if job["media_revision"] == lease.revision:
                    del pending[key]
                elif job["issues"] == "[]" and not chosen_subtitle_id(
                    c["decisions"], key, version_id=job["version_id"]
                ):
                    run(
                        "UPDATE online_subtitles SET media_revision=? WHERE collection_id=? AND episode=?",
                        (lease.revision, cid, key),
                    )
                    del pending[key]
        for key, row in pending.items():
            run(
                """INSERT OR REPLACE INTO online_subtitles
                   (collection_id,episode,source_identity,version_id,media_revision)
                   VALUES(?,?,?,?,?)""",
                (cid, key, row["source_identity"], row["version_id"], lease.revision),
            )

    def _claim(self):
        lib = self.library
        with lib.store.tx() as run:
            job = run(
                """SELECT c.*,s.episode,s.source_identity,s.version_id,s.issues,s.next_run AS due
                   FROM online_subtitles s JOIN collections c ON c.id=s.collection_id
                   WHERE c.state='active' AND c.cancelled=0 AND c.media_revision=s.media_revision
                   ORDER BY s.next_run LIMIT 1"""
            ).mappings().first()
            now = lib.now()
            if not job or job["due"] > now:
                return None, min(60, job["due"] - now) if job else 60
            # 单个执行线程。进程中断或未知错误时给该目标留出恢复时间，其余集继续。
            run(
                "UPDATE online_subtitles SET next_run=? WHERE collection_id=? AND episode=?",
                (now + 60, job["id"], job["episode"]),
            )
            return job, 0

    def _step(self):
        lib = self.library
        if self.stopped.is_set():
            return 60
        job, delay = self._claim()
        if not job:
            return delay
        cid, key = job["id"], job["episode"]
        c = lib.from_row(job)
        row = _pending(c, c["report"].get("rows", [])).get(key)
        if not _same_video(job, row):
            return 0
        args = (cid, key, job["source_identity"], job["version_id"], job["media_revision"])

        def current():
            return not self.stopped.is_set() and lib.store.one(
                """SELECT 1 FROM online_subtitles s JOIN collections c ON s.collection_id=c.id
                   WHERE s.collection_id=? AND s.episode=? AND s.source_identity=? AND s.version_id=?
                     AND s.media_revision=? AND c.media_revision=s.media_revision
                     AND c.state='active' AND c.cancelled=0""", args,
            )

        config = lib.config()
        if not current():
            return 0
        result = {}
        stale = not source_matches(row)
        if not stale:
            with network.online_routes(config):
                result = network.search_episode(
                    lib.folder, config, c, row, current=lambda: current() and source_matches(row)
                )
        if not current():
            return 0
        stale = stale or not source_matches(row)
        if stale:
            result = {}
        if result.get("items"):
            network.save_episode(lib.folder, c, row, result)
        issues = dump(result.get("issues", []))
        wake = stale or bool(result.get("items")) or issues != job["issues"]
        retry = max(60, result.get("retry_after", 300)) if issues != "[]" else network.SEARCH_TTL
        with lib.store.tx() as run:
            if not run(
                """UPDATE online_subtitles SET next_run=?,issues=?
                   WHERE collection_id=? AND episode=? AND source_identity=? AND version_id=?
                     AND media_revision=?""",
                (lib.now() + retry, issues, *args),
            ).rowcount or not wake:
                return 0
            if not run(
                """UPDATE collections SET media_revision=media_revision+1,next_run=0,failure=NULL
                   WHERE id=? AND state='active' AND cancelled=0 AND media_revision=?""",
                (cid, job["media_revision"]),
            ).rowcount:
                return 0
            # 仅本次补字幕造成的版本推进不影响同一报告中其余集的查询或退避。
            run(
                """UPDATE online_subtitles SET media_revision=media_revision+1
                   WHERE collection_id=? AND media_revision=?""", (cid, job["media_revision"]),
            )
        lib.changed.set()
        return 0
