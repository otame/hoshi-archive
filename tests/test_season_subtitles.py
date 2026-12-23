import base64
import io
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from rar_builder import rar5

from backend import media
from backend.app import create_app
from backend.media import network
from backend.media.subtitles import database, import_subtitles, pool
from backend.media.workflow import _collect_candidates, _select

pytestmark = pytest.mark.integration


def series(season=1):
    return {
        "id": "subtitle-test",
        "order": "aired",
        "work": {
            "kind": "tv",
            "title": "魔王2099",
            "original_title": "魔王2099",
            "romanized_titles": ["Maou 2099"],
        },
        "targets": [
            {"key": f"S{season:02d}E{i:02d}", "season": season, "episode": i}
            for i in range(1, 13)
        ],
    }


def episode(number):
    def mark(seconds):
        return f"00:{seconds // 60:02d}:{seconds % 60:02d},000"

    return "\n\n".join(
        f"{i}\n{mark(i * 25)} --> {mark(i * 25 + 2)}\n第{number}集的第{i}句对白。"
        for i in range(1, 51)
    ).encode()


def packed(prefix="Maou 2099 - ", files=None):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as z:
        for name, data in files or [
            (f"{prefix}{i:02d} [BD].srt", episode(i)) for i in range(1, 13)
        ]:
            z.writestr(name, data)
    return result.getvalue()


def test_public_keyword_search_and_one_simplified_attachment_cover_the_season(
    tmp_path, monkeypatch
):
    c = series()
    path = "https://bbs.acgrip.com/thread-12814-1-1.html"
    searches, downloads = [], []

    def get(url, *args):
        if "forum-37" in url:
            return b"<a class='xst' href='thread-92-1-1.html'>Other work</a>"
        if "search.php" in url:
            searches.append(parse_qs(urlsplit(url).query)["srchtxt"][0])
            return "<h3 class='xs3'><a href='forum.php?mod=viewthread&amp;tid=12814'>魔王 2099 / Maou 2099</a></h3>".encode()
        if url == path:
            return """<h1 id='thread_subject'>魔王 2099 / Maou 2099</h1>
            <a href='attachment.php?id=1'>全季繁體.7z</a>
            <a href='attachment.php?id=2'>魔王2099 SC.zip</a>
            <a href='attachment.php?id=3'>精修簡繁字幕.7z</a>""".encode()
        downloads.append(url)
        return packed()

    monkeypatch.setattr(network, "_read", get)
    for _ in range(2):
        result = media.complete_forum_season(tmp_path, c)
        assert result["season"] == {
            "matched": [t["key"] for t in c["targets"]],
            "unresolved": [],
        }
        assert result["issues"] == [] and len(result["items"]) == 12
        assert {m["language"] for m in result["items"]} == {"zh-Hans"}
    assert searches == ["魔王 2099|魔王2099|Maou 2099"] and downloads == [
        "https://bbs.acgrip.com/attachment.php?id=2"
    ]
    imported = pool(tmp_path, c)
    for t in c["targets"]:
        key = t["key"]

        def options(duration):
            return _collect_candidates(
                key,  # noqa: B023 — options 只在本轮迭代内调用
                Path(tmp_path) / (key + ".mkv"),  # noqa: B023 — 同上
                {},
                {"streams": [], "format": {"duration": duration}},
                imported,
                [tmp_path],
                {},
                c,
            )

        assert _select(options(1440), key, {}, {})["key"] == key
        assert _select(options(12), key, {}, {}) is None


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("抱歉，没有找到匹配结果", None),
        ("请先登录后才能继续浏览", "SUBTITLE_AUTH"),
        ("搜索功能已关闭", "FORUM_SEARCH_MESSAGE"),
    ],
)
def test_forum_notices_keep_the_reason(tmp_path, monkeypatch, message, code):
    def read(url, *_):
        if "search.php" in url:
            return f'<meta charset="utf-8"><div id="messagetext"><p>{message}</p></div>'.encode()
        return b"<html></html>"

    monkeypatch.setattr(network, "_read", read)
    result = network.search_forum(tmp_path, series())
    assert result["items"] == []
    assert result["issues"] == ([{"code": code, "message": message}] if code else [])


@pytest.mark.parametrize("http_quota", [False, True])
def test_forum_cooldown_is_shared_but_cached_titles_still_work(
    tmp_path, monkeypatch, http_quota
):
    now = 1000
    searches = []
    slept = []

    def sleep(seconds):
        nonlocal now
        slept.append(seconds)
        now += seconds

    monkeypatch.setattr(
        network, "time", SimpleNamespace(time=lambda: now, sleep=sleep)
    )

    def read(url, *_):
        if "forum-37-2" in url:
            return b"<a class='xst' href='thread-88-1-1.html'>Known show / Another title</a>"
        if "forum-37" in url:
            return b"<html></html>"
        searches.append(parse_qs(urlsplit(url).query)["srchtxt"][0])
        if len(searches) == 1:
            if http_quota:
                error = network.MediaError("SUBTITLE_QUOTA", "HTTP 429")
                error.delay = 120
                raise error
            return '<meta charset="utf-8"><div id="messagetext">您在 2 分钟内只能进行一次搜索</div>'.encode()
        return b"<h3 class='xs3'><a href='thread-42-1-1.html'>Other show</a></h3>"

    monkeypatch.setattr(network, "_read", read)
    network.search_forum(tmp_path, series(), page=2)
    first = network.search_forum(tmp_path, series())
    assert first["issues"][0]["code"] == (
        "SUBTITLE_QUOTA" if http_quota else "FORUM_SEARCH_LIMIT"
    )
    # A two-minute pause is too long to wait inside the request.
    assert len(searches) == 1 and not slept
    now += 100
    other = {"work": {"title": "Other show"}}
    waiting = network.search_forum(tmp_path, other)
    assert waiting["issues"] == [
        {"code": "FORUM_SEARCH_WAIT", "message": "论坛已要求暂停搜索，20 秒后可重试"}
    ]
    known = network.search_forum(tmp_path, {"work": {"title": "Another title"}})
    assert (
        known["items"][0]["url"].endswith("thread-88-1-1.html") and not known["issues"]
    )
    assert len(searches) == 1
    # Once the rest of the pause is short, the request waits for it.
    now += 12
    assert network.search_forum(tmp_path, other)["items"][0]["label"] == "Other show"
    assert len(searches) == 2 and slept == [8]


@pytest.mark.parametrize("limited_twice", [False, True])
def test_a_short_forum_pause_is_waited_out_once(tmp_path, monkeypatch, limited_twice):
    now = 1000
    searches = []
    slept = []

    def sleep(seconds):
        nonlocal now
        slept.append(seconds)
        now += seconds

    monkeypatch.setattr(
        network, "time", SimpleNamespace(time=lambda: now, sleep=sleep)
    )

    def read(url, *_):
        if "search.php" not in url:
            return b"<html></html>"
        searches.append(url)
        if len(searches) == 1 or limited_twice:
            return '<meta charset="utf-8"><div id="messagetext"><p>抱歉，您在 5 秒内只能进行一次搜索</p></div>'.encode()
        return b"<h3 class='xs3'><a href='thread-42-1-1.html'>Short pause</a></h3>"

    monkeypatch.setattr(network, "_read", read)
    result = network.search_forum(tmp_path, {"work": {"title": "Short pause"}})
    assert len(searches) == 2 and slept == [5]
    if limited_twice:
        assert result["issues"][0]["code"] == "FORUM_SEARCH_LIMIT"
    else:
        assert result["items"][0]["label"] == "Short pause" and not result["issues"]


def test_long_aliases_wait_for_the_search_interval(tmp_path, monkeypatch):
    now = 1000
    calls = []
    slept = []
    long_title = "An extremely long original title exceeding forty characters"
    work = {"work": {"title": long_title, "original_title": "短片名"}}

    def sleep(seconds):
        nonlocal now
        slept.append(seconds)
        now += seconds

    monkeypatch.setattr(
        network, "time", SimpleNamespace(time=lambda: now, sleep=sleep)
    )

    def read(url, *_):
        if "search.php" not in url:
            return b"<html></html>"
        query = parse_qs(urlsplit(url).query)["srchtxt"][0]
        calls.append(query)
        if query == "短片名":
            return '<meta charset="utf-8"><h3 class="xs3"><a href="thread-55-1-1.html">短片名</a></h3>'.encode()
        return b"<html></html>"

    monkeypatch.setattr(network, "_read", read)
    assert network.search_forum(tmp_path, work)["items"][0]["label"] == "短片名"
    assert calls == [long_title[:40], "短片名"]
    assert slept == [network._FORUM_SEARCH_INTERVAL]


def test_simultaneous_collections_share_one_forum_search_window(tmp_path, monkeypatch):
    calls = []
    slept = []
    start = Barrier(2)
    monkeypatch.setattr(
        network, "time", SimpleNamespace(time=time.time, sleep=slept.append)
    )

    def read(url, *_):
        if "search.php" in url:
            calls.append(url)
        return b"<html></html>"

    monkeypatch.setattr(network, "_read", read)
    # Warm the board page, just as two users with the subtitle tab open would see it.
    network.search_forum(tmp_path, {"work": {}})

    def search(title):
        start.wait(timeout=5)
        return network.search_forum(tmp_path, {"work": {"title": title}})

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(search, ["First title", "Second title"]))
    # The second search queues behind the first instead of failing.
    assert len(calls) == 2 and not any(result["issues"] for result in results)
    assert len(slept) == 1
    assert network._FORUM_SEARCH_INTERVAL - 1 < slept[0] <= network._FORUM_SEARCH_INTERVAL


def test_unrelated_season_ambiguous_versions_and_incomplete_unseasoned_pack(tmp_path):
    c = series()
    info = {"attribution": "魔王 2099 / Maou 2099", "package_script": "zh-Hans"}
    names = [(f"Maou 2099 - {i:02d}.srt", episode(i)) for i in range(1, 13)]
    # 34(01)：全剧第 34 集、本季第 1 集。差值全包一致才能认定是后面的季。
    second = {t["key"] for t in series(2)["targets"]}
    paired = [(f"Maou 2099 {i + 33}({i:02d}).srt", episode(i)) for i in range(1, 13)]
    mixed = [*paired[:-1], ("Maou 2099 46(12).srt", episode(12))]
    for coll, files, matched in [
        (series(2), paired, second),
        (series(2), mixed, set()),
        (series(2), names, set()),
        (c, names[:6], set()),
        (c, [(f"Other Series - {i:02d}.srt", episode(i)) for i in range(1, 13)], set()),
        (
            c,
            names + [("Maou 2099 - 01 alternate.srt", episode(42))],
            {t["key"] for t in c["targets"][1:]},
        ),
    ]:
        output = import_subtitles(
            tmp_path, coll, "魔王2099 SC.zip", packed(files=files), "vcb", info
        )
        assert {
            item["key"] for item in output["items"] if item.get("season_matched")
        } == matched


def test_multiple_matching_posts_are_offered_once_per_season(tmp_path, monkeypatch):
    listing = "<a class='xst' href='thread-1-1-1.html'>Maou 2099 A组</a><a class='xst' href='thread-2-1-1.html'>魔王 2099 B组</a>"
    monkeypatch.setattr(network, "_read", lambda *_: listing.encode())
    result = media.complete_forum_season(tmp_path, series())
    assert result["issues"][0]["code"] == "FORUM_CHOOSE_POST"
    assert len(result["posts"]) == 2 and not result["items"]


def test_rar_only_thread_is_downloaded_and_matches_the_season(tmp_path, monkeypatch):
    post = "https://bbs.acgrip.com/thread-15-1-1.html"
    attachment = "https://bbs.acgrip.com/attachment.php?id=10"
    files = [(f"Maou 2099 - {i:02d} [BD].srt", episode(i)) for i in range(1, 13)]

    def read(url, *_):
        if url == post:
            return "<title>魔王 2099 / Maou 2099</title><a href='attachment.php?id=10'>Maou 2099 SC.rar</a>".encode()
        assert url == attachment
        return rar5(*files)

    monkeypatch.setattr(network, "_read", read)
    result = network.import_forum(tmp_path, series(), post)
    assert not result["issues"]
    assert result["season"]["matched"] == [t["key"] for t in series()["targets"]]
    assert result["attachments"] == [{"label": "Maou 2099 SC.rar", "url": attachment}]


def test_manual_upload_resolves_its_episode_and_supports_unlabelled_assignment(
    tmp_path,
):
    app = create_app(tmp_path, "demo", start_worker=False)
    client = TestClient(app)
    c = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [t["key"] for t in series()["targets"]],
        },
    ).json()
    upload = f"/api/collections/{c['id']}/subtitle-inputs"
    decide = f"/api/issues/{c['id']}.manual/resolve"
    def send(name):
        return client.post(upload, files={"file": (name, episode(12), "text/plain")})

    item = send("S01E12.BD.chs.srt").json()["items"][0]
    assert item["key"] == "S01E12"
    selection = {"action": "subtitle", "candidate_id": item["id"]}
    assert client.post(decide, json={**selection, "key": "S01E11"}).status_code == 422
    assert client.post(decide, json={**selection, "key": "S01E12"}).is_success

    # Pre-upgrade uploads persisted only the filename and remain protected.
    item.pop("key")
    with database(tmp_path) as db:
        db.execute(
            "UPDATE subtitles SET item=? WHERE collection=? AND id=?",
            (json.dumps(item), c["id"], item["id"]),
        )
    assert client.post(decide, json={**selection, "key": "S01E11"}).status_code == 422

    unnamed = send("manual.chs.srt").json()["items"][0]
    assert not unnamed.get("key")
    chosen = client.post(
        decide,
        json={"action": "subtitle", "candidate_id": unnamed["id"], "key": "S01E11"},
    ).json()
    assert chosen["decisions"]["subtitles"] == {
        "S01E11": unnamed["id"],
        "S01E12": item["id"],
    }


def manual_order(tmp_path):
    client = TestClient(create_app(tmp_path, "demo", start_worker=False))
    c = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [t["key"] for t in series()["targets"]],
        },
    ).json()
    return client, c, f"/api/collections/{c['id']}/subtitle-inputs"


def test_single_subtitle_upload_checks_name_size_and_state(tmp_path):
    client, c, upload = manual_order(tmp_path)
    limit = 36 * 1024 * 1024
    over = client.post(upload, files={"file": ("S01E01.srt", b"\0" * (limit + 1))})
    assert over.status_code == 413 and over.json() == {"detail": "单次上传上限为 36 MiB"}
    missing = client.post(upload, files={"other": ("S01E01.srt", episode(1))})
    assert missing.status_code == 422 and missing.json()["detail"] == "字幕文件名无效"
    for archive_name in ["S01.zip", "S01.7Z", "S01.rar"]:
        refused = client.post(upload, files={"file": (archive_name, b"PK")})
        assert refused.status_code == 409
        assert refused.json()["detail"].startswith("字幕包已改为整季预览")
    assert not pool(client.app.state.library.folder, c)
    client.post(f"/api/collections/{c['id']}/pause")
    paused = client.post(upload, files={"file": ("S01E01.srt", episode(1))})
    assert paused.status_code == 409 and paused.json()["detail"] == "请先恢复片单"


def test_legacy_json_subtitle_upload_still_works(tmp_path):
    """已弃用：打开得早的页面还会把字幕 base64 编码后放进 JSON。"""
    client, c, upload = manual_order(tmp_path)
    encoded = base64.b64encode(episode(3)).decode()
    item = client.post(
        upload, json={"filename": "S01E03.chs.srt", "content_base64": encoded}
    ).json()["items"][0]
    assert item["key"] == "S01E03"
    assert client.post(upload, json={"content_base64": encoded}).json() == {
        "detail": "字幕文件名无效"
    }
    broken = client.post(upload, json={"filename": "a.srt", "content_base64": "not base64!"})
    assert broken.status_code == 422 and broken.json()["detail"] == "字幕内容编码无效"
    too_big = {"filename": "a.srt", "content_base64": "A" * (48 * 1024 * 1024 + 1)}
    assert client.post(upload, json=too_big).status_code == 413
