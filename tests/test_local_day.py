"""「今天」只有一个口径：宿主机（容器里是 TZ）的本地时区。

海报墙「当季在播」、追番仪表盘和 RSS 轮询各自判断今天是星期几。下面固定在 UTC 日期与
本地日期不同的时刻，断言三处说的是同一天，而且就是本地那一天。时区用 POSIX 写法（如
``CST-8``），不依赖系统的 zoneinfo 数据库。
"""

import time
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import discovery
from backend.clock import AdjustableClock, ManualClock, local_time, local_today
from backend.tracking import poller
from backend.tracking import service as tracking_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not hasattr(time, "tzset"), reason="需要 time.tzset 切换进程时区"),
]

# (TZ, 与 UTC 的时差（小时）, 当地时刻)。三个时刻的当地日期都和 UTC 日期不同。
SCENES = [
    # 东八区早上 7:30：UTC 还是前一天 23:30，正是原来海报墙会差一天的时段。
    pytest.param("CST-8", 8, datetime(2026, 12, 11, 7, 30), id="utc+8-early-morning"),
    # 东十四区凌晨 1 点：UTC 前一天 11 点。差得够远，轮询的 ±12 小时窗口也会分出对错。
    pytest.param("LINT-14", 14, datetime(2026, 12, 11, 1, 0), id="utc+14-past-midnight"),
    # 西八区晚上 8 点：UTC 已经是第二天，方向反过来。
    pytest.param("PST+8", -8, datetime(2026, 12, 10, 20, 0), id="utc-8-evening"),
]


@pytest.fixture
def host_tz(monkeypatch):
    def use(tz):
        monkeypatch.setenv("TZ", tz)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


def _epoch(local: datetime, offset_hours: int) -> float:
    return local.replace(tzinfo=timezone(timedelta(hours=offset_hours))).timestamp()


@pytest.mark.parametrize("tz, offset, local", SCENES)
def test_wall_tracking_and_poller_agree_on_the_local_day(host_tz, tmp_path, tz, offset, local):
    host_tz(tz)
    now = _epoch(local, offset)
    today = local.date()
    assert datetime.fromtimestamp(now, UTC).date() != today  # 这个时刻 UTC 与本地确实不是同一天
    clock = ManualClock(now)
    assert local_today(clock) == today
    assert local_time(now).weekday() == today.weekday()

    discovery._airing_cache.clear()
    client = TestClient(create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock))

    # 海报墙「当季在播」：高亮的今天、放送窗口都按本地日期。
    airing = client.get("/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100")
    assert airing.status_code == 200, airing.text
    assert airing.json()["today_weekday"] == today.isoweekday()
    oldest = (today - timedelta(days=discovery._AIRING_WINDOW_DAYS)).isoformat()
    newest = (today + timedelta(days=14)).isoformat()
    assert all(oldest <= card["date"] <= newest for card in airing.json()["items"])

    # 追番仪表盘：星期从周一 0 数起，和海报墙的 1 至 7 差一。
    board = client.get("/api/tracking/dashboard")
    assert board.status_code == 200, board.text
    assert board.json()["today_weekday"] == today.weekday()
    assert [d["weekday"] for d in board.json()["schedule"] if d["is_today"]] == [today.weekday()]
    assert board.json()["today_weekday"] == airing.json()["today_weekday"] - 1

    # 停订前的「还有没播的集」判断：截止日是本地日期往前 7 天。
    cutoff = today - timedelta(seconds=tracking_service.GRACE_PERIOD_SECONDS)
    assert tracking_service._has_upcoming_air_date([{"key": "E1", "date": cutoff.isoformat()}], set(), now)
    day_before = (cutoff - timedelta(days=1)).isoformat()
    assert not tracking_service._has_upcoming_air_date([{"key": "E1", "date": day_before}], set(), now)

    # RSS 轮询：今天（本地）是放送日就 15 分钟一轮，隔三天的放送日按 2 小时。
    assert poller.next_poll_interval(today.weekday(), now) == poller.AIR_DAY_INTERVAL
    assert poller.next_poll_interval((today.weekday() + 3) % 7, now) == poller.OFF_DAY_INTERVAL
    discovery._airing_cache.clear()


def test_utc_plus_14_poller_window_follows_the_local_air_day(host_tz):
    # 本地周五凌晨 1 点 = UTC 周四 11 点。按 UTC 算，离周五开播还有 13 小时，会落在窗口外。
    host_tz("LINT-14")
    now = _epoch(datetime(2026, 12, 11, 1, 0), 14)
    friday = 4
    assert poller.next_poll_interval(friday, now) == poller.AIR_DAY_INTERVAL


def test_demo_clock_moves_today_for_wall_and_tracking_together(host_tz, tmp_path):
    host_tz("CST-8")
    start = _epoch(datetime(2026, 12, 11, 7, 30), 8)
    # 对齐到固定时刻；之后只会走过测试本身花掉的几秒，离午夜还远。
    clock = AdjustableClock(offset=start - time.time())
    discovery._airing_cache.clear()
    client = TestClient(create_app(data_dir=tmp_path / "state", mode="demo", start_worker=False, clock=clock))

    def days():
        wall = client.get("/api/discovery/airing?types=TV,WEB,MOVIE,OVA&region=ALL&limit=100").json()
        board = client.get("/api/tracking/dashboard").json()
        return wall["today_weekday"], board["today_weekday"]

    friday = date(2026, 12, 11)
    assert days() == (friday.isoweekday(), friday.weekday())
    moved = client.post("/api/demo/tracking/advance", json={"action": "advance_clock", "days": 2})
    assert moved.status_code == 200, moved.text
    sunday = friday + timedelta(days=2)
    assert local_today(clock) == sunday
    assert days() == (sunday.isoweekday(), sunday.weekday())
    discovery._airing_cache.clear()
