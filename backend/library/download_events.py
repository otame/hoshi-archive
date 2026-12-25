"""Receive download history and durable media notifications without waiting for publication."""

from datetime import UTC, datetime

from ..activity import TRANSFER_STATES
from ..background import BackgroundService
from ..transfers import store


def _description(event):
    # Never copy raw provider messages or filenames to the activity feed.
    kind = event["kind"]
    if kind == "status":
        return TRANSFER_STATES.get(event["status"])
    if kind == "manifest":
        return "已收到下载文件清单"
    if kind == "requested":
        return "清单已核对，已请求下载器继续下载"
    if kind == "review":
        if event["status"] == "verified":
            return "下载文件清单核对通过"
        return TRANSFER_STATES.get(event["status"], "文件清单需要核对")
    return None


class DownloadEvents(BackgroundService):
    thread_name = "download-events"
    failure_message = "接收下载状态失败"

    def __init__(self, library):
        super().__init__()
        self.library = library

    def _step(self):
        lib = self.library
        mode = lib.default["mode"]
        batch = store.pending_events(lib.folder, mode)
        if not batch:
            return 2
        # Consume a prefix in order. The cursor, history and wake must commit
        # together. A lost acknowledgement then only replays the cursor check.
        wake = False
        with lib.store.tx() as run:
            for event in batch:
                cid = event["collection"]
                seq = event["seq"]
                media = int(bool(event["media"]))
                accepted = run(
                    """UPDATE collections SET download_seq=?, media_revision=media_revision+?,
                              next_run=CASE WHEN ? AND state='active' AND NOT cancelled
                                            THEN 0 ELSE next_run END
                       WHERE id=? AND state<>'deleted' AND download_seq<?""",
                    (seq, media, media, cid, seq),
                )
                if not accepted.rowcount:
                    continue
                wake = wake or bool(media)
                if detail := _description(event):
                    when = datetime.fromtimestamp(event["created"], UTC).isoformat(timespec="seconds")
                    lib.log(run, cid, "transfer", detail, now=when)
        if wake:
            lib.changed.set()
        store.ack_events(lib.folder, mode, batch[-1]["seq"])
        return 0 if len(batch) >= 256 else 2
