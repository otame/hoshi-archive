"""Optional independent browser check. Set ANIMEBD_ACCEPTANCE_CHROME to a Chrome executable."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from legacy_orders import seed_order

from backend.app import create_app


def test_archive_filters_failed_art_and_review_boundaries(tmp_path, monkeypatch):
    binary = os.environ.get("ANIMEBD_ACCEPTANCE_CHROME")
    if not binary:
        pytest.skip("set ANIMEBD_ACCEPTANCE_CHROME to run the real-browser audit")
    playwright = pytest.importorskip("playwright.sync_api")
    for key in list(os.environ):
        if key.startswith("ANIMEBD_"):
            monkeypatch.delenv(key)
    assert Path(binary).is_file()
    app = create_app(tmp_path, "demo", start_worker=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            with playwright.sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=binary, headless=True)
                page = browser.new_page(viewport={"width": 1024, "height": 800})
                page.clock.set_fixed_time("2026-11-19T03:00:00Z")
                calls, errors = [], []
                page.on("request", lambda req: calls.append((req.method, req.url)))
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.route(
                    "**/art/cover-1.jpg", lambda r: r.fulfill(status=404, body="")
                )
                page.goto(base)
                expect = playwright.expect
                expect(page.get_by_role("heading", name="新番海报墙")).to_be_visible()
                expect(page.locator(".poster")).to_have_count(4)
                expect(page.locator(".poster").get_by_text("暂无封面", exact=True)).to_be_visible()
                expect(page.get_by_label("年份", exact=True)).to_have_value("2026")
                toggle = page.get_by_role("button", name="筛选条件")
                if toggle.is_visible():
                    toggle.click()
                expect(page.get_by_label("地区", exact=True)).to_have_value("JP")
                for m in (10, 11, 12):
                    expect(page.get_by_label(f"{m} 月", exact=True)).to_be_checked()
                expect(page.get_by_label("TV", exact=True)).to_be_checked()
                expect(page.get_by_label("WEB", exact=True)).not_to_be_checked()
                expect(page.get_by_label("OVA", exact=True)).not_to_be_checked()
                page.get_by_label("排序").select_option("score_desc")
                page.get_by_label("最低评分", exact=True).fill("8.4")
                page.get_by_label("最低评分人数", exact=True).fill("100")
                expect(page.locator(".poster h3")).to_have_text(
                    ["轨道来信", "群青列车", "星路观察局"]
                )
                page.get_by_role("button", name="重置筛选", exact=True).click()
                page.get_by_label("年份", exact=True).select_option("2025")
                page.get_by_role("button", name="秋季", exact=True).click()
                expect(page.locator(".poster h3")).to_have_text(["雪夜档案"])
                page.get_by_label("年份", exact=True).select_option("2023")
                page.get_by_role("button", name="全年", exact=True).click()
                page.locator(".poster").filter(has_text="星路观察局").click()
                expect(page.get_by_role("heading", name="星轨档案")).to_be_visible()
                expect(page.get_by_label("下载季", exact=True)).to_have_value("mapped")
                expect(page.get_by_text("整季 6 集", exact=True)).to_be_visible()
                expect(page.get_by_label("S01E01", exact=True)).to_have_count(0)
                assert not [
                    (m, u)
                    for m, u in calls
                    if m in ("PUT", "POST")
                    and any(
                        s in u
                        for s in (
                            "/collections",
                            "/searches",
                            "/work-searches",
                            "/transfers",
                            "/matches",
                        )
                    )
                ]
                page.get_by_role("button", name="搜索片源", exact=True).click()
                expect(
                    page.get_by_role("button", name="选择发行包").first
                ).to_be_visible()
                assert page.request.get(base + "/api/collections").json()["items"] == []
                page.goto(base + "/#/subjects/3301")
                expect(
                    page.get_by_role("button", name="搜索片源", exact=True)
                ).to_be_disabled()
                expect(page.get_by_label("下载季", exact=True)).to_have_value("")
                page.get_by_label("下载季", exact=True).select_option("1")
                expect(
                    page.get_by_role("button", name="搜索片源", exact=True)
                ).to_be_enabled()
                movie = page.request.post(
                    base + "/api/collections",
                    data={
                        "work_ref": {
                            "provider": "tvdb",
                            "kind": "movie",
                            "source_id": "810002",
                        },
                        "keys": ["movie"],
                    },
                ).json()
                page.goto(base + "/#/collections/" + movie["id"])
                page.get_by_role("button", name="入库预览", exact=True).click()
                expect(
                    page.get_by_text("请在 Plex 中核对匹配结果。", exact=False)
                ).to_be_visible()
                aired = seed_order(
                    app.state.library,
                    {
                        "work_ref": {
                            "provider": "tvdb",
                            "kind": "tv",
                            "source_id": "810001",
                        },
                        "keys": ["S01E03"],
                    },
                )
                page.goto(base + "/#/collections/" + aired["id"])
                page.get_by_role("button", name="集序对照", exact=True).click()
                page.get_by_label("目标集序").select_option("dvd")
                page.get_by_role("button", name="查看差异").click()
                expect(
                    page.get_by_role("row").filter(has_text="S01E03")
                ).to_contain_text("S01E04")
                page.get_by_role("button", name="按新集序选择下载季").click()
                expect(page.get_by_label("下载季", exact=True)).to_have_value("")
                expect(
                    page.get_by_role("button", name="搜索片源", exact=True)
                ).to_be_disabled()
                prefs = page.request.put(
                    base + "/api/settings", data={"default_provider": "tvdb"}
                )
                assert prefs.ok
                page.goto(base + "/#/wall")
                page.reload()
                box = page.get_by_role("searchbox", name="搜索作品")
                box.fill("星轨档案")
                box.press("Enter")
                # 默认数据源改为 TVDB 后，新搜索直接用 TVDB，结果页上可再切换。
                sources = page.get_by_role("group", name="数据来源")
                expect(
                    sources.get_by_role("button", name="TVDB", exact=True)
                ).to_have_attribute("aria-pressed", "true")
                assert not errors
                browser.close()
        finally:
            server.should_exit = True
            t.join(timeout=10)
