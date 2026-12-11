"""Configurable TV show / movie folders and video file names."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import apply_plan, build_plan
from backend.media import layout_migration as layout
from backend.media.core import MediaError, plex_path
from backend.media.naming import (
    DEFAULT_EPISODE_TEMPLATE,
    DEFAULT_MOVIE_TEMPLATE,
    LEGACY_NAMING,
    Naming,
    configured_naming,
    episode_stem,
    movie_stem,
    preview_movie_naming,
    preview_naming,
    show_naming,
)
from backend.media.subtitles import database
from backend.settings import defaults
from tests.test_layout_migration import saved  # noqa: F401  (fixture)
from tests.test_media import MOVIE as SAMPLE_MKV
from tests.test_media import (
    SRT,
    library,  # noqa: F401  (fixture)
)

WORK = {
    "kind": "tv",
    "provider": "tmdb",
    "source_id": "900001",
    "title": "星轨档案",
    "year": 2023,
}
MOVIE_WORK = {
    "kind": "movie",
    "provider": "tmdb",
    "source_id": "900002",
    "title": "星轨档案 剧场版",
    "original_title": "Hoshi no Kiroku: The Movie",
    "year": 2025,
}
EPISODE = [{"season": 1, "episode": 3, "title": "初次观测"}]
MOVIE_TARGET = [{"key": "movie", "title": "星轨档案 剧场版"}]
SCREENSHOT_STYLE = (
    "{{title}}{% if year %} ({{year}}){% endif %} - {{season_episode}}"
    "{% if episode %} - 第 {{episode}} 集{% endif %}"
)
MOVIE_YEAR_ID_STYLE = (
    "{{title}}{% if year %} ({{year}}){% endif %}"
    "{% if tmdbid %} {tmdb-{{tmdbid}}}{% endif %}"
)


def test_settings_default_to_title_only_folder_and_original_episode_name(tmp_path):
    config = defaults(tmp_path, "demo")
    assert config["tv_folder_format"] == "title"
    assert config["tv_episode_template"] == DEFAULT_EPISODE_TEMPLATE
    assert config["movie_folder_format"] == "title"
    assert config["movie_file_template"] == DEFAULT_MOVIE_TEMPLATE
    naming = configured_naming(config)
    assert plex_path("TV", WORK, EPISODE, ".mkv", naming) == Path(
        "TV/星轨档案/S01/S01E03 - 星轨档案 (2023).mkv"
    )
    assert plex_path("Movies", MOVIE_WORK, MOVIE_TARGET, ".mkv", naming) == Path(
        "Movies/星轨档案 剧场版/星轨档案 剧场版.mkv"
    )
    # Callers without these settings keep the original layout.
    assert configured_naming({}) == LEGACY_NAMING
    assert plex_path("TV", WORK, EPISODE, ".mkv") == Path(
        "TV/星轨档案 (2023) {tmdb-900001}/S01/S01E03 - 星轨档案 (2023).mkv"
    )
    assert plex_path("Movies", MOVIE_WORK, MOVIE_TARGET, ".mkv") == Path(
        "Movies/星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版 (2025).mkv"
    )


@pytest.mark.parametrize(
    "folder_format,year,folder",
    [
        ("title", 2023, "星轨档案"),
        ("title_year", 2023, "星轨档案 (2023)"),
        ("title_year", None, "星轨档案"),
        ("title_year_id", 2023, "星轨档案 (2023) {tmdb-900001}"),
    ],
)
def test_folder_formats(folder_format, year, folder):
    work = {**WORK, "year": year}
    path = plex_path("TV", work, EPISODE, ".MKV", Naming(folder_format, "{{season_episode}}"))
    assert path == Path("TV", folder, "S01", "S01E03.mkv")


def test_episode_template_variables_and_merged_episodes():
    template = (
        "{{season_episode}} {{original_title}} {{tmdbid}} "
        "S{{ '%02d'|format(season|int) }}E{{ '%02d'|format(episode) }}"
        "-{{end_episode}}{% if episode_title %} {{episode_title|upper}}{% endif %}"
    )
    merged = [
        {"season": 1, "episode": 2, "title": "b"},
        {"season": 1, "episode": 1, "title": "a/b"},
    ]
    assert (
        episode_stem({**WORK, "original_title": "Hoshi"}, merged, template)
        == "S01E01-E02 Hoshi 900001 S01E01-2 A_B"
    )
    assert episode_stem(WORK, EPISODE, SCREENSHOT_STYLE) == (
        "星轨档案 (2023) - S01E03 - 第 3 集"
    )


def test_long_titles_are_shortened_before_the_episode_number():
    long_work = {**WORK, "title": "長" * 120}
    stem = episode_stem(
        long_work, EPISODE, "{{title}} {{original_title}} - {{season_episode}}"
    )
    assert stem.endswith(" - S01E03") and 190 < len(stem.encode()) <= 200
    # The original template keeps exactly the length it always had.
    original = plex_path("TV", long_work, EPISODE, ".mkv")
    assert original.name == "S01E03 - " + "長" * 56 + " (2023).mkv"


def test_preview_lists_examples_for_the_settings_page():
    examples = preview_naming("title", SCREENSHOT_STYLE)
    assert examples[0] == "星轨档案/S01/星轨档案 (2023) - S01E03 - 第 3 集.mkv"
    assert "星轨档案/S01/星轨档案 (2023) - S01E01-E02 - 第 1 集.mkv" in examples


@pytest.mark.parametrize(
    "template,message",
    [
        ("{{title}}", "季集编号"),
        (
            "{{title}} S{{ '%02d'|format(season) }}E{{ '%02d'|format(episode) }}",
            "S01E01-E02",
        ),
        ("{{title}}/S{{season}}/{{season_episode}}", "不能包含 /"),
        ("{{season_episode}}{{fileExt}}", "扩展名会自动加上"),
        ("{{season_episode}}{% if part %}-{{part}}{% endif %}", "未知变量 part"),
        ("{% for c in title %}{{c}}{% endfor %}{{season_episode}}", "只支持"),
        ("{{ title.__class__ }}{{season_episode}}", "只支持"),
        ("{{ range(9) }}{{season_episode}}", "只支持"),
        ("{{season_episode}}{{ title|center(99999) }}", "不支持过滤器 center"),
        ("{{season_episode}}{{ '%09999d'|format(1) }}", "宽度"),
        ("{{season_episode", "语法错误"),
        ("   ", "不能为空"),
        ("{{season_episode}}" + "x" * 600, "不能超过"),
    ],
)
def test_unusable_templates_are_rejected(template, message):
    with pytest.raises(MediaError, match=message):
        preview_naming("title", template)


def _core_db(data, *works):
    with sqlite3.connect(Path(data) / "library.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS collections(id TEXT, work TEXT)")
        db.executemany(
            "INSERT INTO collections VALUES(?,?)",
            [(cid, json.dumps(work)) for cid, work in works],
        )


def _published(data, cid, *dests):
    with database(data) as db:
        db.executemany(
            "INSERT INTO published VALUES(?,?,?,?)",
            [(cid, f"S01E{n:02d}", f"src-{cid}-{n}", str(d)) for n, d in enumerate(dests, 1)],
        )


def test_show_folder_already_in_use_is_kept(tmp_path):
    root = (tmp_path / "TV").resolve()
    config = {"tv_folder_format": "title", "tv_episode_template": DEFAULT_EPISODE_TEMPLATE}
    order = {"id": "c1", "work": WORK}
    assert show_naming(tmp_path, config, order, root).folder == "星轨档案"

    legacy = root / "星轨档案 (2023) {tmdb-900001}"
    _published(tmp_path, "c1", legacy / "S01/S01E01 - 星轨档案 (2023).mkv")
    assert show_naming(tmp_path, config, order, root).folder == legacy.name

    # Another order for the same work (season 2, or a tracking subscription).
    _core_db(tmp_path, ("c1", WORK))
    sequel = {"id": "c2", "work": {**WORK, "provider": "tvdb", "source_id": "5", "external_ids": {"tmdb": 900001}}}
    assert show_naming(tmp_path, config, sequel, root).folder == legacy.name


def test_folder_named_with_the_provider_id_is_reused(tmp_path):
    root = (tmp_path / "TV").resolve()
    (root / "星轨档案 (2023) {tmdb-900001}" / "S01" / "Other").mkdir(parents=True)
    config = {"tv_folder_format": "title"}
    naming = show_naming(tmp_path, config, {"id": "c1", "work": WORK}, root)
    assert naming.folder == "星轨档案 (2023) {tmdb-900001}"


def test_same_title_of_another_work_gets_the_year_then_the_id(tmp_path):
    root = (tmp_path / "TV").resolve()
    remake = {**WORK, "source_id": "777", "year": 2019}
    _core_db(tmp_path, ("old", WORK), ("older", {**WORK, "source_id": "778", "year": 2019}))
    _published(tmp_path, "old", root / "星轨档案/S01/S01E01 - 星轨档案 (2023).mkv")
    config = {"tv_folder_format": "title"}
    naming = show_naming(tmp_path, config, {"id": "new", "work": remake}, root)
    assert naming.folder == "星轨档案 (2019)"
    _published(tmp_path, "older", root / "星轨档案 (2019)/S01/S01E01 - x.mkv")
    naming = show_naming(tmp_path, config, {"id": "new", "work": remake}, root)
    assert naming.folder == "星轨档案 (2019) {tmdb-777}"


def test_published_episodes_keep_their_names_when_settings_change(library):  # noqa: F811 — library 是从 test_media 导入的夹具
    data, cfg, collection, video = library
    first = video(1, ".chs.srt")
    plan = build_plan(data, cfg, collection, [first])
    assert not apply_plan(data, cfg, collection, plan)["issues"]
    old = Path(plan["rows"][0]["destination"])
    assert old.parent.parent.name == "星轨档案 (2023) {tmdb-900001}"

    renamed = {
        **cfg,
        "tv_folder_format": "title",
        "tv_episode_template": "{{title}} - {{season_episode}}",
    }
    second = video(2, ".chs.srt")
    plan = build_plan(data, renamed, collection, [first, second])
    rows = {r["key"]: r for r in plan["rows"]}
    assert rows["S01E01"]["destination"] == str(old)
    assert rows["S01E01"]["published"]
    # A new episode of a show already in the library joins its folder.
    assert rows["S01E02"]["destination"] == str(old.parent / "星轨档案 - S01E02.mkv")
    assert not apply_plan(data, renamed, collection, plan)["issues"]
    assert sorted(p.name for p in old.parent.glob("*.mkv")) == [
        "S01E01 - 星轨档案 (2023).mkv",
        "星轨档案 - S01E02.mkv",
    ]


def test_new_show_uses_the_configured_names(library):  # noqa: F811 — library 是从 test_media 导入的夹具
    data, cfg, collection, video = library
    cfg = {**cfg, "tv_folder_format": "title", "tv_episode_template": SCREENSHOT_STYLE}
    plan = build_plan(data, cfg, collection, [video(1, ".chs.srt")])
    dest = Path(plan["rows"][0]["destination"])
    assert dest == Path(cfg["tv_root"]).resolve() / "星轨档案/S01/星轨档案 (2023) - S01E01 - 第 1 集.mkv"
    assert not apply_plan(data, cfg, collection, plan)["issues"]
    assert dest.is_file()


def test_legacy_layout_migrates_to_the_configured_episode_name(saved):  # noqa: F811
    (data, cfg, collection), show, register = saved
    _, first = register("Season 01/Dr. Show (2024) - S01E01.mkv", "S01E01")
    _, sub = register("Season 01/Dr. Show (2024) - S01E01.zh.srt")
    cfg = {**cfg, "tv_folder_format": "title", "tv_episode_template": "{{title}} {{season_episode}}"}
    moved = {
        Path(f["old"]): Path(f["new"])
        for f in layout.migrate_layout(data, cfg, collection, apply=True)["files"]
    }
    # The show keeps its folder; only the episode names follow the template.
    assert moved == {
        first: show / "S01/Dr. Show S01E01.mkv",
        sub: show / "S01/Dr. Show S01E01.zh.srt",
    }


def test_settings_api_validates_and_previews_naming(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        body = client.get("/api/settings").json()
        assert body["tv_folder_format"] == "title"
        assert body["default_episode_template"] == DEFAULT_EPISODE_TEMPLATE

        preview = client.post(
            "/api/settings/naming-preview",
            json={"tv_folder_format": "title_year", "tv_episode_template": SCREENSHOT_STYLE},
        ).json()
        assert preview["ok"] and preview["examples"][0].startswith("星轨档案 (2023)/S01/")
        failed = client.post(
            "/api/settings/naming-preview",
            json={"tv_folder_format": "title", "tv_episode_template": "{{title}}"},
        ).json()
        assert not failed["ok"] and "季集编号" in failed["message"]

        rejected = client.put("/api/settings", json={"tv_episode_template": "{{title}}"})
        assert rejected.status_code == 422 and "季集编号" in rejected.json()["detail"]
        assert client.put("/api/settings", json={"tv_folder_format": "nope"}).status_code == 422
        saved_settings = client.put(
            "/api/settings",
            json={"tv_folder_format": "title_year_id", "tv_episode_template": f"  {SCREENSHOT_STYLE} "},
        )
        assert saved_settings.status_code == 200, saved_settings.text
        assert saved_settings.json()["tv_episode_template"] == SCREENSHOT_STYLE
        assert client.app.state.library.config()["tv_folder_format"] == "title_year_id"


@pytest.mark.parametrize(
    "folder_format,year,folder",
    [
        ("title", 2025, "星轨档案 剧场版"),
        ("title_year", 2025, "星轨档案 剧场版 (2025)"),
        ("title_year", None, "星轨档案 剧场版"),
        ("title_year_id", 2025, "星轨档案 剧场版 (2025) {tmdb-900002}"),
    ],
)
def test_movie_folder_formats(folder_format, year, folder):
    work = {**MOVIE_WORK, "year": year}
    naming = Naming("title", DEFAULT_EPISODE_TEMPLATE, folder_format, "{{title}}")
    path = plex_path("Movies", work, MOVIE_TARGET, ".MKV", naming)
    assert path == Path("Movies", folder, "星轨档案 剧场版.mkv")


def test_movie_template_variables_and_long_title_truncation():
    assert (
        movie_stem(MOVIE_WORK, "{{title}} - {{original_title}} ({{year}}) {{tmdbid}}")
        == "星轨档案 剧场版 - Hoshi no Kiroku_ The Movie (2025) 900002"
    )
    assert movie_stem(MOVIE_WORK, MOVIE_YEAR_ID_STYLE) == (
        "星轨档案 剧场版 (2025) {tmdb-900002}"
    )
    long_movie = {**MOVIE_WORK, "title": "長" * 120}
    stem = movie_stem(long_movie, "{{title}} {{original_title}} ({{year}})")
    assert stem.endswith(" (2025)") and 180 < len(stem.encode()) <= 200


def test_movie_preview_lists_examples_and_rejects_unusable_templates():
    examples = preview_movie_naming("title", DEFAULT_MOVIE_TEMPLATE)
    assert examples == [
        "星轨档案 剧场版/星轨档案 剧场版.mkv",
        "白银航路 剧场版/白银航路 剧场版.mkv",
    ]
    custom = preview_movie_naming("title_year_id", MOVIE_YEAR_ID_STYLE)
    assert custom == [
        "星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版 (2025) {tmdb-900002}.mkv",
        "白银航路 剧场版/白银航路 剧场版.mkv",
    ]
    with pytest.raises(MediaError, match="电影文件夹格式无效"):
        preview_movie_naming("nope", "{{title}}")


@pytest.mark.parametrize(
    "template,message",
    [
        ("   ", "不能为空"),
        ("{{year}}", "结果为空"),
        ("{{tmdbid}}", "结果为空"),
        ("movie", "相同的文件名"),
        ("film ({{year}})", "相同的文件名"),
        ("{{title}}/{{title}}", "电影文件夹"),
        ("{{title}}{{fileExt}}", "扩展名会自动加上"),
        ("{{season_episode}} - {{title}}", "未知变量 season_episode"),
        ("{% for c in title %}{{c}}{% endfor %}", "只支持"),
        ("{{ title|center(99999) }}", "不支持过滤器 center"),
        ("{{title", "语法错误"),
        ("{{title}}" + "x" * 600, "不能超过"),
    ],
)
def test_unusable_movie_templates_are_rejected(template, message):
    with pytest.raises(MediaError, match=message):
        preview_movie_naming("title", template)


def test_movie_folder_reuse_and_collision_fallback(tmp_path):
    root = (tmp_path / "Movies").resolve()
    config = {"movie_folder_format": "title", "movie_file_template": DEFAULT_MOVIE_TEMPLATE}
    order = {"id": "m1", "work": MOVIE_WORK}
    assert show_naming(tmp_path, config, order, root).folder == "星轨档案 剧场版"

    # An existing folder named with the provider ID is reused.
    tagged = root / "星轨档案 剧场版 (2025) {tmdb-900002}"
    tagged.mkdir(parents=True)
    assert show_naming(tmp_path, config, order, root).folder == tagged.name
    tagged.rmdir()

    # Already-published movie folder is kept for this collection and sibling orders.
    with database(tmp_path) as db:
        db.execute(
            "INSERT INTO published VALUES(?,?,?,?)",
            ("m1", "movie", "src-m1", str(tagged / "星轨档案 剧场版 (2025).mkv")),
        )
    assert show_naming(tmp_path, config, order, root).folder == tagged.name
    _core_db(tmp_path, ("m1", MOVIE_WORK))
    sibling = {
        "id": "m2",
        "work": {
            **MOVIE_WORK,
            "provider": "tvdb",
            "source_id": "810002",
            "external_ids": {"tmdb": 900002},
        },
    }
    assert show_naming(tmp_path, config, sibling, root).folder == tagged.name

    # Different movie with the same title gets year, then provider ID.
    other1 = {**MOVIE_WORK, "source_id": "777", "year": 2019}
    other2 = {**MOVIE_WORK, "source_id": "778", "year": 2019}
    _core_db(tmp_path, ("o1", {**MOVIE_WORK, "source_id": "776", "year": 2021}), ("o2", other2))
    with database(tmp_path) as db:
        db.execute(
            "INSERT INTO published VALUES(?,?,?,?)",
            ("o1", "movie", "src-o1", str(root / "星轨档案 剧场版/星轨档案 剧场版.mkv")),
        )
    assert show_naming(tmp_path, config, {"id": "new", "work": other1}, root).folder == (
        "星轨档案 剧场版 (2019)"
    )
    with database(tmp_path) as db:
        db.execute(
            "INSERT INTO published VALUES(?,?,?,?)",
            ("o2", "movie", "src-o2", str(root / "星轨档案 剧场版 (2019)/x.mkv")),
        )
    assert show_naming(tmp_path, config, {"id": "new", "work": other1}, root).folder == (
        "星轨档案 剧场版 (2019) {tmdb-777}"
    )


def _movie_fixture(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    config = {
        "mode": "demo",
        "download_root": str(downloads),
        "tv_root": str(tmp_path / "TV"),
        "movie_root": str(tmp_path / "Movies"),
        "publish_mode": "auto",
    }
    collection = {
        "id": "m1",
        "work": MOVIE_WORK,
        "order": "aired",
        "policy": {},
        "targets": list(MOVIE_TARGET),
    }
    video = downloads / "[Orbit] 星轨档案 剧场版 [BD 1080p].mkv"
    shutil.copyfile(SAMPLE_MKV, video)
    video.with_name(video.stem + ".chs.full.srt").write_bytes(SRT)
    extra = downloads / "SPs/Trailer.mkv"
    extra.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SAMPLE_MKV, extra)
    assets = [
        {
            "path": str(video),
            "relative": str(video.relative_to(downloads)),
            "release": "Orbit 星轨档案 剧场版",
            "transfer_id": "torrent",
        },
        {
            "path": str(extra),
            "relative": str(extra.relative_to(downloads)).replace("\\", "/"),
            "release": "Orbit 星轨档案 剧场版",
            "transfer_id": "torrent",
        },
    ]
    return tmp_path, config, collection, assets


def test_new_movie_defaults_to_title_only_and_places_extras_together(tmp_path):
    data, cfg, collection, assets = _movie_fixture(tmp_path)
    cfg = {
        **cfg,
        "movie_folder_format": "title",
        "movie_file_template": DEFAULT_MOVIE_TEMPLATE,
    }
    plan = build_plan(data, cfg, collection, assets)
    dest = Path(plan["rows"][0]["destination"])
    movie_root = Path(cfg["movie_root"]).resolve()
    assert dest == movie_root / "星轨档案 剧场版/星轨档案 剧场版.mkv"
    assert not apply_plan(data, cfg, collection, plan)["issues"]
    assert dest.is_file()
    assert (movie_root / "星轨档案 剧场版/Other/Trailer.mkv").is_file()


def test_published_movie_keeps_its_name_when_settings_change(tmp_path):
    data, cfg, collection, assets = _movie_fixture(tmp_path)
    # Publish first under legacy layout (no movie naming keys in config).
    plan = build_plan(data, cfg, collection, assets[:1])
    assert not apply_plan(data, cfg, collection, plan)["issues"]
    old = Path(plan["rows"][0]["destination"])
    assert old == (
        Path(cfg["movie_root"]).resolve()
        / "星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版 (2025).mkv"
    )

    renamed = {
        **cfg,
        "movie_folder_format": "title",
        "movie_file_template": DEFAULT_MOVIE_TEMPLATE,
    }
    after = build_plan(data, renamed, collection, assets)
    assert after["rows"][0]["destination"] == str(old)
    assert after["rows"][0]["published"]
    # Extras added later still join the movie's existing folder.
    assert not apply_plan(data, renamed, collection, after)["issues"]
    assert (old.parent / "Other/Trailer.mkv").is_file()


def test_settings_api_validates_and_previews_movie_naming(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        body = client.get("/api/settings").json()
        assert body["movie_folder_format"] == "title"
        assert body["movie_file_template"] == DEFAULT_MOVIE_TEMPLATE
        assert body["default_movie_template"] == DEFAULT_MOVIE_TEMPLATE

        preview = client.post(
            "/api/settings/naming-preview",
            json={
                "kind": "movie",
                "movie_folder_format": "title_year",
                "movie_file_template": MOVIE_YEAR_ID_STYLE,
            },
        ).json()
        assert preview["ok"]
        assert preview["examples"][0] == (
            "星轨档案 剧场版 (2025)/星轨档案 剧场版 (2025) {tmdb-900002}.mkv"
        )
        # Also works without explicit `kind` when only movie fields are sent.
        inferred = client.post(
            "/api/settings/naming-preview",
            json={
                "movie_folder_format": "title",
                "movie_file_template": "{{title}}",
            },
        ).json()
        assert inferred["ok"] and inferred["examples"][0] == "星轨档案 剧场版/星轨档案 剧场版.mkv"

        failed = client.post(
            "/api/settings/naming-preview",
            json={
                "kind": "movie",
                "movie_folder_format": "title",
                "movie_file_template": "movie",
            },
        ).json()
        assert not failed["ok"] and "相同的文件名" in failed["message"]

        rejected = client.put("/api/settings", json={"movie_file_template": "movie"})
        assert rejected.status_code == 422 and "相同的文件名" in rejected.json()["detail"]
        assert (
            client.put("/api/settings", json={"movie_folder_format": "nope"}).status_code
            == 422
        )
        saved_settings = client.put(
            "/api/settings",
            json={
                "movie_folder_format": "title_year_id",
                "movie_file_template": f"  {MOVIE_YEAR_ID_STYLE} ",
            },
        )
        assert saved_settings.status_code == 200, saved_settings.text
        assert saved_settings.json()["movie_file_template"] == MOVIE_YEAR_ID_STYLE
        assert client.app.state.library.config()["movie_folder_format"] == "title_year_id"
