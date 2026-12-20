"""元数据站把几年的续作并成一季时，收完已出的几段就算完成，不等后面那段。"""

from datetime import date, timedelta

import pytest
from media_fixtures import WORK, _file, media_library  # noqa: F401

from backend.media import workflow
from backend.readiness import describe
from backend.release_seasons import uncollected

# 乱马½：TMDB 第 1 季 36 集，实际是 2024、2025、2026 年秋各 12 集。
STARTS = (date(2024, 10, 6), date(2025, 10, 5), date(2026, 10, 4))
TARGETS = [
    {
        "key": f"S01E{n:02d}", "season": 1, "episode": n, "title": f"第{n}话",
        "date": (STARTS[(n - 1) // 12] + timedelta(weeks=(n - 1) % 12)).isoformat(),
    }
    for n in range(1, 37)
]


def test_only_whole_parts_after_the_last_collected_one_are_set_aside():
    c = {"work": WORK, "targets": TARGETS}
    assert uncollected(c, set(range(1, 25))) == set(range(25, 37))
    # 第三段已经开始收，或者缺的在前面、中间：照样算缺。
    assert uncollected(c, {*range(1, 25), 25}) == set()
    assert uncollected(c, set(range(25, 37))) == set()
    assert uncollected(c, set(range(1, 13))) == set(range(13, 37))
    assert uncollected(c, set()) == set()
    # 连着播的一季不分段；特别篇不影响分段。
    weekly = [{**t, "date": (STARTS[0] + timedelta(weeks=t["episode"])).isoformat()} for t in TARGETS]
    assert uncollected({**c, "targets": weekly}, set(range(1, 25))) == set()
    special = {"key": "S00E01", "season": 0, "episode": 1, "date": "2025-01-01"}
    assert uncollected({**c, "targets": [special, *TARGETS]}, set(range(1, 25))) == set(range(25, 37))


def cycle(lib, c, assets, status="ready"):
    c = lib.collection(c["id"])
    batch = {"assets": assets, "transfers": [{"id": "tr", "status": status}]}
    config = lib._config_for(c)
    plan = workflow.build_plan(lib.folder, config, c, assets, c["decisions"])
    report, done = lib._publish_ready(c, config, batch, plan, [])
    state = describe({**c, "report": report, "lifecycle": "collecting"}, by_id=None)
    return report, done, state


@pytest.mark.integration
@pytest.mark.slow
def test_a_collection_is_done_without_the_part_that_is_still_airing(lib):
    c = lib.create(WORK, "aired", TARGETS, {"preview": False})
    release = "[7ACG] Hoshi Archive S01 | 13-24 [BDRip 1080p]"

    def episodes(numbers):
        found = []
        for n in numbers:
            name = f"Hoshi Archive S01E{n:02d} [1080p][BDRip]"
            found.append(_file(lib, name + ".mkv", str(n).encode(), "tr", "bdrip", release))
            found.append(_file(lib, name + ".chs.ass", ASS, "tr", "bdrip", release))
        return found

    # 还有下载在路上时先不下结论：也许下的正是后面那段。
    report, done, _ = cycle(lib, c, episodes(range(1, 25)), status="downloading")
    assert "later" not in report and not done
    report, done, state = cycle(lib, c, episodes(range(1, 25)))
    assert done and report["later"] == [f"S01E{n:02d}" for n in range(25, 37)]
    assert report["progress"]["total"] == 36
    assert (state["total"], state["settled"], state["done"]) == (24, 24, True)
    # 后面那段开始收了：又回到等它收齐。
    report, done, state = cycle(lib, c, episodes(range(1, 27)))
    assert not done and "later" not in report
    assert (state["total"], state["settled"], state["done"]) == (36, 26, False)


@pytest.mark.integration
def test_the_middle_part_alone_still_misses_the_first(lib):
    c = lib.create(WORK, "aired", TARGETS, {"preview": False})
    assets = [
        _file(lib, f"Hoshi Archive S01E{n:02d} [BDRip].mkv", b"x", "tr", "bdrip", "Hoshi Archive S01")
        for n in range(13, 25)
    ]
    report, done, state = cycle(lib, c, assets)
    assert not done and len(report["later"]) == 12 and state["stages"]["waiting"] == 12


ASS = (
    "[Script Info]\nScriptType: v4.00+\n[Events]\n"
    "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好\n"
)
