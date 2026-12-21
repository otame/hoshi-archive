"""下载身份与版本隔离、共享种子、保种和退役策略。"""

import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from fastapi import HTTPException
from test_bd_cleanup import HASH, setup  # noqa: F401
from tracking_fixtures import _demo_config, _targets, _work

from backend.clock import ManualClock
from backend.library import Library
from backend.media import decisions as dec
from backend.media import ledger, publish, retirement, workflow
from backend.media.core import stamp
from backend.media.subtitles import database as operations_db
from backend.settings import u2_retention
from backend.transfers import service as transfer_service
from backend.transfers.client import QBittorrent
from backend.transfers.store import db as transfer_db
from backend.transfers.torrents import Payload, TransferError

pytestmark = pytest.mark.integration


def test_library_owner_key_reuse_release_and_decide_rejects_forged_version(tmp_path):
    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 12)
    first = lib.create(work, "aired", targets, {"preview": False})
    assert first["owner_key"] is not None
    assert first["kind"] == "archive"
    assert first["lifecycle"] == "collecting"
    assert first["created"] == clock.utcnow()

    # record_activity and wake audit use injected clock too.
    clock.advance(60)
    lib.record_activity("startup", "测试时间")
    last_audit = lib.store.one("SELECT time FROM audit ORDER BY seq DESC LIMIT 1")
    assert last_audit["time"] == clock.utcnow()

    # decide() rejects mismatched/forged client version_id with 409.
    with pytest.raises(HTTPException) as exc:
        lib.decide(
            first["id"],
            "waive",
            {"key": "S01E01", "version_id": "ver:forged"},
        )
    assert exc.value.status_code == 409

    # find_by_owner locates the season even if targets append an airing episode.
    assert lib.find_by_owner(work, "aired", _targets(1, 1, 13))["id"] == first["id"]

    # reuse_owner=True reuses the canonical season archive even when policy differs.
    reused = lib.create(
        work, "aired", _targets(1, 1, 13), {"preview": True}, reuse_owner=True
    )
    assert reused["id"] == first["id"]

    # Legacy duplicate with different policy does not crash with IntegrityError; gets NULL owner_key.
    legacy_dup = lib.create(work, "aired", targets, {"preview": True})
    assert legacy_dup["id"] != first["id"]
    assert legacy_dup["owner_key"] is None

    # Deleting the owner releases owner_key so a new archive can claim it.
    lib.control_download(first["id"], "delete")
    assert lib.find_by_owner(work, "aired", targets) is None
    fresh = lib.create(work, "aired", targets, {"preview": False})
    assert fresh["owner_key"] == first["owner_key"]


def test_real_flow_web_to_bd_candidate_version_isolation_and_same_tier_redownload(
    tmp_path, monkeypatch
):
    """End-to-end build_plan -> apply_plan flow proving WEB decisions do not leak to BD,
    superseding creates a new installed row while marking WEB superseded, and same-tier
    redownloads preserve existing decisions."""
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )

    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 1)
    c = lib.create(work, "aired", targets, {"preview": False})
    cid = c["id"]
    cfg = lib._config_for(c)

    # 1. Publish WEB version via real build_plan + apply_plan.
    web_dir = tmp_path / "downloads" / "web_ep1"
    web_dir.mkdir(parents=True)
    web_file = web_dir / "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p].mkv"
    web_file.write_bytes(b"web-video-content-001")
    web_sub = web_dir / "[Group] Hoshi Archive - S01E01 [WEB-DL 1080p].chs.ass"
    web_sub.write_text(
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好\n",
        encoding="utf-8",
    )
    web_assets = [
        {
            "path": str(web_file),
            "relative": web_file.name,
            "size": web_file.stat().st_size,
            "release": "[Group] Hoshi Archive - 01 [WEB-DL 1080p]",
            "transfer_id": "tr_web",
            "tier": "web",
        },
        {
            "path": str(web_sub),
            "relative": web_sub.name,
            "size": web_sub.stat().st_size,
            "release": "[Group] Hoshi Archive - 01 [WEB-DL 1080p]",
            "transfer_id": "tr_web",
            "tier": "web",
        },
    ]
    web_plan = workflow.build_plan(tmp_path, cfg, c, web_assets, c["decisions"])
    web_row = web_plan["rows"][0]
    assert web_row["tier"] == "web"
    assert web_row["version_id"] == ledger.legacy_version_id(cid, "S01E01")
    res_web = publish.apply_plan(tmp_path, cfg, c, web_plan)
    assert res_web["published"] == ["S01E01"]
    assert res_web["issues"] == []

    # Save report & record a WEB-era waiver + explicit uploaded subtitle selection.
    report_web, _ = lib._record(c, {"transfers": []}, web_plan, [])
    assert "versions" not in report_web  # Fix #7: no duplicate report["versions"]
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report_web), cid))
    # Upload a subtitle into the pool so decide("subtitle") can assign it.
    sub_pool_file = tmp_path / "media/subtitles/web_custom.ass"
    sub_pool_file.parent.mkdir(parents=True, exist_ok=True)
    sub_pool_file.write_text(web_sub.read_text(encoding="utf-8"), encoding="utf-8")
    with operations_db(tmp_path) as db:
        db.execute(
            "INSERT OR REPLACE INTO subtitles VALUES(?,?,?)",
            (
                cid,
                "cand_web_1",
                json.dumps(
                    {
                        "id": "cand_web_1",
                        "source": "upload",
                        "label": "Hoshi Archive S01E01.chs.ass",
                        "key": "S01E01",
                        "path": str(sub_pool_file),
                        "language": "zh-Hans",
                        "purpose": "dialogue",
                        "format": "ass",
                        "trusted": False,
                        "end": 3.0,
                    }
                ),
            ),
        )
    lib.decide(cid, "waive", {"key": "S01E01"})
    c = lib.decide(cid, "subtitle", {"key": "S01E01", "candidate_id": "cand_web_1"})
    # Verify explicit untrusted subtitle IS selected for the WEB legacy version.
    web_replan = workflow.build_plan(tmp_path, cfg, c, web_assets, c["decisions"])
    assert web_replan["rows"][0]["subtitle"]["id"] == "cand_web_1"
    assert web_replan["rows"][0]["waived"] is True
    web_id, identity = web_row["version_id"], web_row["source_identity"]
    c = lib.decide(cid, "hard_sub", {"key": "S01E01", "source_identity": identity})
    assert dec.is_waived(c["decisions"], "S01E01", version_id=web_id) is True
    assert dec.chosen_subtitle_id(c["decisions"], "S01E01", version_id=web_id) == "cand_web_1"
    assert dec.is_hardsub_confirmed(c["decisions"], "S01E01", {identity}, version_id=web_id) is True

    # 2. Higher-tier BD candidate arrives (remove old dest to allow publish.apply_plan).
    old_dest = Path(web_row["destination"])
    old_dest.unlink()
    for side in old_dest.parent.glob("S01E01*"):
        side.unlink()
    bd_dir = tmp_path / "downloads" / "bd_s01"
    bd_dir.mkdir(parents=True)
    bd_file = bd_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_file.write_bytes(b"bdrip-video-content-002-larger")
    bd_assets = [
        {
            "path": str(bd_file),
            "relative": bd_file.name,
            "size": bd_file.stat().st_size,
            "release": "[VCB-Studio] Hoshi Archive [BDRip 1080p]",
            "transfer_id": "tr_bd",
            "tier": "bdrip",
        }
    ]
    bd_plan = workflow.build_plan(tmp_path, cfg, c, bd_assets, c["decisions"])
    bd_row = bd_plan["rows"][0]
    assert bd_row["tier"] == "bdrip"
    assert bd_row["version_id"].startswith("ver:")
    assert bd_row["version_id"] != ledger.legacy_version_id(cid, "S01E01")
    # WEB waiver and WEB subtitle selection MUST NOT leak onto BD candidate!
    assert bd_row["waived"] is False
    assert bd_row["subtitle"] is None
    bd_id = bd_row["version_id"]
    assert dec.is_waived(c["decisions"], "S01E01", version_id=bd_id) is False
    assert dec.chosen_subtitle_id(c["decisions"], "S01E01", version_id=bd_id) is None
    assert dec.is_hardsub_confirmed(c["decisions"], "S01E01", {identity}, version_id=bd_id) is False

    # Record a BD-scoped waiver during gate (before apply_plan) via lib.decide.
    report_bd, _ = lib._record(c, {"transfers": []}, bd_plan, [])
    with lib.store.tx() as run:
        run("UPDATE collections SET report=? WHERE id=?", (json.dumps(report_bd), cid))
    c = lib.decide(cid, "waive", {"key": "S01E01"})

    # Re-plan and apply BD -> old WEB row becomes superseded, new BD row becomes installed!
    bd_plan2 = workflow.build_plan(tmp_path, cfg, c, bd_assets, c["decisions"])
    assert bd_plan2["rows"][0]["version_id"] == bd_row["version_id"]
    assert bd_plan2["rows"][0]["waived"] is True
    res_bd = publish.apply_plan(tmp_path, cfg, c, bd_plan2)
    assert res_bd["published"] == ["S01E01"]
    assert res_bd["issues"] == []

    with operations_db(tmp_path) as db:
        all_vers = {
            r["id"]: dict(r)
            for r in db.execute(
                "SELECT * FROM episode_versions WHERE collection=? AND target='S01E01'",
                (cid,),
            ).fetchall()
        }
    assert len(all_vers) == 2
    assert all_vers[ledger.legacy_version_id(cid, "S01E01")]["state"] == "superseded"
    assert all_vers[ledger.legacy_version_id(cid, "S01E01")]["tier"] == "web"
    assert all_vers[bd_row["version_id"]]["state"] == "installed"
    assert all_vers[bd_row["version_id"]]["tier"] == "bdrip"

    # 3. Same-tier redownload after library file lost preserves BD version_id & BD waiver!
    Path(bd_plan2["rows"][0]["destination"]).unlink()
    bd_redl_dir = tmp_path / "downloads" / "bd_s01_redl"
    bd_redl_dir.mkdir(parents=True)
    bd_redl = bd_redl_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_redl.write_bytes(b"bdrip-video-content-002-larger")
    redl_plan = workflow.build_plan(
        tmp_path,
        cfg,
        c,
        [
            {
                "path": str(bd_redl),
                "relative": bd_redl.name,
                "size": bd_redl.stat().st_size,
                "release": "[VCB-Studio] Hoshi Archive [BDRip 1080p]",
                "transfer_id": "tr_bd_2",
                "tier": "bdrip",
            }
        ],
        c["decisions"],
    )
    assert redl_plan["rows"][0]["version_id"] == bd_row["version_id"]
    assert redl_plan["rows"][0]["waived"] is True

    # 给重下的 BD 单独选字幕，原 WEB 的选择仍能通过旧字段读取。
    decisions = c["decisions"]
    dec.record_subtitle(decisions, "S01E01", "cand_bd_9", version_id=bd_id)
    assert dec.is_waived(decisions, "S01E01", version_id=bd_id) is True
    assert dec.chosen_subtitle_id(decisions, "S01E01", version_id=bd_id) == "cand_bd_9"
    assert dec.chosen_subtitle_id(decisions, "S01E01", version_id=web_id) == "cand_web_1"
    assert decisions["subtitles"]["S01E01"] == "cand_web_1"


def test_submit_validation_and_shared_torrent_category_update(tmp_path):
    lib = Library(tmp_path, "demo")
    c1 = lib.create(_work("900001"), "aired", _targets(1, 1, 1), {"preview": True})
    c2 = lib.create(_work("900002"), "aired", _targets(1, 1, 1), {"preview": True})
    h = "c" * 40
    magnet = f"magnet:?xt=urn:btih:{h}&dn=Show+Complete"
    cfg = lib.config()

    for bad_body in [
        {"magnet": magnet, "seed_ratio": "bad"},
        {"magnet": magnet, "seed_ratio": True},
        {"magnet": magnet, "seed_ratio": float("nan")},
        {"magnet": magnet, "seed_ratio": -1},
        {"magnet": magnet, "seed_ratio": 101},
        {"magnet": magnet, "seed_hours": "bad"},
        {"magnet": magnet, "seed_hours": True},
        {"magnet": magnet, "seed_hours": 1.5},
        {"magnet": magnet, "seed_hours": -1},
        {"magnet": magnet, "seed_hours": 8761},
        {"magnet": magnet, "qb_category": 123},
        {"magnet": magnet, "qb_category": "x" * 65},
        {"magnet": magnet, "revision": 0},
        {"magnet": magnet, "revision": True},
        {"magnet": magnet, "retention_mode": "forever"},
    ]:
        with pytest.raises(TransferError) as exc:
            transfer_service.submit(tmp_path, cfg, c1, bad_body)
        assert exc.value.status == 422

    # First collection submits with empty category; second collection reuses same torrent and sets category.
    t1 = transfer_service.submit(tmp_path, cfg, c1, {"magnet": magnet, "qb_category": ""})
    t2 = transfer_service.submit(
        tmp_path, cfg, c2, {"magnet": magnet, "qb_category": "  hoshi-bd  "}
    )
    assert t1["id"] == t2["id"]
    with transfer_db(tmp_path, "demo") as conn:
        cat = conn.execute(
            "SELECT qb_category FROM transfers WHERE id=?", (t1["id"],)
        ).fetchone()[0]
        assert cat == "hoshi-bd"

    # Existing non-empty category is preserved if another link passes a different one.
    c3 = lib.create(_work("900003"), "aired", _targets(1, 1, 1), {"preview": True})
    transfer_service.submit(
        tmp_path, cfg, c3, {"magnet": magnet, "qb_category": "hoshi-other"}
    )
    with transfer_db(tmp_path, "demo") as conn:
        cat2 = conn.execute(
            "SELECT qb_category FROM transfers WHERE id=?", (t1["id"],)
        ).fetchone()[0]
        assert cat2 == "hoshi-bd"


def test_qbittorrent_share_limits_deferred_to_retirement_and_handles_errors(
    tmp_path, monkeypatch, setup  # noqa: F811
):
    class StubHttp:
        def __init__(self):
            self.calls = []

        def send(self, url, data, headers):
            self.calls.append((url, data, headers))
            return b"Ok."

    qb = QBittorrent({"qb_url": "http://127.0.0.1:8080", "qb_api_key": "qbt_" + "a" * 28})
    qb.http = StubHttp()
    payload = Payload(
        hashes=("a" * 40,),
        private=False,
        name="Test Ep 01",
        magnet="magnet:?xt=urn:btih:" + "a" * 40,
        category="hoshi-rss",
    )
    qb.add(payload, "animebd-1")
    url, body, _ = qb.http.calls[-1]
    assert url.endswith("/torrents/add")
    assert b'name="category"\r\n\r\nhoshi-rss' in body

    qb.set_share_limits("a" * 40, ratio_limit=1.5, seeding_time_limit=4320)
    url, body, _ = qb.http.calls[-1]
    assert url.endswith("/torrents/setShareLimits")
    parsed = parse_qs(body.decode())
    assert parsed["hashes"] == ["a" * 40]
    assert parsed["ratioLimit"] == ["1.5000"]
    assert parsed["seedingTimeLimit"] == ["4320"]

    # 1. Before publication, seed_until must not stop or set share limits yet.
    class PollFakeQB:
        def __init__(self):
            self.controls = []
            self.limits = []

        def control(self, cmd, ident):
            self.controls.append((cmd, ident))

        def set_share_limits(self, ident, *, ratio_limit=-1.0, seeding_time_limit=-1):
            self.limits.append((ident, ratio_limit, seeding_time_limit))

        def files(self, ident):
            return []

    cfg = {"mode": "live", "qb_url": "http://127.0.0.1:8080", "stop_completed": True}
    h = "b" * 40
    remote = {
        "hash": h,
        "tags": "animebd-t1",
        "state": "uploading",
        "progress": 1.0,
        "size": 100,
        "amount_left": 0,
        "ratio": 0.1,
        "seeding_time": 60,
        "ratio_limit": -2,
        "seeding_time_limit": -2,
    }
    def synchronized(mode):
        root = tmp_path / mode
        lib = Library(root, "live")
        try:
            c = lib.create(_work(), "aired", _targets(1, 1, 1), {})
            lib.config = lambda: cfg
            task = transfer_service.submit(root, cfg, c, {
                "magnet": f"magnet:?xt=urn:btih:{h}", "retention_mode": mode,
                "seed_hours": 72 if mode == "seed_until" else 0,
            })
            fake = PollFakeQB()
            fake.torrents = lambda: [{**remote, "tags": "animebd-" + task["id"]}]
            with monkeypatch.context() as patch:
                patch.setattr(transfer_service, "QBittorrent", lambda _: fake)
                lib.downloads.step()
            assert transfer_service.list_transfers(root, cfg, c["id"])[0]["status"] == "ready"
            return fake
        finally:
            lib.close()

    fqb1 = synchronized("retire_on_publish")
    assert fqb1.controls == [("stop", h)]
    assert fqb1.limits == []

    fqb2 = synchronized("keep_seeding")
    assert fqb2.controls == []
    assert fqb2.limits == []

    fqb3 = synchronized("seed_until")
    assert fqb3.controls == []
    assert fqb3.limits == []

    # The real publication creates proofs before the first share-limit request.
    lib, root, fake, add, refresh = setup
    cid, tid = add()
    with transfer_db(lib.folder, "live") as conn:
        conn.execute(
            "UPDATE transfers SET retention_mode='seed_until',seed_hours=72 WHERE id=?", (tid,)
        )
    fake.jobs[0].update(ratio=0.1, seeding_time=60, ratio_limit=-2, seeding_time_limit=-2)
    pushed = []

    def limits(ident, *, ratio_limit=-1.0, seeding_time_limit=-1):
        assert retirement._stored(lib.folder, cid, "source-proof:" + tid)
        pushed.append((ident, ratio_limit, seeding_time_limit))
        if len(pushed) == 2:
            raise TransferError("UPSTREAM_HTTP", "qB error", 502)

    monkeypatch.setattr(fake, "set_share_limits", limits, raising=False)
    assert refresh(cid, cleanup=False)["complete"]
    assert not pushed
    lib.cleanup._step()
    assert refresh(cid, cleanup=False)["source_cleanup"]["status"] == "seeding"
    assert pushed == [(HASH, -1.0, 72 * 60)] and not fake.commands

    # A failed request to set share limits leaves the task seeding until a later check.
    lib.clock.advance(60)
    lib.cleanup._step()
    assert refresh(cid, cleanup=False)["source_cleanup"]["status"] == "seeding"
    assert len(pushed) == 2 and not fake.commands and (root / "Show S01E01.mkv").exists()
    fake.jobs[0].update(seeding_time=72 * 3600)
    lib.clock.advance(60)
    lib.cleanup._step()
    assert fake.commands == ["delete"] and not (root / "Show S01E01.mkv").exists()


def test_retirement_tracking_granularity_and_seeding_guards():
    report = {
        "complete": False,
        "rows": [
            {"key": "S01E01", "published": True, "covering_transfers": ["t1"]},
            {"key": "S01E02", "published": False, "covering_transfers": []},
        ],
        "issues": [],
    }
    row = {"id": "t1", "link_target_keys": '["S01E01"]'}
    assert retirement._transfer_ready({"kind": "archive"}, row, report) is False
    assert retirement._transfer_ready({"kind": "tracking"}, row, report) is True

    # 从保存了两项阈值的设置生成任务，只有当前选中的条件能触发清理。
    def u2_task(policy):
        mode, ratio, hours = u2_retention({"u2_retention": policy, "u2_seed_ratio": "1.5", "u2_seed_hours": "48"})
        return {"retention_mode": mode, "seed_ratio": ratio, "seed_hours": hours}

    immediate = u2_task("retire_on_publish")
    assert immediate == {"retention_mode": "retire_on_publish", "seed_ratio": 0, "seed_hours": 0}
    assert retirement._seeding_satisfied(immediate, {}) is True
    assert retirement._seeding_satisfied(u2_task("keep_seeding"), {"ratio": 99}) is False
    by_ratio = u2_task("ratio")
    assert by_ratio == {"retention_mode": "seed_until", "seed_ratio": 1.5, "seed_hours": 0}
    assert retirement._seeding_satisfied(by_ratio, {"ratio": 1.2, "seeding_time": 999999}) is False
    assert retirement._seeding_satisfied(by_ratio, {"ratio": 1.5, "seeding_time": 10}) is True
    by_hours = u2_task("hours")
    assert by_hours == {"retention_mode": "seed_until", "seed_ratio": 0, "seed_hours": 48}
    assert retirement._seeding_satisfied(by_hours, {"ratio": 99, "seeding_time": 48 * 3600 - 1}) is False
    assert retirement._seeding_satisfied(by_hours, {"ratio": 0.0, "seeding_time": 48 * 3600}) is True
    assert (
        retirement._seeding_satisfied(
            {"retention_mode": "seed_until", "seed_ratio": 0.0, "seed_hours": 0},
            {"ratio": 0.0, "seeding_time": 0},
        )
        is True
    )


def test_needs_search_skips_web_tier_only_for_tracking_and_manual_clock(
    tmp_path, monkeypatch
):
    clock = ManualClock(1767225600.0)
    lib = Library(tmp_path, "demo", clock=clock)
    work = _work()
    targets = _targets(1, 1, 1)
    archive_col = lib.create(work, "aired", targets, {"preview": True}, kind="archive")
    tracking_col = lib.create(
        _work("900099"), "aired", targets, {"preview": True}, kind="tracking"
    )

    from backend.media import network
    from backend.media.core import token

    src = tmp_path / "downloads" / "e01.mkv"
    src.parent.mkdir(exist_ok=True)
    src.write_bytes(b"episode")
    searched = []

    def fake_search_online(_folder, _cfg, col, row, **kwargs):
        assert row["key"] == "S01E01"
        searched.append(col["id"])
        return {"items": [], "issues": []}

    def make_compute(tier_by_cid):
        def _compute(col):
            tier = tier_by_cid[col["id"]]
            plan = {
                "collection_id": col["id"],
                "rows": [
                    {
                        "key": "S01E01",
                        "title": "Ep 1",
                        "version_id": ledger.legacy_version_id(col["id"], "S01E01"),
                        "tier": tier,
                        "downloaded": True,
                        "subtitle_satisfied": False,
                        "subtitle_published": False,
                        "waived": False,
                        "published": False,
                        "status": "ready",
                        "source": str(src),
                        "source_identity": token(["tr:" + src.name, str(src), stamp(src)]),
                        "transfer_id": "tr",
                        "relative": src.name,
                        "destination": str(tmp_path / "TV Shows/e01.mkv"),
                        "subtitle": None,
                        "issues": [],
                        "candidates": [],
                        "covering_transfers": [],
                    }
                ],
                "extras": [],
                "files": [],
                "issues": [],
                "progress": {
                    "total": 1,
                    "downloaded": 1,
                    "subtitled": 0,
                    "published": 0,
                    "waived": 0,
                },
                "plan_version": "pv1",
            }
            return lib._config_for(col), {"assets": [], "transfers": [], "issues": []}, plan, []

        return _compute

    monkeypatch.setattr(network, "search_episode", fake_search_online)
    monkeypatch.setattr(
        lib,
        "compute",
        make_compute({archive_col["id"]: "web", tracking_col["id"]: "web"}),
    )

    # Process both collections: archive+web MUST search; tracking+web MUST skip!
    assert lib._work_once() is True
    assert lib._work_once() is True
    assert not searched
    assert lib.online._step() == 0
    assert lib.online._step() > 0
    assert searched == [archive_col["id"]]

    # Advance ManualClock past next_run and switch tracking collection to bdrip -> MUST search!
    assert lib._claim("tok-early") is None
    clock.advance(400)
    monkeypatch.setattr(
        lib,
        "compute",
        make_compute({archive_col["id"]: "web", tracking_col["id"]: "bdrip"}),
    )
    assert lib._work_once() is True
    assert lib._work_once() is True
    assert lib.online._step() == 0
    assert lib.online._step() > 0
    assert searched == [archive_col["id"], tracking_col["id"]]
    # 已查过的归档版本重启后仍保留原定重试时间，与媒体复查无关。
    lib.close()
    restarted = Library(tmp_path, "demo", clock=clock)
    assert restarted.online._step() > 0
    clock.advance(6 * 3600 - 400)
    assert restarted.online._step() == 0
    assert restarted.online._step() > 0
    assert searched == [archive_col["id"], tracking_col["id"], archive_col["id"]]
    restarted.close()


def test_tracking_web_assumes_embedded_subtitles_while_bd_and_archive_still_require_subs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        workflow,
        "probe",
        lambda path, cfg, require_video=True: {
            "streams": [{"codec_type": "video"}],
            "format": {"duration": "1440.0"},
        },
    )
    lib = Library(tmp_path, "demo")
    targets = _targets(1, 1, 1)
    tracking_col = lib.create(
        _work("900010"), "aired", targets, {"preview": False}, kind="tracking"
    )
    archive_col = lib.create(
        _work("900011"), "aired", targets, {"preview": False}, kind="archive"
    )

    dl_dir = tmp_path / "downloads" / "fansub_ep1"
    dl_dir.mkdir(parents=True)
    web_file = dl_dir / "[ANi] Hoshi Archive - 01 [1080P][Baha][WEB-DL].mp4"
    web_file.write_bytes(b"hardsubbed-web-mp4")
    web_asset = [
        {
            "path": str(web_file),
            "relative": web_file.name,
            "size": web_file.stat().st_size,
            "release": web_file.stem,
            "transfer_id": "tr_web_1",
            "tier": "web",
        }
    ]

    # 1. Tracking + WEB: fansub hardsubbed video with NO sidecar/softsub is auto-satisfied.
    cfg_t = lib._config_for(tracking_col)
    plan_t = workflow.build_plan(tmp_path, cfg_t, tracking_col, web_asset, {})
    row_t = plan_t["rows"][0]
    assert row_t["subtitle_satisfied"] is True
    assert row_t["subtitle_assumed"] == "hardsub_zh_hans"
    assert [f["kind"] for f in plan_t["files"]] == ["video"]
    res_t = publish.apply_plan(tmp_path, cfg_t, tracking_col, plan_t)
    assert res_t["published"] == ["S01E01"]

    # After publish, subtitle_published is True and subtitles_pending is empty.
    plan_t_after = workflow.build_plan(tmp_path, cfg_t, tracking_col, web_asset, {})
    assert plan_t_after["rows"][0]["subtitle_published"] is True
    report_t, _ = lib._record(tracking_col, {"transfers": []}, plan_t_after, [])
    assert report_t["subtitles_pending"] == []

    # 2. Same tracking collection with a BD raw asset STILL requires BD subtitles!
    Path(row_t["destination"]).unlink()
    bd_file = dl_dir / "[VCB-Studio] Hoshi Archive - S01E01 [BDRip 1080p].mkv"
    bd_file.write_bytes(b"raw-bdrip-mkv")
    plan_bd = workflow.build_plan(
        tmp_path,
        cfg_t,
        tracking_col,
        [
            {
                "path": str(bd_file),
                "relative": bd_file.name,
                "size": bd_file.stat().st_size,
                "release": bd_file.stem,
                "transfer_id": "tr_bd_1",
                "tier": "bdrip",
            }
        ],
        {},
    )
    assert plan_bd["rows"][0]["tier"] == "bdrip"
    assert plan_bd["rows"][0]["subtitle_satisfied"] is False
    assert "subtitle_assumed" not in plan_bd["rows"][0]

    # 3. Normal archive collection + WEB without subtitles STILL requires subtitles (no regression).
    cfg_a = lib._config_for(archive_col)
    plan_a = workflow.build_plan(tmp_path, cfg_a, archive_col, web_asset, {})
    assert plan_a["rows"][0]["subtitle_satisfied"] is False
    assert "subtitle_assumed" not in plan_a["rows"][0]


def test_episode_transfer_requires_single_target_and_integer_offset(tmp_path):
    cfg = _demo_config(tmp_path)
    col = {
        "id": "c1",
        "state": "active",
        "cancelled": False,
        "work": {"kind": "tv", "title": "潮汐电台"},
        "targets": [{"key": "S01E01", "season": 1, "episode": 1}],
        "policy": {},
    }
    magnet = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Test"

    # Empty target_keys on role='episode' MUST return 422 INVALID_INPUT.
    with pytest.raises(TransferError) as exc_empty:
        transfer_service.prepare(
            tmp_path, cfg, col, {"magnet": magnet, "role": "episode", "target_keys": []}
        )
    assert exc_empty.value.code == "INVALID_INPUT"
    assert exc_empty.value.status == 422

    # Multiple target_keys on role='episode' MUST return 422 INVALID_INPUT.
    with pytest.raises(TransferError) as exc_multi:
        transfer_service.prepare(
            tmp_path, cfg, col, {"magnet": magnet, "role": "episode", "target_keys": ["S01E01", "S01E02"]}
        )
    assert exc_multi.value.code == "INVALID_INPUT"
    assert exc_multi.value.status == 422

    # Non-integer episode_offset MUST return 422 INVALID_INPUT (not 500 ValueError).
    with pytest.raises(TransferError) as exc_off:
        transfer_service.prepare(
            tmp_path,
            cfg,
            col,
            {"magnet": magnet, "role": "episode", "target_keys": ["S01E01"], "episode_offset": "abc"},
        )
    assert exc_off.value.code == "INVALID_INPUT"
    assert exc_off.value.status == 422

    # A cached preparation cannot bypass the same checks at submit time.
    body = {"magnet": magnet, "role": "episode", "target_keys": ["S01E01"]}
    prepared = transfer_service.prepare(tmp_path, cfg, col, body)
    with pytest.raises(TransferError) as null_offset:
        transfer_service.submit(tmp_path, cfg, col, {**body, "episode_offset": None}, prepared=prepared)
    assert (null_offset.value.code, null_offset.value.status) == ("INVALID_INPUT", 422)
    with pytest.raises(TransferError) as no_target:
        transfer_service.submit(tmp_path, cfg, col, {**body, "target_keys": []}, prepared=prepared)
    assert (no_target.value.code, no_target.value.status) == ("INVALID_INPUT", 422)
    assert not transfer_service.list_transfers(tmp_path, cfg, col["id"])
