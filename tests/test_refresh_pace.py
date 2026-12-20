"""片单没有变化时，后台处理一次比一次隔得久（最长半小时），也不再把报告整份重写一遍。

下载都完成了、却还缺集的收藏片单（整季包只下了后半季），以前每 5 秒处理一遍：问下载器、
看一遍所有文件、把整份报告写回数据库，什么都不会变，却一直不停。
"""

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.clock import ManualClock
from backend.library import QUIET_DOWNLOAD, QUIET_REFRESH, SETTLED_REFRESH

pytestmark = pytest.mark.integration

KEYS = [f"S01E{n:02d}" for n in range(1, 13)]
WORK = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}


def _row(library, cid):
    return library.store.one("SELECT next_run, updated, report FROM collections WHERE id=?", (cid,))


def test_quiet_passes_wait_longer_each_time_up_to_half_an_hour(tmp_path):
    clock = ManualClock(1_791_000_000.0)
    app = create_app(data_dir=tmp_path, mode="demo", start_worker=False, clock=clock)
    library = app.state.library
    # 5 秒一轮的片单：没有变化就翻倍，到半小时为止。
    waits = [library._pace("a", 5, True, False) for _ in range(11)]
    assert waits == [5, 10, 20, 40, 80, 160, 320, 640, 1280, 1800, 1800]
    assert QUIET_REFRESH == 1800
    # 有了变化就回到原来的间隔，之后重新翻倍。
    assert library._pace("a", 5, False, False) == 5
    assert library._pace("a", 5, True, False) == 5
    assert library._pace("a", 5, True, False) == 10
    # 正在下载的，进度靠这几轮带回来：最多隔一分钟。
    waits = [library._pace("b", 5, True, True) for _ in range(6)]
    assert waits == [5, 10, 20, 40, QUIET_DOWNLOAD, QUIET_DOWNLOAD]
    # 本来就隔得更久的（已完成、没有下载的片单）不会被缩短。
    assert library._pace("c", SETTLED_REFRESH, True, False) == SETTLED_REFRESH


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

    # 用户一动（这里是暂停再继续），下一次马上处理，间隔也从头算起。
    assert client.post(f"/api/collections/{cid}/pause").status_code == 200
    while library._work_once():
        pass
    assert client.post(f"/api/collections/{cid}/resume").status_code == 200
    assert _row(library, cid)["next_run"] == 0
    assert library._work_once()
    assert _row(library, cid)["next_run"] - clock.now() == 300
    assert [next_pass() for _ in range(3)] == [600, 1200, 1800]
    assert not library._work_once()  # 还没到时间。
