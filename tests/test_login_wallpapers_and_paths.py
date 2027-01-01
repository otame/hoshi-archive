import json
from datetime import date
from pathlib import PurePosixPath

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import wallpaper
from backend.catalog.common import db_at
from backend.directory_probe import ephemeral_mount, probe_directory


@pytest.mark.integration
def test_login_artwork_comes_from_public_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "local-art-fixture")
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        choices = client.get("/api/auth/wallpapers").json()["items"]
        assert len(choices) >= 2
        assert all(set(option) == {"id", "title", "image"} for option in choices)
        assert all(option["image"].startswith("/art/cover-") for option in choices)
        assert client.get("/api/settings").status_code == 401

    year = 2027
    monkeypatch.setattr(wallpaper, "local_today", lambda: date(year, 1, 2))
    monkeypatch.setattr(wallpaper.archive, "year", lambda year: None)
    cards = [
        {
            "subject_id": 802001 + i,
            "title": "Sample",
            "poster": url,
            "date": f"{year}-01-01",
            "type": "TV",
            "regions": ["JP"],
        }
        for i, url in enumerate(
            [
                "https://lain.bgm.tv/pic/cover/test.jpg",
                "http://127.0.0.1/private",
                "https://unrelated.invalid/cover",
            ]
        )
    ]
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        with db_at(tmp_path / "live") as db:
            db.execute(
                "INSERT INTO years VALUES(?,?,?,?,?)",
                ("live", year, "regions1-example", 0, json.dumps(cards)),
            )
        # 无内置索引时只剩一张合规封面，原样给出地址，不换成本地图片。
        reply = client.get("/api/auth/wallpapers").json()
        assert reply == {
            "items": [
                {
                    "id": 802001,
                    "title": "Sample",
                    "image": "https://lain.bgm.tv/pic/cover/test.jpg",
                }
            ]
        }


@pytest.mark.integration
def test_login_artwork_fills_sparse_new_year_from_public_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(wallpaper, "local_today", lambda: date(2027, 1, 2))

    def card(sid, day="2027-01-01", image=None):
        return {
            "subject_id": sid,
            "title": f"Sample {sid}",
            "poster": f"https://lain.bgm.tv/pic/cover/{image or sid}.jpg",
            "date": day,
            "type": "TV",
            "regions": ["JP"],
        }

    with db_at(tmp_path) as db:
        db.executemany(
            "INSERT INTO years VALUES('live', ?, 'regions1-example', 0, ?)",
            [
                (2027, json.dumps([card(1), card(2, "2027-01-03")])),
                (2026, json.dumps([card(5, "2026-12-01")])),
            ],
        )
    # 同一条目换过封面，另一条目共用封面，均不能重复上墙。
    bundled = {
        2027: {"rows": [card(1, image="old"), card(3, image=1), card(4)]},
        2026: {"rows": [card(i, "2026-10-01") for i in range(6, 16)]},
    }
    monkeypatch.setattr(wallpaper.archive, "year", bundled.get)

    choices = wallpaper.wallpaper_choices(tmp_path, "live")
    ids = {item["id"] for item in choices}
    images = {item["image"] for item in choices}
    assert len(choices) == len(ids) == len(images) == 8
    assert {1, 4, 5} <= ids
    assert ids.isdisjoint({2, 3})
    assert card(1)["poster"] in images


@pytest.mark.integration
def test_directory_probe_distinguishes_missing_path_from_file(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:

        def probe(path):
            return client.post(
                "/api/settings/test",
                json={
                    "service": "download_root",
                    "draft": {"download_root": str(path)},
                },
            ).json()

        target = tmp_path / "shared-folder"
        missing = probe(target)
        assert missing["ok"] is False and "挂载" in missing["message"]
        assert not target.exists()
        target.write_text("sample")
        assert "不是有效的目录" in probe(target)["message"]
        target.unlink()
        target.mkdir()
        assert probe(target)["ok"] is True


def test_ephemeral_mount_checks_directory_boundaries():
    mounts = (
        "1 0 0:1 / / rw - overlay overlay rw\n"
        "2 1 0:2 / /volume9/demo/catalog rw - btrfs disk rw\n"
        r"3 1 0:3 / /volume9/demo/Test\040Library rw - btrfs disk rw"
        "\n4 1 0:4 / /dev/shm rw - tmpfs shm rw"
        "\n5 1 0:5 / /data rw,relatime shared:1 - ext4 /dev/sda1 rw"
    )
    for inside in (
        "/volume9/demo/catalog-backup",
        "/media/TV Shows",
        "/dev/shm/TV",
        "/database",
    ):
        assert ephemeral_mount(PurePosixPath(inside), mounts), inside
    for mounted in (
        "/volume9/demo/catalog/Season 01",
        "/volume9/demo/Test Library",
        "/data/TV Shows",
    ):
        assert not ephemeral_mount(PurePosixPath(mounted), mounts), mounted


@pytest.mark.integration
def test_library_probe_only_creates_missing_directories_when_requested(tmp_path):
    target = tmp_path / "unsaved" / "nested"
    assert probe_directory(target, writable=True, create=False)["ok"] is True
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []

    assert probe_directory(target, writable=True)["ok"] is True
    assert target.is_dir() and list(target.iterdir()) == []


@pytest.mark.integration
def test_media_library_defaults_only_apply_to_new_orders(tmp_path):
    choices = [
        ("tv", "900001", [f"S01E{i:02}" for i in range(1, 13)]),
        ("movie", "900002", ["movie"]),
    ]
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:

        def order(kind, source_id, keys):
            response = client.post(
                "/api/collections",
                json={
                    "work_ref": {
                        "provider": "tmdb",
                        "kind": kind,
                        "source_id": source_id,
                    },
                    "keys": keys,
                },
            )
            response.raise_for_status()
            return response.json()

        historic = [order(*selection) for selection in choices]
        defaults = {
            "tv_root": str(tmp_path / "Anime"),
            "movie_root": str(tmp_path / "AnimeMovie"),
        }
        client.put("/api/settings", json=defaults).raise_for_status()
        for (kind, source_id, keys), old in zip(choices, historic):
            new = order(kind, source_id, keys)
            assert (
                new["id"] != old["id"]
                and new["library_root"] == defaults[kind + "_root"]
            )
            retained = client.get("/api/collections/" + old["id"]).json()
            assert retained["library_root"] == old["library_root"]
