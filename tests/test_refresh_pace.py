"""下载通知、本地文件重试、归档巡检和媒体写入的独立调度。"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_fixtures import ASS, _file, _run, _targets, idle_thread, media_library  # noqa: F401
from test_bd_cleanup import setup  # noqa: F401

from backend.app import create_app
from backend.clock import ManualClock
from backend.library import SETTLED_REFRESH, UNTIL_WOKEN
from backend.media import MediaError

pytestmark = pytest.mark.integration

KEYS = [f"S01E{n:02d}" for n in range(1, 13)]
WORK = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}


def _row(library, cid):
    return library.store.one("SELECT next_run, updated, report FROM collections WHERE id=?", (cid,))


def test_a_collection_with_nothing_on_its_way_is_left_alone_until_something_changes(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path, mode="demo", start_worker=False, clock=clock)
    client, library = TestClient(app), app.state.library
    created = client.post("/api/collections", json={"work_ref": WORK, "keys": KEYS})
    assert created.status_code == 200, created.text
    cid = created.json()["id"]

    def next_pass():
        """等到下一次处理的时间，处理一次，返回下一次还要等几秒。"""
        due = _row(library, cid)["next_run"]
        clock.set(max(clock.now(), due))
        assert library._work_once()
        return _row(library, cid)["next_run"] - clock.now()

    # 第一次处理写出报告。一集也没有、也没有下载：原来每 5 分钟看一次。
    assert next_pass() == 300
    first = _row(library, cid)
    # 之后什么都没变：一次比一次隔得久，到半小时为止；报告和「最后变化的时间」都不动。
    assert [next_pass() for _ in range(4)] == [300, 600, 1200, 1800]
    assert next_pass() == 1800
    later = _row(library, cid)
    assert (later["report"], later["updated"]) == (first["report"], first["updated"])

    # 空片单也能暂停、继续和删除。继续后立即处理，退避从头开始。
    url = f"/api/collections/{cid}"
    paused = client.post(url + "/pause")
    assert paused.status_code == 200 and paused.json()["state"] == "paused"
    while library._work_once():
        pass
    resumed = client.post(url + "/resume")
    assert resumed.status_code == 200 and resumed.json()["state"] == "active"
    assert _row(library, cid)["next_run"] == 0
    assert library._work_once()
    assert _row(library, cid)["next_run"] - clock.now() == 300
    assert [next_pass() for _ in range(3)] == [600, 1200, 1800]
    assert not library._work_once()  # 还没到时间。
    assert client.delete(url).json()["state"] == "deleted"
    assert not client.get("/api/collections").json()["items"]


def test_progress_waits_for_a_notification_but_late_files_retry_locally(setup):  # noqa: F811
    lib, root, qb, add, _ = setup
    clock = lib.clock
    cid, _ = add(preview=True)
    qb.jobs[0].update(state="downloading", progress=0.2, amount_left=80)
    assert lib._work_once()
    assert _row(lib, cid)["next_run"] == UNTIL_WOKEN
    assert lib.store.one("SELECT inspect_at FROM collections WHERE id=?", (cid,))["inspect_at"] is None
    clock.advance(3600)
    qb.jobs[0].update(progress=0.21, amount_left=79)
    assert not lib._work_once()

    video = root / "Show S01E01.mkv"
    pending = video.rename(root / "copying")
    qb.jobs[0].update(state="stoppedUP", progress=1, amount_left=0)
    assert lib._work_once()
    assert lib.collection(cid)["report"]["transfers"][0]["status"] == "waiting_files"

    # 远端完成但尚未落盘，实际重试间隔逐步延长，最多一分钟。
    def retry():
        delay = _row(lib, cid)["next_run"] - clock.now()
        clock.advance(delay)
        assert lib._work_once()
        return delay

    assert [retry() for _ in range(6)] == [5, 5, 10, 20, 40, 60]
    pending.rename(video)
    assert retry() == 60
    assert lib.collection(cid)["progress"]["downloaded"] == 1


def test_recheck_of_an_unchanged_manifest_wakes_publication(setup):  # noqa: F811
    lib, _, qb, add, _ = setup
    cid, _ = add()
    lib.downloads.step()
    while lib.download_events._step() == 0:
        pass
    # 首次通知已到，但片单尚在排队。轮到入库时下载器正在重新校验。
    qb.jobs[0]["state"] = "checkingUP"
    assert lib._work_once()
    assert _row(lib, cid)["next_run"] == UNTIL_WOKEN
    assert lib.collection(cid)["progress"]["published"] == 0
    qb.jobs[0]["state"] = "stoppedUP"
    assert lib._work_once()
    assert lib.collection(cid)["progress"]["published"] == 1


def test_download_error_and_recovery_update_outstanding_issues(setup, monkeypatch):  # noqa: F811
    from unittest.mock import Mock, call

    from backend.activity import unresolved
    from backend.transfers import service
    from backend.transfers.store import db

    lib, _, qb, add, _ = setup
    cid, tid = add()
    qb.jobs[0].update(state="downloading", progress=0.2, amount_left=80)
    assert lib._work_once()
    assert _row(lib, cid)["next_run"] == UNTIL_WOKEN
    qb.jobs[0]["state"] = "error"
    assert lib._work_once()
    [issue] = lib.collection(cid)["report"]["issues"]
    assert (issue["code"], issue["transfer_id"]) == ("CLIENT_STATE", tid)
    rows = lib.store.all("SELECT * FROM audit WHERE collection_id=? AND action='issue'", (cid,))
    assert len(rows) == 1 and unresolved(lib.store, rows) == {rows[0]["seq"]}
    assert not lib._work_once()

    # qB 仍报异常，进度即使显示完成也不能读文件，剩余字节数仍要刷新。
    qb.jobs[0].update(state="missingFiles", progress=1, amount_left=70)
    observed = Mock(wraps=qb)
    monkeypatch.setattr(service, "QBittorrent", lambda _: observed)
    assert not lib._work_once()
    batch = service.load_assets(lib.folder, lib.config(), lib.collection(cid))
    assert [t["id"] for t in batch["transfers"]] == [tid]
    assert observed.mock_calls == [call.torrents()] and not batch["assets"]
    assert batch["issues"] == [
        {"code": "CLIENT_STATE", "message": "请检查下载器中的任务状态", "transfer_id": tid},
    ]
    with db(lib.folder, "live") as conn:
        assert conn.execute("SELECT status FROM transfers WHERE id=?", (tid,)).fetchone()[0] == "blocked"
        assert [tuple(r) for r in conn.execute("SELECT * FROM transfer_stats")] == [(tid, 30, 100)]
    qb.jobs[0].update(state="metaDL", progress=0.2, amount_left=80)
    assert lib._work_once()
    assert not lib.collection(cid)["report"]["issues"] and not unresolved(lib.store, rows)


@pytest.mark.parametrize("retention", ["legacy", "keep_seeding"])
def test_inspection_watches_source_folders_of_retained_downloads(setup, retention):  # noqa: F811
    from backend.transfers.store import db

    lib, root, qb, add, refresh = setup
    cid, tid = add()
    if retention == "legacy":
        with lib.store.tx() as run:
            run("INSERT INTO retained_downloads VALUES(?)", (cid,))
    else:
        with db(lib.folder, "live") as conn:
            conn.execute("UPDATE transfers SET retention_mode=? WHERE id=?", (retention, tid))
    assert refresh(cid)["complete"] and not qb.commands
    assert _row(lib, cid)["next_run"] == UNTIL_WOKEN
    (root / "Show S01E01.cht.ass").write_text(ASS, encoding="utf8")
    lib.clock.advance(SETTLED_REFRESH)
    lib.inspection._step()
    assert _row(lib, cid)["next_run"] == lib.now()


@pytest.fixture
def archived(lib):
    c = lib.create({**WORK, "title": "Show", "year": 2026}, "aired", _targets("S01E01"), {})
    video = _file(lib, "Show S01E01.mkv", b"video", "tr", "web", "Show")
    sub = _file(lib, "Show S01E01.chs.ass", ASS, "tr", "web", "Show")
    _run(lib, c, [video, sub])
    assert lib._work_once()
    report = lib.collection(c["id"])["report"]
    assert report["complete"]
    yield c["id"], Path(report["rows"][0]["destination"])
    lib.close()


def test_inspection_checks_for_new_subtitles_without_replanning(lib, archived, monkeypatch):
    cid, video = archived
    first = _row(lib, cid)
    assert first["next_run"] == UNTIL_WOKEN
    inspection = lib.store.one("SELECT inspect_at FROM collections WHERE id=?", (cid,))
    assert inspection["inspect_at"] == lib.now() + 6 * 3600
    with monkeypatch.context() as patch:
        patch.setattr("backend.media.build_plan", lambda *a: pytest.fail("巡检不能解包或规划"))
        lib.clock.advance(SETTLED_REFRESH)
        lib.inspection._step()
        assert _row(lib, cid) == first
        subs = video.parent / "Subs"
        subs.mkdir()
        (subs / f"{video.stem}.cht.ass").write_text(ASS, encoding="utf8")
        lib.clock.advance(SETTLED_REFRESH)
        lib.inspection._step()
        assert _row(lib, cid) == {**first, "next_run": lib.now()}
    assert lib._work_once()
    candidates = lib.collection(cid)["report"]["rows"][0]["candidates"]
    assert any(c["label"].endswith(".cht.ass") for c in candidates)


@pytest.mark.parametrize("change", ["volume", "replacement", "foreign"])
def test_archive_changes_wake_media_without_editing_the_report(lib, archived, change):
    from backend.media.library_roots import MARKER

    cid, video = archived
    first = _row(lib, cid)
    if change == "volume":
        (Path(lib.collection(cid)["library_root"]) / MARKER).write_text("other", encoding="ascii")
    elif change == "replacement":
        original = video.stat()
        replacement = video.with_suffix(".tmp")
        replacement.write_bytes(b"other")
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        replacement.replace(video)
    else:
        video.with_name("Show S01E01 WEB.mkv").write_bytes(b"foreign")
    lib.clock.advance(SETTLED_REFRESH)
    lib.inspection._step()
    assert _row(lib, cid) == {**first, "next_run": lib.now()}
    if change == "volume":
        assert lib._work_once()
        assert lib.collection(cid)["report"]["issues"][0]["code"] == "LIBRARY_UNMOUNTED"


def test_unchanged_archive_stays_asleep_past_old_weekly_deadline(lib, archived):
    from backend.storage import dump, json_dict

    cid, _ = archived
    first = _row(lib, cid)
    # 升级前的快照即使已经过期，也能继续用原文件指纹。
    with lib.store.tx() as run:
        snapshot = json_dict(run("SELECT inspect_snapshot FROM collections WHERE id=?", (cid,)).first()[0])
        snapshot["deep"] = lib.now()
        run("UPDATE collections SET inspect_snapshot=? WHERE id=?", (dump(snapshot), cid))
    lib.clock.advance(30 * 86400)
    lib.inspection._step()
    assert _row(lib, cid) == first
    assert not lib._work_once()
    lib.clock.advance(SETTLED_REFRESH)
    lib.inspection._step()
    assert not lib._work_once()


def test_display_and_update_settings_leave_stable_archives_asleep(lib, archived):
    cid, _ = archived
    first = _row(lib, cid)
    lib.configure({"poster_language": "ja", "update_channel": "prerelease"})
    assert _row(lib, cid) == first
    assert not lib._work_once()
    lib.configure({"plex_scan": not lib.config()["plex_scan"]})
    assert _row(lib, cid)["next_run"] == 0


def test_changed_archive_waits_behind_an_explicit_media_request(lib, archived):
    from backend.library.diagnostics import queues

    cid, video = archived
    video.with_suffix(".cht.ass").write_text(ASS, encoding="utf8")
    lib.clock.advance(SETTLED_REFRESH)
    pending = queues(lib)
    assert pending["archive_inspection"]["due"] == 1
    assert pending["worker"]["due"] == 0
    lib.inspection._step()
    assert _row(lib, cid)["next_run"] == lib.now()
    other = lib.create({**WORK, "title": "Other", "year": 2026}, "aired", [], {})["id"]
    assert lib._work_once()
    assert lib.collection(other)["report"]
    pending = queues(lib)
    assert pending["archive_review"]["due"] == 1
    assert pending["archive_inspection"]["due"] == 0
    assert pending["worker"]["due"] == pending["waiting"]["publication"] == 0
    assert _row(lib, cid)["next_run"] == lib.now()
    assert lib._work_once()
    assert _row(lib, cid)["next_run"] == UNTIL_WOKEN


def test_late_inspection_cannot_postpone_a_new_media_request(lib, archived, monkeypatch):
    cid, _ = archived
    entered, release = threading.Event(), threading.Event()

    def slow_mount(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        raise OSError("mount unavailable")

    lib.clock.advance(SETTLED_REFRESH)
    monkeypatch.setattr("backend.library.inspection.ensure_root", slow_mount)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(lib.inspection._step)
        try:
            assert entered.wait(10)
            lib.wake(cid)
            current = _row(lib, cid)
            assert current["next_run"] == 0
        finally:
            release.set()
        pending.result(timeout=10)
    assert _row(lib, cid) == current


@pytest.mark.parametrize("error", [MediaError("LIBRARY_UNMOUNTED", "未挂载"), OSError()])
def test_late_error_cannot_supersede_a_new_request(tmp_path, monkeypatch, error):
    lib = create_app(tmp_path, "demo", start_worker=False).state.library
    cid = lib.create({**WORK, "title": "Show", "year": 2026}, "aired", [], {})["id"]
    original = _row(lib, cid)

    def interrupted(*args):
        lib.wake(cid)
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(lib, "_settle_library", interrupted)
        assert lib._work_once()
    assert _row(lib, cid) == original
    assert lib.collection(cid)["failure"] is None
    assert lib._work_once()


def test_expired_media_lease_cannot_commit_a_report(tmp_path, monkeypatch):
    clock = ManualClock()
    lib = create_app(tmp_path, "demo", start_worker=False, clock=clock).state.library
    cid = lib.create({**WORK, "title": "Show", "year": 2026}, "aired", [], {})["id"]
    compute = lib.compute

    def slow(c):
        result = compute(c)
        clock.advance(121)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(lib, "compute", slow)
        assert lib._work_once()
    assert not lib.collection(cid)["report"]
    assert lib._work_once()
    assert lib.collection(cid)["report"]


def _watch_passes(monkeypatch, *workers):
    """在真实后台轮次提交后唤醒断言，避免按固定时间猜测进度。"""
    changed = threading.Condition()

    def watch(step):
        def run():
            delay = step()
            with changed:
                changed.notify_all()
            return delay

        return run

    for worker in workers:
        monkeypatch.setattr(worker, "_step", watch(worker._step))

    def wait_for(predicate):
        with changed:
            return changed.wait_for(predicate, timeout=15)

    return wait_for


def _season_download(lib, root, qb, count):
    """已下载好的一季，还没入库。返回片单、下载任务和各集文件名。"""
    from test_bd_cleanup import HASH, SAMPLE

    from backend.transfers import service

    names = [f"Show S01E{n:02d}.mkv" for n in range(1, count + 1)]
    qb.members = []
    for n, name in enumerate(names):
        (root / name).write_bytes(SAMPLE.read_bytes())
        qb.members.append({"name": "Show/" + name, "size": (root / name).stat().st_size,
                           "priority": 1, "index": n, "progress": 1})
    work = {**WORK, "title": "Show", "year": 2026}
    season = lib.create(work, "aired", _targets(*KEYS[:count]), {})["id"]
    tid = service.submit(lib.folder, lib.config(), lib.collection(season),
                         {"magnet": f"magnet:?xt=urn:btih:{HASH}&dn=Show"})["id"]
    qb.jobs.append({"hash": HASH, "tags": "animebd-" + tid, "size": 100, "amount_left": 0, "progress": 1,
                    "state": "stoppedUP", "save_path": str(root.parent), "content_path": str(root)})
    return season, tid, names


def test_a_long_season_is_written_while_other_collections_go_on(setup, monkeypatch):  # noqa: F811
    import errno

    from test_bd_cleanup import HASH

    from backend.media import publish, retirement
    from backend.transfers import service

    lib, root, qb, _, _ = setup
    season, tid, names = _season_download(lib, root, qb, 3)
    # 另一张片单只要第二集，用同一个下载，放在另一个媒体库。
    other = lib.create({**WORK, "title": "Show", "year": 2026}, "aired", _targets("S01E02"), {},
                       root=str(root.parents[1] / "other"))["id"]
    service.submit(lib.folder, lib.config(), lib.collection(other),
                   {"magnet": f"magnet:?xt=urn:btih:{HASH}&dn=Show"})
    copy, copied = publish.copy_to_staging, []
    broken = True

    def slow(src, tmp):
        if src.suffix != ".mkv":
            return copy(src, tmp)  # 字幕很小，入库时就地写。
        # 复制期间入库线程照常处理其他片单。
        while lib._work_once():
            pass
        assert _row(lib, other)["next_run"] > lib.now()
        if broken and src.name == names[0]:
            raise OSError(errno.EIO, "read error")
        copy(src, tmp)
        copied.append(src.name)

    monkeypatch.setattr(publish, "_link", lambda *a: False)
    monkeypatch.setattr(publish, "copy_to_staging", slow)
    monkeypatch.setattr(lib.staging, "thread", idle_thread())

    def state():
        while lib._work_once():
            pass
        c = lib.collection(season)
        return c["progress"]["published"], c["report"]["complete"], c["lifecycle"]

    # 先只安排，不在入库线程里写。
    assert state() == (0, False, "collecting") and not copied
    # 第一集读不出来：原因写到片单上，后面的集照样继续，写好一集入库一集。
    lib.staging._step()
    assert state() == (0, False, "collecting")
    [issue] = lib.collection(season)["report"]["issues"]
    assert (issue["key"], issue["code"]) == ("S01E01", "WRITE_FAILED")
    # 各片单轮流，一季不会让只差一集的片单排到最后。
    lib.staging._step()
    assert state() == (0, False, "collecting") and copied == [names[1]]
    assert lib.collection(other)["report"]["complete"]
    lib.staging._step()
    assert state() == (1, False, "collecting") and copied == [names[1]] * 2
    assert lib.staging.progress(season) == {
        "state": "waiting", "done": 1, "total": 3, "episodes": True
    }
    lib.staging._step()
    assert state() == (2, False, "collecting") and copied == [names[1], *names[1:]]
    # 还差一集，不能生成清理下载源的凭据。出错的一集按次数退避，到时间自动再试。
    assert not retirement._stored(lib.folder, season, "source-proof:" + tid)
    broken = False
    assert lib.staging._step() > 0 and len(copied) == 3
    lib.clock.advance(30)
    lib.staging._step()
    assert state() == (3, True, "archived") and copied[3:] == [names[0]]
    assert retirement._stored(lib.folder, season, "source-proof:" + tid)
    assert lib.staging.progress(season) is None


def test_staged_publication_survives_restart_and_unchanged_final_pass(setup, monkeypatch):  # noqa: F811
    from backend import media
    from backend.library import Library

    lib, root, qb, _, _ = setup
    cid, _, _ = _season_download(lib, root, qb, 2)
    apply = media.apply_plan

    def still_staging(*args, **kwargs):
        result = apply(*args, **kwargs)
        result["staging"].append("extra:bonus")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(media, "apply_plan", still_staging)
        patch.setattr(lib.staging, "thread", idle_thread())
        patch.setitem(lib.default, "publish_mode", "copy")
        assert lib._work_once()
        lib.staging._step()
        assert lib._work_once()
        assert lib.collection(cid)["report"]["publishing"] == KEYS[:1]
        lib.staging._step()
        assert lib._work_once()
        assert lib.collection(cid)["report"]["publishing"] == KEYS[:2]
        assert not lib.store.all("SELECT seq FROM audit WHERE action='published'")
    lib.close()
    restarted = Library(lib.folder, "live", clock=lib.clock)
    restarted.refresh_collection(cid)
    restarted.refresh_collection(cid)
    assert not restarted.collection(cid)["report"].get("publishing")
    assert restarted.collection(cid)["report"]["subtitles_pending"] == ["S01E02"]
    [entry] = restarted.store.all("SELECT detail FROM audit WHERE action='published'")
    assert entry["detail"] == "新入库 S01E01–S01E02（2 集），片单 2/2；1 集还缺字幕"
    restarted.close()


def test_published_files_are_announced_once_after_report_rollback(setup, monkeypatch):  # noqa: F811
    lib, _, _, add, _ = setup
    cid, _ = add()
    log = lib.log

    def interrupt(run, cid, action, detail, **kwargs):
        log(run, cid, action, detail, **kwargs)
        if action == "published":
            raise OSError("写入报告中断")

    with monkeypatch.context() as patch:
        patch.setattr(lib, "log", interrupt)
        assert lib._work_once()
    assert lib.collection(cid)["failure"] == "OSError"
    assert not lib.store.all("SELECT seq FROM audit WHERE action='published'")
    lib.refresh_collection(cid)
    lib.refresh_collection(cid)
    [entry] = lib.store.all("SELECT detail FROM audit WHERE action='published'")
    assert entry["detail"] == "新入库 S01E01，片单 1/1"


def test_a_file_staged_during_a_pass_still_wakes_its_collection(setup, monkeypatch):  # noqa: F811
    from backend.media import staging

    lib, root, qb, _, _ = setup
    season, _, _ = _season_download(lib, root, qb, 1)
    lib.default["publish_mode"] = "copy"
    monkeypatch.setattr(lib.staging, "thread", idle_thread())
    save, notified = lib._save_refresh, lib.staging.notified

    def finish_just_before_saving(*args):
        # 文件在这一轮看过它之后才写好，而这一轮结束时会把排期写成「等唤醒」。
        monkeypatch.setattr(lib, "_save_refresh", save)
        lib.staging._step()
        lib._wake_prepared()
        assert notified.is_set()  # 片单还在处理，唤醒先留着。
        args = list(args)
        args[-2] = UNTIL_WOKEN
        save(*args)

    monkeypatch.setattr(lib, "_save_refresh", finish_just_before_saving)
    assert lib._work_once()
    assert _row(lib, season)["next_run"] == UNTIL_WOKEN
    # 唤醒已经落盘，重启后也会补上。
    assert lib._work_once()
    assert lib.collection(season)["progress"]["published"] == 1

    def fail(*args, **kwargs):
        # 用掉共用的成品、登记好唤醒之后，这一轮才出错。
        with staging.database(lib.folder) as db:
            db.execute("INSERT INTO staging_notices VALUES(?,'shared')", (season,))
        raise RuntimeError

    lib.wake(season)
    with monkeypatch.context() as patch:
        patch.setattr("backend.media.apply_plan", fail)
        assert lib._work_once()
    assert _row(lib, season)["next_run"] > lib.now()
    assert lib._work_once()  # 不用等到出错后的重试时间。


@pytest.mark.parametrize("reason, kind", [("pause", "copy"), ("shutdown", "remux")])
def test_a_long_write_stops_midway_and_can_be_made_again(setup, monkeypatch, reason, kind, buffered_copy):  # noqa: F811
    import sys

    from backend.media import episode_audio, mux_publish, publish, staging

    lib, root, qb, _, _ = setup
    season, _, [name] = _season_download(lib, root, qb, 1)
    lib.default["publish_mode"] = "copy"
    if kind == "remux":
        sound = root / Path(name).with_suffix(".mka")
        sound.write_bytes(b"sound")
        qb.members.append({"name": "Show/" + sound.name, "size": 5, "priority": 1, "index": 1, "progress": 1})
    monkeypatch.setattr(lib.staging, "thread", idle_thread())
    monkeypatch.setattr("backend.library.staging.CHECK_SECONDS", 0)
    copyfileobj = publish.shutil.copyfileobj
    folder = Path(lib.config()["tv_root"]) / ".anime-bd-staging"
    parts = []

    def interrupt():
        parts.extend(folder.glob("stage-*.part"))
        if reason == "pause":
            assert lib.control_download(season, "pause")["state"] == "paused"
        else:
            lib.staging.stopped.set()

    def copy(source, out, size):
        out.write(source.read(1000))
        interrupt()
        copyfileobj(source, out, size)
        pytest.fail("没有停下来")

    def remux(video, audio, part, config):
        assert (video, audio) == (root / name, [sound])
        part.touch()
        interrupt()
        # 封装由外部程序写文件，停下时要结束它，不能等它写完。
        episode_audio._run_ffmpeg([sys.executable, "-c", "import time; time.sleep(60)"], part)
        pytest.fail("没有停下来")

    def finish_remux(video, audio, part, config):
        publish.shutil.copyfile(video, part)
        return {"channels": 6, "track": 1, "added": 1}

    assert lib._work_once()  # 入库线程只登记任务，不在这里写。
    monkeypatch.setattr(publish.shutil, "copyfileobj", copy)
    monkeypatch.setattr(mux_publish, "mux_episode", remux)
    began = time.monotonic()
    lib.staging._step()
    assert time.monotonic() - began < 30
    assert parts and not parts[0].exists()
    lib.staging._step() if reason == "pause" else lib.staging.stopped.clear()
    # 暂停后不再需要这个文件。关闭程序时任务留着，下次启动接着做。
    assert len(staging.waiting(lib.folder)) == (reason == "shutdown")
    monkeypatch.setattr(publish.shutil, "copyfileobj", copyfileobj)
    monkeypatch.setattr(mux_publish, "mux_episode", finish_remux)
    if reason == "pause":
        assert not lib._work_once()
        lib.control_download(season, "resume")
        assert lib._work_once()
    lib.staging._step()
    # 成品已经写好，入库线程只剩改名。
    monkeypatch.setattr(mux_publish, "mux_episode", remux)
    assert lib._work_once()
    report = lib.collection(season)["report"]
    assert report["progress"]["published"] == 1
    assert bool(report["rows"][0].get("audio_mux")) == (kind == "remux")
    assert not list(folder.glob("*.part"))


def test_new_mapping_survives_an_inflight_manifest_commit(setup, monkeypatch):  # noqa: F811
    from backend.transfers import review, service

    lib, _, qb, add, _ = setup
    cid, _ = add(preview=True)
    lib.downloads.step()
    worker = lib.downloads.review
    wait_for = _watch_passes(monkeypatch, worker)
    entered, release = threading.Event(), threading.Event()
    files, db = qb.files, review.db
    reads = []

    def manifest(ident):
        reads.append(threading.current_thread())
        return files(ident)

    def before_save(*args, **kwargs):
        # 第一份清单已读完，正在等下载库写锁。这时修改同一个文件的对应。
        if reads == [threading.current_thread()] and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return db(*args, **kwargs)

    monkeypatch.setattr(qb, "files", manifest)
    monkeypatch.setattr(review, "db", before_save)
    video = qb.members[0]["name"]
    lib.decide(cid, "map", {"relative": video, "keys": ["S01E01"]})
    worker.start()
    try:
        assert entered.wait(10)
        latest = lib.decide(cid, "map", {"relative": video, "keys": []})
    finally:
        release.set()
    # 时钟没有推进到下一次定期核对。新映射应立即得到可用清单。
    assert wait_for(lambda: service.load_assets(lib.folder, lib.config(), latest)["assets"])
    assert len(reads) == 2


def _due_archives(lib):
    from backend.storage import dump

    # 旧片已在库中，同时到期且缺少有效文件指纹，需要重新核验。
    for number in range(56):
        work = {**WORK, "source_id": str(100 + number), "title": f"Old {number}", "year": 2020}
        c = lib.create(work, "aired", _targets("S01E01"), {}, lifecycle="archived")
        path = Path(c["library_root"]) / work["title"] / "S01E01.mkv"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old")
        row = {"key": "S01E01", "destination": str(path), "published": True}
        with lib.store.tx() as run:
            run("UPDATE collections SET report=? WHERE id=?",
                (dump({"complete": True, "rows": [row]}), c["id"]))
    with lib.store.tx() as run:
        updated = run(
            """UPDATE collections SET next_run=?,inspect_at=?,inspect_snapshot=?
               WHERE lifecycle='archived'""",
            (UNTIL_WOKEN, lib.now(), dump({})),
        )
        assert updated.rowcount == 56


def _web_batch(lib):
    from test_web_archive import pick

    from backend.transfers import sources, store, web

    keys = [*KEYS, "S01E13"]
    c = lib.create({**WORK, "title": "Series", "year": 2026}, "aired", _targets(*keys),
                   {"season_pack": True})
    items = [
        sources.make_item("mikan", f"[Group] Series [{n}]", f"/Home/Episode/{n}",
                          f"magnet:?xt=urn:btih:{n:040x}")
        for n in range(50, 63)
    ]
    with store.db(lib.folder, "live") as conn:
        conn.execute("INSERT INTO results VALUES('web','mikan',?,'ok','',0,0,0)", (store.dumps(items),))
    picks = [{**pick(item), "target_key": k} for item, k in zip(items, keys, strict=True)]
    accepted = web.download(lib, "web", c, {"episode_offset": -49, "picks": picks})
    assert [t["target_keys"] for t in accepted["transfers"]] == [[key] for key in keys]
    return c["id"]


def test_web_batch_runs_during_archive_backlog_and_publication(setup, monkeypatch):  # noqa: F811
    from unittest.mock import Mock

    from test_bd_cleanup import HASH
    from test_download_controls import DownloadClient

    from backend import media
    from backend.listing import current_transfers
    from backend.media import publish
    from backend.transfers import controls, service, store

    lib, root, original, add, _ = setup
    publishing, _ = add()
    lib.downloads.step()
    while lib.download_events._step() == 0:
        pass
    _due_archives(lib)
    copying, release_copy = threading.Event(), threading.Event()
    reading, release_manifest = threading.Event(), threading.Event()
    copy = publish.copy_to_staging

    def slow_copy(src, tmp):
        if src == root / "Show S01E01.mkv":
            copying.set()
            assert release_copy.wait(60)
        copy(src, tmp)

    class Episodes(DownloadClient):
        def torrents(self):
            return [dict(r) for r in self.rows]

        def add(self, payload, tag):
            assert payload.stop_at_metadata
            submitted.append(payload.hashes[0])
            self.rows.append(dict(hash=payload.hashes[0], tags=tag, state="stoppedDL",
                                  progress=0, size=100, amount_left=100, private=False))

        def files(self, ident):
            if ident == HASH:
                return original.files(ident)
            number = int(ident, 16)
            if number == 50:
                reading.set()
                assert release_manifest.wait(45)
            return [{"name": f"Series [{number}].mkv", "size": 100, "progress": 0}]

        def control(self, cmd, ident):
            super().control(cmd, ident)
            if cmd == "start":
                next(r for r in self.rows if r["hash"] == ident).update(progress=0.2, amount_left=80)

    submitted = []
    qb = Episodes()
    qb.rows = original.torrents()
    for mod in (service, controls):
        monkeypatch.setattr(mod, "QBittorrent", lambda cfg: qb)
    monkeypatch.setattr(publish, "_link", lambda *a: False)
    monkeypatch.setattr(publish, "copy_to_staging", slow_copy)
    plan = Mock(wraps=media.build_plan)
    monkeypatch.setattr(media, "build_plan", plan)
    wait_for = _watch_passes(monkeypatch, lib, lib.inspection, lib.downloads.sync, lib.download_events)
    hashes = [f"{n:040x}" for n in range(50, 63)]

    def commands(action):
        return sorted(h for cmd, h in qb.calls if cmd == action)

    def progress():
        return {t["target_keys"][0]: (t["status"], t["progress"])
                for t in current_transfers(lib, lib.config(), lib.collection(cid))}

    def planned():
        return sum(call.args[2]["id"] == cid for call in plan.call_args_list)

    def media_state():
        return lib.store.one("SELECT media_revision,download_seq FROM collections WHERE id=?", (cid,))

    lib.start()
    try:
        assert copying.wait(15), lib.collection(publishing)
        assert wait_for(lambda: lib.store.one(
            "SELECT 1 FROM collections WHERE lifecycle='archived' AND next_run=?", (lib.now(),)
        ))
        cid = _web_batch(lib)
        assert reading.wait(15)
        expected = {f"S01E{n:02d}": ("downloading", 0.2) for n in range(2, 14)}
        expected["S01E01"] = ("paused_remote", 0)
        # 复制期间入库线程照常处理归档片单和这一批，等它看过这一批为止。
        assert wait_for(lambda: progress() == expected and not store.pending_events(lib.folder, "live")
                        and _row(lib, cid)["next_run"] == UNTIL_WOKEN)
        assert sorted(submitted) == hashes
        assert commands("start") == hashes[1:]

        # 第一集清单仍未返回，第二轮批量进度也必须已持久化。
        previous = media_state()
        plans = planned()
        assert plans > 0
        for row in qb.rows:
            if row["hash"] in hashes[1:]:
                row.update(progress=0.21, amount_left=79)
        lib.downloads.sync.wake_event.set()
        assert wait_for(lambda: controls.summaries(lib.folder, "live", cid)[cid]["completed_bytes"] == 12 * 21)
        assert not store.pending_events(lib.folder, "live")
        assert media_state() == previous and planned() == plans
        release_manifest.set()
        assert wait_for(lambda: progress()["S01E01"] == ("downloading", 0.2))
        assert commands("start") == hashes
        assert lib.control_download(cid, "pause")["state"] == "paused"
        assert commands("stop") == hashes
        assert lib.control_download(cid, "delete")["state"] == "deleted"
        assert commands("delete") == hashes
        assert not service.list_transfers(lib.folder, lib.config(), cid)
        assert lib.collection(publishing)["progress"]["published"] == 0
    finally:
        release_manifest.set()
        release_copy.set()
    assert wait_for(lambda: lib.collection(publishing)["progress"]["published"] == 1)


def test_list_timeout_allows_verified_media_but_defers_deletion(setup, monkeypatch):  # noqa: F811
    from backend.media import retirement
    from backend.transfers import service
    from backend.transfers.torrents import TransferError

    lib, root, qb, add, _ = setup
    cid, tid = add()
    other = lib.create({**WORK, "title": "Other", "year": 2026}, "aired", _targets("S01E01"), {})
    other_task = service.submit(
        lib.folder, lib.config(), other, {"magnet": "magnet:?xt=urn:btih:" + "b" * 40}
    )
    qb.jobs.append({"hash": "b" * 40, "tags": "animebd-" + other_task["id"], "state": "metaDL"})
    lib.downloads.step()
    while lib.download_events._step() == 0:
        pass
    entered, release = threading.Event(), threading.Event()
    wait_for = _watch_passes(monkeypatch, lib, lib.downloads.sync, lib.cleanup)

    def unavailable():
        if threading.current_thread() is lib.downloads.sync.thread:
            entered.set()
            assert release.wait(40)
        raise TransferError("TIMEOUT", "列表超时", 503)

    def deferred():
        schedule = retirement._stored(lib.folder, "source-schedule", tid) or {}
        return schedule.get("result", {}).get("message") == "列表超时"

    monkeypatch.setattr(qb, "torrents", unavailable)
    lib.downloads.sync.start()
    try:
        assert entered.wait(10)
        lib.start()
        # 正片和特典都由暂存线程写好，分两轮入库。
        assert wait_for(lambda: lib.collection(cid)["report"].get("complete"))
        report = lib.collection(cid)["report"]
        assert Path(report["rows"][0]["destination"]).is_file()
        assert wait_for(deferred)
    finally:
        release.set()
    assert wait_for(lambda: service.list_transfers(
        lib.folder, lib.config(), other["id"]
    )[0]["sync_error"] == "TIMEOUT")
    assert not qb.commands and (root / "Show S01E01.mkv").is_file()
    assert service.list_transfers(lib.folder, lib.config(), cid)[0]["status"] == "ready"
