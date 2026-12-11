import json
from datetime import date
from pathlib import PurePosixPath

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.catalog import archive
from backend.catalog.common import db_at
from backend.catalog.wallpaper import CLASSIC_UNTIL
from backend.directory_probe import ephemeral_mount, probe_directory


def test_login_artwork_comes_from_public_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "local-art-fixture")
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        choices = client.get("/api/auth/wallpapers").json()["items"]
        assert len(choices) >= 2
        assert all(set(option) == {"id", "title", "image"} for option in choices)
        assert all(option["image"].startswith("/art/cover-") for option in choices)
        assert client.get("/api/settings").status_code == 401

        # 登录页海报墙：只用随应用打包的老动画缩略图，每次随机、互不重复。
        wall = client.get("/api/auth/wallpapers").json()["wall"]
        assert 12 <= len(wall) <= 28
        assert len({w["id"] for w in wall}) == len(wall)
        assert all(set(w) == {"id", "title", "image"} for w in wall)
        assert all(w["image"] == f"/art/bangumi/{w['id']}.jpg" for w in wall)
        assert all(
            int(archive.subject(w["id"])["date"][:4]) <= CLASSIC_UNTIL
            for w in wall
        )

    year = date.today().year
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
        assert [
            w["id"] for w in client.get("/api/auth/wallpapers").json()["items"]
        ] == [802001]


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


def test_library_probe_actually_writes_and_cleans_up(tmp_path):
    target = tmp_path / "library"
    assert probe_directory(target, writable=True)["ok"]
    assert target.is_dir() and list(target.iterdir()) == []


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
