"""百度网盘离线回归，只用虚构 OpenList、论坛与命令响应。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.media import network
from backend.transfers import baidu, baidu_jobs, openlist, service
from backend.transfers.torrents import TransferError
from tests.test_cloud115 import FILES, SUB, VIDEO, refresh

pytestmark = pytest.mark.integration


@pytest.fixture
def disk(tmp_path, monkeypatch):
    for key, value in dict(MOUNT="/Baidu/Anime", URL="http://openlist:5244", TOKEN="secret",
                           PCS="/fake/pcs", PCS_ROOT="/Anime").items():
        monkeypatch.setenv("ANIMEBD_BAIDU_" + key, value)
    app = create_app(tmp_path, "live", start_worker=False)
    lib = app.state.library
    lib.configure({k + "_root": str(tmp_path / k) for k in ("download", "movie", "tv", "font")})
    c = lib.create(
        {"title": "Show", "kind": "tv", "provider": "tmdb", "source_id": "5", "year": 2026},
        "aired", [{"key": "S01E01", "season": 1, "episode": 1}], {"season_pack": True},
    )
    files = FILES.copy()

    def request(url, method, **kwargs):
        assert kwargs["headers"]["Authorization"] == "secret"
        path = kwargs["json"]["path"]
        assert path.startswith("/Baidu/Anime")
        rows = [{"name": k, "is_dir": False, "size": len(v)} for k, v in files.items()]
        data = {"provider": "BaiduNetdisk"}
        if url.endswith("/list"):
            data.update(content=rows, total=len(rows))
        elif Path(path).name in files:
            i = list(files).index(Path(path).name)
            data.update(rows[i], raw_url=f"/p/{i}")
        else:
            data.update(is_dir=True)
        return {"code": 200, "data": data}

    monkeypatch.setattr(openlist, "_request", request)
    def stream(url, offset, size, **kwargs):
        yield list(files.values())[int(url[-1])][offset:]

    monkeypatch.setattr(openlist, "stream", stream)
    with TestClient(app) as client:
        yield client, "/api/collections/" + c["id"] + "/baidu", app.state.baidu_worker, c, files


def test_watch_and_publish(disk, tmp_path):
    client, route, worker, c, files = disk
    assert len(client.get(route + "/files").json()["items"]) == 2
    body = {"path": "Show", "watch": True}
    job = client.post(route, json=body).json()
    assert client.post(route, json=body).json()["id"] == job["id"]
    assert worker._step() == 0
    lib = worker.lib
    batch = service.load_assets(lib.folder, lib.config(), c)
    assert len(batch["assets"]) == 2, client.get(route).json()
    refresh(lib, c)
    assert next((tmp_path / "tv").rglob("*.mkv")).read_bytes() == VIDEO
    files["Show S01E02.mkv"] = VIDEO
    saved = next(baidu_jobs.jobs(lib.folder))
    baidu_jobs.save(lib.folder, {**saved, "due": 0})
    baidu_jobs.BaiduWorker(lib)._step()
    assert client.get(route).json()["jobs"][0]["count"] == 3
    assert client.delete(route + "/" + job["id"]).is_success
    assert worker._step() > 0
    assert Path(batch["assets"][0]["path"]).exists()


def test_truncated_download_never_published(disk, monkeypatch):
    client, route, worker, c, _ = disk
    monkeypatch.setattr(openlist, "stream", lambda *a, **kw: [b"short"])
    assert client.post(route, json={"path": "Show"}).is_success
    worker._step()
    lib = worker.lib
    assert not service.load_assets(lib.folder, lib.config(), c)["assets"]
    assert "未下载完整" in client.get(route).text
    assert not list(Path(lib.config()["download_root"]).rglob("*.part"))


def test_unsafe_directory_rejected(disk):
    client, route, *_ = disk
    assert client.post(route, json={"path": "../115"}).status_code == 409
    assert client.get(route + "/files?path=../115").status_code == 409


def test_forum_share_to_preview(disk, monkeypatch):
    client, route, worker, c, files = disk
    files.clear()
    files["Show S01E01.chs.srt"] = SUB
    calls = []

    def command(*args):
        calls.append(args)
        return {"mkdir": "创建目录成功:", "cd": "改变工作目录: " + args[-1],
                "transfer": "转存成功, 保存了文件"}[args[0]]

    monkeypatch.setattr(baidu, "command", command)
    monkeypatch.setattr(network, "_read", lambda *a: '<div class="t_f"><a href="https://pan.baidu.com/s/1abc">字幕</a>提取码：xY90</div>')
    job = client.post(route, json={"source": "https://bbs.acgrip.com/thread-123-1-1.html"}).json()
    assert calls[-1] == ("transfer", "https://pan.baidu.com/s/1abc", "xY90")
    assert calls[1] == ("cd", "/Anime/" + job["id"])
    worker._step()
    assert "xY90" not in next((worker.lib.folder / "baidu").glob("*.json")).read_text()
    preview = client.post(route + "/" + job["id"] + "/preview", json={"path": next(iter(files))})
    assert preview.is_success and preview.json()["rows"], preview.text
    assert not service.load_assets(worker.lib.folder, worker.lib.config(), c)["assets"]


def test_only_confirmed_public_hash_is_submitted(monkeypatch):
    monkeypatch.setenv("ANIMEBD_BAIDU_PCS", "pcs")
    monkeypatch.setenv("ANIMEBD_BAIDU_PCS_ROOT", "/Anime")
    calls = []
    monkeypatch.setattr(baidu, "command", lambda *args: calls.append(args) or "创建目录成功: 添加离线任务成功")
    link = "magnet:?xt=urn:btih:" + "ab" * 20
    with pytest.raises(TransferError, match="公开"):
        baidu.submit(link, "", False, "job")
    assert not calls
    baidu.submit(link + "&tr=https://tracker.invalid/passkey", "", True, "job")
    assert calls[-1] == ("offlinedl", "add", "-path=/Anime/job", link)


def test_interrupted_pack_recovers_without_publishing_partial_files(disk, monkeypatch):
    client, route, worker, c, _ = disk
    offsets = []
    real = openlist.stream

    def interrupted(url, offset, size, **kwargs):
        offsets.append(offset)
        if len(offsets) == 2:
            # 没有修改时间的字幕在重试前被同名等长替换。不能续用旧文件开头。
            yield b"old"
            raise OSError("interrupted")
        yield from real(url, offset, size, **kwargs)

    monkeypatch.setattr(openlist, "stream", interrupted)
    assert client.post(route, json={"path": "Show"}).is_success
    worker._step()
    lib = worker.lib
    assert not service.load_assets(lib.folder, lib.config(), c)["assets"]
    saved = next(baidu_jobs.jobs(lib.folder))
    baidu_jobs.save(lib.folder, {**saved, "due": 0})
    baidu_jobs.BaiduWorker(lib)._step()
    assets = service.load_assets(lib.folder, lib.config(), c)["assets"]
    assert len(assets) == 2
    assert offsets == [0, 0, 0]
    assert {Path(a["path"]).name: Path(a["path"]).read_bytes() for a in assets} == FILES
    assert not list(Path(lib.config()["download_root"]).rglob("*.part"))


def test_stop_during_download_preserves_unrelated_file(disk, monkeypatch, tmp_path):
    client, route, worker, c, _ = disk
    job = client.post(route, json={"path": "Show"}).json()
    directory = tmp_path / "download" / ".hoshi-baidu" / job["id"]
    directory.mkdir(parents=True)
    foreign = directory / "untouched"
    foreign.write_bytes(b"keep")

    def stream(*args, **kwargs):
        yield VIDEO[:3]
        assert client.delete(route + "/" + job["id"]).is_success
        yield VIDEO[3:]

    monkeypatch.setattr(openlist, "stream", stream)
    worker._step()
    assert list(directory.iterdir()) == [foreign]
    assert foreign.read_bytes() == b"keep"
    assert not list(tmp_path.rglob("*.part"))
    assert not client.get(route).json()["jobs"][0]["active"]


def test_existing_local_file_is_never_adopted(disk, tmp_path):
    client, route, worker, c, _ = disk
    job = client.post(route, json={"path": "Show"}).json()
    dest = tmp_path / "download" / ".hoshi-baidu" / job["id"] / next(iter(FILES))
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"x" * len(VIDEO))
    worker._step()
    assert dest.read_bytes() == b"x" * len(VIDEO)
    assert not service.load_assets(worker.lib.folder, worker.lib.config(), c)["assets"]
    assert "未登记" in client.get(route).text


def test_repeated_cloud_request_uses_first_remote_directory(disk, monkeypatch):
    client, route, worker, _, _ = disk
    calls = []
    monkeypatch.setattr(baidu, "command", lambda *args: calls.append(args) or "创建目录成功: 添加离线任务成功")
    magnet = "magnet:?xt=urn:btih:" + "cd" * 20
    first = client.post(route, json={"source": magnet, "public_confirmed": True}).json()
    second = client.post(route, json={"source": magnet + "&dn=Show", "public_confirmed": True}).json()
    assert first["id"] == second["id"]
    assert len(calls) == 2
    assert all(magnet not in p.read_text() for p in (worker.lib.folder / "baidu").glob("*.json"))


def test_baidu_download_uses_own_user_agent_and_no_api_token():
    from http.server import BaseHTTPRequestHandler

    from tests.http_fixtures import serve_http

    seen = []

    class File(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers["User-Agent"], self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"video")

    with serve_http(File) as base:
        assert b"".join(openlist.stream(base + "/p/clip", 0, 5, base=base, baidu=True)) == b"video"
        assert seen == [("/p/clip", "pan.baidu.com", None)]
    with pytest.raises(TransferError, match="不受信任"):
        list(openlist.stream("https://pan.baidu.com.invalid/video", 0, 5, baidu=True))


def test_demo_never_submits_cloud_task(tmp_path, monkeypatch):
    monkeypatch.setattr(baidu, "command", lambda *args: pytest.fail("unexpected command"))
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as client:
        assert client.post("/api/collections/demo/baidu", json={
            "source": "https://pan.baidu.com/s/1abc",
        }).status_code == 409


def test_saved_connection_works_without_environment_and_keeps_token_private(disk, monkeypatch):
    client, route, worker, _, _ = disk
    for key in ("MOUNT", "URL", "TOKEN"):
        monkeypatch.delenv("ANIMEBD_BAIDU_" + key)
    body = {"url": "http://openlist:5244", "token": "secret", "folder": "/Baidu/Anime"}
    result = client.put("/api/baidu/connection", json=body)
    assert result.is_success and "secret" not in result.text
    assert client.get(route).json()["configured"]
    assert client.get(route + "/files").is_success
    assert not openlist.read(worker.lib.folder)
    assert "secret" not in client.get("/api/baidu/connection").text
    assert client.put("/api/baidu/connection", json={
        **body, "url": "http://other.invalid", "token": "",
    }).status_code == 409
    assert client.delete("/api/baidu/connection").is_success
    assert not client.get(route).json()["configured"]


def test_incomplete_managed_connection_is_not_reported_as_connected(disk, monkeypatch):
    client, route, *_ = disk
    monkeypatch.delenv("ANIMEBD_BAIDU_TOKEN")
    assert not client.get(route).json()["configured"]
    assert client.get("/api/baidu/connection").json() == {
        "managed": True, "connected": False, "folder": "/Baidu/Anime",
    }
    assert client.get(route + "/files").status_code == 409


def test_connection_probe_is_private_and_never_replaces_saved_mount(disk, monkeypatch):
    client, _, worker, *_ = disk
    endpoint = "/api/baidu/connection"
    for key in ("MOUNT", "URL", "TOKEN"):
        monkeypatch.delenv("ANIMEBD_BAIDU_" + key)
    body = {"url": "http://openlist:5244", "token": "secret", "folder": "/Baidu/Anime"}
    result = client.post(endpoint + "/test", json=body)
    assert result.is_success and "secret" not in result.text
    assert not client.get(endpoint).json()["connected"]
    assert not (worker.lib.folder / "baidu-connection").exists()
    assert client.put(endpoint, json=body).is_success
    draft = {**body, "folder": "/Baidu/Anime/Show", "token": ""}
    assert client.post(endpoint + "/test", json=draft).is_success
    assert client.get(endpoint).json()["folder"] == body["folder"]
    error = client.post(endpoint + "/test", json={**draft, "url": "http://other.invalid"})
    assert error.status_code == 409
    assert error.json()["field"] == "baidu_token"
    assert error.json()["settings"] == {"section": "download", "panel": "baidu"}
    invalid = client.put(endpoint, json={**draft, "folder": 1})
    assert invalid.status_code == 422 and invalid.json()["field"] == "baidu_folder"


def test_managed_mount_shows_dependency_on_115_without_accepting_edits(disk, monkeypatch):
    client, route, worker, *_ = disk
    for key in ("URL", "TOKEN"):
        monkeypatch.delenv("ANIMEBD_BAIDU_" + key)
    body = {"url": "http://openlist:5244", "folder": "/115/AnimeBD", "token": "secret"}
    openlist._save(worker.lib.folder, {**body, "id": "fixture"})
    endpoint = "/api/baidu/connection"
    response = client.get(endpoint)
    assert response.json()["uses_115"] and "secret" not in response.text
    assert response.json()["folder"] == "/Baidu/Anime"
    assert client.get(route + "/files").is_success
    assert client.put(endpoint, json=body).status_code == 409
    assert client.delete(endpoint).status_code == 409
    assert client.delete("/api/openlist").is_success
    assert not client.get(endpoint).json()["connected"]
    assert client.get(endpoint).json()["uses_115"]


def _remote_version(monkeypatch):
    version = {"modified": "2026-01-01T00:00:00Z"}
    query = baidu.Disk.query

    def versioned(self, route, path, **kwargs):
        data = query(self, route, path, **kwargs)
        for row in data.get("content", [data]):
            row.update(version)
        return data

    monkeypatch.setattr(baidu.Disk, "query", versioned)
    return version


def test_interrupted_baidu_file_resumes_from_part_offset(disk, monkeypatch):
    client, route, worker, c, files = disk
    _remote_version(monkeypatch)
    files.clear()
    payload = VIDEO
    files["Show S01E01.mkv"] = payload
    offsets = []

    def resumable_stream(url, offset, size, **kwargs):
        offsets.append(offset)
        if len(offsets) == 1:
            yield payload[:64]
            raise OSError("transient drop")
        yield payload[offset:]

    monkeypatch.setattr(openlist, "stream", resumable_stream)
    assert client.post(route, json={"path": "Show"}).is_success
    worker._step()
    lib = worker.lib
    assert offsets == [0]
    assert not service.load_assets(lib.folder, lib.config(), c)["assets"]
    saved = next(baidu_jobs.jobs(lib.folder))
    baidu_jobs.save(lib.folder, {**saved, "due": 0})
    baidu_jobs.BaiduWorker(lib)._step()
    assert offsets == [0, 64]
    assets = service.load_assets(lib.folder, lib.config(), c)["assets"]
    assert len(assets) == 1 and Path(assets[0]["path"]).read_bytes() == payload
    assert not list(Path(lib.config()["download_root"]).rglob("*.part"))


def test_baidu_rechecks_remote_version_before_publishing(disk, monkeypatch, tmp_path):
    client, route, worker, _, files = disk
    files.pop("Show S01E01.chs.srt")
    version = _remote_version(monkeypatch)

    def changed(*args, **kwargs):
        yield VIDEO
        version["modified"] = "2026-01-02T00:00:00Z"

    monkeypatch.setattr(openlist, "stream", changed)
    assert client.post(route, json={"path": "Show"}).is_success
    worker._step()
    assert "云端文件发生变化" in client.get(route).text
    assert not list(tmp_path.rglob("*.part"))
    assert not list((tmp_path / "download").rglob("*.mkv"))


def test_stop_after_baidu_interruption_discards_only_owned_partial(disk, monkeypatch, tmp_path):
    client, route, worker, *_ = disk
    _remote_version(monkeypatch)

    def interrupted(*args, **kwargs):
        yield VIDEO[:64]
        raise OSError("connection lost")

    monkeypatch.setattr(openlist, "stream", interrupted)
    job = client.post(route, json={"path": "Show"}).json()
    worker._step()
    part = next(tmp_path.rglob("*.part"))
    other = part.with_name("other.part")
    other.write_bytes(b"keep")
    assert client.delete(route + "/" + job["id"]).is_success
    assert not part.exists()
    assert other.read_bytes() == b"keep"


def test_baidu_never_adopts_or_removes_replaced_partial(disk, monkeypatch, tmp_path):
    client, route, worker, c, files = disk
    _remote_version(monkeypatch)
    files.pop("Show S01E01.chs.srt")
    offsets = []

    def interrupted(url, offset, size, **kwargs):
        offsets.append(offset)
        if len(offsets) == 1:
            yield VIDEO[:64]
            raise OSError("connection lost")
        yield VIDEO[offset:]

    monkeypatch.setattr(openlist, "stream", interrupted)
    assert client.post(route, json={"path": "Show"}).is_success
    worker._step()
    part = next(tmp_path.rglob("*.part"))
    part.rename(part.with_suffix(".backup"))
    part.write_bytes(b"unrelated")
    saved = next(baidu_jobs.jobs(worker.lib.folder))
    baidu_jobs.save(worker.lib.folder, {**saved, "due": 0})
    worker._step()
    assert part.read_bytes() == b"unrelated"
    assert offsets == [0, 0]
    assets = service.load_assets(worker.lib.folder, worker.lib.config(), c)["assets"]
    assert Path(assets[0]["path"]).read_bytes() == VIDEO
