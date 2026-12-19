"""入库测试共用的演示片库、下载文件和完整的发布流程。"""

import json

import pytest

from backend.clock import ManualClock
from backend.library import Library
from backend.media import publish, workflow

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
