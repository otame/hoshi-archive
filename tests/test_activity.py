from fastapi.testclient import TestClient

from backend.app import create_app
from backend.activity import log_changes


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
        assert [r["label"] for r in result["items"]] == ["删除下载单", "处理进度"]
        assert [r["category"] for r in result["items"]] == ["download", "library"]
        assert result["items"][0]["title"] == order["work"]["title"]
        assert result["items"][0]["collection_id"] is None
        assert "已入库 1/1" in result["items"][1]["detail"]
        app.state.library.record_activity("startup", "片库已启动")
        older = client.get(
            "/api/activity", params={"before": result["next_before"], "limit": 2}
        ).json()
        assert [r["label"] for r in older["items"]] == ["创建下载单", "设置已保存"]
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
            history[0]["label"] == "重新检查下载单" and history[0]["action"] == "retry"
        )
        assert "字幕" in history[0]["message"]
        assert [
            event["label"] for event in client.get("/api/activity").json()["items"]
        ] == ["重新检查下载单", "创建下载单"]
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


def test_identical_worker_reports_do_not_repeat_activity():
    recorded = []
    report = {
        "transfers": [{"id": "abc", "status": "checking"}],
        "issues": [{"code": "NO_SPACE"}],
        "progress": {"downloaded": 1, "subtitled": 0, "published": 0, "total": 2},
    }

    def log(run, cid, action, detail):
        recorded.append((action, detail))

    log_changes(log, None, "test", {}, report)
    assert [r[0] for r in recorded] == ["transfer", "issue", "progress"]
    log_changes(log, None, "test", report, report)
    assert len(recorded) == 3
