"""片库、订阅页和导航角标每隔几秒读一遍所有片单：响应要小，没变的片单不重新解析，
订阅页不必为了它提到的几张片单把整个片库读一遍。"""

import time

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend.app import create_app
from backend.clock import ManualClock
from backend.library import Library

pytestmark = pytest.mark.integration

KEYS = [f"S01E{n:02}" for n in range(1, 7)]


def order(library, source_id="900001", keys=KEYS):
    return seed_order(
        library,
        {"work_ref": {"provider": "tmdb", "kind": "tv", "source_id": source_id}, "keys": keys},
    )["id"]


def get(client, path, **kwargs):
    response = client.get("/api" + path, **kwargs)
    assert response.status_code == 200, response.text
    return response


def filed(client, cid):
    """走完演示下载，让片单带上逐集明细。"""
    hits = client.post(f"/api/collections/{cid}/searches", json={}).json()["items"]
    hit = next(item for item in hits if item["type"] == "bdrip")
    assert client.post(f"/api/collections/{cid}/transfers", json={"release_id": hit["id"]}).is_success
    deadline = time.monotonic() + 30
    while True:
        item = get(client, "/collections/" + cid).json()
        if item["progress"]["published"] == len(item["targets"]):
            return item
        assert time.monotonic() < deadline, (item["progress"], item["failure"])
        time.sleep(0.2)


def test_the_library_list_leaves_per_episode_detail_to_the_detail_page(tmp_path):
    with TestClient(create_app(tmp_path, "demo")) as client:
        cid = order(client.app.state.library)
        detail = filed(client, cid)
        assert len(detail["report"]["rows"]) == len(KEYS)

        listed = get(client, "/collections", headers={"Accept-Encoding": "gzip"})
        # 几百张片单的列表有几 MB，压缩后再发。
        assert listed.headers["content-encoding"] == "gzip"
        (item,) = listed.json()["items"]
        assert not {"rows", "transfers", "extras", "videos"} & item["report"].keys()
        assert item["report"]["complete"] == detail["report"]["complete"]
        assert item["awaiting_preview"] is False
        # 卡片要的状态都还在，和详情页算出来的一样。
        for key in ("progress", "source_tier", "download_progress"):
            assert item[key] == detail[key]
        assert item["readiness"] == detail["readiness"]


def test_awaiting_preview_is_worked_out_before_the_rows_are_dropped(tmp_path):
    from backend import listing

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        col = library.collection(order(library))
        held = {
            **col,
            "policy": {**col["policy"], "preview": True},
            "report": {"rows": [{"key": "S01E01", "status": "ready", "published": False}]},
        }
        placed = {**held, "report": {"rows": [{"key": "S01E01", "status": "ready", "published": True}]}}
        first, second = listing.entries(library, "demo", [held, placed])
        assert (first["awaiting_preview"], second["awaiting_preview"]) == (True, False)
        assert "rows" not in first["report"]
        # 传进来的片单不被改动：它们可能是 listed() 在多次请求之间共用的对象。
        assert held["report"]["rows"] and "awaiting_preview" not in held


def test_unchanged_collections_are_not_parsed_again(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        library = client.app.state.library
        first, second = order(library), order(library, "900022")
        parsed = []
        from_row = Library.from_row
        monkeypatch.setattr(
            Library,
            "from_row",
            staticmethod(lambda row: parsed.append(row["id"]) or from_row(row)),
        )

        once = library.listed()
        assert sorted(parsed) == sorted([first, second])
        again = library.listed()
        assert len(parsed) == 2
        assert again == once
        # 每次给的是新的一层，调用方可以往上加字段，不会带到下一次。
        once[0]["readiness"] = {"done": True}
        assert "readiness" not in library.listed()[0]

        # 三个轮询的接口都走这条路。
        for path in ("/collections", "/tracking/dashboard", "/tracking/badges"):
            get(client, path)
        assert len(parsed) == 2

        # 只要这一行有任何变化（这里的写法并不更新 updated），就重新解析这一张。
        with library.store.tx() as run:
            run("UPDATE collections SET failure='磁盘已满' WHERE id=?", (first,))
        failures = {c["id"]: c["failure"] for c in library.listed()}
        assert failures == {first: "磁盘已满", second: None}
        assert parsed[2:] == [first]

        # 删掉的片单不留在内存里。
        with library.store.tx() as run:
            run("UPDATE collections SET state='deleted' WHERE id=?", (second,))
        assert [c["id"] for c in library.listed()] == [first]
        assert set(library._parsed) == {first}


def test_list_views_only_read_what_they_share(tmp_path):
    with TestClient(create_app(tmp_path, "demo")) as client:
        library = client.app.state.library
        filed(client, order(library))
        order(library, "900022")
        # 后台还在处理这两张片单，所以不和调用前比，而是和同一行现在重新解析出来的比：
        # 记着的结果只要被哪个列表视图改过，就会对不上。后台也可能在读完列表之后
        # 又改了每一行，这时一行都比不上，就再读一遍，直到至少有一行读完后没再变。
        deadline = time.monotonic() + 10
        while True:
            for path in ("/collections", "/tracking/dashboard", "/tracking/badges", "/spotlight"):
                assert client.get("/api" + path).status_code == 200, path
            checked = 0
            for row in library.store.all("SELECT * FROM collections"):
                stamp, parsed = library._parsed[row["id"]]
                if stamp == tuple(row.values()):
                    assert parsed == Library.from_row(row)
                    checked += 1
            if checked:
                break
            assert time.monotonic() < deadline, "后台一直在改片单，没有一行可以比"
            time.sleep(0.2)


def test_the_tracking_page_gets_its_collections_with_the_dashboard(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path, mode="demo", start_worker=False, clock=clock)
    with TestClient(app) as client:
        library = app.state.library
        archived = order(library)
        reply = client.post(
            "/api/subscriptions",
            json={
                "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
                "order": "aired",
                "keys": KEYS,
                "subject_id": "3103",
                "feeds": [
                    {
                        "type": "mikan",
                        "bangumi_id": "9004",
                        "subgroup_id": "382",
                        "subgroup_name": "喵萌奶茶屋",
                        "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
                    }
                ],
            },
        )
        tracked = reply.json()["collection"]["id"]

        dash = get(client, "/tracking/dashboard").json()
        # 只带页面上提到的那一张，不是整个片库；片库里有几张另外给个数。
        assert [c["id"] for c in dash["collections"]] == [tracked]
        assert dash["collections_total"] == 2
        assert archived not in {c["id"] for c in dash["collections"]}

        # 同一张片单在订阅页和片库里的状态一样。
        (mine,) = dash["collections"]
        listed = {c["id"]: c for c in get(client, "/collections").json()["items"]}
        assert mine == listed[tracked]
        assert mine["readiness"]["total"] == len(KEYS)
        assert mine["subscription"]["subgroup"] == "喵萌奶茶屋"
        assert "rows" not in mine["report"]
