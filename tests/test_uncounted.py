"""元数据站在季终后面多列的占位集：自动或手动移出目标集，真的播了再加回来。"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from test_manifest_coverage import KEYS as FULL
from test_manifest_coverage import REF, torrent
from tracking_fixtures import (
    FEED,
    KEYS,
    SEASON,
    _ensure_probe_when_ffprobe_missing,  # noqa: F401
    _make_demo_app,
)

from backend import catalog, listing, uncounted
from backend.catalog import metadata
from backend.clock import ManualClock
from backend.storage import compute_collection_identity
from backend.tracking import season_end, service
from backend.transfers import service as transfers

NOVEMBER = 1_794_000_000.0  # 2026-11-06


def _listed(finale=5, **dates):
    """潮汐电台的集表：到 ``finale`` 播完，后面的集没有日期。"""
    return [
        {
            "key": key, "season": 1, "episode": n, "title": f"第 {n} 集",
            "date": dates.get(key, f"2026-10-{n:02d}" if n <= finale else ""),
            **({"finale": True} if n == finale else {}),
        }
        for n, key in enumerate(KEYS, 1)
    ]


def _keys(library, cid):
    return [t["key"] for t in library.collection(cid)["targets"]]


def test_only_undated_episodes_after_an_aired_finale_are_placeholders(monkeypatch):
    def season(*rows):
        episodes = [
            {"id": n, "episode_number": n, "name": "", "air_date": day, "episode_type": kind}
            for n, (day, kind) in enumerate(rows, 1)
        ]
        monkeypatch.setattr(metadata, "tmdb", lambda *a, **k: {"season/1": {"episodes": episodes}})
        return uncounted.placeholders(metadata._tmdb_season_rows({}, 1, [1]), date(2026, 12, 24))

    aired, finale = ("2026-12-15", "standard"), ("2026-12-22", "finale")
    assert season(aired, finale, (None, "standard")) == {"S01E03"}
    # 季终当天还没播完；分割放送的前半不是季终；没标季终的不猜；后面有一集定了日期就还没完。
    assert season(aired, ("2026-12-24", "finale"), (None, "standard")) == set()
    assert season(aired, ("2026-12-22", "mid_season"), (None, "standard")) == set()
    assert season(aired, (None, "standard")) == set()
    assert season(aired, finale, (None, "standard"), ("2027-01-12", "standard")) == set()


@pytest.mark.integration
@pytest.mark.slow
def test_a_tracked_show_finishes_without_the_placeholder_until_it_airs(tmp_path, monkeypatch):
    clock = ManualClock(1_791_000_000.0)
    app, _ = _make_demo_app(tmp_path, clock=clock)
    client, library = TestClient(app), app.state.library
    created = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]}).json()["collection"]
    cid = created["id"]
    assert client.post("/api/demo/tracking/advance", json={
        "collection_id": cid, "action": "fin", "episode": 5, "poll": True, "run_worker": True,
    }).is_success
    while library._work_once():
        pass
    url = f"/api/collections/{cid}"
    assert client.get(url).json()["readiness"]["done"] is False
    clock.set(NOVEMBER)

    def adopt(listed):
        return service.adopt_appended_targets(library, library.collection(cid), available=listed)

    # 季终后面的集已经有文件：季终标错了，后面的一集都不动。
    adopt(_listed(finale=4))
    assert _keys(library, cid) == KEYS
    # 移出占位集：片单、订阅总集数和季度完结处理都按 5 集算，也不会被当成新集收回来。
    for _ in range(2):
        assert adopt(_listed()) == []
    detail = client.get(url).json()
    assert [t["key"] for t in detail["targets"]] == KEYS[:5]
    assert detail["decisions"]["uncounted"]["S01E06"]["by"] == "auto"
    assert detail["subscription"]["expected_total"] == 5
    assert not detail["readiness"]["stages"].get("waiting")
    assert season_end.overview(library)["items"][0]["missing"] == 0
    # 再选整季时还是这一张片单。
    assert client.post("/api/subscriptions", json=SEASON).json()["collection"]["id"] == cid
    # 补上播出日期后加回来，用新的日期。
    assert adopt(_listed(S01E06="2026-11-20")) == ["S01E06"]
    back = library.collection(cid)
    assert back["targets"][-1]["date"] == "2026-11-20" and "uncounted" not in back["decisions"]
    assert back["owner_key"] == created["owner_key"]
    assert service.get_subscription(library, cid)["expected_total"] == 6

    # 又成了占位集，但订阅源里有了发布：先加回来再下载，之后不再自动移出。
    adopt(_listed())
    assert _keys(library, cid) == KEYS[:5]
    monkeypatch.setattr(catalog, "get_episodes", lambda *a, **k: _listed())
    assert client.post("/api/demo/tracking/advance", json={
        "collection_id": cid, "action": "fin", "episode": 6, "poll": True,
    }).json()["poll"]["submitted"] == 1
    adopt(_listed())
    assert _keys(library, cid) == KEYS


@pytest.mark.integration
def test_a_choice_made_by_hand_outranks_the_catalogue(tmp_path, monkeypatch):
    app, _ = _make_demo_app(tmp_path, clock=ManualClock(NOVEMBER))
    client, library = TestClient(app), app.state.library
    cid = client.post("/api/collections", json=SEASON).json()["id"]

    def decide(action, key):
        return client.post(f"/api/issues/{cid}.manual/resolve", json={"action": action, "key": key})

    def sweep(listed):
        monkeypatch.setattr(catalog, "get_episodes", lambda *a, **k: listed)
        uncounted.sweep(library, library.stopped)

    with library.store.tx() as run:
        run("UPDATE collections SET targets=? WHERE id=?", (uncounted.dump(_listed()), cid))
    # 没有订阅的片单由后台核对。用户加回来以后，不再自动移出。
    sweep(_listed())
    assert _keys(library, cid) == KEYS[:5]
    assert decide("restore", "S01E06").is_success
    sweep(_listed())
    assert _keys(library, cid) == KEYS
    # 用户标的不随集表变，追更也不再下这一集。
    assert decide("leave_out", "S01E06").is_success
    sweep(_listed(S01E06="2026-11-20"))
    assert _keys(library, cid) == KEYS[:5]
    assert client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]}).is_success
    client.post("/api/demo/tracking/advance", json={
        "collection_id": cid, "action": "fin", "episode": 6, "poll": True, "run_worker": True,
    })
    assert _keys(library, cid) == KEYS[:5]
    assert library.collection(cid)["progress"]["published"] == 5
    # 追更片单有 6 集、收藏片单不计入第 6 集时，仍合成一页。
    c = library.collection(cid)
    followed = {**c, "id": "web", "kind": "tracking", "targets": _listed(), "decisions": {}}
    assert listing.merged_into([{**c, "kind": "archive"}, followed], set()) == {"web": cid}
    # 换目录以后，再选整季（6 集）仍认得出是这张片单。
    library._repoint(cid, tmp_path / "moved")
    row = library.store.one("SELECT * FROM collections WHERE id=?", (cid,))
    assert row["identity"] == compute_collection_identity(
        row["library_root"], c["work"], c["order"], _listed(), c["policy"]
    )
    # 有文件的集、片单外的集和没移出的集都不接受。
    assert [decide(*args).status_code for args in (
        ("leave_out", "S01E01"), ("leave_out", "S01E06"), ("restore", "S01E01"),
    )] == [409, 422, 409]


@pytest.mark.integration
def test_a_season_pack_is_accepted_without_the_left_out_episode(tmp_path):
    app, _ = _make_demo_app(tmp_path)
    client, library = TestClient(app), app.state.library
    cid = client.post("/api/collections", json={"work_ref": REF, "keys": FULL}).json()["id"]
    url = f"/api/collections/{cid}"

    def submit(name, keys):
        return client.post(url + "/transfers", json={
            "torrent_base64": torrent(name, [k + ".mkv" for k in keys], False),
        })

    assert submit("Show S01", FULL[:11]).status_code == 422
    # 还没有文件清单的磁力先按 12 集提交，核对范围要跟着变。
    assert client.post(url + "/transfers", json={
        "magnet": "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=Show+S01+[01-12]",
    }).is_success
    magnet, = transfers.list_transfers(library.folder, library.config(), cid)
    assert client.post(f"/api/issues/{cid}.manual/resolve", json={
        "action": "leave_out", "key": FULL[11],
    }).is_success
    scope = transfers._pack_scope(magnet, library.collection(cid))
    assert [t["key"] for t in scope["targets"]] == FULL[:11]
    assert submit("Show S01", FULL[:11]).is_success
    # 另一个包里真有这一集：照常问要不要收，收下以后重新计入。
    assert submit("Show S01 v2", FULL).is_success
    assert library._work_once()
    preview = client.get(url + "/archive-scope").json()
    extra, = (f for group in preview["items"] for f in group["files"])
    assert extra["keys"] == [FULL[11]]
    assert client.post(url + "/archive-scope", json={
        "token": preview["token"], "review": {extra["asset_id"]: FULL[11]},
    }).is_success
    c = library.collection(cid)
    assert [t["key"] for t in c["targets"]] == FULL
    assert "uncounted" not in c["decisions"] and c["decisions"]["counted"] == [FULL[11]]
