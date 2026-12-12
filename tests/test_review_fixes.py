"""Regressions found by the November 2026 review. Media and downloader are synthetic."""

import os
import shutil
import sqlite3
import subprocess
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from test_bd_cleanup import HASH, setup  # noqa: F401

from backend import reset_password
from backend.app import create_app
from backend.bd_structure import mask_titles
from backend.library import Library
from backend.maintenance import prune
from backend.media import (
    core,
    fonts,
    layout_migration,
    library_roots,
    mux_publish,
    network,
    publish,
    retirement,
    subtitles,
    workflow,
)
from backend.media.core import MediaError, classify, source_keys
from backend.settings import validated
from backend.transfers import season_pack, service, torrents
from backend.transfers.store import db as transfer_db

WORK = {
    "title": "Show",
    "kind": "tv",
    "provider": "tmdb",
    "source_id": "5",
    "year": 2026,
}
TARGET = [{"key": "S01E01", "season": 1, "episode": 1}]


def member(qb, root, name, data=b"synthetic member"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    qb.members.append(
        {
            "name": "Show/" + name,
            "size": len(data),
            "priority": 1,
            "index": len(qb.members),
            "progress": 1,
        }
    )
    return path


def job(root, transfer):
    return {
        "hash": HASH,
        "tags": "animebd-" + transfer["id"],
        "size": 100,
        "amount_left": 0,
        "progress": 1,
        "state": "uploading",
        "save_path": str(root.parent),
        "content_path": str(root),
    }


# --- 1. Only identified leftovers may be deleted ---------------------------------------

UNIDENTIFIED = ["Show S01E01.mks", "SPs/PV.vob", "Extra.bin", "Setup.exe", "SPs/disc.mdf"]
OLDER_CONTAINERS = ["SPs/Interview.wmv", "SPs/PV.mpg", "SPs/CM01.flv", "SPs/Menu.ogm"]
COLLECTIBLES = [
    "Scans/booklet.pdf",
    "CDs/OST Vol.1/01.flac",
    "CDs/OST Vol.1/01.tta",
    "CDs/OST Vol.1/cover.png",
    "readme.txt",
    "CDs/OST Vol.1/01.cue",
]


def test_leftover_members_are_sorted_by_name():
    """The rules behind the cleanups below. Each rule is also run once end to end."""
    for name in UNIDENTIFIED:
        assert classify("Show/" + name, 1) == "auxiliary", name
        assert not retirement.disposable("Show/" + name), name
    # Episode audio outside an album folder is not a collectible.
    assert classify("Show/Show S01E01.tta", 1) == "audio"
    assert not retirement.disposable("Show/Show S01E01.tta")
    for name in OLDER_CONTAINERS:
        assert classify("Show/" + name, 1) == "extra", name
    for name in COLLECTIBLES:
        assert retirement.disposable("Show/" + name), name


@pytest.mark.parametrize("name", ["Show S01E01.mks", "Show S01E01.tta"])
def test_unidentified_members_keep_the_whole_download(setup, name):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, name)
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] != "completed"
    assert path.exists() and (root / "Show S01E01.mkv").exists()
    assert qb.commands == []


def test_extras_in_older_containers_reach_the_library(setup, tmp_path):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, OLDER_CONTAINERS[0])
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    published = list((tmp_path / "tv").rglob("Other/*" + path.suffix))
    assert len(published) == 1 and published[0].read_bytes() == b"synthetic member"
    assert not path.exists()


@pytest.mark.parametrize("name", ["Scans/booklet.pdf", "CDs/OST Vol.1/01.flac"])
def test_collectibles_are_still_removed(setup, name):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, name)
    cid, _ = add()
    assert refresh(cid)["source_cleanup"]["status"] == "completed"
    assert not path.exists()


def test_unidentified_archive_members_are_protected(setup):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = root / "Bonus.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("game/data.pak", b"unknown")
    qb.members.append(
        {
            "name": "Show/Bonus.zip",
            "size": path.stat().st_size,
            "priority": 1,
            "index": 9,
            "progress": 1,
        }
    )
    cid, _ = add()
    cleanup = refresh(cid)["source_cleanup"]
    assert cleanup["status"] == "protected" and "data.pak" in cleanup["message"]
    assert path.exists()


# --- Fonts are gathered in one folder ---------------------------------------------------


def font_dir(lib):
    return Path(lib.config()["font_root"])


def test_fonts_are_collected_once_before_the_source_is_removed(setup):  # noqa: F811
    lib, root, qb, add, refresh = setup
    loose = member(qb, root, "Fonts/方正准圆.ttf", b"font one")
    duplicate = member(qb, root, "Subs/copy.TTF", b"font one")
    other = member(qb, root, "Subs/方正准圆.ttf", b"a different font, same name")
    pack = root / "[Fonts].zip"
    with zipfile.ZipFile(pack, "w") as archive:
        archive.writestr("a/方正准圆.ttf", b"font one")
        archive.writestr("a/华康.otf", b"font three")
        archive.writestr("说明.txt", b"about")
    qb.members.append(
        {
            "name": "Show/[Fonts].zip",
            "size": pack.stat().st_size,
            "priority": 1,
            "index": 20,
            "progress": 1,
        }
    )
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    assert not any(p.exists() for p in (loose, duplicate, other, pack))
    stored = {p.name: p.read_bytes() for p in font_dir(lib).iterdir() if p.suffix}
    assert sorted(stored.values()) == sorted(
        [b"font one", b"a different font, same name", b"font three"]
    )
    assert stored["方正准圆.ttf"] in (b"font one", b"a different font, same name")
    assert "华康.otf" in stored and len(stored) == 3
    assert not list(font_dir(lib).glob(".hoshi-font-*"))
    assert report["fonts"] == {"files": 3, "problems": []}


def test_unreadable_font_archive_is_reported_and_kept(setup):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, "Fonts.7z", b"7z\xbc\xaf'\x1c not really an archive")
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] != "completed"
    assert path.exists() and (root / "Show S01E01.mkv").exists()


def test_seven_zip_fonts_are_extracted(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    source = tmp_path / "downloads" / "Fonts.7z"
    source.parent.mkdir()
    with py7zr.SevenZipFile(source, "w") as archive:
        archive.writestr(b"seven zip font", "字体/思源黑体.otf")
        archive.writestr(b"text", "readme.txt")
    config = {
        "mode": "live",
        "download_root": str(source.parent),
        "font_root": str(tmp_path / "Fonts"),
    }
    asset = {"path": str(source), "relative": "Fonts.7z"}
    first = fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert first["added"] == 1 and not first["problems"], first
    assert (tmp_path / "Fonts/思源黑体.otf").read_bytes() == b"seven zip font"
    again = fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert again["added"] == 0 and again["covered"] == first["covered"]
    # A font that was deleted from the folder is collected again while its source exists.
    (tmp_path / "Fonts/思源黑体.otf").unlink()
    fonts.collect(tmp_path / "state", config, {"id": "one"}, [asset])
    assert (tmp_path / "Fonts/思源黑体.otf").is_file()


def test_uncollected_fonts_keep_the_download(setup, monkeypatch):  # noqa: F811
    _, root, qb, add, refresh = setup
    path = member(qb, root, "Fonts/font.ttf", b"font")

    def full(config):
        raise MediaError("NO_SPACE", "字体目录所在卷空间不足")

    monkeypatch.setattr(fonts, "font_root", full)
    cid, _ = add()
    report = refresh(cid)
    assert report["fonts"]["problems"] == ["Show/Fonts/font.ttf：字体目录所在卷空间不足"]
    assert "字体尚未收集" in report["source_cleanup"]["message"]
    assert path.exists() and (root / "Show S01E01.mkv").exists() and not qb.commands


def test_font_folder_inside_downloads_is_refused(tmp_path):
    config = {
        "download_root": str(tmp_path / "dl"),
        "font_root": str(tmp_path / "dl/Fonts"),
    }
    with pytest.raises(MediaError):
        fonts.font_root(config)


# --- 2. An unmounted library never receives files ---------------------------------------


def test_lost_library_mount_stops_publishing_and_keeps_the_report(setup, tmp_path):  # noqa: F811
    lib, root, qb, add, refresh = setup
    qb.ack = False  # keep the source, as if the cleanup were still waiting
    cid, _ = add()
    first = refresh(cid)
    assert first["progress"]["published"] == 1
    tv = tmp_path / "tv"
    tv.rename(tmp_path / "unmounted")
    for empty in (False, True):
        if empty:
            tv.mkdir()
        report = refresh(cid)
        assert report["issues"][-1]["code"] == "LIBRARY_UNMOUNTED"
        assert report["progress"]["published"] == 1 and not report["complete"]
        assert not list(tv.rglob("*")) and (root / "Show S01E01.mkv").exists()
    tv.rmdir()
    (tmp_path / "unmounted").rename(tv)
    qb.ack = True
    assert refresh(cid)["source_cleanup"]["status"] == "completed"


def test_container_layer_is_never_published_to(setup, tmp_path, monkeypatch):  # noqa: F811
    _, root, qb, add, refresh = setup
    monkeypatch.setattr(library_roots, "container_unmounted", lambda path: True)
    cid, _ = add()
    assert refresh(cid)["issues"][-1]["code"] == "LIBRARY_UNMOUNTED"
    assert not (tmp_path / "tv").exists() and not qb.commands
    assert (root / "Show S01E01.mkv").exists()


def test_library_filled_by_an_earlier_version_is_accepted_only_when_visible(tmp_path):
    state, root = tmp_path / "state", (tmp_path / "TV").resolve()
    root.mkdir()
    video = root / "Show.mkv"
    with subtitles.database(state) as db:
        db.execute("INSERT INTO published VALUES('c','S01E01','src',?)", (str(video),))
    with pytest.raises(MediaError):
        library_roots.ensure_root(state, root)
    asked = library_roots.reregister(state, root)
    assert asked["confirm"] and not (root / library_roots.MARKER).exists()
    video.write_bytes(b"visible")
    library_roots.ensure_root(state, root)
    assert (root / library_roots.MARKER).is_file()
    (root / library_roots.MARKER).unlink()
    with pytest.raises(MediaError):
        library_roots.ensure_root(state, root)
    assert library_roots.reregister(state, root)["ok"]
    library_roots.ensure_root(state, root)


def test_directory_test_can_accept_a_replaced_library(tmp_path):
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        roots = {
            "tv_root": str(tmp_path / "TV"),
            "movie_root": str(tmp_path / "Movies"),
            "download_root": str(tmp_path / "dl"),
        }
        assert client.put("/api/settings", json=roots).status_code == 200
        folder = app.state.library.folder
        root = Path(roots["tv_root"]).resolve()
        library_roots.ensure_root(folder, root)
        with subtitles.database(folder) as db:
            db.execute(
                "INSERT INTO published VALUES('c','S01E01','s',?)",
                (str(root / "gone.mkv"),),
            )
        (root / library_roots.MARKER).unlink()
        probe = {"service": "tv_root"}
        asked = client.post("/api/settings/test", json=probe).json()
        assert not asked["ok"] and asked["confirm"]
        done = client.post("/api/settings/test", json={**probe, "confirm": True}).json()
        assert done["ok"]
        library_roots.ensure_root(folder, root)


# --- 4. The worker survives database errors and reports its health ----------------------


def test_worker_survives_a_locked_database_and_reports_failures(setup, monkeypatch):  # noqa: F811
    lib, *_ = setup
    original = lib.store.tx
    broken = threading.Event()

    def tx():
        if broken.is_set():
            raise OperationalError("x", {}, sqlite3.OperationalError("locked"))
        return original()

    monkeypatch.setattr(lib.store, "tx", tx)
    monkeypatch.setattr(lib.stopped, "wait", lambda timeout=None: time.sleep(0.02))
    assert lib.health() == "disabled"
    lib.start()
    time.sleep(0.2)
    assert lib.health() == "running"
    broken.set()
    deadline = time.monotonic() + 5
    while lib.health() != "failing" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert lib.health() == "failing" and lib.thread.is_alive()
    broken.clear()
    deadline = time.monotonic() + 5
    while lib.health() != "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert lib.health() == "running"


def test_health_endpoints_fail_with_the_worker(tmp_path, monkeypatch):
    app = create_app(tmp_path, start_worker=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        for state in ("stopped", "failing"):
            monkeypatch.setattr(app.state.library, "health", lambda s=state: s)
            assert client.get("/healthz").status_code == 503
            assert client.get("/api/health").json()["worker"] == state


# --- 5/6. Recognition -------------------------------------------------------------------


def order(title, season, count, aliases=(), **extra):
    return {
        "policy": {"season_pack": True},
        "order": "aired",
        "work": {
            "title": title,
            "original_title": title,
            "kind": "tv",
            "provider": "tmdb",
            "source_id": "1",
            "aliases": list(aliases),
            **extra,
        },
        "targets": [
            {"key": f"S{season:02}E{n:02}", "season": season, "episode": n}
            for n in range(1, count + 1)
        ],
    }


@pytest.mark.parametrize(
    "collection, pattern",
    [
        (order("Overlord", 4, 13), "[G] Overlord IV - {:02} (BD 1080p).mkv"),
        (order("Overlord", 4, 13), "Overlord.IV.{:02}.mkv"),
        (order("地下城", 4, 11, ["DanMachi"]), "[G] DanMachi IV - {:02} [BD].mkv"),
        (
            order("亚人酱", 1, 12, ["Interviews with Monster Girls"]),
            "[G] Interviews with Monster Girls - {:02} [BD 1080p].mkv",
        ),
        (
            order("亚人酱", 1, 12, ["Interviews with Monster Girls"]),
            "Interviews with Monster Girls S01E{:02}.mkv",
        ),
        (order("86", 1, 11, ["Eighty Six"]), "[DBD-Raws][86][{:02}][1080P][BDRip].mkv"),
        (order("Show", 1, 12), "Show S01E{:02} - The Interview.mkv"),
        (order("Show", 1, 12), "Show.S01E{:02}.A.Preview.of.Summer.1080p.BluRay.mkv"),
        (order("Show", 1, 12), "Show - {:02} - Trailer Park.mkv"),
        (order("Hellsing OVA", 1, 10), "[G] Hellsing OVA [{:02}].mkv"),
    ],
)
def test_episodes_are_not_mistaken_for_extras(collection, pattern):
    paths = [pattern.format(t["episode"]) for t in collection["targets"]]
    assert season_pack.manifest_status(paths, collection) == "season"
    for path, target in zip(paths, collection["targets"]):
        assert core.classify_in(collection, path) == "video"
        assert source_keys(path, collection)[0] == [target["key"]]


@pytest.mark.parametrize(
    "name",
    [
        "[G] Show [IV01].mkv",
        "SPs/IV 02.mkv",
        "Show S01E12 - Web Preview.mkv",
        "Show S01E01 - Opening.mkv",
        "Show S01E01 - Clean Ending.mkv",
        "Show - 05 - Next Episode Preview.mkv",
        "Show S01E01 Interview.mkv",
        "Show NCED1.mkv",
        "Show OVA [01].mkv",
    ],
)
def test_reels_are_still_extras(name):
    assert classify(name, None, {"title": "Show"}) == "extra"


def test_ova_series_needs_one_confirmation_and_then_maps(tmp_path):
    c = order("Hellsing Ultimate", 1, 2, ["Hellsing"])
    paths = ["[G] Hellsing Ultimate OVA [01].mkv", "[G] Hellsing Ultimate OVA [02].mkv"]
    assert season_pack.manifest_status(paths, c) == "review"
    with pytest.raises(torrents.TransferError):
        season_pack.require_manifest(paths, c)
    season_pack.require_manifest(paths, c, True)
    assert season_pack.needs_specials(paths, c)
    confirmed = {**c, "specials_as_episodes": True}
    assert [core.classify_in(confirmed, p) for p in paths] == ["video", "video"]
    assert season_pack.manifest_status(paths[:1], c) == "incompatible"


def test_manual_assignment_unblocks_an_unrecognized_pack():
    c = order("Show", 1, 2)
    paths = ["Pack/Alpha.mkv", "Pack/S01E02 NCOP.mkv"]
    assert season_pack.manifest_status(paths, c) != "season"
    c["decisions"] = {
        "mappings": {"Pack/Alpha.mkv": ["S01E01"], "t:Pack/S01E02 NCOP.mkv": ["S01E02"]}
    }
    assert season_pack.manifest_status(paths, c) == "season"


@pytest.mark.parametrize(
    "title",
    [
        "[G] Title BD Vol.1-6 Fin [1080p]",
        "[G][Title][BD][Vol.1-6 Fin][1080p]",
        "[G] Title BDRip 1-6卷 全",
        "[G] Title 第1-6卷 BDRip",
        "Title BD-BOX 1-2 [BDRip 1080p]",
        "[G] Title Disc 1-6 BD Remux",
        "[G] Title BD Remux Vol.01-Vol.06",
    ],
)
def test_volume_ranges_are_not_episode_ranges(title):
    assert season_pack.status(title, order("Title", 1, 12)) != "incompatible"


def test_episode_ranges_next_to_volumes_still_count():
    c = order("Title", 1, 12)
    assert season_pack.status("[G] Title Vol.1-3 [01-06] BDRip", c) == "incompatible"
    assert season_pack.status("[G] Title Vol.1-6 [01-12] BDRip", c) == "season"


# --- 7. OpenSubtitles -------------------------------------------------------------------


class Reply:
    def __init__(self, status=200, data=None, headers=None):
        self.status_code, self.data, self.headers = status, data or {}, headers or {}

    def json(self):
        return self.data


OS = {
    "opensubtitles_key": "key",
    "opensubtitles_username": "user",
    "opensubtitles_password": "secret",
}


def test_subtitle_queries_are_canonical_and_follow_only_the_same_api(monkeypatch):
    seen = []

    def request(method, url, **kw):
        seen.append((url, kw.get("params")))
        if len(seen) == 1:
            return Reply(301, headers={"Location": "/api/v1/subtitles?a=1"})
        return Reply(200, {"data": ["hit"]})

    monkeypatch.setattr(network.requests, "request", request)
    params = {"type": "episode", "languages": "zh-CN", "episode_number": 1}
    assert network._os_json("GET", "subtitles", OS, params=params)["data"] == ["hit"]
    assert seen[0][1] == [
        ("episode_number", "1"),
        ("languages", "zh-cn"),
        ("type", "episode"),
    ]
    assert seen[1] == (network.OS_API + "subtitles?a=1", None)

    moved = Reply(301, headers={"Location": "https://elsewhere.invalid/api/v1/x"})
    calls = []
    monkeypatch.setattr(
        network.requests, "request", lambda *a, **k: calls.append(a) or moved
    )
    with pytest.raises(MediaError):
        network._os_json("GET", "subtitles", OS, params=params)
    assert len(calls) == 1


def test_subtitle_login_is_reused_and_renewed_once(monkeypatch):
    network._os_tokens.clear()
    calls, expired = [], []

    def service_json(method, path, config, *, session_token=None, **kw):
        calls.append(path)
        if path == "login":
            return {"token": f"token-{calls.count('login')}"}
        if session_token in expired:
            raise MediaError("SUBTITLE_AUTH", "expired")
        return {"link": "https://dl.opensubtitles.com/x"}

    monkeypatch.setattr(network, "_os_json", service_json)
    for file_id in range(12):
        network._os_request_link(OS, file_id)
    assert calls.count("login") == 1 and calls.count("download") == 12
    expired.append("token-1")
    assert network._os_request_link(OS, 99)["link"]
    assert calls.count("login") == 2
    network._os_tokens.clear()


# --- 8/9. Downloader --------------------------------------------------------------------


@pytest.mark.parametrize("private, accepted", [(False, True), (True, False), (None, False)])
def test_existing_public_torrent_is_reused(setup, private, accepted):  # noqa: F811
    _, root, qb, add, refresh = setup
    cid, _ = add()
    qb.jobs[0].update(tags="", private=private)
    codes = {i["code"] for i in refresh(cid)["issues"]}
    assert ("PRIVATE_SCOPE_CONFLICT" not in codes) == accepted
    assert (root / "Show S01E01.mkv").exists() and not qb.commands


def test_same_release_can_be_downloaded_again_after_its_files_are_lost(
    setup, tmp_path, monkeypatch  # noqa: F811
):
    lib, root, qb, _add, refresh = setup
    saved = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    c = lib.create(WORK, "aired", TARGET, {})
    payload = torrents.magnet_payload("magnet:?xt=urn:btih:" + HASH + "&dn=Show")
    monkeypatch.setattr(
        service, "prepare", lambda *a: (payload, "nyaa", "public", "Show", "")
    )
    body = {"release_id": "x", "origin_id": "y", "idempotency_key": "release:x:y"}

    def submit():
        order = lib.collection(c["id"])
        return service.submit(lib.folder, lib.config(), order, dict(body))

    first = submit()
    qb.jobs.append(job(root, first))
    assert refresh(c["id"])["source_cleanup"]["status"] == "completed"
    # Nothing is missing yet: a repeated click must not download the season again.
    assert submit()["id"] == first["id"]
    for path in (tmp_path / "tv").rglob("S01E01*.mkv"):
        path.unlink()
    second = submit()
    assert second["id"] != first["id"] and second["status"] == "queued"
    assert submit()["id"] == second["id"]
    for path, data in saved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    qb.jobs.append(job(root, second))
    report = refresh(c["id"])
    assert report["rows"][0]["published"], report
    assert report["source_cleanup"]["status"] == "completed"


# --- 10. Identities survive a remount ---------------------------------------------------


def stamped_modules():
    from backend.media import cleanup, episode_audio, release_assets

    return (
        core,
        publish,
        mux_publish,
        workflow,
        release_assets,
        episode_audio,
        layout_migration,
        cleanup,
        network,
        retirement,
        fonts,
    )


@pytest.mark.parametrize("stored", ["current", "legacy"])
def test_remuxed_episode_survives_a_new_device_number(setup, monkeypatch, stored):  # noqa: F811
    try:
        ffmpeg = core.media_executable("ffmpeg", {})
    except MediaError:
        pytest.skip("ffmpeg is not available")
    _, root, qb, add, refresh = setup
    sound = root / "Show S01E01.mka"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=d=4", "-c:a", "flac", sound],
        check=True,
    )
    qb.members.append(
        {
            "name": "Show/" + sound.name,
            "size": sound.stat().st_size,
            "priority": 1,
            "index": 9,
            "progress": 1,
        }
    )
    real = core.stamp
    if stored == "legacy":
        # What the previous version wrote: identities including the device number.
        def legacy(path):
            return [Path(path).stat().st_dev, *real(path)[1:]]

        for module in stamped_modules():
            if hasattr(module, "stamp"):
                monkeypatch.setattr(module, "stamp", legacy)
        monkeypatch.setattr(
            mux_publish, "stamp_tokens", lambda p: (core.token(legacy(p)),) * 2
        )
    cid, _ = add()
    report = refresh(cid)
    assert report["rows"][0]["audio_mux"] and report["source_cleanup"]["status"] == "completed"
    monkeypatch.undo() if stored == "legacy" else None
    if stored == "legacy":
        monkeypatch.setattr(retirement, "QBittorrent", lambda cfg: qb)
        monkeypatch.setattr(service, "QBittorrent", lambda cfg: qb)
        assert refresh(cid)["rows"][0]["published"]  # adopts the new form
    original = Path.stat

    def remounted(self, **kw):
        st = original(self, **kw)
        return os.stat_result(
            (st.st_mode, st.st_ino, st.st_dev + 7, *st[3:10]),
            {
                "st_mtime_ns": st.st_mtime_ns,
                "st_atime_ns": st.st_atime_ns,
                "st_ctime_ns": st.st_ctime_ns,
            },
        )

    monkeypatch.setattr(Path, "stat", remounted)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(os.path.realpath(self)))
    report = refresh(cid)
    assert report["rows"][0]["published"] and report["complete"], report["rows"][0]


# --- 11. Subtitle labels ----------------------------------------------------------------


def test_words_of_the_title_are_not_subtitle_labels():
    names = ("Vivy -Fluorite Eye's Song-",)
    label = "[G] Vivy Fluorite Eye's Song [01].sc.ass"
    assert subtitles.purpose(label, names) == "unknown"
    assert subtitles.purpose("[G] Vivy Fluorite Eye's Song [01].songs.ass", names) == "partial"
    for plain in ("[G] Assignment [01].ass", "Designated S01E01.ass", "Resigned.srt"):
        assert subtitles.purpose(plain) == "unknown"
    for partial in ("01.signs.ass", "01_songs.ass", "Signs & Songs", "01.Forced.srt", "招牌.ass"):
        assert subtitles.purpose(partial) == "partial"
    masked = mask_titles(label, names)
    assert len(masked) == len(label) and "Song" not in masked


# --- 12/13. Stopped and deleted orders --------------------------------------------------


def test_stopped_order_can_be_resumed(setup):  # noqa: F811
    lib, *_ = setup
    c = lib.create(WORK, "aired", TARGET, {})
    lib.stop_collection(c["id"])
    assert lib.create(WORK, "aired", TARGET, {})["cancelled"]
    body = {"magnet": "magnet:?xt=urn:btih:" + HASH}
    with pytest.raises(torrents.TransferError):
        service.submit(lib.folder, lib.config(), lib.collection(c["id"]), body)
    lib.control_download(c["id"], "resume")
    resumed = lib.collection(c["id"])
    assert not resumed["cancelled"] and resumed["state"] == "active"
    assert service.submit(lib.folder, lib.config(), resumed, body)["status"] == "queued"


def test_deleted_order_releases_its_episode_order_once_its_files_are_gone(setup):  # noqa: F811
    lib, _root, _qb, add, refresh = setup
    cid, _ = add()
    refresh(cid)
    lib.control_download(cid, "delete")
    root = Path(lib.config()["tv_root"]).resolve()
    c = lib.create({**WORK, "external_ids": {}}, "dvd", TARGET, {})
    assert lib._order_conflict(c)
    with pytest.raises(MediaError):
        publish.order_allowed(lib.folder, root, c, claim=True)
    for path in root.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
    assert not lib._order_conflict(c)
    publish.order_allowed(lib.folder, root, c, claim=True)
    other = lib.create(WORK, "aired", TARGET, {})
    with pytest.raises(MediaError):
        publish.order_allowed(lib.folder, root, other)


# --- 14. Long file operations do not block anything else --------------------------------


def test_commands_and_uploads_proceed_during_a_long_copy(setup, monkeypatch):  # noqa: F811
    lib, _root, qb, add, refresh = setup
    cid, _ = add()
    copying, finish = threading.Event(), threading.Event()
    original = shutil.copyfileobj

    def slow(*args):
        copying.set()
        assert finish.wait(20)
        return original(*args)

    monkeypatch.setattr(publish, "_link", lambda *a: False)
    monkeypatch.setattr(publish.shutil, "copyfileobj", slow)
    thread = threading.Thread(target=refresh, args=(cid,))
    thread.start()
    try:
        assert copying.wait(10)
        started = time.monotonic()
        with subtitles.database(lib.folder) as db:
            db.execute("INSERT INTO requests VALUES('x','y','done','{}',0)")
        other = lib.create({**WORK, "source_id": "9"}, "aired", TARGET, {})
        lib.decide(other["id"], "waive", {"key": "S01E01"})
        lib.control_download(cid, "pause")
        assert time.monotonic() - started < 5
    finally:
        finish.set()
        thread.join(20)
    assert lib.collection(cid)["state"] == "paused"
    assert not qb.commands  # a paused order is not retired by the running pass


def test_pausing_between_publishing_and_cleanup_keeps_the_source(setup, monkeypatch):  # noqa: F811
    lib, root, qb, add, refresh = setup
    cid, _ = add()
    collect = fonts.collect

    def pause_first(*args):
        lib.control_download(cid, "pause")
        return collect(*args)

    monkeypatch.setattr(fonts, "collect", pause_first)
    refresh(cid)
    assert lib.collection(cid)["state"] == "paused"
    assert not qb.commands and (root / "Show S01E01.mkv").exists()
    monkeypatch.setattr(fonts, "collect", collect)
    lib.control_download(cid, "resume")
    assert refresh(cid)["source_cleanup"]["status"] == "completed"


def test_copied_files_are_verified_and_installed_atomically(setup, tmp_path, monkeypatch):  # noqa: F811
    _, root, _qb, add, refresh = setup
    monkeypatch.setattr(publish, "_link", lambda *a: False)
    cid, _ = add()
    report = refresh(cid)
    assert report["source_cleanup"]["status"] == "completed", report
    assert not list((tmp_path / "tv").rglob("*.part"))
    assert len(list((tmp_path / "tv").rglob("*.mkv"))) == 2
    assert not (root / "Show S01E01.mkv").exists()


def test_manual_plan_reports_a_busy_worker(setup, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    lib, *_ = setup
    c = lib.create(WORK, "aired", TARGET, {"preview": True})
    monkeypatch.setattr("backend.library.BUSY_TIMEOUT", 0.2)
    held, release = threading.Event(), threading.Event()

    def hold():
        with lib.work:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    with pytest.raises(HTTPException) as busy:
        lib.preview(c["id"])
    release.set()
    thread.join()
    assert busy.value.status_code == 409


# --- 18/19. Sign-in and settings --------------------------------------------------------


def test_strangers_cannot_lock_out_a_known_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "owner-password")
    app = create_app(tmp_path, start_worker=False)
    good = {"username": "admin", "password": "owner-password"}
    bad = {**good, "password": "guess"}
    with TestClient(app) as owner, TestClient(app) as stranger:
        assert owner.post("/api/auth/login", json=good).status_code == 200
        assert owner.cookies.get("hoshi_device", path="/api/auth")
        owner.post("/api/auth/logout")
        for _ in range(8):
            assert stranger.post("/api/auth/login", json=bad).status_code == 401
        assert stranger.post("/api/auth/login", json=good).status_code == 429
        assert owner.post("/api/auth/login", json=good).status_code == 200
        # The device cookie alone opens nothing, and it has a limit of its own.
        owner.post("/api/auth/logout")
        assert owner.get("/api/settings").status_code == 401
        for _ in range(8):
            assert owner.post("/api/auth/login", json=bad).status_code == 401
        assert owner.post("/api/auth/login", json=good).status_code == 429
        stranger.cookies.set("hoshi_device", "x" * 43, path="/api/auth")
        assert stranger.post("/api/auth/login", json=good).status_code == 429


def test_forgotten_web_password_can_be_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIMEBD_ADMIN_PASSWORD", "bootstrap")
    login = {"username": "admin", "password": "bootstrap"}
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        assert client.post("/api/auth/login", json=login).status_code == 200
        change = {
            "current_password": "bootstrap",
            "new_password": "forgotten-one",
            "confirm_password": "forgotten-one",
        }
        assert client.post("/api/auth/password", json=change).status_code == 200
        client.post("/api/auth/logout")
        assert client.post("/api/auth/login", json=login).status_code == 401
    assert reset_password.reset(tmp_path / "live")
    with TestClient(create_app(tmp_path, "live", start_worker=False)) as client:
        assert client.post("/api/auth/login", json=login).status_code == 200


def test_saved_credentials_never_follow_a_changed_address(tmp_path):
    lib = Library(tmp_path, "live")
    key = "qbt_" + "a" * 28
    lib.configure({"qb_url": "http://qb:8080", "qb_api_key": key})
    lib.configure({"prowlarr_url": "http://prowlarr:9696", "prowlarr_key": "indexer"})
    draft = validated(lib.config(), {"qb_url": "http://attacker:8080"})
    assert not draft["qb_api_key"]
    draft = validated(lib.config(), {"prowlarr_url": "http://attacker:9696"})
    assert not draft["prowlarr_key"]
    same = validated(lib.config(), {"qb_url": "http://qb:8080/"})
    assert same["qb_api_key"] == key
    both = validated(lib.config(), {"qb_url": "http://new:1", "qb_api_key": key})
    assert both["qb_api_key"] == key
    lib.close()


def test_probe_program_cannot_be_chosen_from_the_web(tmp_path, monkeypatch):
    monkeypatch.setenv("FFPROBE_PATH", "/usr/bin/ffprobe")
    app = create_app(tmp_path, "live", start_worker=False)
    with TestClient(app) as client:
        assert client.put("/api/settings", json={"ffprobe": "/data/x"}).status_code == 422
        with app.state.library.store.tx() as run:
            run("INSERT OR REPLACE INTO settings VALUES(1,?)", ('{"ffprobe":"/data/x"}',))
        assert app.state.config()["ffprobe"] == "/usr/bin/ffprobe"


# --- 21. Housekeeping -------------------------------------------------------------------


def test_old_lookups_are_pruned_and_receipts_are_kept(tmp_path):
    lib = Library(tmp_path, "live")
    now = time.time()
    old = now - 90 * 86400
    with transfer_db(lib.folder, "live") as db:
        for name, created in (("old", old), ("new", now)):
            db.execute("INSERT INTO searches VALUES(?,?,'{}',?)", (name, "c", created))
            db.execute(
                "INSERT INTO results VALUES(?,'nyaa','[]','ok','',0,0,0)", (name,)
            )
    with subtitles.database(lib.folder) as db:
        for ident in ("search:x", "paid:1", "source-proof:t", "bundle-v2:x"):
            db.execute("INSERT INTO requests VALUES('c',?,'done','{}',?)", (ident, old))
        db.execute("INSERT INTO requests VALUES('c','page:1','pending','{}',?)", (old,))
    prune(lib.folder, lib.store, "live")
    with transfer_db(lib.folder, "live") as db:
        assert [r[0] for r in db.execute("SELECT id FROM searches")] == ["new"]
        assert [r[0] for r in db.execute("SELECT search_id FROM results")] == ["new"]
    with subtitles.database(lib.folder) as db:
        kept = {r[0] for r in db.execute("SELECT id FROM requests")}
    assert kept == {"paid:1", "source-proof:t", "bundle-v2:x", "page:1"}
    lib.close()
