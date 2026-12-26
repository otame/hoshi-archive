"""U2 的站内搜索与私种交付。只使用虚构的页面、账号标识和种子。"""

import pytest

from backend.transfers import search, service, u2_auth
from backend.transfers.store import db
from backend.transfers.torrents import TransferError
from backend.transfers.transport import Http
from tests.test_public_sources import finish
from tests.test_transfers import INFO, C, bencode

CONFIG = {"mode": "live"}
RESULT = """<table class="torrents"><tbody><tr>
  <td>BDRip</td><td><table class="torrentname"><tr><td>
   <a href="details.php?id=42&amp;key=secret-1">[U2-Rip] 星轨档案 BDRip</a>
   <a href="download.php?id=42&amp;passkey=secret-2">下载</a>
  </td></tr></table></td><td>5</td>
  <td><time title="2026-01-03 14:05:06">昨天</time></td>
  <td>1.5<br>GiB</td><td><a>8</a></td>
</tr></tbody></table><a href="?search=BDRip&amp;page=1">下一页</a>""".encode()


@pytest.fixture
def connected(monkeypatch):
    saved = {"id": "a" * 32, "cookie": "secret-session"}
    monkeypatch.setattr(u2_auth, "read", lambda root: dict(saved))
    return saved


def find(root):
    result = search.start(root, CONFIG, C, {"sources": ["u2"], "query": "BDRip"})
    return finish(root, CONFIG, result)


@pytest.mark.integration
def test_u2_search_and_fetch_private_torrent(tmp_path, connected, monkeypatch):
    raw = bencode({b"announce": b"https://tracker.invalid/secret-passkey", b"info": INFO})
    requests = []

    def get(connection, path, config, *, params):
        requests.append((path, params))
        if path == "/torrents.php":
            assert params["search"] == "BDRip"
            if params["page"] == 0:
                return RESULT
            return b"<table class='torrents'></table>"
        if path == "/details.php":
            return b"""
              <a href="https://invalid.test/download.php?id=42&amp;key=foreign">bad</a>
              <a href="download.php?id=99">other</a>
              <a href="/download.php?id=42&amp;passkey=secret-3">download</a>"""
        assert path == "/download.php" and params == {"id": "42", "passkey": "secret-3"}
        return raw

    monkeypatch.setattr(u2_auth, "get", get)
    result = find(tmp_path)
    assert result["sources"][0]["has_more"] and len(requests) == 1
    [item] = result["items"]
    assert item["title"] == "[U2-Rip] 星轨档案 BDRip"
    assert (item["size_bytes"], item["seeders"]) == (1610612736, 8)
    assert item["published"] == "2026-01-03T14:05:06+08:00"
    assert not item["origins"][0]["detail_url"] and connected["id"] not in str(result)
    result = finish(tmp_path, CONFIG, search.more(tmp_path, CONFIG, result["id"], "u2", C))
    assert requests[-1][1]["page"] == 1 and not result["sources"][0]["has_more"]
    body = {"release_id": item["id"]}
    with pytest.raises(TransferError) as exc:
        service.submit(tmp_path, CONFIG, C, {**body, "downloader": "115"})
    assert exc.value.code == "CLOUD115" and len(requests) == 2
    prepared = service.prepare(tmp_path, CONFIG, C, body)
    payload, source, scope, *_ = prepared
    assert requests[-2] == ("/details.php", {"id": "42"})
    assert source == "u2" and payload.private and scope.startswith("u2:") and payload.raw == raw
    with db(tmp_path, "live") as conn:
        stored = conn.execute("SELECT items FROM results").fetchone()["items"]
    assert "secret" not in stored + str(result)

    # 同一下载器上只有 U2 私种默认持续保种，公开任务仍在入库后清理。
    config = {**CONFIG, "qb_url": "http://qb"}
    service.submit(tmp_path, config, C, body, prepared=prepared)
    config["u2_retention"] = "keep_seeding"
    service.submit(tmp_path, config, C, {"magnet": "magnet:?xt=urn:btih:" + "b" * 40})
    tasks = service.list_transfers(tmp_path, config, C["id"])
    assert {t["source"]: t["retention_mode"] for t in tasks} == {"u2": "keep_seeding", "manual": "retire_on_publish"}


@pytest.mark.integration
def test_u2_saved_results_do_not_follow_account_changes(tmp_path, connected, monkeypatch):
    requests = []

    def get(connection, path, config, *, params):
        requests.append(path)
        return RESULT

    monkeypatch.setattr(u2_auth, "get", get)
    result = find(tmp_path)
    body = {"release_id": result["items"][0]["id"]}
    connected["id"] = "b" * 32
    stale = finish(tmp_path, CONFIG, search.more(tmp_path, CONFIG, result["id"], "u2", C))
    assert stale["sources"][0]["status"] == "config_changed" and len(requests) == 1
    new = find(tmp_path)
    assert new["items"][0]["id"] != body["release_id"]
    with pytest.raises(TransferError) as account:
        service.prepare(tmp_path, CONFIG, C, body)
    assert account.value.code == "CONFIG_CHANGED"
    assert requests == ["/torrents.php", "/torrents.php"]


@pytest.mark.integration
def test_results_saved_by_the_removed_prowlarr_search_must_be_searched_again(
    tmp_path, connected, monkeypatch
):
    requests = []

    def get(connection, path, config, *, params):
        requests.append(path)
        return RESULT

    monkeypatch.setattr(u2_auth, "get", get)
    monkeypatch.setattr(Http, "_request", lambda *a, **kw: pytest.fail("向结果里保存的地址发了请求"))
    result = find(tmp_path)
    body = {"release_id": result["items"][0]["id"]}
    # 升级前经 Prowlarr 搜到的结果，保存的下载地址指向索引器，不是 U2 的种子编号。
    link = "http://prowlarr:9696/1/download?file=42"
    with db(tmp_path, "live") as conn:
        saved = conn.execute("SELECT items FROM results").fetchone()["items"]
        assert f"u2:{connected['id']}:42" in saved
        conn.execute("UPDATE results SET items=?", (saved.replace(f"u2:{connected['id']}:42", link),))
    config = {**CONFIG, "prowlarr_url": "http://prowlarr:9696", "prowlarr_key": "old-key"}
    # 下载和翻页都只提示重新搜索：不访问那个地址，也不把 U2 会话发给它。
    with pytest.raises(TransferError) as old:
        service.prepare(tmp_path, config, C, body)
    assert (old.value.code, old.value.status) == ("CONFIG_CHANGED", 409)
    assert "请重新搜索" in old.value.message
    stale = finish(tmp_path, config, search.more(tmp_path, config, result["id"], "u2", C))
    assert stale["sources"][0]["status"] == "config_changed"
    assert "请重新搜索" in stale["sources"][0]["message"] and not stale["sources"][0]["has_more"]
    assert requests == ["/torrents.php"]
