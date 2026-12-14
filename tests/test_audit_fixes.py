"""Regression tests covering security, reliability, media, catalog, and transfer fixes."""

import gzip
import io
import json
import sqlite3
import time
import zipfile
from pathlib import Path
from urllib.request import Request

import py7zr
import pytest

from backend import activity, auth, bd_structure, directory_probe, healthcheck, server, settings
from backend.catalog import common, discovery, metadata, scheduler
from backend.media import (
    core,
    episode_audio,
    fonts,
    library_roots,
    network,
    pack_review,
    publish,
    release_assets,
    retirement,
    subtitles,
)
from backend.transfers import controls, season_pack, service, sources, torrents
from scripts import build_bangumi_index

ROOT = Path(__file__).resolve().parent.parent


# --- 1. Deploy, Auth, Settings, Probe, Server -------------------------------------------


def _repo_file(name):
    for base in (ROOT, Path("/src")):
        candidate = base / name
        if candidate.is_file():
            return candidate
    pytest.skip(f"{name} is not present in this test layout")


def test_entrypoint_lf_and_safe_ownership():
    raw = _repo_file("entrypoint.sh").read_bytes()
    assert b"\r\n" not in raw, "entrypoint.sh must use LF line endings"
    text = raw.decode("utf-8")
    assert "chown -R" not in text
    assert "-xdev" in text
    assert 'export HOME=/tmp' in text
    assert 'gid="${PGID:-1000}"' in text


def test_compose_has_stop_grace_period():
    text = _repo_file("compose.yaml").read_text(encoding="utf-8")
    assert "stop_grace_period:" in text


def test_healthcheck_bypasses_env_proxy(monkeypatch):
    seen = {}

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeOpener:
        def open(self, url, timeout=None):
            seen["url"] = url
            seen["timeout"] = timeout
            return FakeResp()

    def fake_build_opener(*handlers):
        seen["handlers"] = handlers
        return FakeOpener()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ANIMEBD_LISTEN_HOST", "127.0.0.1")
    monkeypatch.setattr(healthcheck.urllib.request, "build_opener", fake_build_opener)
    assert healthcheck.main() == 0
    assert seen["url"].startswith("http://127.0.0.1:")
    assert any(
        isinstance(h, healthcheck.urllib.request.ProxyHandler) and h.proxies == {}
        for h in seen["handlers"]
    )


def test_auth_password_cap_origin_normalization_and_device_key_rotation(tmp_path):
    assert auth._origin_key("http", "example.com", 80) == auth._origin_key("http", "example.com", None)
    assert auth._origin_key("https", "example.com", 443) == auth._origin_key("https", "example.com", None)
    assert auth._origin_key("http", "example.com", 80) != auth._origin_key("https", "example.com", 443)

    sessions = auth.AdminSessions(None, "bootstrap-pass")
    tok = "A" * 43
    k1 = sessions.device_key(tok, None)
    k2 = sessions.device_key(tok, {"verifier": b"new-verifier"})
    assert k1 and k2 and k1 != k2
    assert auth.MAX_PASSWORD_BYTES == 1024


def test_settings_endpoint_normalization_and_font_root_validation(tmp_path):
    dl = tmp_path / "dl"
    tv = tmp_path / "tv"
    mv = tmp_path / "mv"
    fr = tmp_path / "fonts"
    for p in (dl, tv, mv, fr):
        p.mkdir()
    base = {
        **settings.defaults(tmp_path, "live"),
        "qb_url": "",
        "qb_api_key": "qbt_" + "A" * 28,
        "download_root": str(dl),
        "tv_root": str(tv),
        "movie_root": str(mv),
        "font_root": str(fr),
        "path_mappings": [],
    }
    # Even when previous qb_url was empty, setting a new qb_url without supplying a new key clears the old key.
    res = settings.validated(base, {"qb_url": "http://qb:8080"})
    assert res["qb_api_key"] == ""
    # Default port / trailing slash normalization preserves credentials.
    with_url = {**base, "qb_url": "http://qb:80/api"}
    res2 = settings.validated(with_url, {"qb_url": "http://qb/api/"})
    assert res2["qb_api_key"] == base["qb_api_key"]
    # Moving tv_root onto existing font_root fails even if font_root is not in patch.
    with pytest.raises(settings.SettingsError) as exc:
        settings.validated(base, {"tv_root": str(fr)})
    assert exc.value.status_code == 422
    assert exc.value.metadata["field"] == "tv_root"
    assert "font_root" in exc.value.metadata["fields"]
    # path_mappings[*].local overlapping tv_root is rejected.
    with pytest.raises(settings.SettingsError) as exc2:
        settings.validated(
            base, {"path_mappings": [{"remote": "/downloads", "local": str(tv)}]}
        )
    assert exc2.value.status_code == 422
    assert exc2.value.metadata["index"] == 0


def test_directory_probe_create_false_does_not_create_draft(tmp_path):
    draft = tmp_path / "unsaved" / "nested"
    res = directory_probe.probe_directory(draft, writable=True, create=False)
    assert res["ok"] is True
    assert not draft.exists()


def test_server_shutdown_safe_before_serve_forever():
    srv = server.SharedPortServer(None, None, None)
    assert srv.accepting is None


def test_activity_has_cleanup_label():
    assert "cleanup" in activity.LABELS


# --- 2. Library Roots, Retirement, Fonts, Publish, Archives -----------------------------


def test_reregister_refuses_silent_replace_of_unmounted_font_root(tmp_path):
    data = tmp_path / "state"
    dl = tmp_path / "dl"
    fr = tmp_path / "fonts"
    dl.mkdir()
    fr.mkdir()
    f = dl / "demo.ttf"
    f.write_bytes(b"TTF-DATA")
    cfg = {"download_root": str(dl), "font_root": str(fr)}
    col = {"id": "c-fonts"}
    collected = fonts.collect(data, cfg, col, [{"path": str(f)}])
    assert collected["added"] == 1
    # Simulate unmounted empty font_root (marker and font files vanish).
    for child in list(fr.iterdir()):
        child.unlink()
    reply = library_roots.reregister(data, fr, confirmed=False)
    assert reply is not None
    assert reply["ok"] is False and reply["confirm"] is True


def test_fonts_collect_unmounted_blocks_all_assets_and_dry_run_is_readonly(tmp_path):
    data = tmp_path / "state"
    dl = tmp_path / "dl"
    fr = tmp_path / "fonts"
    dl.mkdir()
    fr.mkdir()
    library_roots.ensure_root(data, fr)
    (fr / library_roots.MARKER).unlink()
    f1 = dl / "a.ttf"
    f2 = dl / "b.ttf"
    f1.write_bytes(b"font-a")
    f2.write_bytes(b"font-b")
    cfg = {"download_root": str(dl), "font_root": str(fr)}
    col = {"id": "c-unmount"}
    res = fonts.collect(data, cfg, col, [{"path": str(f1)}, {"path": str(f2)}])
    assert res["covered"] == {}
    assert len(res["problems"]) == 2
    assert list(fr.iterdir()) == []

    # Remount and verify dry_run does not write files
    fr2 = tmp_path / "fonts2"
    fr2.mkdir()
    cfg2 = {"download_root": str(dl), "font_root": str(fr2)}
    dry = fonts.collect(data, cfg2, col, [{"path": str(f1)}], dry_run=True)
    assert dry["covered"] == {}
    assert dry["added"] == 0
    assert list(fr2.iterdir()) == []


def test_fonts_root_rejects_media_library_overlap(tmp_path):
    tv = tmp_path / "tv"
    tv.mkdir()
    with pytest.raises(core.MediaError) as exc:
        fonts.font_root({"font_root": str(tv / "sub"), "tv_root": str(tv)})
    assert exc.value.code == "FONT_ROOT"


def test_zip_and_7z_bounded_decompression():
    payload = b"1\n00:00:01,000 --> 00:00:03,000\nLine\n" * 150
    for method in (
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
        zipfile.ZIP_BZIP2,
        zipfile.ZIP_LZMA,
    ):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=method) as z:
            z.writestr("01.chs.srt", payload)
        buf.seek(0)
        with zipfile.ZipFile(buf, "r") as z:
            assert subtitles.read_zip_bounded(z, z.infolist()[0], len(payload) + 16) == payload
            with pytest.raises(core.MediaError) as exc:
                subtitles.read_zip_bounded(z, z.infolist()[0], 128)
            assert exc.value.code == "ARCHIVE_LIMIT"

    buf7 = io.BytesIO()
    with py7zr.SevenZipFile(buf7, "w") as z:
        z.writestr(b"X" * 4096, "01.chs.srt")
    buf7.seek(0)
    with py7zr.SevenZipFile(buf7, "r") as z:
        assert subtitles.check_7z_bounds(z, 8192) == 4096
        with pytest.raises(core.MediaError) as exc:
            subtitles.check_7z_bounds(z, 1024)
        assert exc.value.code == "ARCHIVE_LIMIT"


def test_replace_owned_subtitle_only_replaces_hoshi_owned_files(tmp_path):
    data = tmp_path / "state"
    src_dir = tmp_path / "subs"
    lib_dir = tmp_path / "tv"
    src_dir.mkdir()
    lib_dir.mkdir()
    s1 = src_dir / "v1.chs.srt"
    s2 = src_dir / "v2.chs.srt"
    s1.write_text("1\n00:00:01,000 --> 00:00:02,000\nv1\n", encoding="utf-8")
    s2.write_text("1\n00:00:01,000 --> 00:00:02,000\nv2\n", encoding="utf-8")
    dst = lib_dir / "Show" / "Season 01" / "Show - S01E01.zh-Hans.srt"
    cfg = {"publish_mode": "copy"}
    publish._write(data, cfg, lib_dir, s1, dst, core.stamp(s1), "copy")
    assert publish.subtitle_owned(data, dst)
    publish._replace_owned_subtitle(data, cfg, lib_dir, s2, dst, core.stamp(s2), "copy")
    assert dst.read_text(encoding="utf-8") == s2.read_text(encoding="utf-8")
    assert publish.subtitle_owned(data, dst)

    # A foreign user-created subtitle must NOT be replaced.
    foreign = lib_dir / "Show" / "Season 01" / "Show - S01E02.zh-Hans.srt"
    foreign.write_text("user manual subtitle", encoding="utf-8")
    assert not publish.subtitle_owned(data, foreign)
    with pytest.raises(core.MediaError) as exc:
        publish._replace_owned_subtitle(data, cfg, lib_dir, s2, foreign, core.stamp(s2), "copy")
    assert exc.value.code == "TARGET_CONFLICT"


def test_core_clean_segment_and_episode_audio_delay():
    long_name = "a" * 169 + " . " + "b" * 20
    cleaned = core.clean_segment(long_name)
    assert not cleaned.endswith((".", " "))
    assert "dtshd" in core.NATIVE_MEDIA_FORMATS and ",rm," in core.NATIVE_MEDIA_FORMATS
    assert episode_audio._DELAY.search("Show_DELAY_-24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY -24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY-24ms.mka")[1] == "-24"
    assert episode_audio._DELAY.search("Show DELAY +120 ms.mka")[1] == "+120"
    assert episode_audio._DELAY.search("Show_DELAY_0ms.mka")[1] == "0"


def test_retirement_archive_covered_normalizes_backslashes(tmp_path):
    zip_path = tmp_path / "subs.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr(r"Sub\01.chs.srt", "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    asset = {"path": str(zip_path), "relative": "subs.zip", "transfer_id": "t1"}
    col = {"id": "c1"}
    # Register a done bundle receipt for the zip so _archive_covered checks normalized member paths.
    from backend.media.cleanup import _receipt

    _receipt(
        tmp_path,
        "c1",
        "bundle-v2:" + core.token([str(zip_path), core.stamp(zip_path), "t1"]),
        {"items": [{"label": "Sub/01.chs.srt", "path": str(tmp_path / "x.srt")}], "issues": []},
        "done",
    )
    dst_sub = tmp_path / "x.srt"
    dst_sub.write_text("hi", encoding="utf-8")
    plan = {
        "files": [
            {
                "source": str(dst_sub),
                "destination": str(dst_sub),
                "kind": "subtitle",
                "mode": "existing",
            }
        ]
    }
    assert (
        retirement._archive_covered(
            tmp_path, col, "t1", asset, plan, {"covered": {}, "outputs": {}}
        )
        == core.stamp(zip_path)
    )


# --- 3. Recognition, Subtitles, OpenSubtitles, Season Pack ------------------------------


def test_bd_structure_fixes():
    assert bd_structure.number("1十") == 10
    assert bd_structure.number("2十3") == 23

    t0 = time.monotonic()
    assert bd_structure._extra_directory.fullmatch("extra" + "1" * 35 + "!") is None
    assert (time.monotonic() - t0) < 0.5

    assert not bd_structure.bonus_material("Overlord IV - 01.mkv", 4, {"title": "Overlord"})
    assert bd_structure.bonus_material("Overlord [IV - 01].mkv", 4, {"title": "Overlord"})
    assert bd_structure.bonus_material("IV - 01.mkv", 4, {"title": "Overlord"})

    show = {"title": "Show"}
    assert bd_structure.bonus_material("Show S01E01 - Opening (Clean).mkv", 1, show)
    assert bd_structure.bonus_material("Show S01E01 - Preview of Next Episode.mkv", 1, show)
    assert bd_structure.bonus_material("Show S01E01 - Interview with the Cast.mkv", 1, show)
    assert not bd_structure.bonus_material("Show S01E01 - The Interview.mkv", 1, show)
    assert not bd_structure.bonus_material("Show S01E01 - The Ending.mkv", 1, show)
    assert not bd_structure.bonus_material("[G] Show [01] - The Interview.mkv", 1, show)


def test_subtitles_language_and_utf16_decoding():
    assert subtitles.language("Walpurgisnacht.eng.srt") == "en"
    assert subtitles.language("CHS_CHT/01.cht.ass") == "zh-Hant"
    assert subtitles.language("CHS/01.ass") == "zh-Hans"
    assert subtitles.language("ze") == "zh"

    for enc in ("utf-16-le", "utf-16-be"):
        blob = "1\n00:00:01,000 --> 00:00:03,000\n你好世界\n".encode(enc)
        info = subtitles.inspect_text("01.chs.srt", blob)
        assert info["language"] == "zh-Hans"
        assert info["end"] == 3.0


def test_release_assets_manual_extra_override_and_isolation():
    col = {
        "work": {"kind": "tv", "title": "Show"},
        "targets": [{"season": 1, "episode": 1, "key": "S01E01"}],
        "policy": {"season_pack": True},
        "order": "aired",
    }
    main = Path("Main/01.mkv")
    sp = Path("SPs/01.mkv")
    # Regular main episode must NOT be claimed by SPs/01.chs.srt
    assert release_assets.association("SPs/01.chs.srt", [(main, "S01E01", "Main/01.mkv")], col) is None
    # Manually overridden extra-named video DOES receive its companion subtitle
    assert (
        release_assets.association("SPs/01.chs.srt", [(sp, "S01E01", "SPs/01.mkv")], col)
        == sp
    )


def test_season_pack_fixes():
    col = {
        "policy": {"season_pack": True},
        "work": {"title": "Blue Box", "kind": "tv"},
        "targets": [
            {"key": f"S01E{i:02d}", "season": 1, "episode": i} for i in range(1, 13)
        ],
    }
    assert season_pack.status("[G] Blue Box [EP 01 - EP 12] [1080p]", col) == "season"
    assert season_pack.status("[G] Blue Box [4x3] Complete [BDRip]", col) == "season"
    assert season_pack.status("[G] Blue Box - 01 [1080p]", col) == "incompatible"
    assert season_pack.status("[G] Show Vol.1-6 - 01 [1080p]", col) == "incompatible"

    ova = {
        "policy": {"season_pack": True},
        "work": {"title": "Hellsing Ultimate", "kind": "tv"},
        "targets": [
            {"key": "S01E01", "season": 1, "episode": 1},
            {"key": "S01E02", "season": 1, "episode": 2},
        ],
    }
    assert season_pack.needs_specials(
        ["[G] Hellsing Ultimate OVA 01.mkv", "[G] Hellsing Ultimate - OVA02.mkv"], ova
    )
    iso = {
        **ova,
        "decisions": {"mappings": {"t1:Alpha.mkv": ["S01E01"], "t1:Beta.mkv": ["S01E02"]}},
    }
    assert season_pack.manifest_status(["Alpha.mkv", "Beta.mkv"], iso, transfer_id="t1") == "season"
    assert season_pack.manifest_status(["Alpha.mkv", "Beta.mkv"], iso, transfer_id="t2") != "season"


def test_opensubtitles_vip_base_url_and_token_eviction(monkeypatch):
    assert network._os_base_url("vip-api.opensubtitles.com") == "https://vip-api.opensubtitles.com/api/v1/"
    assert network._os_base_url("https://evil.invalid/api/v1/") == network.OS_API

    network._os_tokens.clear()
    cfg = {
        "opensubtitles_key": "k",
        "opensubtitles_username": "u",
        "opensubtitles_password": "p",
    }
    calls = []

    def fake_json(method, path, config, *, session_token=None, base_url=None, **kw):
        calls.append((path, base_url, session_token))
        if path == "login":
            if len(calls) == 1:
                return {"token": "tok-1", "base_url": "vip-api.opensubtitles.com"}
            raise core.MediaError("SUBTITLE_AUTH", "relogin failed")
        return {"link": "https://dl.opensubtitles.com/file"}

    monkeypatch.setattr(network, "_os_json", fake_json)
    tok, base = network._os_session_info(cfg)
    assert tok == "tok-1" and base == "https://vip-api.opensubtitles.com/api/v1/"
    with pytest.raises(core.MediaError):
        network._os_session_info(cfg, rejected="tok-1")
    # Dead token must have been evicted even though re-login failed.
    assert network._os_tokens == {}


def test_pack_review_respects_specials_as_episodes():
    col = {
        "work": {"title": "Hellsing Ultimate", "kind": "tv"},
        "targets": [{"key": "S01E01", "season": 1, "episode": 1}],
        "specials_as_episodes": True,
    }
    assert pack_review._review_reason("Hellsing.zip", "Hellsing OVA 01.chs.ass", col) == ""


# --- 4. Transfers, Torrents, Sources, Controls ------------------------------------------


def test_magnet_rejects_newline_injection():
    bad = "magnet:?xt=urn:btih:" + "a" * 40 + "\nhttp://169.254.169.254/secret"
    with pytest.raises(torrents.TransferError) as exc:
        torrents.magnet_payload(bad)
    assert exc.value.code == "INVALID_MAGNET"


def test_sources_xml_utf16_nyaa_empty_dmhy_date_and_apikey_strip():
    xml_u16 = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a [<!ENTITY x "1">]><rss><channel></channel></rss>'.encode(
        "utf-16"
    )
    with pytest.raises(torrents.TransferError) as exc:
        sources.parse_feed(xml_u16, "nyaa", {})
    assert exc.value.code == "PARSE_FAILED"

    assert sources.parse_history(b"<html><body><h3>No results found</h3></body></html>", "nyaa", {}) == ([], False)
    assert sources.parse_history(b'<table class id="topic_list"><tr><td><a rel href>x</a></td></tr></table>', "dmhy", {}) == ([], False)

    dmhy_html = (
        '<table id="topic_list"><tr>'
        '<td><span style="display:none">2024/5/9 8:30</span>2024/05/09</td>'
        '<td>cat</td>'
        '<td><a href="/topics/view/99">[VCB-Studio] Show [1080p]</a></td>'
        '<td><a href="magnet:?xt=urn:btih:' + "c" * 40 + '">m</a></td>'
        '<td>2.0GB</td><td>5</td></tr></table>'
    ).encode("utf-8")
    items, _ = sources.parse_history(dmhy_html, "dmhy", {})
    assert len(items) == 1 and items[0]["published"].startswith("2024-05-09T08:30:00")

    cleaned = sources.safe_link(
        "u2",
        "http://prowlarr:9696/1/download?apikey=MYSECRET&file=abc",
        {"prowlarr_url": "http://prowlarr:9696"},
    )
    assert "MYSECRET" not in cleaned and "file=abc" in cleaned


def test_controls_summary_excludes_retired_when_active_exists():
    result = controls.summary(
        [
            {"status": "retired", "completed": 1000, "total": 1000},
            {"status": "downloading", "completed": 400, "total": 1000},
        ]
    )
    assert result["count"] == 1
    assert result["completed_bytes"] == 400
    assert result["fraction"] == pytest.approx(0.4)


def test_published_files_missing_false_when_library_unmounted(tmp_path):
    data = tmp_path / "state"
    tv = tmp_path / "tv"
    tv.mkdir()
    library_roots.ensure_root(data, tv)
    # Simulate unmounted volume by removing marker
    (tv / library_roots.MARKER).unlink()
    col = {
        "id": "c-missing",
        "work": {"kind": "tv", "title": "Show"},
        "targets": [{"key": "S01E01", "season": 1, "episode": 1}],
    }
    cfg = {"mode": "live", "tv_root": str(tv)}
    assert service._published_files_missing(data, cfg, col) is False


# --- 5. Catalog, Scheduler, Bangumi Index -----------------------------------------------


def test_catalog_safe_redirect_strips_cross_host_auth():
    handler = common._SafeAuthRedirectHandler()
    req = Request("https://api.themoviedb.org/3/tv/1", headers={"Authorization": "Bearer secret"})
    cross = handler.redirect_request(req, None, 302, "Found", {}, "https://evil.invalid/x")
    assert "Authorization" not in cross.headers and "Authorization" not in cross.unredirected_hdrs
    same = handler.redirect_request(req, None, 302, "Found", {}, "https://api.themoviedb.org/3/tv/2")
    assert same.get_header("Authorization") == "Bearer secret"


def test_catalog_metadata_tvdb_nulls_movie_date_and_zero_query(monkeypatch):
    row = metadata.metadata_row(
        "tvdb",
        "movie",
        {
            "id": "movie-77",
            "name": "Movie",
            "year": "2024",
            "releaseDate": "2024-07-19",
            "remoteIds": None,
            "seasons": None,
            "aliases": None,
        },
    )
    assert row["date"] == "2024-07-19" and row["year"] == 2024

    called = []
    monkeypatch.setattr(
        metadata,
        "tmdb",
        lambda cfg, path, **p: (called.append((path, p)), {"results": [], "total_pages": 0})[1],
    )
    res = metadata.search_page({"mode": "live"}, "tmdb", "00", kind="tv")
    assert res["items"] == [] and called[0][0] == "/search/tv"

    # TVDB empty episodes page must terminate cleanly even when links.next is truthy.
    monkeypatch.setattr(
        metadata,
        "get_work",
        lambda *a, **k: {"orders": ["aired"], "source_id": "10", "title": "X", "date": ""},
    )
    monkeypatch.setattr(
        metadata,
        "tvdb",
        lambda *a, **k: {"data": {"episodes": []}, "links": {"next": "http://loop"}},
    )
    assert metadata.get_episodes({"mode": "live"}, "tvdb", "tv", "10", "aired") == []


def test_catalog_discovery_subject_bounds_and_malformed_dates():
    with pytest.raises(common.CatalogError) as exc:
        discovery.subject(".", {"mode": "demo"}, 10**25)
    assert exc.value.status == 422


def test_bangumi_wiki_fields_and_bundled_index_clean():
    fields = build_bangumi_index._wiki_fields("|中文名=演示\n|别名={\n}\n|话数=12\n")
    alias = next(f for f in fields if f["key"] == "别名")
    assert alias["value"] == []

    db_path = ROOT / "backend" / "catalog" / "data" / "bangumi.sqlite3"
    con = sqlite3.connect(db_path)
    try:
        for (blob,) in con.execute("SELECT cards FROM years"):
            for card in json.loads(gzip.decompress(blob).decode("utf-8")):
                assert "{" not in (card.get("aliases") or [])
    finally:
        con.close()


def test_scheduler_health_states(tmp_path):
    class FakeLib:
        folder = tmp_path

    sched = scheduler.RefreshSchedule(FakeLib(), "demo")
    assert sched.health() == "disabled"
    sched.failures = 3
    # Simulate an alive thread
    class AliveThread:
        def is_alive(self):
            return True

    sched.thread = AliveThread()
    assert sched.health() == "failing"
    sched.failures = 0
    assert sched.health() == "running"
