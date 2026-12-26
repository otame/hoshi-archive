import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.transfers import router, search, service, sources
from backend.transfers.client import map_path
from backend.transfers.torrents import TransferError, magnet_payload, torrent_payload
from tests.http_fixtures import serve_http
from tests.transfer_fixtures import advance_downloads


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, dict):
        return (
            b"d"
            + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value))
            + b"e"
        )
    return b"l" + b"".join(bencode(x) for x in value) + b"e"


INFO = {
    b"name": b"episode.mkv",
    b"length": 4,
    b"piece length": 16384,
    b"pieces": hashlib.sha1(b"test").digest(),
}
PRIVATE = bencode(
    {
        b"announce": b"https://tracker.invalid/test-secret-passkey",
        b"info": {**INFO, b"private": 1},
    }
)
C = {
    "id": "c1",
    "work": {
        "title": "星轨档案",
        "original_title": "Hoshi Kiroku",
        "kind": "tv",
        "aliases": [],
    },
    "targets": [
        {"key": f"S01E{i:02}", "episode": i, "season": 1} for i in range(1, 14)
    ],
}


def test_torrent_hashes_exact_info_bytes_and_v2():
    hybrid = {**INFO, b"meta version": 2, b"file tree": {}}
    wire = bencode({b"info": hybrid})
    payload = torrent_payload(wire)
    assert payload.raw == wire
    assert payload.hashes == (
        hashlib.sha1(bencode(hybrid)).hexdigest(),
        hashlib.sha256(bencode(hybrid)).hexdigest(),
    )
    v1_b32 = base64.b32encode(bytes.fromhex(payload.hashes[0])).decode()
    m = magnet_payload(
        "magnet:?xt=urn:btmh:1220" + payload.hashes[1] + "&xt=urn:btih:" + v1_b32
    )
    assert set(m.hashes) == set(payload.hashes)
    for bad in [b"0:", wire + b"junk", b"d4:infodee", b"l" * 70 + b"e" * 70]:
        with pytest.raises(TransferError):
            torrent_payload(bad)


URUSEI_B32 = "5YSNKNG2CNK5BFEKHKLEUKAUKJ4T3C6Z"  # btih ee24d534…


def test_feed_types_mirror_dedup_and_history():
    h = "ee24d534da1355d0948a3a964a281452793d8bd9"
    nyaa = f"""<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa"><channel><item>
    <title>[Orbit] Test [01-12] BDRip</title><nyaa:infoHash>{h}</nyaa:infoHash><link>https://nyaa.si/download/7.torrent</link>
    <guid>https://nyaa.si/view/7</guid><nyaa:size>1.5 GiB</nyaa:size><nyaa:seeders>0</nyaa:seeders>
    <nyaa:comments>2</nyaa:comments></item></channel></rss>""".encode()
    dmhy = f"""<rss><channel><item><title>Test BDRip</title><link>https://share.dmhy.org/topics/view/7.html</link>
    <enclosure url="magnet:?xt=urn:btih:{URUSEI_B32}&amp;dn=" length="1" type="application/x-bittorrent" />
    </item></channel></rss>""".encode()
    a = sources.parse_feed(nyaa, "nyaa", {})
    b = sources.parse_feed(dmhy, "dmhy", {})
    # 评论数不能覆盖来源帖地址，同一帖从 RSS 和搜索页命中只保留一次。
    assert a[0]["origins"][0]["detail_url"] == "https://nyaa.si/view/7"
    merged = sources.merge_items(a + b)
    assert len(merged) == 1 and merged[0]["size_bytes"] == 1610612736
    assert merged[0]["sources"] == ["dmhy", "nyaa"] and merged[0]["coverage"] == "1–12"
    # dmhy 的 length="1" 是占位符。它先返回时仍应补上 Nyaa 的大小和零做种数。
    assert b[0]["size_bytes"] is None and b[0]["seeders"] is None
    [dmhy_first] = sources.merge_items(b + a)
    assert dmhy_first["size_bytes"] == 1610612736 and dmhy_first["seeders"] == 0
    with pytest.raises(TransferError):
        sources.parse_feed(b"<html>error</html>", "nyaa", {})
    assert [
        sources.classify(s) for s in ("[RAW] AV1 1080p", "BDISO", "BD Remux", "WEB-DL")
    ] == ["unknown", "disc", "remux", "web"]
    page = f"""<table class="torrent-list"><tr><td></td><td><a href="/view/7">{a[0]["title"]}</a></td>
    <td><a href="magnet:?xt=urn:btih:{h}">magnet</a></td></tr>
    <tr><td></td><td><a href="/view/8">Historical BD Remux</a></td>
    <td><a href="magnet:?xt=urn:btih:{"b" * 40}">magnet</a></td></tr></table><a rel="next" href="?p=2">Next</a>"""
    items, has_more = sources.parse_history(page.encode(), "nyaa", {})
    assert has_more and items[1]["type"] == "remux"
    same, other = sources.merge_items(a + items)
    assert len(same["origins"]) == 1 and other["type"] == "remux"


URUSEI = "[异域-11番小队][福星小子 Urusei Yatsura][1-218][BDRIP][X264_AAC][960x720]"
# Trimmed from the live dmhy search page (2026-12-16): sizes in "GB", seeds "-" or a count.
DMHY_LIST = f"""<table class="tablesorter" id="topic_list"><thead><tr><th>張貼日期</th><th>大小</th></tr></thead><tbody>
<tr class=""><td width="98">
2016/08/02 21:12<span style="display: none;">2016/08/02 21:12</span></td>
<td><a class="sort-31" href="/topics/list/sort_id/31"><b>季度全集</b></a></td>
<td class="title"><span class="tag"><a href="/topics/list/team_id/366">异域-11番小队</a></span>
<a href="/topics/view/438883_-11_Urusei_Yatsura_1-218_BDRIP_X264_AAC_960x720.html" target="_blank">
[<span class="keyword">异域</span>-11番小队][<span class="keyword">福星小子</span> Urusei Yatsura][1-218][BDRIP][X264_AAC][960x720]</a>
<span style="color: gray;">約24條評論</span></td>
<td><a class="download-arrow arrow-magnet" href="magnet:?xt=urn:btih:{URUSEI_B32}&dn=">&nbsp;</a></td>
<td nowrap="nowrap" align="center">30.0GB</td>
<td nowrap="nowrap" align="center"><span class="btl_1">-</span></td>
<td><span class="bts_1">-</span></td><td>-</td><td><a href="/topics/list/user_id/225253">u</a></td></tr>
<tr class=""><td>今天 11:07<span style="display: none;">2026/12/16 11:07</span></td><td>cat</td>
<td class="title"><a href="/topics/view/700001_x.html">[Orbit] Test [01-12][BDRip 1080p]</a></td>
<td><a href="magnet:?xt=urn:btih:{"e" * 40}">&nbsp;</a></td>
<td>870.5MB</td><td><span class="btl_1">8</span></td><td>15</td><td>16</td><td>u</td></tr>
</tbody></table><a href="/topics/list/page/2?keyword=x">下一頁</a>""".encode()


def test_dmhy_search_returns_sizes_seed_counts_and_next_page(monkeypatch):
    asked = []
    monkeypatch.setattr(sources, "source_http", lambda source, config: None)

    def page(http, source, config, url, params):
        asked.append((url, params))
        return DMHY_LIST

    monkeypatch.setattr(sources, "public_page", page)
    first, more = sources.query_source("dmhy", "福星小子", {}, 0)
    sources.query_source("dmhy", "福星小子", {}, 1)
    assert more and [i["title"] for i in first] == [URUSEI, "[Orbit] Test [01-12][BDRip 1080p]"]
    urusei, orbit = first
    assert urusei["size_bytes"] == 30 * 1024**3 and urusei["seeders"] is None
    assert orbit["size_bytes"] == int(870.5 * 1024**2) and orbit["seeders"] == 8
    # dmhy lists Beijing time; its RSS gives +0800 for the same post.
    assert urusei["published"] == "2016-08-02T21:12:00+08:00"
    assert orbit["published"] == "2026-12-16T11:07:00+08:00"
    assert [u for u, _ in asked] == [
        "https://share.dmhy.org/topics/list/page/1",
        "https://share.dmhy.org/topics/list/page/2",
    ]
    assert asked[0][1] == {"keyword": "福星小子"}


def test_dmhy_keywords_drop_the_hyphen_that_ends_a_word(monkeypatch):
    # dmhy answered HTTP 400 to every search for the title 「物理魔法使-马修-」 (2026-12-16).
    assert sources.dmhy_keyword("物理魔法使-马修- S01") == "物理魔法使-马修 S01"
    assert sources.dmhy_keyword("物理魔法使-马修-") == "物理魔法使-马修"
    assert sources.dmhy_keyword("Re-Zero S01- -WEB") == "Re-Zero S01 -WEB"
    asked = []
    monkeypatch.setattr(sources, "source_http", lambda source, config: None)
    monkeypatch.setattr(
        sources, "public_page", lambda *a: asked.append(a[4]) or DMHY_LIST
    )
    sources.query_source("dmhy", "物理魔法使-马修- BDRip", {}, 0)
    assert asked == [{"keyword": "物理魔法使-马修 BDRip"}]
    assert sources.query_source("dmhy", " - ", {}, 0) == ([], False) and len(asked) == 1


@pytest.mark.integration
def test_demo_gui_and_persistent_replay(tmp_path):
    config = {
        "mode": "demo",
        "release_type": "remux",
        "release_resolution": "1080p",
        "release_group": "Orbit",
    }
    app = FastAPI()
    app.state.data_dir = tmp_path
    app.state.config = lambda: config
    app.state.collection = lambda _: C
    app.state.wake_collection = lambda _: None
    app.include_router(router, prefix="/api")
    client = TestClient(app)
    result = client.post("/api/collections/c1/searches", json={}).json()
    assert (
        next(s for s in result["sources"] if s["source"] == "u2")["status"]
        == "config_required"
    )
    assert "magnet:?" not in str(result)
    best = next(i for i in result["items"] if i["type"] == "bdrip")
    assert len(best["origins"]) == 2
    body = {"release_id": best["id"], "idempotency_key": "k" * 200}
    url = "/api/collections/c1/transfers"
    assert client.post(url, json={**body, "idempotency_key": "k" * 201}).status_code == 400
    assert client.post(url, json={**body, "idempotency_key": 123}).status_code == 400
    first = client.post(url, json=body)
    assert first.status_code == 202
    assert client.post(url, json=body).json()["id"] == first.json()["id"]
    assert client.post(url, json={**body, "release_id": "other"}).status_code == 409
    b = advance_downloads(tmp_path, config, C)
    assert len([a for a in b["assets"] if "S01E" in a["relative"]]) == 24
    assert any(a["relative"] == "NCOP01.mkv" for a in b["assets"])
    videos = [
        f
        for f in b["assets"]
        if "S01E" in f["relative"] and f["relative"].endswith(".mkv")
    ]
    assert len(videos) == 12
    from pathlib import Path

    assert Path(videos[0]["path"]).read_bytes()[:4] == b"\x1aE\xdf\xa3"
    page = client.post(
        f"/api/searches/{result['id']}/more", json={"source": "nyaa"}
    ).json()
    # 整季按覆盖集数优先，若只缺第 12 集则偏好的 Remux 排第一。
    top = page["items"][0]
    assert top["type"] == "bdrip" and top["estimated_targets"] == 12
    one = {**C, "targets": [C["targets"][11]]}
    more = next(i for i in page["items"] if i["type"] == "remux")
    preferred = search.get(tmp_path, config, result["id"], one)["items"][0]
    assert preferred["id"] == more["id"]
    assert preferred["type"] == "remux" and preferred["estimated_targets"] == 1
    assert preferred["preference_matches"] == ["片源类型", "分辨率", "发行组"]
    client.post(url, json={"release_id": more["id"]})
    b = advance_downloads(tmp_path, config, C)
    assert len(b["transfers"]) == 2 and any(
        "S01E13" in f["relative"] for f in b["assets"]
    )
    assert not advance_downloads(tmp_path, config, {**C, "cancelled": True})["assets"]


@pytest.fixture
def qb_http(tmp_path):
    state = {"adds": 0, "rows": [], "sent": b"", "drop": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, payload, code=200, kind="application/json", cookie=None):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            if cookie:
                self.send_header("Set-Cookie", f"SID={cookie}; path=/")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path.endswith("/auth/login"):
                if self.headers.get("Content-Type") != "application/x-www-form-urlencoded":
                    return self.answer(b"", code=415)
                state["logins"] = state.get("logins", 0) + 1
                reply = state.get("login_reply", b"Ok.")
                if reply != b"Fails.":
                    state["sid"] = f"session-{state['logins']}"
                return self.answer(reply, kind="text/plain", cookie=state.get("sid"))
            if self.path.endswith("/torrents/add"):
                state["adds"] += 1
                state["sent"] = body
                from re import search as regex

                tag = regex(rb"animebd-[0-9a-f]+", body)[0].decode()
                state["rows"] = [
                    {
                        "name": "episode.mkv",
                        "hash": torrent_payload(PRIVATE).hashes[0],
                        "tags": tag,
                        "progress": 1,
                        "state": "moving",
                        "private": True,
                        "save_path": "/downloads",
                        "content_path": "/downloads/episode.mkv",
                    }
                ]
                if state["drop"]:
                    self.close_connection = True
                    return
                return self.answer(b"Ok.", kind="text/plain")
            self.answer(b"Ok.", kind="text/plain")

        def do_GET(self):
            path = urlsplit(self.path).path
            if "sid" in state and "/api/v2/" in path and self.headers.get("Cookie") != f"SID={state['sid']}":
                return self.answer(b"Forbidden", 403, kind="text/plain")
            if path.endswith("/torrents/info"):
                return self.answer(json.dumps(state["rows"]).encode())
            if path.endswith("/torrents/files"):
                return self.answer(
                    b'[{"name":"episode.mkv","size":4,"progress":1,"index":0}]'
                )
            if path.endswith("/app/version"):
                return self.answer(b"v5.1.0", kind="text/plain")
            if path == "/1/api":
                if self.headers.get("X-Api-Key") != "test-key":
                    return self.answer(b"", 403)
                url = f"http://127.0.0.1:{self.server.server_port}/1/download?token=secret"
                return self.answer(
                    f"<rss><channel><item><title>U2 private BDRip</title><link>{url}</link></item></channel></rss>".encode()
                )
            if path == "/1/download" and self.headers.get("X-Api-Key") == "test-key":
                state["torrent_requests"] = state.get("torrent_requests", 0) + 1
                return self.answer(PRIVATE, kind="application/x-bittorrent")
            self.answer(b"", 404)

    with serve_http(Handler) as base:
        yield (
            state,
            {
                "mode": "live",
                "qb_url": base,
                "prowlarr_url": base,
                "prowlarr_key": "test-key",
                "u2_indexer": "1",
                "download_root": str(tmp_path / "unrelated"),
                "path_mappings": [],
            },
        )


@pytest.mark.integration
def test_live_private_bytes_response_loss_path_and_concurrent_idempotency(
    tmp_path, qb_http
):
    state, config = qb_http
    config.update(u2_retention="ratio", u2_seed_ratio="2.5", u2_seed_hours="48")
    result = search.start(tmp_path, config, C, {"sources": ["u2"], "query": "BDRip"})
    import time

    for _ in range(100):
        result = search.get(tmp_path, config, result["id"])
        if result["status"] == "done":
            break
        time.sleep(0.02)
    assert (
        result["items"]
        and "token=secret" not in str(result)
        and "test-key" not in str(result)
    )
    body = {"release_id": result["items"][0]["id"], "idempotency_key": "click"}
    with pytest.raises(TransferError, match="115"):
        service.submit(tmp_path, config, C, {**body, "downloader": "115", "public_confirmed": True})
    assert "torrent_requests" not in state
    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(service.submit, tmp_path, config, C, body) for _ in range(2)
        ]
        task_ids = {f.result()["id"] for f in futures}
        assert len(task_ids) == 1
    task_id = task_ids.pop()
    # 修改设置后的重试和重新关联都复用原任务，不能混入时长阈值导致提前清理。
    config["u2_retention"] = "keep_seeding"
    assert service.submit(tmp_path, config, C, body)["id"] == task_id
    other = {**body, "idempotency_key": "relink", "retention_mode": "seed_until", "seed_ratio": 0.1, "seed_hours": 1}
    assert service.submit(tmp_path, config, C, other)["id"] == task_id
    [saved] = service.list_transfers(tmp_path, config, C["id"])
    assert (saved["retention_mode"], saved["seed_ratio"], saved["seed_hours"]) == ("seed_until", 2.5, 0)
    first = advance_downloads(tmp_path, config, C)
    assert (
        state["adds"] == 1
        and PRIVATE in state["sent"]
        and first["transfers"][0]["status"] == "checking"
    )
    # qB 的全局分享限制可能会在入库前停种甚至删除下载，U2 保种任务须独立管理。
    for field in (b"ratioLimit", b"seedingTimeLimit", b"inactiveSeedingTimeLimit"):
        assert b'name="' + field + b'"\r\n\r\n-1\r\n' in state["sent"]
    assert not first["assets"] and "test-secret-passkey" not in str(first)
    state["rows"][0]["state"] = "stalledUP"
    wrong = advance_downloads(tmp_path, config, C)
    assert not wrong["assets"] and wrong["issues"][0]["code"] == "PATH_UNMAPPED"
    folder = tmp_path / "data"
    folder.mkdir()
    config["path_mappings"] = [{"remote": "/downloads", "local": str(folder)}]
    assert advance_downloads(tmp_path, config, C)["issues"][0]["code"] == "WAIT_FILES"
    (folder / "episode.mkv").write_bytes(b"test")
    final = advance_downloads(tmp_path, config, C)
    assert final["assets"][0]["path"] == str(folder / "episode.mkv")
    assert state["adds"] == 1 and service.test_connection(config, "qb")["ok"]
    h = torrent_payload(PRIVATE).hashes[0]
    with pytest.raises(TransferError, match="不同权限域"):
        service.submit(tmp_path, config, C, {"magnet": "magnet:?xt=urn:btih:" + h})

    # Losing sight of the confirmed task must not trigger an automatic resubmit.
    state["rows"].clear()
    missing = advance_downloads(tmp_path, config, C)
    assert missing["issues"][0]["code"] == "SUBMISSION_UNCERTAIN"
    assert missing["transfers"][0]["status"] == "uncertain" and state["adds"] == 1


@pytest.mark.integration
def test_private_external_task_requires_manual_binding(tmp_path, qb_http):
    state, config = qb_http
    p = torrent_payload(PRIVATE)
    state["rows"] = [
        {
            "hash": p.hashes[0],
            "tags": "external",
            "private": True,
            "state": "metaDL",
            "progress": 0,
        }
    ]
    row = service.submit(
        tmp_path, config, C, {"torrent_base64": base64.b64encode(PRIVATE).decode()}
    )
    report = advance_downloads(tmp_path, config, C)
    assert (
        report["issues"][0]["code"] == "PRIVATE_SCOPE_CONFLICT" and state["adds"] == 0
    )
    service.reconcile(tmp_path, config, C, row["id"], p.hashes[0], False)
    assert (
        advance_downloads(tmp_path, config, C)["transfers"][0]["status"] == "metadata"
    )
    assert state["adds"] == 0


def test_windows_and_posix_mapping_boundaries(tmp_path):
    conf = {
        "path_mappings": [
            {"remote": "/downloads", "local": str(tmp_path / "general")},
            {"remote": "/downloads/a", "local": str(tmp_path / "exact")},
            {"remote": r"D:\Torrents", "local": str(tmp_path / "win")},
        ]
    }
    assert map_path("/downloads/a/video", conf) == tmp_path / "exact" / "video"
    assert map_path(r"d:\torrents\A.mkv", conf) == tmp_path / "win" / "A.mkv"
    for bad in ("/downloads-old/mkv", "/downloads/../outside", "relative"):
        with pytest.raises(TransferError):
            map_path(bad, conf)


@pytest.mark.integration
def test_qb5_login_accepts_status_only_success(qb_http):
    state, config = qb_http
    config.update(qb_username="local-test", qb_password="temporary-test-value")
    state["login_reply"] = b""
    assert service.test_connection(config, "qb")["ok"]
    # 上次登录的会话还有效，也要核实现在的密码。
    state["login_reply"] = b"Fails."
    with pytest.raises(TransferError) as error:
        service.test_connection(config, "qb")
    assert error.value.code == "AUTH_REQUIRED"


@pytest.mark.integration
def test_qb_workers_share_one_login_and_renew_it_once(qb_http):
    state, config = qb_http
    config.update(qb_username="shared-test", qb_password="temporary-test-value")

    def read(_=None):
        return service.QBittorrent(config).torrents()

    assert [read() for _ in range(3)] == [[], [], []] and state["logins"] == 1
    # qB 重启后旧会话失效。同时被拒绝的几个线程只重新登录一次，各自的请求都要补发成功。
    clients = [service.QBittorrent(config) for _ in range(3)]
    state["sid"] = "restarted"
    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(lambda qb: qb.torrents(), clients)) == [[], [], []]
    assert state["logins"] == 2


def test_magnet_rejects_newline_injection():
    bad = "magnet:?xt=urn:btih:" + "a" * 40 + "\nhttp://169.254.169.254/secret"
    with pytest.raises(TransferError) as exc:
        magnet_payload(bad)
    assert exc.value.code == "INVALID_MAGNET"


def test_sync_maindata_merges_incremental_updates_and_falls_back(monkeypatch):
    from types import SimpleNamespace

    from backend.transfers import observations

    replies = iter(
        [
            {
                "rid": 1,
                "full_update": True,
                "torrents": {
                    "a" * 40: {"state": "downloading", "progress": 0.2},
                    "b" * 40: {"state": "uploading", "progress": 1.0},
                },
            },
            {
                "rid": 2,
                "torrents": {"a" * 40: {"progress": 0.9}},
                "torrents_removed": ["b" * 40],
            },
        ]
    )
    rids = []

    class FakeQB:
        def __init__(self, cfg):
            pass

        def sync_maindata(self, rid=0):
            rids.append(rid)
            return next(replies)

        def torrents(self):
            return [{"hash": "c" * 40, "state": "uploading", "progress": 1.0}]

    monkeypatch.setattr(service, "QBittorrent", FakeQB)
    worker = SimpleNamespace()
    first = observations._fetch_torrents(worker, {}, "client-1")
    assert {t["hash"] for t in first} == {"a" * 40, "b" * 40}
    second = observations._fetch_torrents(worker, {}, "client-1")
    assert second == [{"hash": "a" * 40, "state": "downloading", "progress": 0.9}]
    assert rids == [0, 1]

    class NoMaindataQB(FakeQB):
        def sync_maindata(self, rid=0):
            raise TransferError("UPSTREAM_HTTP", "404", 502, http_status=404)

    monkeypatch.setattr(service, "QBittorrent", NoMaindataQB)
    worker2 = SimpleNamespace()
    assert observations._fetch_torrents(worker2, {}, "client-2")[0]["hash"] == "c" * 40
    assert worker2._maindata_supported is False
