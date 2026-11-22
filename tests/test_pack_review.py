import base64
import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import network, pack_sources
from backend.media.subtitles import pool
from backend.media.workflow import _collect_candidates, _select


def client_and_order(folder):
    client = TestClient(create_app(folder, "demo", start_worker=False))
    lib = client.app.state.library
    response = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        },
    )
    response.raise_for_status()
    c = response.json()
    return client, lib, c, "/api/collections/" + c["id"] + "/subtitle-packs"


def pack(files):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        for i, name in enumerate(files):
            archive.writestr(
                name, f"1\n00:00:00,100 --> 00:00:02,000\n这是第{i}份字幕。\n"
            )
    return {
        "source": "upload",
        "filename": "整季.chs.zip",
        "content_base64": base64.b64encode(result.getvalue()).decode(),
    }


def test_draft_not_visible_to_worker_and_atomic_confirm(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    upload = pack([f"{i:02d}.chs.srt" for i in range(1, 13)])
    draft = client.post(base + "/preview", json=upload).json()
    choices = {r["key"]: r["selected"] for r in draft["rows"]}
    assert len(choices) == 12 and all(choices.values())
    assert not pool(lib.folder, c)
    assert not lib.collection(c["id"])["decisions"].get("subtitles")
    assert client.get(base + "/preview").json()["draft"]["id"] == draft["id"]
    assert all("path" not in item for item in draft["items"])
    wrong = dict(choices, S01E01=choices["S01E02"])
    assert (
        client.post(
            base + "/confirm", json={"id": draft["id"], "choices": wrong}
        ).status_code
        == 422
    )
    assert not pool(lib.folder, c)
    wrong["S01E02"] = choices["S01E01"]
    body = {"id": draft["id"], "choices": wrong, "overrides": ["S01E01", "S01E02"]}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 12}
    assert client.post(base + "/confirm", json=body).json() == {"confirmed": 12}
    c = lib.collection(c["id"])
    active = pool(lib.folder, c)
    assert len(active) == 12
    for key in choices:
        video = Path(tmp_path) / (key + ".mkv")
        options = _collect_candidates(
            key,
            video,
            {},
            {"streams": [], "format": {}},
            active,
            [tmp_path],
            c["decisions"],
            c,
        )
        chosen = _select(options, key, c["decisions"], {})
        assert chosen and chosen["id"] == c["decisions"]["subtitles"][key]
        if key == "S01E01":
            assert chosen["label"] == "02.chs.srt"
    assert client.get(base + "/preview").json()["draft"]["confirmed"]
    assert client.post(base + "/preview", json=upload).json()["rows"][0]["keep"]


def test_selections_scope_ambiguity_and_stale_drafts(tmp_path):
    client, lib, c, base = client_and_order(tmp_path)
    first = client.post(
        base + "/preview",
        json=pack(["S01E01.chs.srt", "S01E01.v2.chs.srt", "S01E02.cht.srt"]),
    ).json()
    assert not first["rows"][0]["selected"] and first["rows"][1]["selected"]
    second = client.post(base + "/preview", json=pack(["S01E03.chs.srt"])).json()
    assert (
        client.post(
            base + "/confirm",
            json={
                "id": first["id"],
                "choices": {"S01E02": first["rows"][1]["selected"]},
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            base + "/confirm",
            json={"id": second["id"], "choices": {"S01E99": second["items"][0]["id"]}},
        ).status_code
        == 422
    )
    assert not pool(lib.folder, c)
    old = client.post(
        base.replace("subtitle-packs", "subtitle-inputs"), json=pack(["S01E01.chs.srt"])
    )
    assert old.status_code == 409 and not pool(lib.folder, c)


@pytest.mark.parametrize(
    "name,prefix",
    [
        ("第二季.chs.zip", ""),
        ("Show S02 BD SC.zip", ""),
        ("show.zip", "第二季/"),
        ("show.zip", "Season 02/"),
        ("show.zip", "OP/"),
        ("show.zip", "Extras/ED/"),
        ("Show OP.chs.zip", ""),
        ("Show S01-S02.zip", ""),
        ("Show S02.zip", "Season 01/"),
    ],
)
def test_cross_season_and_bonus_subtitles_require_manual_review(tmp_path, name, prefix):
    client, _, _, base = client_and_order(tmp_path)
    payload = {
        **pack([f"{prefix}{i:02d}.chs.srt" for i in range(1, 13)]),
        "filename": name,
    }
    draft = client.post(base + "/preview", json=payload).json()
    assert len(draft["rows"]) == 12 and not any(r["selected"] for r in draft["rows"])
    item = draft["items"][0]
    assert item["review_reason"] and not item["unavailable"]
    decision = {"id": draft["id"], "choices": {"S01E01": item["id"]}}
    assert client.post(base + "/confirm", json=decision).status_code == 422
    assert (
        client.post(
            base + "/confirm", json={**decision, "overrides": ["S01E01"]}
        ).status_code
        == 200
    )


def test_multi_season_archive_selects_only_labels_with_proven_membership(tmp_path):
    client, _, _, base = client_and_order(tmp_path)
    names = [
        f"{folder}/{i:02d}.chs.srt"
        for folder in ("第一季", "Season 02", "OP", "Extras")
        for i in range(1, 13)
    ]
    draft = client.post(
        base + "/preview", json={**pack(names), "filename": "Show S01-S02 + Extras.zip"}
    ).json()
    assigned = {r["selected"] for r in draft["rows"]}
    assert len(assigned) == 12 and "" not in assigned
    assert all(
        i["label"].startswith("第一季/") for i in draft["items"] if i["id"] in assigned
    )


def test_searches_whole_forum_when_latest_index_unreachable(tmp_path, monkeypatch):
    def read(url, *_):
        if "forum-37-" in url:
            raise network.MediaError("SUBTITLE_TIMEOUT", "字幕站点响应超时")
        if "search.php" in url:
            return b"<h3 class='xs3'><a href='thread-123-1-1.html'>Shana BD</a></h3>"
        return (
            '<title>Shana</title><a href="attachment.php?id=1">全集SC.zip</a>'.encode()
        )

    monkeypatch.setattr(network, "_read", read)
    result = pack_sources.forum_packages(tmp_path, {"work": {"title": "Shana"}})
    assert result["items"][0]["label"] == "全集SC.zip" and not result["issues"]


def test_failures_distinguished_from_no_hits(tmp_path, monkeypatch):
    def offline(*_):
        raise network.MediaError("SUBTITLE_CONNECTION", "无法连接字幕站点")

    monkeypatch.setattr(network, "_read", offline)
    work = {"work": {"title": "Shana"}}
    issues = pack_sources.forum_packages(tmp_path, work)["issues"]
    assert issues and all(i["code"] == "SUBTITLE_CONNECTION" for i in issues)
    monkeypatch.setattr(network, "_read", lambda *_: b"<div>zero titles</div>")
    clean = pack_sources.forum_packages(tmp_path / "empty", work)
    assert clean == {"items": [], "issues": []}
