"""追番修订版的替换限制、原子发布与崩溃恢复。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_fixtures import StagingQueue, idle_thread
from tracking_fixtures import (
    SAMPLE_MKV,
    SUBSCRIPTION,
    _demo_config,
    _ensure_probe_when_ffprobe_missing,  # noqa: F401
    _make_demo_app,
    record_web_v1,
    revision_files,
)

from backend.clock import ManualClock
from backend.library import Library
from backend.media import ledger, retirement, staging, supersede
from backend.media.core import MediaError
from backend.media.subtitles import database as operations_db
from backend.transfers.demo import _write_mkv_variant

pytestmark = pytest.mark.integration


def test_v2_supersede_gated_and_atomic_swap_with_superseded_retirement(tmp_path, monkeypatch):
    clock = ManualClock(1_791_000_000.0)
    app, data_dir = _make_demo_app(tmp_path, clock=clock)
    client = TestClient(app)
    library: Library = app.state.library

    res = client.post(
        "/api/subscriptions",
        json={
            **SUBSCRIPTION,
            "allow_v2_replace": True,
        },
    )
    cid = res.json()["collection"]["id"]

    # Poll & ingest v1 (E01, E02).
    client.post(f"/api/collections/{cid}/subscription/poll")
    library._work_once()
    col_v1 = client.get(f"/api/collections/{cid}").json()
    ep2_dst = Path({r["key"]: r for r in col_v1["report"]["rows"]}["S01E02"]["destination"])
    v1_bytes = ep2_dst.read_bytes()
    assert v1_bytes == SAMPLE_MKV.read_bytes()

    # Global rss_v2_enabled defaults to False -> v2 item MUST be skipped and v1 untouched!
    adv_off = client.post(
        "/api/demo/tracking/advance",
        json={"collection_id": cid, "action": "v2", "episode": 2, "poll": True, "run_worker": True},
    ).json()
    assert adv_off["poll"]["submitted_v2"] == 0
    assert ep2_dst.read_bytes() == v1_bytes

    # Enable global rss_v2_enabled -> force re-poll picks up E02v2 and atomically swaps!
    put_res = client.put("/api/settings", json={"rss_v2_enabled": True})
    assert put_res.status_code == 200
    poll_v2 = client.post(f"/api/collections/{cid}/subscription/poll").json()
    assert poll_v2["submitted_v2"] == 1

    # The ingest thread only asks for the new file. Until it is ready v1 stays, and the
    # order is not complete.
    monkeypatch.setattr(library.staging, "thread", idle_thread())
    while library._work_once():
        pass
    assert ep2_dst.read_bytes() == v1_bytes and not library.collection(cid)["report"]["complete"]
    library.staging._step()
    assert ep2_dst.read_bytes() == v1_bytes
    while library._work_once():
        pass
    v2_bytes = ep2_dst.read_bytes()
    assert v2_bytes != v1_bytes
    assert b"HOSHI-REV-2" in v2_bytes
    history = client.get(f"/api/collections/{cid}").json()["history"]
    assert [e["message"] for e in history if e["action"] == "swapped"] == ["S01E02 已换成修订版"]
    assert sum(e["action"] == "published" for e in history) == 1

    # Verify episode_versions: v1 superseded, v2 installed (revision=2), staging cleaned (0h).
    with operations_db(data_dir) as opdb:
        rows = opdb.execute(
            "SELECT tier, revision, state, release_group, transfer_id, source FROM episode_versions "
            "WHERE collection=? AND target='S01E02' ORDER BY revision ASC",
            (cid,),
        ).fetchall()
        assert len(rows) == 2
        assert (rows[0]["tier"], rows[0]["revision"], rows[0]["state"]) == ("web", 1, "superseded")
        assert (rows[1]["tier"], rows[1]["revision"], rows[1]["state"]) == ("web", 2, "installed")
        v1_tid = rows[0]["transfer_id"]
        v1_src = rows[0]["source"]
        assert rows[1]["release_group"] == "喵萌奶茶屋"

    # Superseded v1 transfer passes _superseded_proof (never deadlocks retirement).
    proof = retirement._superseded_proof(
        data_dir,
        library.collection(cid),
        [{"path": v1_src, "transfer_id": v1_tid}],
        v1_tid,
    )
    assert proof is not None
    assert proof["keys"] == ["S01E02"]

    staging_root = Path(library.config()["tv_root"]) / ".anime-bd-staging"
    if staging_root.exists():
        swap_dirs = [p for p in staging_root.iterdir() if p.name.startswith("swap-")]
        assert swap_dirs == []


def test_v2_supersede_guards_reject_unowned_diff_group_and_cross_suffix(tmp_path):
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dst, src_v1, src_v2_mkv = revision_files(data_dir, cfg)
    src_v2_mp4 = src_v2_mkv.with_suffix(".mp4")
    _write_mkv_variant(SAMPLE_MKV, src_v2_mp4, 2)
    with operations_db(data_dir) as db:
        ver_id = record_web_v1(db, src_v1, dst)

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}
    base_op = {
        "key": "S01E02",
        "source": str(src_v2_mkv),
        "destination": str(dst),
        "old_version_id": ver_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "mode": "copy",
        "transfer_id": "t2",
    }

    # 1. Cross-suffix (.mp4 -> .mkv) rejected.
    with pytest.raises(MediaError) as exc_sfx:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "source": str(src_v2_mp4)})
    assert exc_sfx.value.code == "SUPERSEDE_SUFFIX_MISMATCH"

    # 2. Different group rejected.
    with pytest.raises(MediaError) as exc_grp:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "new_group": "LoliHouse"})
    assert exc_grp.value.code == "SUPERSEDE_GROUP_MISMATCH"

    # 3. Non-WEB tier rejected.
    with pytest.raises(MediaError) as exc_tier:
        supersede.execute_v2_swap(data_dir, cfg, col, {**base_op, "old_tier": "bdrip"})
    assert exc_tier.value.code == "SUPERSEDE_UNSUPPORTED"

    # 4. Externally modified / unowned file rejected without overwriting user file!
    user_bytes = b"USER_CUSTOM_EDITED_FILE"
    dst.write_bytes(user_bytes)
    with pytest.raises(MediaError) as exc_own:
        supersede.execute_v2_swap(data_dir, cfg, col, base_op)
    assert exc_own.value.code == "SUPERSEDE_UNOWNED"
    assert dst.read_bytes() == user_bytes


def test_v2_supersede_crash_recovery_rollback_and_rollforward(tmp_path, monkeypatch):
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dst, src_v1, src_v2 = revision_files(data_dir, cfg)
    v1_bytes = dst.read_bytes()
    v2_bytes = src_v2.read_bytes()
    clock = ManualClock(1_791_000_000.0)

    def _seed_v1():
        dst.unlink()  # After a swap it is a hard link to the source.
        dst.write_bytes(v1_bytes)
        with operations_db(data_dir) as db:
            db.execute("DELETE FROM swaps")
            db.execute("DELETE FROM episode_versions")
            db.execute("DELETE FROM writes")
            db.execute("DELETE FROM published")
            return record_web_v1(db, src_v1, dst, now=clock.now())

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}

    # Case A: Crash after staging (BEFORE os.replace) -> recover_pending_swaps rolls back!
    v1_id = _seed_v1()
    swap_op = {
        "key": "S01E02",
        "source": str(src_v2),
        "destination": str(dst),
        "old_version_id": v1_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "mode": "copy",
        "transfer_id": "t2",
    }

    def crash_on_staged(phase, *_rest):
        if phase == "staged":
            raise RuntimeError("simulated power loss after staged")

    with pytest.raises(RuntimeError, match="after staged"):
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op, clock=clock, on_phase=crash_on_staged)

    assert dst.read_bytes() == v1_bytes
    rec_a = supersede.recover_pending_swaps(data_dir, clock=clock)
    assert len(rec_a["rolled_back"]) == 1
    assert len(rec_a["rolled_forward"]) == 0
    assert dst.read_bytes() == v1_bytes
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "aborted"
        assert ledger.active_version(db, "c1", "S01E02")["revision"] == 1

    # Case B: Crash after os.replace (BEFORE DB commit) -> recover_pending_swaps rolls forward!
    v1_id = _seed_v1()
    swap_op["old_version_id"] = v1_id

    def crash_on_replaced(phase, *_rest):
        if phase == "replaced":
            raise RuntimeError("simulated crash after os.replace")

    with pytest.raises(RuntimeError, match="after os.replace"):
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op, clock=clock, on_phase=crash_on_replaced)

    # Disk already has v2 bytes, but DB still records v1 installed & swap in 'staged'.
    assert dst.read_bytes() == v2_bytes
    with operations_db(data_dir) as db:
        assert ledger.active_version(db, "c1", "S01E02")["revision"] == 1

    rec_b = supersede.recover_pending_swaps(data_dir, clock=clock)
    assert len(rec_b["rolled_forward"]) == 1
    assert len(rec_b["rolled_back"]) == 0
    assert dst.read_bytes() == v2_bytes
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "committed"
        active = ledger.active_version(db, "c1", "S01E02")
        assert active["revision"] == 2
        assert active["source"] == str(src_v2)
        old_row = db.execute("SELECT state FROM episode_versions WHERE id=?", (v1_id,)).fetchone()
        assert old_row["state"] == "superseded"

    # Case C: the staging thread made the new file. Nothing before the replacement may cost
    # it, and a crash after the replacement still rolls forward.
    swap_op["old_version_id"] = _seed_v1()
    cfg = {**cfg, "publish_mode": "copy"}
    stager = StagingQueue(data_dir, cfg).stager(col)
    prepared = supersede.prepare_v2_swap(data_dir, cfg, col, swap_op, stager)
    staging_root = prepared.path.parent

    def swap(on_phase=None):
        again = supersede.prepare_v2_swap(data_dir, cfg, col, swap_op, stager)
        assert again == prepared  # Not written a second time.
        supersede.execute_v2_swap(
            data_dir, cfg, col, swap_op, clock=clock, on_phase=on_phase, prepared=again
        )

    def tamper(phase, *_rest):
        prepared.path.unlink()
        prepared.path.write_bytes(b"another file")

    with pytest.raises(MediaError, match="暂存文件已变化"):
        swap(tamper)
    assert dst.read_bytes() == v1_bytes
    prepared = supersede.prepare_v2_swap(data_dir, cfg, col, swap_op, stager)
    with pytest.raises(RuntimeError, match="after staged"):
        swap(crash_on_staged)
    assert len(supersede.recover_pending_swaps(data_dir, clock=clock)["rolled_back"]) == 1
    with monkeypatch.context() as patch:
        patch.setattr(supersede, "_is_transient_busy", lambda exc: True)
        patch.setattr(supersede.time, "sleep", lambda _: None)
        patch.setattr(supersede.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("busy")))
        with pytest.raises(MediaError, match="正在被占用"):
            swap()
    assert dst.read_bytes() == v1_bytes
    with pytest.raises(RuntimeError, match="after os.replace"):
        swap(crash_on_replaced)
    assert len(supersede.recover_pending_swaps(data_dir, clock=clock)["rolled_forward"]) == 1
    assert dst.read_bytes() == v2_bytes and not prepared.path.exists()
    with operations_db(data_dir) as db:
        assert ledger.active_version(db, "c1", "S01E02")["revision"] == 2
    assert not list(staging_root.glob("swap-*")) and not list(staging_root.glob("*.part"))

    # Without a crash the job is finished together with the ledger.
    swap_op["old_version_id"] = _seed_v1()
    prepared = supersede.prepare_v2_swap(data_dir, cfg, col, swap_op, stager)
    swap()
    assert dst.read_bytes() == v2_bytes and staging.load(data_dir, prepared.job) is None


def test_v2_supersede_rejects_published_sidecar_and_cleans_staging_on_busy(tmp_path, monkeypatch):
    """Refuse v2 supersede when external sidecar subtitle exists; clean staging & abort WAL on FILE_BUSY."""
    cfg = _demo_config(tmp_path, rss_v2_enabled=True)
    data_dir = tmp_path / "data"
    dst, src_v1, src_v2 = revision_files(data_dir, cfg)
    with operations_db(data_dir) as db:
        ver_id = record_web_v1(db, src_v1, dst)

    col = {"id": "c1", "work": {"kind": "tv", "title": "Show"}}
    swap_op = {
        "key": "S01E02",
        "source": str(src_v2),
        "destination": str(dst),
        "from_version": ver_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": 1,
        "new_revision": 2,
        "old_group": "喵萌奶茶屋",
        "new_group": "喵萌奶茶屋",
        "transfer_id": "t2",
    }

    # 1) External .ass sidecar present beside dst -> refused with SUPERSEDE_SIDECAR_UNSUPPORTED.
    sidecar = dst.with_name(dst.stem + ".zh-Hans.ass")
    sidecar.write_text("[Script Info]\n", encoding="utf-8")
    with pytest.raises(MediaError) as exc_sc:
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op)
    assert exc_sc.value.code == "SUPERSEDE_SIDECAR_UNSUPPORTED"
    sidecar.unlink()

    # 2) Pre-replace FILE_BUSY failure immediately marks WAL aborted AND removes swap-* staging dir!
    monkeypatch.setattr(
        supersede,
        "_atomic_replace_retry",
        lambda *_a, **_kw: (_ for _ in ()).throw(MediaError("FILE_BUSY", "目标文件正忙")),
    )
    with pytest.raises(MediaError) as exc_busy:
        supersede.execute_v2_swap(data_dir, cfg, col, swap_op)
    assert exc_busy.value.code == "FILE_BUSY"
    staging_root = Path(cfg["tv_root"]) / ".anime-bd-staging"
    swap_dirs = [p for p in staging_root.iterdir() if p.name.startswith("swap-")] if staging_root.exists() else []
    assert swap_dirs == []
    with operations_db(data_dir) as db:
        assert db.execute("SELECT phase FROM swaps").fetchone()["phase"] == "aborted"
