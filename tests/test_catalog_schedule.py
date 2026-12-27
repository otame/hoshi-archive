import json
import threading
import time
from datetime import date

import pytest
from api_shapes import documented_get
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import discovery
from backend.catalog.common import CatalogError, db_at
from backend.catalog.scheduler import DAY
from backend.schemas import responses as rs

pytestmark = pytest.mark.integration


def test_manual_sync_writes_snapshots_and_joined_requests(tmp_path, monkeypatch):
    year = date.today().year
    entered, release = threading.Event(), threading.Event()
    called = []

    def fetch(cfg, number, offset):
        called.append(number)
        if number == year:
            entered.set()
            assert release.wait(timeout=5)
        return [], 0, 0

    monkeypatch.setattr(discovery, "year_page", fetch)
    app = create_app(tmp_path, "demo", start_worker=False)
    with TestClient(app) as client:
        assert documented_get(client, "/api/catalog-refresh", rs.CatalogRefreshStatus)["interval_days"] == 7
        assert client.put("/api/catalog-refresh", json={"days": 0}).status_code == 422
        assert (
            client.put("/api/catalog-refresh", json={"days": 2}).json()["interval_days"]
            == 2
        )
        with db_at(app.state.data_dir) as db:
            db.execute("INSERT INTO catalog_watched VALUES('demo',1998)")
        try:
            assert client.post("/api/catalog-refresh").status_code == 202
            assert entered.wait(timeout=5)
            assert client.post("/api/catalog-refresh").json()["year"] == year
            assert client.get("/api/catalog-refresh").json()["status"] == "running"
        finally:
            release.set()
        until = time.monotonic() + 5
        while (state := client.get("/api/catalog-refresh").json())[
            "status"
        ] == "running":
            assert time.monotonic() < until
            time.sleep(0.01)
        assert state["status"] == "ready" and state["completed"] == state["total"] == 4
        assert state["next_run"] == state["last_success"] + 2 * DAY
        assert len(called) == 4 and set(called) == {year - 1, year, year + 1, 1998}
        with db_at(app.state.data_dir) as db:
            assert db.execute("SELECT count(*) FROM years").fetchone()[0] == 4
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        assert client.get("/api/catalog-refresh").json() == state


def test_timer_refresh_preserves_snapshot_on_failure_and_restarts(
    tmp_path, monkeypatch
):
    year = date.today().year
    app = create_app(tmp_path, "demo", start_worker=False)
    root = app.state.data_dir
    sample = json.dumps(discovery.fixtures.cards(year))
    with db_at(root) as db:
        db.execute(
            "INSERT INTO years VALUES('demo',?,'regions1-original',?,?)",
            (year, time.time(), sample),
        )
        db.execute("UPDATE catalog_schedule SET next_run=0")

    def offline(*_):
        raise CatalogError("无法连接上游数据源", 503)

    monkeypatch.setattr(discovery, "year_page", offline)
    manager = app.state.catalog_schedule
    manager._step()
    failed = manager.status()
    assert failed["status"] == "error" and failed["year"] == year
    assert 3590 < failed["next_run"] - time.time() <= 3600
    with db_at(root) as db:
        assert db.execute("SELECT version,cards FROM years").fetchone()[:] == (
            "regions1-original",
            sample,
        )
        db.execute("UPDATE catalog_schedule SET next_run=0")
    manager.close()
    monkeypatch.setattr(discovery, "year_page", lambda cfg, y, offset: ([], 0, 0))
    with TestClient(create_app(tmp_path, "demo")) as client:
        deadline = time.monotonic() + 5
        while (state := client.get("/api/catalog-refresh").json())["status"] != "ready":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert state["total"] == 3 and state["last_success"] > 0
        with db_at(root) as db:
            assert (
                db.execute(
                    "SELECT version FROM years WHERE year=?", (year,)
                ).fetchone()[0]
                != "regions1-original"
            )
