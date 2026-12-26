"""字幕压缩包大小限制、OpenSubtitles 查询和登录凭据。"""

import io
import zipfile
from types import SimpleNamespace

import py7zr
import pytest

from backend.media import network, subtitles
from backend.media.core import MediaError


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
            with pytest.raises(MediaError) as exc:
                subtitles.read_zip_bounded(z, z.infolist()[0], 128)
            assert exc.value.code == "ARCHIVE_LIMIT"

    buf7 = io.BytesIO()
    with py7zr.SevenZipFile(buf7, "w") as z:
        z.writestr(b"X" * 4096, "01.chs.srt")
    buf7.seek(0)
    with py7zr.SevenZipFile(buf7, "r") as z:
        assert subtitles.check_7z_bounds(z, 8192) == 4096
        with pytest.raises(MediaError) as exc:
            subtitles.check_7z_bounds(z, 1024)
        assert exc.value.code == "ARCHIVE_LIMIT"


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

    monkeypatch.setattr(network, "_os_session", lambda no_env, proxy: SimpleNamespace(request=request))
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
    elsewhere = SimpleNamespace(request=lambda *a, **k: calls.append(a) or moved)
    monkeypatch.setattr(network, "_os_session", lambda no_env, proxy: elsewhere)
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
            raise MediaError("SUBTITLE_AUTH", "relogin failed")
        return {"link": "https://dl.opensubtitles.com/file"}

    monkeypatch.setattr(network, "_os_json", fake_json)
    tok, base = network._os_session_info(cfg)
    assert tok == "tok-1" and base == "https://vip-api.opensubtitles.com/api/v1/"
    with pytest.raises(MediaError):
        network._os_session_info(cfg, rejected="tok-1")
    # Dead token must have been evicted even though re-login failed.
    assert network._os_tokens == {}
