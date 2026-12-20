"""追番、订阅和转存场景共用的离线样本与环境。"""

import os
import shutil
from pathlib import Path

import pytest

from backend.app import create_app
from backend.media import ledger, publish, workflow
from backend.media.core import MediaError, stamp, token
from backend.settings import defaults
from backend.transfers.demo import _write_mkv_variant

KEYS = ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"]
SEASON = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
    "order": "aired",
    "keys": KEYS,
}
FEED = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
}
SUBSCRIPTION = {**SEASON, "feeds": [FEED]}


SAMPLE_MKV = Path(__file__).resolve().parents[1] / "backend" / "media" / "fixtures" / "sample.mkv"


def _fake_probe(path, _config):
    """Lightweight ffprobe substitute used only when real ffprobe is unavailable."""
    p = Path(path)
    if not p.is_file():
        raise MediaError("FILE_UNAVAILABLE", "file missing")
    return {
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "ffv1",
                "width": 64,
                "height": 36,
            }
        ],
        "chapters": [],
        "format": {
            "filename": str(p),
            "format_name": "matroska,webm",
            "duration": "4.000000",
            "size": str(p.stat().st_size),
        },
    }


def _ffprobe_available() -> bool:
    configured = os.environ.get("FFPROBE_PATH", "").strip()
    if configured and Path(configured).is_file():
        return True
    return bool(shutil.which("ffprobe"))


@pytest.fixture(autouse=True)
def _ensure_probe_when_ffprobe_missing(monkeypatch):
    """Ensure tests pass without FFPROBE_PATH while using real ffprobe whenever available."""
    if not _ffprobe_available():
        monkeypatch.setattr(workflow, "probe", _fake_probe)
        monkeypatch.setattr(publish, "probe", _fake_probe, raising=False)


def _demo_config(tmp_path: Path, **overrides) -> dict:
    dl = tmp_path / "downloads"
    tv = tmp_path / "tv"
    movies = tmp_path / "movies"
    fonts = tmp_path / "fonts"
    for folder in (dl, tv, movies, fonts):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = defaults(tmp_path, "demo")
    cfg.update(
        mode="demo",
        download_root=str(dl),
        tv_root=str(tv),
        movie_root=str(movies),
        font_root=str(fonts),
        **overrides,
    )
    return cfg


def revision_files(data_dir, cfg):
    downloads = data_dir / "downloads"
    downloads.mkdir(parents=True)
    dst = Path(cfg["tv_root"]) / "Show" / "Season 01" / "Show - S01E02.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    v1, v2 = downloads / "ep02_v1.mkv", downloads / "ep02_v2.mkv"
    _write_mkv_variant(SAMPLE_MKV, v1, 1)
    _write_mkv_variant(SAMPLE_MKV, dst, 1)
    _write_mkv_variant(SAMPLE_MKV, v2, 2)
    return dst, v1, v2


def record_web_v1(db, src, dst, *, now=None):
    db.execute(
        "INSERT INTO writes(dest, source, identity, phase) VALUES(?,?,?,'done')",
        (publish._path_key(dst), str(src), token(stamp(dst))),
    )
    db.execute(
        "INSERT INTO published(collection, target, source, dest) VALUES('c1','S01E02',?,?)",
        (str(src), str(dst)),
    )
    return ledger.record_installed_version(
        db, "c1", "S01E02", source=str(src), dest=str(dst),
        tier="web", revision=1, release_group="喵萌奶茶屋", now=now,
    )


def _make_demo_app(tmp_path: Path, clock=None):
    base_dir = tmp_path / "state"
    app = create_app(data_dir=base_dir, mode="demo", start_worker=False, clock=clock)
    return app, app.state.data_dir


def _work(source_id="900001", kind="tv", provider="tmdb"):
    return {
        "provider": provider,
        "kind": kind,
        "source_id": source_id,
        "title": "星轨档案",
        "original_title": "Hoshi Archive",
        "year": "2023",
    }


def _targets(season=1, start=1, end=12):
    return [
        {
            "key": f"S{season:02d}E{n:02d}",
            "season": season,
            "episode": n,
            "title": f"Ep {n}",
        }
        for n in range(start, end + 1)
    ]
