import json

import pytest
from api_shapes import documented_get
from fastapi.testclient import TestClient

from backend.activity import log_changes
from backend.app import create_app
from backend.schemas import responses as rs

pytestmark = pytest.mark.integration


def test_activity_translates_existing_audit_rows_and_paginates_without_secrets(
    tmp_path,
):
    app = create_app(tmp_path, "demo", start_worker=False)
    with TestClient(app) as client:
        client.put(
            "/api/settings", json={"tmdb_token": "sensitive-test-token"}
        ).raise_for_status()
        order = client.post(
            "/api/collections",
            json={
                "work_ref": {
                    "provider": "tmdb",
                    "kind": "movie",
                    "source_id": "900002",
                },
                "keys": ["movie"],
            },
        ).json()
        app.state.library.record_activity(
            "progress",
            '{"total":1,"downloaded":1,"subtitled":1,"published":1}',
            order["id"],
        )
        client.delete("/api/collections/" + order["id"]).raise_for_status()
        result = client.get("/api/activity", params={"limit": 2}).json()
        assert [r["label"] for r in result["items"]] == ["删除片单", "处理进度"]
        assert [r["category"] for r in result["items"]] == ["download", "library"]
        assert result["items"][0]["title"] == order["work"]["title"]
        assert result["items"][0]["collection_id"] is None
        assert "已入库 1/1" in result["items"][1]["detail"]
        app.state.library.record_activity("cleanup", "清理完成")
        latest = client.get("/api/activity", params={"limit": 1}).json()["items"][0]
        assert latest["label"] == "清理下载源文件" and latest["category"] == "library"
        older = client.get(
            "/api/activity", params={"before": result["next_before"], "limit": 2}
        ).json()
        assert [r["label"] for r in older["items"]] == ["创建片单", "设置已保存"]
        assert [r["category"] for r in older["items"]] == ["download", "system"]
        assert "sensitive-test-token" not in str(older)


def test_user_recheck_has_one_chinese_event_but_worker_wake_does_not(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    with TestClient(app) as client:
        movie = client.post(
            "/api/collections",
            json={
                "work_ref": {
                    "provider": "tmdb",
                    "kind": "movie",
                    "source_id": "900002",
                },
                "keys": ["movie"],
            },
        ).json()
        cid = movie["id"]
        path = "/api/collections/" + cid
        app.state.library.wake(cid)
        assert client.post(path + "/retry").json()["accepted"]
        history = client.get(path).json()["history"]
        assert (
            history[0]["label"] == "重新检查片单" and history[0]["action"] == "retry"
        )
        assert "字幕" in history[0]["message"]
        assert [
            event["label"] for event in client.get("/api/activity").json()["items"]
        ] == ["重新检查片单", "创建片单"]
        client.post(path + "/pause").raise_for_status()
        assert client.post(path + "/retry").status_code == 409
        assert (
            len(
                [
                    r
                    for r in client.get(path).json()["history"]
                    if r["action"] == "retry"
                ]
            )
            == 1
        )


def test_identical_worker_reports_do_not_repeat_activity(tmp_path):
    from backend.transfers import store

    lib = create_app(tmp_path, "live", start_worker=False).state.library
    cid = lib.create(
        {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "aired", [{"key": "S01E01"}], {},
    )["id"]
    recorded = []
    report = {
        "transfers": [{"id": "abc", "status": "checking"}],
        "issues": [{"code": "NO_SPACE"}],
        "progress": {"downloaded": 1, "subtitled": 0, "published": 0, "total": 2},
    }

    def log(run, cid, action, detail):
        recorded.append((action, detail))

    with store.db(lib.folder, "live") as conn:
        conn.execute(
            "INSERT INTO transfer_events(collection,transfer_id,kind,status) VALUES(?, 'abc', 'status', 'checking')",
            (cid,),
        )
    lib.download_events._step()
    lib.download_events._step()
    recorded.extend((r["action"], r["detail"]) for r in lib.store.all(
        "SELECT action,detail FROM audit WHERE collection_id=? AND action='transfer'", (cid,)
    ))
    assert recorded == [("transfer", "正在校验文件")]
    lib.close()
    log_changes(log, None, cid, {}, report)
    assert [r[0] for r in recorded] == ["transfer", "issue", "progress"]
    log_changes(log, None, cid, report, report)
    assert len(recorded) == 3
    pending = {**report, "scope_candidates": [{"asset_id": "pack:a"}]}
    log_changes(log, None, cid, report, pending)
    log_changes(log, None, cid, pending, pending)
    assert [action for action, _ in recorded[3:]] == ["scope_review"]


def test_download_notification_replay_after_failed_ack_keeps_one_wake_and_event(tmp_path, monkeypatch):
    from backend.transfers import store

    lib = create_app(tmp_path, "live", start_worker=False).state.library
    cid = lib.create(
        {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
        "aired", [{"key": "S01E01"}], {},
    )["id"]
    sql = "SELECT next_run,media_revision FROM collections WHERE id=?"
    with lib.store.tx() as run:
        run("UPDATE collections SET next_run=999 WHERE id=?", (cid,))
    batch = [
        dict(seq=1, collection=cid, transfer_id="a", kind="status", status="downloading",
             message="", created=1_700_000_000, media=0),
    ]
    monkeypatch.setattr(store, "pending_events", lambda *args: batch)
    acked = []
    monkeypatch.setattr(store, "ack_events", lambda root, mode, seq: acked.append(seq))
    lib.download_events._step()
    assert tuple(lib.store.one(sql, (cid,)).values()) == (999, 0)

    batch[:] = [dict(batch[0], seq=2, status="ready", media=1)]
    with monkeypatch.context() as interrupted:
        def fail(*args):
            raise OSError("ack interrupted")
        interrupted.setattr(store, "ack_events", fail)
        with pytest.raises(OSError):
            lib.download_events._step()
    assert tuple(lib.store.one(sql, (cid,)).values()) == (0, 1)
    lib.close()
    restarted = create_app(tmp_path, "live", start_worker=False).state.library
    restarted.download_events._step()
    assert acked == [1, 2]
    assert tuple(restarted.store.one(sql, (cid,)).values()) == (0, 1)
    history = restarted.store.all(
        "SELECT time,detail FROM audit WHERE action='transfer' AND collection_id=? ORDER BY seq", (cid,)
    )
    assert [row["detail"] for row in history] == ["正在下载", "下载完成，可整理"]
    assert history[0]["time"] == "2023-11-14T22:13:20+00:00"
    restarted.close()


def _attention(client):
    return [
        (r["label"], r["attention"])
        for r in client.get("/api/activity", params={"limit": 100}).json()["items"]
    ]


def test_global_errors_stop_needing_attention_after_a_later_success(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    with TestClient(app) as client:
        lib.record_activity("plex_error", "连不上 Plex")
        lib.record_activity("plex_scan_error", "扫描请求失败")
        lib.record_activity("catalog_error", "海报墙更新失败")
        lib.record_activity("bangumi_error", "Bangumi 授权过期")
        assert all(flag for _, flag in _attention(client)[:4])

        lib.record_activity("plex_error", "连不上 Plex")
        assert len(_attention(client)) == 4
        lib.record_activity("plex_error", "授权过期")
        assert len(_attention(client)) == 5
        lib.record_activity("plex_sync", "已从 Plex 同步")
        lib.record_activity("bangumi_sync", "已同步 Bangumi 收藏")
        flags = dict(_attention(client))
        assert flags["Plex 同步失败"] is False
        assert flags["Bangumi 同步失败"] is False
        # 扫描和海报墙还没有成功过，仍待处理
        assert flags["Plex 扫描请求失败"] is True
        assert flags["海报墙更新失败"] is True
        # 待处理清单只列还没恢复的这两件，各自指到设置里对应的分区
        todo = client.get("/api/pending").json()["items"]
        assert [(i["title"], i["action"], i["settings_section"]) for i in todo] == [
            ("海报墙更新失败", "settings", "bangumi"), ("Plex 扫描请求失败", "settings", "plex"),
        ]

        # 恢复之后又出错，新的这条仍待处理，旧的那条不算
        lib.record_activity("plex_error", "授权过期")
        plex = [flag for label, flag in _attention(client) if label == "Plex 同步失败"]
        assert plex == [True, False, False]


def test_collection_errors_follow_the_collection_current_state(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    with TestClient(app) as client:
        cid = client.post(
            "/api/collections",
            json={
                "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
                "keys": ["movie"],
            },
        ).json()["id"]
        with lib.store.tx() as run:
            run(
                "UPDATE collections SET failure=?, report=? WHERE id=?",
                ("TransferError", '{"issues":[{"code":"NO_SPACE"}]}', cid),
            )
            run(
                """INSERT INTO subscriptions(id,collection_id,status,last_error,created,updated)
                   VALUES('sub',?,'error','RSS 超时','t','t')""",
                (cid,),
            )
        lib.record_activity("issue", "旧问题", cid)
        for action in ("worker_error", "issue", "tracking_error", "subtitle_error"):
            lib.record_activity(action, "出错了", cid)
        params = {"scope": "key", "category": "attention", "limit": 2}
        first = client.get("/api/activity", params=params).json()
        second = client.get("/api/activity", params={**params, "before": first["next_before"]}).json()
        assert first["attention_count"] == second["attention_count"] == 4
        assert [r["label"] for r in first["items"] + second["items"]] == [
            "字幕处理失败", "订阅拉取异常", "片单待处理", "处理失败",
        ]
        assert second["next_before"] is None
        # 日志里的四条记录，清单上按现在的状态合成三件事：片单有后台失败时先说失败
        todo = client.get("/api/pending").json()["items"]
        assert [(i["kind"], i["action"]) for i in todo] == [
            ("subscription", "poll"), ("collection", "retry"), ("subtitle", "open"),
        ]
        assert all(i["collection_id"] == cid and i["title"] for i in todo)
        assert _attention(client) == [
            ("字幕处理失败", True), ("订阅拉取异常", True), ("片单待处理", True),
            ("处理失败", True), ("片单待处理", False), ("创建片单", False),
        ]

        lib.record_activity("plex_scan_error", "扫描请求失败")
        scoped = client.get("/api/activity", params={**params, "collection_id": cid}).json()
        assert scoped == first
        assert client.get("/api/activity", params={"category": "tracking"}).json()["attention_count"] == 5
        lib.record_activity("plex_scan", "扫描请求成功")

        with lib.store.tx() as run:
            run("UPDATE collections SET failure=NULL, report='{}' WHERE id=?", (cid,))
            run("UPDATE subscriptions SET status='active', last_error='' WHERE id='sub'")
        lib.record_activity("subtitle_preview", "已生成整季字幕预览", cid)
        assert client.get("/api/activity").json()["attention_count"] == 0
        assert client.get("/api/pending").json() == {"items": [], "total": 0}
        flags = dict(_attention(client))
        assert not any(
            flags[label] for label in ("处理失败", "片单待处理", "订阅拉取异常", "字幕处理失败")
        )

        # 片单删掉以后，它以前的问题也不再待处理
        with lib.store.tx() as run:
            run("UPDATE collections SET failure='TransferError' WHERE id=?", (cid,))
        lib.record_activity("worker_error", "又出错了", cid)
        assert [flag for label, flag in _attention(client) if label == "处理失败"] == [True, False]
        client.delete("/api/collections/" + cid).raise_for_status()
        assert not any(flag for _, flag in _attention(client))


def test_legacy_subtitle_search_notices_only_remain_in_history(tmp_path):
    with TestClient(create_app(tmp_path, start_worker=False)) as api:
        lib = api.app.state.library

        def old_search(source_id, message):
            cid = lib.create(
                {"provider": "tmdb", "kind": "movie", "source_id": source_id},
                "aired", [{"key": "movie"}], {},
            )["id"]
            lib.record_activity("subtitle_error", message, cid)
            return cid, message

        # 同一份旧片库里，每张片单最后一条字幕记录都可能占用一个角标名额。
        history = [
            old_search("900001", "已提交请求，结果待核对"),
            old_search("900002", "未发现可直接读取的字幕附件，请打开原帖或上传字幕"),
            old_search("900003", "目标站点 bbs.acgrip.com 请求过于频繁，请稍后重试"),
            old_search("900004", "您在 2 分钟内只能进行一次搜索"),
            old_search("900005", "每天最多搜索 5 次"),
        ]
        assert api.get("/api/pending").json() == {"items": [], "total": 0}
        page = api.get("/api/activity?category=attention").json()
        assert page["items"] == [] and page["attention_count"] == 0
        rows = api.get("/api/activity?category=subtitle").json()["items"]
        assert [(r["collection_id"], r["detail"]) for r in rows] == history[::-1]
        assert not any(r["attention"] for r in rows)


def test_attention_shows_remaining_issue_after_partial_recovery(tmp_path):
    with TestClient(create_app(tmp_path, start_worker=False)) as api:
        lib = api.app.state.library
        cid = lib.create(
            {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "aired", [{"key": "S01E01"}, {"key": "S01E02"}], {},
        )["id"]
        space = {"code": "NO_SPACE", "transfer_id": "a"}
        conflict = {"code": "TARGET_CONFLICT", "key": "S01E01"}
        old = {}

        def report(*issues):
            nonlocal old
            current = {"issues": list(issues), "progress": {}}
            with lib.store.tx() as run:
                run("UPDATE collections SET report=? WHERE id=?", (json.dumps(current), cid))
                log_changes(lib.log, run, cid, old, current)
            old = current

        report(space)
        report(space, conflict)
        report(space)
        page = api.get("/api/activity?category=attention").json()
        assert page["attention_count"] == 1 and page["items"][0]["detail"] == "磁盘空间不足"
        history = documented_get(api, "/api/activity", rs.ActivityPage)["items"]
        assert any("入库目标已有其他文件" in row["detail"] and not row["attention"] for row in history)
        report(conflict)
        report({**conflict, "key": "S01E02"})
        assert "S01E02" in api.get("/api/activity").json()["items"][0]["detail"]
        report()
        assert api.get("/api/activity").json()["attention_count"] == 0

        # 只剩字幕站限流时，不再提醒。混有其他问题时，两张清单都只说需要动手的那一项。
        limited = {"code": "SUBTITLE_RATE_LIMIT"}
        report(limited, space)
        todo, = api.get("/api/pending").json()["items"]
        assert todo["message"] == "磁盘空间不足"
        entry, = api.get("/api/activity?category=attention").json()["items"]
        assert entry["detail"] == todo["message"]
        report(limited)
        assert api.get("/api/pending").json() == {"items": [], "total": 0}
        assert api.get("/api/activity").json()["attention_count"] == 0

        # 单集下载回执可以重新授权，和等待搜索结果的提示不同。
        receipt = {"code": "SUBTITLE_REQUEST_PENDING", "key": "S01E02", "message": "已提交请求，结果待核对"}
        report(limited, receipt)
        todo, = api.get("/api/pending").json()["items"]
        assert todo["message"] == "S01E02 · 已提交请求，结果待核对"
        assert api.get("/api/activity").json()["attention_count"] == 1


def test_activity_filters_before_paging_and_keeps_key_history(tmp_path):
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    with TestClient(app) as client:
        cid = client.post("/api/collections", json={
            "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
            "keys": ["movie"],
        }).json()["id"]
        lib.record_activity("manifest", "已取得清单", cid)
        lib.record_activity("relinked", "已更新关联", cid)
        lib.record_activity("transfers_removed", "已移除 2 个下载", cid)
        lib.record_activity("future_action", "未知动作", cid)
        with lib.store.tx() as run:
            for _ in range(51):
                lib.log(run, cid, "transfer", "下载中")
        lib.record_activity("tracking_hit", "命中", cid)
        lib.record_activity("manifest", "其他任务")

        def page(**params):
            return client.get("/api/activity", params={
                "collection_id": cid, "scope": "key", "category": "download", "limit": 2, **params,
            }).json()

        first = page()
        assert [r["detail"] for r in first["items"]] == ["已移除 2 个下载", "已取得清单"]
        second = page(before=first["next_before"])
        assert [r["label"] for r in second["items"]] == ["创建片单"]
        assert second["next_before"] is None
        assert [r["detail"] for r in page(category="library")["items"]] == ["已更新关联"]
        assert [r["label"] for r in page(category="system")["items"]] == ["片库活动"]
        assert [r["label"] for r in page(scope="all", category="all")["items"]] == [
            "RSS 命中新集", "下载器状态",
        ]
        history = client.get(f"/api/collections/{cid}").json()["history"]
        assert [r["label"] for r in history] == [
            "片库活动", "批量移除下载", "重新关联视频", "补取文件清单", "创建片单",
        ]


def test_new_issue_reasons_are_safe_and_distinguish_transfers():
    entries = []

    def log(run, cid, action, detail):
        entries.append((action, detail))

    old = {"issues": [{"code": "NO_SPACE", "transfer_id": "a"}], "progress": {}}
    new = {**old, "issues": [
        {**old["issues"][0], "message": "措辞变化"},
        {"code": "NO_SPACE", "transfer_id": "b", "message": "写入 /private/media 失败"},
        {"code": "LAYOUT_CONFLICT", "message": r"冲突 C:\private\media"},
    ]}
    log_changes(log, None, "c", old, new)
    assert entries == [("issue", "磁盘空间不足等 2 项")]
    log_changes(log, None, "c", new, {**new, "issues": [dict(i, message="已调整") for i in new["issues"]]})
    assert len(entries) == 1
    log_changes(log, None, "c", {}, {**new, "issues": new["issues"][-1:]})
    assert entries[-1] == ("issue", "媒体库命名迁移遇到冲突")


def test_worker_error_only_explains_known_codes(tmp_path, monkeypatch):
    from backend.media import MediaError

    lib = create_app(tmp_path, "demo", start_worker=False).state.library
    cid = lib.create(
        {"provider": "tmdb", "kind": "movie", "source_id": "900002"},
        "aired", [{"key": "movie"}], {},
    )["id"]

    def fail(c):
        raise error

    monkeypatch.setattr(lib, "compute", fail)
    error = MediaError("NO_SPACE", "/private/secret")
    lib.refresh_collection(cid)
    error = RuntimeError("password=secret")
    lib.refresh_collection(cid)
    entries = lib.store.all("SELECT detail FROM audit WHERE action='worker_error' ORDER BY seq")
    assert [r["detail"] for r in entries] == [
        "磁盘空间不足，稍后会重试", "后台处理未完成，稍后会重试",
    ]
    lib.close()
