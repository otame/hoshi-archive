"""点进作品详情时少联网：季列表不重复问、各季一次问完、Bangumi 条目记一天、连接复用。"""

import gzip
import http.client
import json

import pytest

from backend.catalog import common, discovery, metadata
from backend.catalog.common import CatalogError

WORK = {
    "id": 77,
    "name": "星轨测试",
    "original_name": "Hoshi Test",
    "first_air_date": "2024-01-06",
    "seasons": [{"season_number": 0}, {"season_number": 1}],
}


def season(number, count):
    return {
        "episodes": [
            {"episode_number": n, "id": number * 100 + n, "name": f"第{n}话", "air_date": ""}
            for n in range(1, count + 1)
        ]
    }


def live(tmp_path):
    return {"mode": "live", "tmdb_token": "local-test", "data_dir": tmp_path}


def fake_tmdb(monkeypatch, appended):
    calls = []

    def tmdb(config, path, **params):
        calls.append((path, params.get("append_to_response")))
        if path == "/tv/77" and params.get("append_to_response", "").startswith("external_ids"):
            return WORK
        if path == "/tv/77" and "append_to_response" in params:
            return {"id": 77, **appended(params["append_to_response"])}
        if path == "/tv/77":
            return WORK
        if path.startswith("/tv/77/season/"):
            return season(int(path.rsplit("/", 1)[1]), 3)
        raise AssertionError(path)

    monkeypatch.setattr(metadata, "tmdb", tmdb)
    return calls


def test_episodes_reuse_the_season_list_and_ask_for_every_season_at_once(tmp_path, monkeypatch):
    calls = fake_tmdb(
        monkeypatch,
        lambda wanted: {key: season(int(key.split("/")[1]), 2 if key.endswith("0") else 12) for key in wanted.split(",")},
    )
    rows = metadata.get_episodes(live(tmp_path), "tmdb", "tv", "77")
    assert [r["key"] for r in rows][:3] == ["S00E01", "S00E02", "S01E01"]
    assert len(rows) == 14
    # 作品资料一次、所有季一次；不再为季列表重复问 /tv/77，也不再逐季去问。
    assert calls == [
        ("/tv/77", "external_ids,alternative_titles,translations"),
        ("/tv/77", "season/0,season/1"),
    ]
    # 第二次全走缓存。
    assert metadata.get_episodes(live(tmp_path), "tmdb", "tv", "77") == rows
    assert len(calls) == 2


def test_a_season_missing_from_the_bundle_is_asked_for_on_its_own(tmp_path, monkeypatch):
    calls = fake_tmdb(monkeypatch, lambda wanted: {"season/0": season(0, 1)})
    rows = metadata.get_episodes(live(tmp_path), "tmdb", "tv", "77")
    assert [r["key"] for r in rows] == ["S00E01", "S01E01", "S01E02", "S01E03"]
    assert calls[-1] == ("/tv/77/season/1", None)


def test_a_rejected_bundle_falls_back_to_one_request_per_season(tmp_path, monkeypatch):
    def refused(wanted):
        raise CatalogError("目标不存在或已移除", 404)

    calls = fake_tmdb(monkeypatch, refused)
    rows = metadata.get_episodes(live(tmp_path), "tmdb", "tv", "77")
    assert len(rows) == 6
    assert ("/tv/77/season/0", None) in calls and ("/tv/77/season/1", None) in calls


def test_without_a_fresh_season_list_the_series_is_read_first(monkeypatch):
    # 没有缓存目录（或作品资料是很久以前取的）时，照旧先读季列表。
    calls = fake_tmdb(
        monkeypatch,
        lambda wanted: {key: season(int(key.split("/")[1]), 1) for key in wanted.split(",")},
    )
    rows = metadata.get_episodes({"mode": "live", "tmdb_token": "local-test"}, "tmdb", "tv", "77")
    assert len(rows) == 2
    assert ("/tv/77", None) in calls


def test_memo_still_counts_a_cached_null_as_a_hit(tmp_path):
    asked = []
    config = live(tmp_path)
    for _ in range(2):
        assert metadata.memo(config, ["nothing"], lambda: asked.append(1)) is None
    assert asked == [1]


def test_a_live_bangumi_subject_is_fetched_once_and_then_read_offline(tmp_path, monkeypatch):
    asked = []

    def bangumi(url, params=None, **kwargs):
        asked.append(url)
        return {
            "id": 987654321,
            "type": 2,
            "platform": "TV",
            "name": "テスト",
            "name_cn": "测试续作",
            "date": "2025-04-05",
            "rating": {"score": 7.5, "total": 300},
            "eps": 12,
        }

    monkeypatch.setattr(discovery, "http_json", bangumi)
    config = live(tmp_path)
    first = discovery.subject(tmp_path, config, 987654321)
    assert first["title"] == "测试续作"
    assert discovery.subject(tmp_path, config, 987654321) == first
    assert discovery.subject(tmp_path, config, 987654321, offline=True) == first
    assert len(asked) == 1


def test_a_failed_bangumi_lookup_is_not_remembered(tmp_path, monkeypatch):
    replies = [CatalogError("无法连接上游数据源，请检查连接后重试", 503), {"id": 987654321, "type": 1}]

    def bangumi(url, params=None, **kwargs):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(discovery, "http_json", bangumi)
    config = live(tmp_path)
    with pytest.raises(CatalogError) as first:
        discovery.subject(tmp_path, config, 987654321)
    assert first.value.status == 503
    with pytest.raises(CatalogError) as second:
        discovery.subject(tmp_path, config, 987654321)
    assert second.value.status == 404
    with pytest.raises(CatalogError):
        discovery.subject(tmp_path, config, 987654321, offline=True)


# ── 连接复用 ──


class FakeResponse:
    def __init__(self, status, body, headers=None, will_close=False):
        self.status = status
        self._body = body
        self._headers = headers or {}
        self.will_close = will_close
        self._closed = False

    def read(self, amt=None):
        self._closed = True
        return self._body

    def isclosed(self):
        return self._closed

    def getheader(self, name, default=None):
        return self._headers.get(name, default)


class FakeConnection:
    def __init__(self, server, host, port, proxy, timeout):
        self.server = server
        self.target = (host, port, proxy)
        self.timeout = timeout
        self.sock = None
        self.closed = False
        self.sent = []

    def request(self, method, selector, headers=None):
        self.sent.append((method, selector, headers))
        failure = self.server["fail"].pop(0) if self.server["fail"] else None
        if failure:
            raise failure

    def getresponse(self):
        return self.server["replies"].pop(0)

    def close(self):
        self.closed = True


@pytest.fixture
def server(monkeypatch):
    state = {"opened": [], "replies": [], "fail": []}

    def open_connection(host, port, proxy, timeout):
        conn = FakeConnection(state, host, port, proxy, timeout)
        state["opened"].append(conn)
        return conn

    monkeypatch.setattr(common, "_new_connection", open_connection)
    monkeypatch.setattr(common, "_pool", {})
    return state


@pytest.mark.integration
def test_metadata_reads_keep_their_connection_and_accept_gzip(server):
    server["replies"] = [
        FakeResponse(200, gzip.compress(b'{"n":1}'), {"Content-Encoding": "gzip"}),
        FakeResponse(200, b'{"n":2}'),
    ]
    config = {"proxy_mode": "off"}
    first = common.http_json("https://api.themoviedb.org/3/tv/77", {"language": "zh-CN"}, config=config, headers={"Authorization": "Bearer t"})
    second = common.http_json("https://api.themoviedb.org/3/tv/78", config=config)
    assert (first, second) == ({"n": 1}, {"n": 2})
    assert len(server["opened"]) == 1
    method, selector, headers = server["opened"][0].sent[0]
    assert (method, selector) == ("GET", "/3/tv/77?language=zh-CN")
    assert headers["Accept-Encoding"] == "gzip" and headers["Authorization"] == "Bearer t"


@pytest.mark.integration
def test_a_connection_closed_by_the_other_side_is_replaced_once(server):
    server["replies"] = [FakeResponse(200, b"{}"), FakeResponse(200, b'{"ok":true}')]
    config = {"proxy_mode": "off"}
    common.read_url("https://api.bgm.tv/v0/subjects/1", config=config)
    server["fail"] = [http.client.RemoteDisconnected("closed")]
    assert json.loads(common.read_url("https://api.bgm.tv/v0/subjects/2", config=config)) == {"ok": True}
    assert len(server["opened"]) == 2 and server["opened"][0].closed


@pytest.mark.integration
def test_a_fresh_connection_that_fails_reports_the_usual_error(server):
    server["fail"] = [ConnectionResetError("reset")]
    with pytest.raises(CatalogError) as err:
        common.read_url("https://api.bgm.tv/v0/subjects/1", config={"proxy_mode": "off"})
    assert err.value.status == 503 and len(server["opened"]) == 1


@pytest.mark.integration
def test_upstream_errors_and_size_limits_match_the_old_path(server):
    config = {"proxy_mode": "off"}
    server["replies"] = [FakeResponse(429, b"{}")]
    with pytest.raises(CatalogError) as limited:
        common.read_url("https://api.themoviedb.org/3/tv/1", config=config)
    assert limited.value.status == 429 and "频率受限" in str(limited.value)
    server["replies"] = [FakeResponse(200, gzip.compress(b"x" * 64), {"Content-Encoding": "gzip"})]
    with pytest.raises(CatalogError) as large:
        common.read_url("https://api.themoviedb.org/3/tv/1", config=config, limit=32)
    assert large.value.status == 502
    server["replies"] = [FakeResponse(200, b"not gzip", {"Content-Encoding": "gzip"})]
    with pytest.raises(CatalogError) as broken:
        common.read_url("https://api.themoviedb.org/3/tv/1", config=config)
    assert broken.value.status == 502


@pytest.mark.integration
def test_the_configured_proxy_carries_the_tunnel_and_its_password(server, monkeypatch):
    monkeypatch.delenv("ANIMEBD_BANGUMI_PROXY", raising=False)
    server["replies"] = [FakeResponse(200, b"{}")]
    config = {
        "proxy_mode": "custom",
        "proxy_url": "http://user:p%40ss@proxy.invalid:8080",
        "proxy_services": ["tmdb"],
    }
    common.read_url("https://api.themoviedb.org/3/tv/1", config=config)
    host, port, proxy = server["opened"][0].target
    assert (host, port) == ("api.themoviedb.org", 443)
    assert proxy[:2] == ("proxy.invalid", 8080)
    assert proxy[2]["Proxy-Authorization"] == "Basic dXNlcjpwQHNz"


@pytest.mark.integration
def test_redirects_posts_and_other_hosts_stay_on_urllib(server, monkeypatch):
    sent = []

    class Opener:
        def open(self, request, timeout):
            sent.append((request.get_method(), request.host))
            from io import BytesIO

            return BytesIO(b"{}")

    def build(*handlers):
        return Opener()

    monkeypatch.setattr(common, "build_opener", build)
    monkeypatch.setattr(common, "_ORIG_BUILD_OPENER", build)
    config = {"proxy_mode": "off"}
    server["replies"] = [FakeResponse(302, b"")]
    common.read_url("https://api.themoviedb.org/3/tv/1", config=config)
    common.read_url("https://api4.thetvdb.com/v4/login", config=config, data={"apikey": "x"})
    common.read_url("https://github.com/x/y/releases/latest/download/manifest.json", config=config)
    assert sent == [("GET", "api.themoviedb.org"), ("POST", "api4.thetvdb.com"), ("GET", "github.com")]
    assert len(server["opened"]) == 1
