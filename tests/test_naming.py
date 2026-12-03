"""Configurable TV show folder and episode file names."""

import json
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
    LEGACY_NAMING,
    Naming,
    configured_naming,
    episode_stem,
    preview_naming,
    show_naming,
)
from backend.media.subtitles import database
from backend.settings import defaults
from tests.test_layout_migration import saved  # noqa: F401  (fixture)
from tests.test_media import library  # noqa: F401  (fixture)

WORK = {
    "kind": "tv",
    "provider": "tmdb",
    "source_id": "900001",
    "title": "星轨档案",
    "year": 2023,
}
EPISODE = [{"season": 1, "episode": 3, "title": "初次观测"}]
SCREENSHOT_STYLE = (
    "{{title}}{% if year %} ({{year}}){% endif %} - {{season_episode}}"
    "{% if episode %} - 第 {{episode}} 集{% endif %}"
)


def test_settings_default_to_title_only_folder_and_original_episode_name(tmp_path):
    config = defaults(tmp_path, "demo")
    assert config["tv_folder_format"] == "title"
    assert config["tv_episode_template"] == DEFAULT_EPISODE_TEMPLATE
    naming = configured_naming(config)
    assert plex_path("TV", WORK, EPISODE, ".mkv", naming) == Path(
        "TV/星轨档案/S01/S01E03 - 星轨档案 (2023).mkv"
    )
    # Callers without these settings keep the original layout.
    assert configured_naming({}) == LEGACY_NAMING
    assert plex_path("TV", WORK, EPISODE, ".mkv") == Path(
        "TV/星轨档案 (2023) {tmdb-900001}/S01/S01E03 - 星轨档案 (2023).mkv"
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


def test_published_episodes_keep_their_names_when_settings_change(library):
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


def test_new_show_uses_the_configured_names(library):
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
