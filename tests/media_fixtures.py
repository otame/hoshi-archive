"""入库测试共用的演示片库、下载文件和完整的发布流程。"""

import json
import threading

import pytest

from backend.clock import ManualClock
from backend.library import Library
from backend.media import publish, staging, workflow

ASS = (
    "[Script Info]\nScriptType: v4.00+\n[Events]\n"
    "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好\n"
)
WORK = {
    "provider": "tmdb",
    "kind": "tv",
    "source_id": "900001",
    "title": "Hoshi Archive",
    "original_title": "Hoshi Archive",
    "year": 2023,
}


def _targets(*keys):
    return [
        {"key": k, "season": int(k[1:3]), "episode": int(k[4:6]), "title": k} for k in keys
    ]


@pytest.fixture(name="lib")
def media_library(tmp_path, monkeypatch):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )
    return Library(tmp_path, "demo", clock=ManualClock(1767225600.0))


def _file(lib, relative, data, transfer, tier, release):
    path = lib.folder / "downloads" / transfer / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return {
        "path": str(path),
        "relative": relative,
        "size": path.stat().st_size,
        "release": release,
        "transfer_id": transfer,
        "tier": tier,
    }


class StagingQueue:
    """没有后台线程的暂存器。默认在请求时就地写完，deferred 时等测试调用 write()。"""

    def __init__(self, folder, config, *, deferred=False):
        self.folder, self.config = folder, config
        self.thread = threading.current_thread() if deferred else None
        self.wake_event = threading.Event()

    def stager(self, collection):
        return staging.Stager(self.folder, self.config, collection, self)

    def run(self, job_id):
        staging.write(self.folder, self.config, staging.load(self.folder, job_id), 0)

    def write(self):
        """写一个文件，返回它的任务，没有可写的返回 None。"""
        job, _ = staging.next_job(self.folder, 0, {})
        if job is not None:
            self.run(job["id"])
        return job


def idle_thread():
    """一个已经结束的线程。放进 lib.staging.thread，暂存就由测试调用 _step() 推进。"""
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


def _run(lib, c, assets):
    """One worker cycle: plan, publish, then save the refreshed report."""
    c = lib.collection(c["id"])
    cfg = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    result = publish.apply_plan(lib.folder, cfg, c, plan, clock=lib.clock)
    lib._note_replaced(c, result)
    after = workflow.build_plan(lib.folder, cfg, c, assets, c["decisions"])
    report, _ = lib._record(c, {"transfers": []}, after, [])
    with lib.store.tx() as run:
        run(
            "UPDATE collections SET report=? WHERE id=?", (json.dumps(report), c["id"])
        )
    return plan, result, after, report
