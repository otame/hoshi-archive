import base64

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.transfers import season_pack
from backend.transfers.store import db, dumps, load

KEYS = [f"S01E{i:02d}" for i in range(1, 13)]
REF = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
SEASON = {
    "policy": {"season_pack": True},
    "targets": [{"season": 1, "episode": n} for n in range(1, 13)],
}


@pytest.mark.parametrize(
    "whole, single",
    [
        ("名称 S01E01-E12 BDRip", "名称 S01E03 (12 episodes) BDRip"),
        ("名称 第01至12话 BDRip", "名称 第十一集"),
    ],
)
def test_full_range_and_single_episode_are_distinct(whole, single, subtests):
    with subtests.test(title=whole):
        assert season_pack.status(whole, SEASON) == "season"
    with subtests.test(title=single):
        assert season_pack.status(single, SEASON) == "incompatible"


def test_complete_pack_for_another_season_is_rejected_even_with_the_right_count(subtests):
    wrong_season = ("incompatible", "season")
    with subtests.test("大写数字"):
        assert season_pack.title_evidence("アニメ 第弐期 全十二話", SEASON) == wrong_season
    with subtests.test("复合数字"):
        assert season_pack.title_evidence("アニメ 第十二期 全12話", SEASON) == wrong_season
    with subtests.test("英文序数"):
        assert season_pack.title_evidence("Show 2nd Season Complete", SEASON) == wrong_season


def test_dates_and_encoding_details_are_not_episode_evidence():
    title = "Maou 2099 [720] 2026-02-01 10-bit AAC 2.0-5.1"
    assert season_pack.title_evidence(title, SEASON) == ("review", "vague")


@pytest.mark.integration
def test_whole_season_and_verified_cour_are_accepted_from_both_new_entry_points(
    tmp_path,
):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    for route in ("/api/collections", "/api/work-searches"):
        for keys in (["S01E01"], KEYS[:-1], ["S01E12", "S02E01"]):
            assert (
                client.post(
                    route,
                    json={
                        "work_ref": REF,
                        "sources": ["nyaa"],
                        "keys": keys,
                        "policy": {"season_pack": False},
                    },
                ).status_code
                == 422
            )
        assert client.post(
            route, json={"work_ref": REF, "sources": ["nyaa"], "keys": KEYS}
        ).is_success
        # 特别篇互相独立，可以只收其中一集。正片仍要整季。
        assert client.post(
            route, json={"work_ref": REF, "sources": ["nyaa"], "keys": ["S00E02"]}
        ).is_success
        assert client.post(
            route,
            json={
                "work_ref": REF,
                "subject_id": 3303,
                "sources": ["nyaa"],
                "keys": KEYS[:6],
            },
        ).is_success
        assert (
            client.post(
                route,
                json={
                    "work_ref": REF,
                    "subject_id": 3303,
                    "sources": ["nyaa"],
                    "keys": KEYS[1:6],
                },
            ).status_code
            == 422
        )


@pytest.mark.integration
def test_full_season_order_does_not_accept_single_episode_manual_payload(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    c = client.post("/api/collections", json={"work_ref": REF, "keys": KEYS}).json()
    endpoint = "/api/collections/" + c["id"] + "/transfers"
    magnet = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Anime.S01E03.mkv"
    assert (
        client.post(
            endpoint, json={"magnet": magnet, "confirm_season_pack": True}
        ).status_code
        == 422
    )
    # Generic pack name, but the torrent lists a single, explicitly numbered media file.
    raw = b"d4:infod5:filesld6:lengthi123e4:pathl16:Anime S01E03.mkveee4:name4:Pack6:pieces0:ee"
    r = client.post(
        endpoint,
        json={
            "torrent_base64": base64.b64encode(raw).decode(),
            "confirm_season_pack": True,
        },
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "NOT_SEASON_PACK"
    assert client.get(endpoint).json()["items"] == []


@pytest.mark.integration
def test_confirmed_unknown_pack_is_allowed_but_explicit_single_cannot_be_forced(
    tmp_path,
):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    draft = client.post(
        "/api/work-searches", json={"work_ref": REF, "keys": KEYS, "sources": ["nyaa"]}
    ).json()
    sid = draft["id"]
    with db(tmp_path / "demo", "demo") as conn:
        row = conn.execute(
            "SELECT items FROM results WHERE search_id=?", (sid,)
        ).fetchone()
        raw = load(row["items"])
        one, unidentified = raw[0], raw[1]
        one["title"] = "名称 S01E03 [BDRip]"
        unidentified["title"] = "名称 [BDRip 1080p]"
        conn.execute("UPDATE results SET items=? WHERE search_id=?", (dumps(raw), sid))
    listed = client.get("/api/searches/" + sid).json()
    assert all(r["id"] != one["id"] for r in listed["items"])
    assert (
        next(r for r in listed["items"] if r["id"] == unidentified["id"])["pack_status"]
        == "review"
    )

    def submit(hit, **options):
        return client.post(
            "/api/work-searches/" + sid + "/download",
            json={
                "release_id": hit["id"],
                "origin_id": hit["origins"][0]["id"],
                **options,
            },
        )

    assert submit(one, confirm_season_pack=True).status_code == 422
    assert not client.get("/api/collections").json()["items"]
    assert submit(unidentified).status_code == 202
