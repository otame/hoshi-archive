"""Exercise existing library layouts through the public preview and worker paths."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from legacy_orders import seed_order

from backend.app import create_app
from backend.media.core import plex_path, stamp
from backend.media.publish import _write
from backend.media.subtitles import database
from backend.storage import dump

pytestmark = pytest.mark.integration


def old_episode(library, preview):
    order = seed_order(
        library,
        {
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": ["S01E01"],
            "policy": {"preview": preview},
        },
    )
    config = library.config()
    source = Path(config["download_root"]) / "original.mkv"
    sample = Path(__file__).parents[1] / "backend/media/fixtures/sample.mkv"
    source.write_bytes(sample.read_bytes())
    root = Path(order["library_root"])
    work = order["work"]
    title = f"{work['title']} ({work['year']})"
    series = root / (title + " {tmdb-900001}")
    old = series / "Season 01" / (title + " - S01E01.mkv")
    new = series / "S01" / ("S01E01 - " + title + ".mkv")
    _write(library.folder, config, root, source, old, stamp(source), "hardlink")
    with database(library.folder) as db:
        db.execute(
            "INSERT INTO published VALUES(?,?,?,?)",
            (order["id"], "S01E01", str(source), str(old)),
        )
    return order["id"], old, new, source


def refresh(library, cid):
    library.wake(cid)
    assert library._work_once()
    return library.collection(cid)["report"]


@pytest.mark.parametrize("preview", [False, True])
def test_existing_order_uses_updated_layout(tmp_path, preview):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        lib = api.app.state.library
        cid, old, new, source = old_episode(lib, preview)
        report = refresh(lib, cid)
        if preview:
            assert old.is_file() and not new.exists()
            assert "LAYOUT_PREVIEW" in {i["code"] for i in report["issues"]}
            plan = api.post(f"/api/collections/{cid}/plans").json()
            assert [{"old": str(old), "new": str(new)}] == [
                {k: f[k] for k in ("old", "new")} for f in plan["layout_changes"]
            ]
            url = f"/api/plans/{plan['id']}/apply"
            assert api.post(url, json={"plan_version": "stale"}).status_code == 409
            assert old.is_file() and not new.exists()
            assert (
                api.post(url, json={"plan_version": plan["plan_version"]}).json()[
                    "renamed"
                ]
                == 1
            )
            report = refresh(lib, cid)
        assert new.samefile(source) and not old.exists()
        assert report["rows"][0]["destination"] == str(new)
        assert report["progress"]["published"] == 1
        assert refresh(lib, cid)["rows"][0]["destination"] == str(new)


def test_existing_user_file_blocks_migration_and_normal_publication(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        lib = api.app.state.library
        cid, old, new, source = old_episode(lib, False)
        new.parent.mkdir(parents=True)
        new.write_bytes(b"user content")
        report = refresh(lib, cid)
        assert "LAYOUT_CONFLICT" in {i["code"] for i in report["issues"]}
        refresh(lib, cid)
        [entry] = lib.store.all("SELECT detail FROM audit WHERE action='issue'")
        assert entry["detail"] == "媒体库命名迁移遇到冲突"
        assert report["complete"] is False
        assert new.read_bytes() == b"user content" and old.samefile(source)
        assert api.post(f"/api/collections/{cid}/plans").status_code == 409


@pytest.mark.parametrize("preview", [False, True])
def test_current_order_relocates_root_extra_then_reconciles(
    tmp_path, monkeypatch, preview
):
    from backend.transfers import service

    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        lib = api.app.state.library
        order = seed_order(
            lib,
            {
                "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
                "keys": ["S02E01"],
                "policy": {"preview": preview},
            },
        )
        cid = order["id"]
        cfg = lib.config()
        root = Path(order["library_root"])
        episode = plex_path(root, order["work"], order["targets"], ".mkv")
        season = episode.parent
        assert season.name == "S02"
        old = season.parent / "Other" / "NCOP.mkv"
        new = season / "Other" / old.name
        src = Path(cfg["download_root"]) / "BD" / "SPs" / "NCOP.mkv"
        src.parent.mkdir(parents=True)
        src.write_bytes(
            (
                Path(__file__).parents[1] / "backend/media/fixtures/sample.mkv"
            ).read_bytes()
        )
        _write(lib.folder, cfg, root, src, old, stamp(src), "hardlink")
        feature = src.parents[1] / "S02E01.mkv"
        feature.write_bytes(src.read_bytes())
        _write(lib.folder, cfg, root, feature, episode, stamp(feature), "hardlink")
        with database(lib.folder) as db:
            db.execute(
                "INSERT INTO published VALUES(?,?,?,?)",
                (cid, "S02E01", str(feature), str(episode)),
            )
        rel = "BD/SPs/NCOP.mkv"
        with lib.store.tx() as run:
            run(
                "UPDATE collections SET report=? WHERE id=?",
                (
                    dump(
                        {
                            "extras": [
                                {
                                    "relative": rel,
                                    "transfer_id": "torrent",
                                    "type": "extra",
                                    "destination": str(old),
                                    "published": True,
                                }
                            ]
                        }
                    ),
                    cid,
                ),
            )
        batch = {
            "assets": [
                {"relative": rel, "path": str(src), "transfer_id": "torrent"},
                {
                    "relative": "BD/S02E01.mkv",
                    "path": str(feature),
                    "transfer_id": "torrent",
                },
            ]
        }
        monkeypatch.setattr(service, "load_assets", lambda *_: batch)

        def check_report(report):
            (extra,) = (row for row in report["extras"] if row["type"] == "extra")
            assert extra["destination"] == str(new) and extra["published"]

        if preview:
            assert refresh(lib, cid)["issues"][0]["code"] == "LAYOUT_PREVIEW"
            plan = api.post(f"/api/collections/{cid}/plans").json()
            assert [(f["old"], f["new"]) for f in plan["layout_changes"]] == [
                (str(old), str(new))
            ]
            assert old.samefile(src) and not new.exists()
            reply = api.post(
                f"/api/plans/{plan['id']}/apply",
                json={"plan_version": plan["plan_version"]},
            )
            assert reply.json()["renamed"] == 1
        check_report(refresh(lib, cid))
        assert new.samefile(src) and not old.exists()
        assert episode.samefile(feature)
        check_report(refresh(lib, cid))
