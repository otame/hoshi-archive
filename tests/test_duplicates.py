"""跨命名查重只读检查清单：硬链接、重复副本、多版本、懒哈希与自动清理阻断。"""

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_fixtures import (  # noqa: F401
    ASS,
    WORK,
    _file,
    _run,
    _targets,
    media_library,
)

from backend.app import create_app
from backend.media import core, duplicates, publish
from backend.plex import store as plex_store
from backend.plex import sync as plex_sync
from backend.schemas import responses as rs
from backend.transfers.store import db as transfer_db

pytestmark = pytest.mark.integration

_DEFAULT_STREAMS = [
    {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080},
    {"codec_type": "audio", "codec_name": "flac", "channels": 2, "tags": {"language": "jpn"}},
]


@pytest.fixture(autouse=True)
def default_probe(monkeypatch):
    monkeypatch.setattr(
        duplicates, "probe", lambda path, cfg: {"streams": list(_DEFAULT_STREAMS)}
    )


def _order(lib, *keys, work=WORK):
    return lib.create(work, "aired", _targets(*keys), {"preview": False})


def _publish_episodes(lib, c, payloads: dict[str, bytes], *, transfer="tr_dup"):
    assets = []
    for key, data in payloads.items():
        name = f"[HoshiSub] Hoshi Archive - {key} [BDRip 1080p]"
        assets.append(_file(lib, name + ".mkv", data, transfer, "bdrip", name))
        assets.append(_file(lib, name + ".zh-Hans.ass", ASS, transfer, "bdrip", name))
    _run(lib, c, assets)
    refreshed = lib.collection(c["id"])
    dests = {
        r["key"]: Path(r["destination"])
        for r in refreshed["report"]["rows"]
        if r.get("published") and r.get("destination")
    }
    return refreshed, dests


def _detach_download_links(lib, dests: dict[str, Path]):
    """Rewrite published files onto fresh unshared inodes (simulating retired downloads)."""
    for dest in dests.values():
        raw = dest.read_bytes()
        tmp = dest.with_suffix(".tmp-copy")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        assert dest.stat().st_nlink == 1


def _audit(lib, c):
    result = duplicates.inspect_collection(lib, c["id"])
    rs.DuplicateAudit.model_validate(result)
    return result


def test_hardlinks_are_not_counted_as_copies_and_skip_hashing(lib, monkeypatch):
    c = _order(lib, "S01E01")
    payload = b"episode-01-hardlink-content" * 32
    c, dests = _publish_episodes(lib, c, {"S01E01": payload})
    _detach_download_links(lib, dests)

    dest = dests["S01E01"]
    alias_dir = dest.parent.parent / "Season 01"
    alias_dir.mkdir(parents=True, exist_ok=True)
    alias_path = alias_dir / "[AltGroup] Hoshi Archive - 01 [1080p].mkv"
    os.link(dest, alias_path)

    hash_calls = []
    monkeypatch.setattr(
        duplicates, "digest", lambda p: (hash_calls.append(Path(p)), core.digest(p))[1]
    )

    audit = _audit(lib, c)
    assert hash_calls == []
    assert audit["read_only"] is True
    assert audit["summary"]["groups"] == 1
    assert audit["summary"]["hardlink_groups"] == 1
    assert audit["summary"]["reclaimable_bytes"] == 0
    assert audit["summary"]["hashed_files"] == 0

    group = audit["groups"][0]
    assert group["key"] == "S01E01"
    assert group["kind"] == "hardlink"
    assert group["physical_bytes"] == len(payload)
    assert group["reclaimable_bytes"] == 0
    assert group["auto_clean_safe"] is False
    assert {b["code"] for b in group["blockers"]} >= {"hardlink_only"}
    assert len(group["files"]) == 2
    assert {f["inode_group"] for f in group["files"]} == {1}
    assert all(f["nlink"] == 2 and f["hash_status"] == "skipped_hardlink" for f in group["files"])
    assert sorted(f["managed"] for f in group["files"]) == [False, True]
    assert dest.is_file() and alias_path.is_file()


def test_cross_naming_exact_duplicates_use_lazy_hashing_and_cache_reuse(lib, monkeypatch):
    c = _order(lib, "S01E01", "S01E02")
    ep1 = b"starlight-ep01-exact-bytes" * 40
    ep2 = b"starlight-ep02-managed-bytes" * 40
    c, dests = _publish_episodes(lib, c, {"S01E01": ep1, "S01E02": ep2})
    _detach_download_links(lib, dests)
    # Remove managed sidecars so S01E01 has no unique-subtitle blocker.
    for dest in dests.values():
        for sub in dest.parent.glob(dest.stem + ".*.ass"):
            sub.unlink()

    tv_root = Path(c["library_root"])
    # Cross-naming folder with provider tag + Season 01 for S01E01 exact copy.
    alt_show = tv_root / "Hoshi Archive (2023) {tmdb-900001}" / "Season 01"
    alt_show.mkdir(parents=True, exist_ok=True)
    dup_copy = alt_show / "[MirrorGroup] Hoshi Archive - 01 [1080p].mkv"
    dup_copy.write_bytes(ep1)

    # Different-size file for S01E02: must NEVER be hashed.
    diff_copy = dests["S01E02"].parent / "[OtherGroup] Hoshi Archive - 02 [720p].mkv"
    diff_copy.write_bytes(ep2 + b"extra-bytes-different-size")

    with publish._digests_lock:
        publish._digests.clear()

    hash_calls: list[Path] = []
    monkeypatch.setattr(
        duplicates, "digest", lambda p: (hash_calls.append(Path(p)), core.digest(p))[1]
    )

    first = _audit(lib, c)
    assert len(hash_calls) == 2
    assert {p.resolve() for p in hash_calls} == {dests["S01E01"].resolve(), dup_copy.resolve()}
    assert first["summary"]["duplicate_groups"] == 1
    assert first["summary"]["version_groups"] == 1
    assert first["summary"]["reclaimable_bytes"] == len(ep1)
    assert first["summary"]["hashed_files"] == 2
    assert first["summary"]["cached_hashes"] == 0

    by_key = {g["key"]: g for g in first["groups"]}
    g1, g2 = by_key["S01E01"], by_key["S01E02"]
    assert g1["kind"] == "duplicate"
    assert g1["reclaimable_bytes"] == len(ep1)
    assert g1["auto_clean_safe"] is True
    assert g1["blockers"] == []
    assert len({f["sha256"] for f in g1["files"]}) == 1
    assert all(f["hash_status"] == "computed" for f in g1["files"])

    assert g2["kind"] == "version"
    assert g2["reclaimable_bytes"] == 0
    assert g2["auto_clean_safe"] is False
    assert any(b["code"] == "different_versions" for b in g2["blockers"])
    assert all(f["hash_status"] == "skipped_size" and f["sha256"] is None for f in g2["files"])

    # Second run reuses in-memory cache (0 disk reads).
    hash_calls.clear()
    second = _audit(lib, c)
    assert hash_calls == []
    assert second["summary"]["hashed_files"] == 0
    assert second["summary"]["cached_hashes"] == 2

    # Clearing in-memory cache still reuses persistent SQLite hash cache (0 disk reads).
    with publish._digests_lock:
        publish._digests.clear()
    third = _audit(lib, c)
    assert hash_calls == []
    assert third["summary"]["hashed_files"] == 0
    assert third["summary"]["cached_hashes"] == 2
    assert all(f["hash_status"] == "cached" for f in third["groups"][0]["files"])
    assert dests["S01E01"].read_bytes() == ep1 and dup_copy.read_bytes() == ep1


def test_version_audio_unique_subtitles_and_seeding_block_auto_clean(lib, monkeypatch):
    c = _order(lib, "S01E01", "S01E02", "S01E03")
    ep1 = b"audio-version-ep01" * 30
    ep2 = b"subtitle-dup-ep02" * 30
    ep3 = b"seeding-dup-ep03" * 30
    c, dests = _publish_episodes(
        lib, c, {"S01E01": ep1, "S01E02": ep2, "S01E03": ep3}, transfer="tr_seed"
    )

    # Detach S01E01 and S01E02 from downloads; keep S01E03 hardlinked to active seeding transfer.
    _detach_download_links(lib, {"S01E01": dests["S01E01"], "S01E02": dests["S01E02"]})
    with transfer_db(lib.folder, "demo") as conn:
        conn.execute(
            """INSERT OR REPLACE INTO transfers(
                   id, title, source, scope, client, hashes, tag, status, message, progress,
                   raw, magnet, recipe, remote_hash, tier, retention_mode
               ) VALUES(?, ?, 'u2', 'private', 'demo', '[]', 'tag', 'ready', '保种中', 1.0,
                        X'', '', '', '', 'bdrip', 'keep_seeding')""",
            ("tr_seed", "[HoshiSub] Hoshi Archive S01 BD"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO links(collection, transfer_id) VALUES(?, ?)",
            (c["id"], "tr_seed"),
        )

    # S01E01: different size + dual audio version.
    ep1_dual = dests["S01E01"].parent / "[DualAudio] Hoshi Archive - S01E01.mkv"
    ep1_dual.write_bytes(ep1 + b"-dual-audio-track")

    # S01E02: exact duplicate copy with a UNIQUE companion subtitle.
    for sub in dests["S01E02"].parent.glob(dests["S01E02"].stem + ".*.ass"):
        sub.unlink()
    ep2_dup = dests["S01E02"].parent / "[SubFan] Hoshi Archive - 02.mkv"
    ep2_dup.write_bytes(ep2)
    ep2_unique_sub = dests["S01E02"].parent / "[SubFan] Hoshi Archive - 02.zh-Hant.ass"
    ep2_unique_sub.write_text(ASS.replace("你好", "繁體獨有字幕"), encoding="utf-8")

    # S01E03: exact duplicate copy while managed file is hardlinked to active seeding source.
    for sub in dests["S01E03"].parent.glob(dests["S01E03"].stem + ".*.ass"):
        sub.unlink()
    ep3_dup = dests["S01E03"].parent / "[ExtraCopy] Hoshi Archive - 03.mkv"
    ep3_dup.write_bytes(ep3)

    dual_streams = [
        {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080},
        {"codec_type": "audio", "codec_name": "flac", "channels": 2, "tags": {"language": "jpn"}},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "chi", "title": "国语"}},
    ]
    monkeypatch.setattr(
        duplicates,
        "probe",
        lambda path, cfg: {
            "streams": dual_streams if Path(path).resolve() == ep1_dual.resolve() else _DEFAULT_STREAMS
        },
    )

    audit = _audit(lib, c)
    by_key = {g["key"]: g for g in audit["groups"]}

    # S01E01: different versions + different audio tracks.
    g1 = by_key["S01E01"]
    assert g1["kind"] == "version"
    assert g1["auto_clean_safe"] is False
    assert {"different_versions", "different_audio"} <= {b["code"] for b in g1["blockers"]}

    # S01E02: unique companion subtitle blocks auto-clean.
    g2 = by_key["S01E02"]
    assert g2["kind"] == "duplicate"
    assert g2["auto_clean_safe"] is False
    assert "unique_subtitles" in {b["code"] for b in g2["blockers"]}
    dup_entry = next(f for f in g2["files"] if Path(f["path"]).resolve() == ep2_dup.resolve())
    assert len(dup_entry["subtitles"]) == 1
    assert dup_entry["subtitles"][0]["unique"] is True

    # S01E03: active seeding blocks auto-clean; reclaimable counts only unshared duplicate inode.
    g3 = by_key["S01E03"]
    assert g3["kind"] == "duplicate"
    assert g3["auto_clean_safe"] is False
    assert "active_seeding" in {b["code"] for b in g3["blockers"]}
    assert g3["reclaimable_bytes"] == len(ep3)
    managed_ep3 = next(f for f in g3["files"] if f["managed"])
    assert managed_ep3["seeding"] is True
    assert managed_ep3["external_links"] >= 1
    assert "[HoshiSub] Hoshi Archive S01 BD" in managed_ep3["seeding_transfers"]

    # If the second copy is ALSO hardlinked externally, reclaimable space drops to 0.
    ext_holder = lib.folder / "external_pin.mkv"
    os.link(ep3_dup, ext_holder)
    audit_pinned = _audit(lib, c)
    g3_pinned = next(g for g in audit_pinned["groups"] if g["key"] == "S01E03")
    assert g3_pinned["reclaimable_bytes"] == 0


def test_same_size_different_content_and_plex_reported_path(lib):
    known = {"provider_episode_id": "5001", "date": "2023-04-07"}
    c = lib.create(WORK, "aired", [{**_targets("S01E01")[0], **known}], {"preview": False})
    ep1_a = b"A" * 1024
    ep1_b = b"B" * 1024  # Exact same byte length, different content.
    c, dests = _publish_episodes(lib, c, {"S01E01": ep1_a})
    _detach_download_links(lib, dests)

    # Put unmanaged same-size different-content file in a custom folder reported only via Plex cache.
    plex_dir = lib.folder / "plex_other_folder" / "Season 1"
    plex_dir.mkdir(parents=True, exist_ok=True)
    plex_file = plex_dir / "CustomName_Ep01.mkv"
    plex_file.write_bytes(ep1_b)
    # 另一套集序：编号或播出日期对得上的列作参考，只有「第 3 集」这种标题的不猜。
    target = c["targets"][0]
    renumbered = {n: plex_dir / f"Renumbered S02E0{n}.mkv" for n in (1, 2, 3)}
    for n, path in renumbered.items():
        path.write_bytes(b"C" * n)

    lib.configure({"plex_url": "http://plex.example.test:32400", "plex_token": "tok"})
    cfg = lib.config()
    server = plex_sync._server_id(cfg)
    cfg_hash = plex_sync._config_hash(cfg)
    works = [
        {
            "kind": "tv",
            "section_key": "1",
            "section_title": "Anime",
            "section_locations": [str(lib.folder / "plex_other_folder")],
            "ids": ["tmdb:900001"],
            "titles": ["Hoshi Archive"],
            "year": "2023",
            "seasons": {"1": [1], "2": [1, 2, 3]},
            "season_tiers": {"1": {"1": "web"}, "2": {"1": "web", "2": "web", "3": "web"}},
            "season_ep_parts": {
                "1": {"1": [[str(plex_file), "web", "path"]]},
                "2": {str(n): [[str(path), "web", "path"]] for n, path in renumbered.items()},
            },
            "episode_ids": {f"tmdb:{target['provider_episode_id']}": [2, 1]},
            "season_ep_meta": {"2": {
                "1": {"title": "x", "date": ""}, "2": {"title": "y", "date": target["date"]},
                "3": {"title": "第3集", "date": "1999-01-01"},
            }},
            "rating_key": "101",
        }
    ]
    with plex_store.database(lib.folder) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO library(
                   server, updated, attempted, error, counts, works, sections, schema_version, config_hash
               ) VALUES(?, 1767225600.0, 1767225600.0, '', '{}', ?, '[]', ?, ?)""",
            (server, json.dumps(works), plex_sync.PLEX_SCHEMA_VERSION, cfg_hash),
        )

    audit = _audit(lib, c)
    assert audit["summary"]["version_groups"] == 1
    assert audit["summary"]["duplicate_groups"] == 0
    assert audit["summary"]["reclaimable_bytes"] == 0
    assert [(r["key"], r["plex_key"], r["matched_by"], r["size"]) for r in audit["renumbered"]] == [
        ("S01E01", "S02E01", "id", 1), ("S01E01", "S02E02", "date", 2),
    ]
    assert audit["renumbered"][0]["own_path"]

    group = audit["groups"][0]
    assert group["kind"] == "version"
    assert group["auto_clean_safe"] is False
    assert any(b["code"] == "different_versions" for b in group["blockers"])
    plex_entry = next(f for f in group["files"] if Path(f["path"]).resolve() == plex_file.resolve())
    assert plex_entry["via_plex"] is True
    assert plex_entry["managed"] is False
    assert plex_entry["hash_status"] in {"computed", "cached"}
    assert len({f["sha256"] for f in group["files"]}) == 2


def test_duplicates_api_endpoint_is_read_only_and_leaves_files_untouched(tmp_path):
    app = create_app(tmp_path / "state", "demo", start_worker=False)
    try:
        client = TestClient(app)
        created = client.post(
            "/api/collections",
            json={
                "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
                "keys": [f"S01E{i:02d}" for i in range(1, 13)],
            },
        )
        assert created.status_code == 200
        cid = created.json()["id"]
        col = app.state.library.collection(cid)
        season_dir = Path(col["library_root"]) / "星轨档案" / "S01"
        season_dir.mkdir(parents=True, exist_ok=True)
        file_a = season_dir / "S01E01 - 星轨档案 (2023).mkv"
        file_b = season_dir / "[SubGroup] Starlight - S01E01.mkv"
        payload = b"read-only-api-duplicate-payload" * 16
        file_a.write_bytes(payload)
        file_b.write_bytes(payload)

        resp = client.get(f"/api/collections/{cid}/duplicates")
        assert resp.status_code == 200
        body = resp.json()
        rs.DuplicateAudit.model_validate(body)
        assert body["read_only"] is True
        assert body["summary"]["duplicate_groups"] == 1
        assert body["summary"]["reclaimable_bytes"] == len(payload)

        # Strictly read-only: no DELETE or POST mutation endpoint on duplicates.
        assert client.delete(f"/api/collections/{cid}/duplicates").status_code == 405
        assert client.post(f"/api/collections/{cid}/duplicates", json={}).status_code == 405
        assert file_a.read_bytes() == payload and file_b.read_bytes() == payload
    finally:
        app.state.library.close()


def test_edition_compare_separates_tags_tracks_history_and_cross_season_manifest(
    tmp_path, monkeypatch
):
    """文件名标 WEB/AAC/SRT 但实际为 FLAC 且与 BD 清单（01-25 对库内 26-50）75 处吻合；改 1 字幕只标该文件且不自动覆盖。"""
    from backend.media import adoption, edition_compare

    app = create_app(tmp_path / "state", "demo", start_worker=False)
    try:
        client = TestClient(app)
        library = app.state.library
        targets = [
            {
                "key": f"S01E{ep:02d}",
                "season": 1,
                "episode": ep,
                "title": f"边境篇第{ep}话",
                "date": f"2024-10-{(ep - 25):02d}" if ep <= 50 else "2024-11-01",
            }
            for ep in range(26, 51)
        ]
        work = {
            "provider": "tmdb",
            "kind": "tv",
            "source_id": "900088",
            "title": "星尘边境",
            "original_title": "Stardust Frontier",
            "year": 2024,
        }
        col = library.create(work, "aired", targets, {"preview": False, "season_pack": True})
        cid = col["id"]
        season_dir = Path(col["library_root"]) / "星尘边境" / "S01"
        season_dir.mkdir(parents=True, exist_ok=True)

        entries = []
        manifest = []
        sub_paths = {}
        for idx, ep in enumerate(range(26, 51), 1):
            vid = season_dir / f"[WebGroup] Stardust Frontier - S01E{ep:02d} [WebRip 1080p AAC 2xSRT].mkv"
            v_bytes = b"V" * (2000 + idx * 17)
            vid.write_bytes(v_bytes)
            chs = season_dir / f"[WebGroup] Stardust Frontier - S01E{ep:02d} [WebRip 1080p AAC 2xSRT].zh-Hans.srt"
            cht = season_dir / f"[WebGroup] Stardust Frontier - S01E{ep:02d} [WebRip 1080p AAC 2xSRT].zh-Hant.srt"
            chs_bytes = f"1\n00:00:01,000 --> 00:00:02,000\n简体第{idx}话\n".encode()
            cht_bytes = f"1\n00:00:01,000 --> 00:00:02,000\n繁體第{idx}話!\n".encode()
            chs.write_bytes(chs_bytes)
            cht.write_bytes(cht_bytes)
            sub_paths[(ep, "chs")] = chs
            entries.append(
                {
                    "key": f"S01E{ep:02d}",
                    "path": vid,
                    "tier": "bdrip",
                    "release_group": "BDGroup",
                }
            )
            manifest.extend(
                [
                    {"name": f"[BDGroup] Stardust Frontier S2 - {idx:02d} [BDRip 1080p FLAC].mkv", "size": len(v_bytes)},
                    {"name": f"[BDGroup] Stardust Frontier S2 - {idx:02d}.chs.srt", "size": len(chs_bytes)},
                    {"name": f"[BDGroup] Stardust Frontier S2 - {idx:02d}.cht.srt", "size": len(cht_bytes)},
                ]
            )
        adoption.adopt(library.folder, library._config_for(col), col, entries)

        monkeypatch.setattr(
            edition_compare,
            "probe",
            lambda p, cfg: {
                "streams": [
                    {"codec_type": "video", "height": 1080, "codec_name": "hevc"},
                    {"codec_type": "audio", "codec_name": "flac", "channels": 2, "tags": {"language": "jpn"}},
                ]
            },
        )
        res = client.post(
            f"/api/collections/{cid}/edition-compare",
            json={"manifest": manifest, "release_title": "BDGroup S2 01-25"},
        )
        assert res.status_code == 200, res.text
        report = res.json()
        rs.EditionCompareReport.model_validate(report)
        assert report["read_only"] is True and report["auto_action"] == "none"
        assert report["offset_applied"] == 25
        assert report["summary"]["total_compared_files"] == 75
        assert report["summary"]["matched_files"] == 75
        assert report["summary"]["matched_videos"] == 25
        assert report["summary"]["matched_subtitles"] == 50
        assert report["summary"]["mismatched_count"] == 0
        assert report["summary"]["filename_vs_container_mismatches"] == 25
        assert report["summary"]["likely_same_edition"] is True
        ep26 = report["episodes"][0]
        assert ep26["filename_tags"]["source_tier"] == "web"
        assert "AAC" in ep26["filename_tags"]["audio_tags"]
        assert "FLAC" in ep26["container_tracks"]["audio_codecs"]
        assert ep26["ledger_history"][0]["tier"] == "bdrip"

        # 改变其中 1 份字幕的大小：只标出这 1 个文件，且不自动覆盖或删除任何文件。
        mutated = sub_paths[(30, "chs")]
        before_bytes = mutated.read_bytes() + b"extra-diff"
        mutated.write_bytes(before_bytes)
        res2 = client.post(
            f"/api/collections/{cid}/edition-compare",
            json={"manifest": manifest, "episode_offset": 25},
        ).json()
        assert res2["summary"]["matched_files"] == 74
        assert res2["summary"]["mismatched_count"] == 1
        assert len(res2["mismatched_files"]) == 1
        assert res2["mismatched_files"][0]["key"] == "S01E30"
        assert res2["mismatched_files"][0]["local_name"] == mutated.name
        assert mutated.read_bytes() == before_bytes
    finally:
        app.state.library.close()
