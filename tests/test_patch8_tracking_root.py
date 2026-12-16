"""修改点 8: 追番目录, Mikan subgroup release lists."""

from pathlib import Path
from unittest import mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import selection
from backend.clock import ManualClock
from backend.library import Library
from backend.media.publish import library_root
from backend.settings import library_root_for, validated
from backend.tracking import feeds
from backend.transfers.transport import Http
from tests.test_phase1_tracking import (  # noqa: F401  (autouse fixture)
    SAMPLE_MKV,
    _ensure_probe_when_ffprobe_missing,
    _make_demo_app,
)

SEASON = {
    "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900022"},
    "order": "aired",
    "keys": ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06"],
}
FEED = {
    "type": "mikan",
    "bangumi_id": "9004",
    "subgroup_id": "382",
    "subgroup_name": "喵萌奶茶屋",
    "url": "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
}


def _row(title, size, when, ident):
    return f"""
        <tr>
          <td><input type="checkbox" class="js-episode-select" data-magnet="magnet:?xt=urn:btih:{ident}"/></td>
          <td><a class="magnet-link-wrap" href="/Home/Episode/{ident}">{title}</a>
              <a class="js-magnet magnet-link">[复制磁连]</a></td>
          <td>{size}</td>
          <td>{when}</td>
          <td><a href="/Download/20261128/{ident}.torrent"><img/></a></td>
          <td></td>
        </tr>"""


MIKAN_PAGE = f"""<html><body><div class="central-container">
  <div class="subgroup-scroll-top-370"></div>
  <div class="subgroup-text" id="370">
    <a href="/Home/PublishGroup/223">LoliHouse</a>
    <a href="/RSS/Bangumi?bangumiId=4098&subgroupid=370" class="mikan-rss"><i></i></a>
    <a class="pull-right subgroup-subscribe">订阅</a>
  </div>
  <div class="episode-table">
    <table class="table">
      <thead><tr><th></th><th>番组名</th><th>大小</th><th>更新时间</th><th>下载</th><th>播放</th></tr></thead>
      <tbody>
        {_row("[SweetSub&amp;LoliHouse] 冰之城墙 / Koori no Jouheki - 23 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]", "546.55 MB", "2026/11/28 02:31", "c" * 40)}
        {_row("[SweetSub&amp;LoliHouse] 冰之城墙 / Koori no Jouheki - 22 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]", "456.84 MB", "2026/11/22 01:27", "e" * 40)}
      </tbody>
    </table>
  </div>
  <div class="subgroup-scroll-end-370"></div>
  <div class="subgroup-text" id="202">
    生肉/不明字幕
    <a href="/RSS/Bangumi?bangumiId=4098&subgroupid=202" class="mikan-rss"><i></i></a>
  </div>
  <div class="episode-table"><table><tbody>
    {_row("冰之城墙「氷の城壁」The Ramparts of Ice S02E09 1080p 日英双语-多国字幕", "909.4MB", "2026/11/27 00:00", "2" * 40)}
  </tbody></table></div>
  <div class="subgroup-scroll-end-202"></div>
  <div class="subgroup-text" id="357">
    <a href="/Home/PublishGroup/77">SweetSub</a>
    <a href="/RSS/Bangumi?bangumiId=4098&subgroupid=357" class="mikan-rss"><i></i></a>
  </div>
  <div class="episode-table"><table><tbody>
    {_row("[SweetSub][冰之城墙][Koori no Jouheki][23][WebRip][1080P][AVC 8bit][简日双语]", "333.8MB", "2026/11/28 02:29", "d" * 40)}
    {_row("[SweetSub][冰之城墙][Koori no Jouheki][22.5][WebRip][1080P][AVC 8bit][简日双语]", "120MB", "2026/11/25 02:29", "a" * 40)}
  </tbody></table></div>
  <a class="episode-expand js-expand-episode" data-subtitlegroupid="357">显示更多</a>
  <div class="subgroup-text" id="999">
    <a href="/Home/PublishGroup/9">空组</a>
    <a href="/RSS/Bangumi?bangumiId=4098&subgroupid=999" class="mikan-rss"><i></i></a>
  </div>
</div></body></html>""".encode()


# --- 2. 字幕组最近发布 -----------------------------------------------------------------


def test_mikan_subgroups_list_recent_releases_per_group():
    class Page:
        def get(self, url, params=None):
            assert url == "https://mikanani.me/Home/Bangumi/4098"
            return MIKAN_PAGE

    with mock.patch.object(feeds, "_mikan_http", lambda config: Page()):
        groups = feeds.mikan_subgroups("4098", {"mikan_base_url": "https://mikanani.me"}, mode="live")
    by_id = {g["subgroup_id"]: g for g in groups}
    assert list(by_id) == ["370", "202", "357", "999"]

    loli = by_id["370"]
    assert loli["name"] == "LoliHouse"
    assert loli["latest_episode"] == 23
    assert loli["updated_at"] == "2026-11-28 02:31"
    assert loli["tags"] == ["1080p", "简", "繁", "日", "内封"]
    assert loli["more"] is False
    assert loli["releases"] == [
        {
            "title": "[SweetSub&LoliHouse] 冰之城墙 / Koori no Jouheki - 23 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
            "size": "546.55 MB",
            "published": "2026-11-28 02:31",
            "episode": 23,
        },
        {
            "title": "[SweetSub&LoliHouse] 冰之城墙 / Koori no Jouheki - 22 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
            "size": "456.84 MB",
            "published": "2026-11-22 01:27",
            "episode": 22,
        },
    ]
    # A group without a publisher page keeps its plain-text name; SxxEyy numbers count.
    assert by_id["202"]["name"] == "生肉/不明字幕"
    assert by_id["202"]["latest_episode"] == 9
    assert by_id["202"]["tags"] == ["1080p", "日", "英"]
    # Decimal recaps carry no episode; Mikan's "显示更多" marks a truncated list.
    sweet = by_id["357"]
    assert [r["episode"] for r in sweet["releases"]] == [23, None]
    assert sweet["latest_episode"] == 23 and sweet["more"] is True
    # A group whose table is missing must not borrow the previous group's releases.
    assert by_id["999"]["releases"] == [] and by_id["999"]["latest_episode"] is None


def _mikan_search_page(bangumi, rows):
    """A Mikan search page: menus, the bangumi list, then a table of matching torrents."""
    listing = "".join(
        f"""
        <li><a href="/Home/Bangumi/{bid}" target="_blank">
          <span data-src="/images/Bangumi/202210/{bid}.jpg?width=400&amp;height=400" class="b-lazy"></span>
          <div class="an-info"><div class="an-info-group">
            <div class="an-text" title="{title}">{title}</div>
          </div></div>
        </a></li>"""
        for bid, title in bangumi
    )
    torrents = "".join(
        _row(f"[LoliHouse] 福星小子 2022 - {n:02d} [WebRip 1080p]", "512.3 MB", "2023/03/24 01:00", f"{n:040x}")
        for n in range(rows)
    )
    return f"""<html><body>
      <ul class="nav navbar-nav"><li><a href="/">首页</a></li></ul>
      <div class="central-container">
        {f'<ul class="list-inline an-ul" style="margin-top:20px;">{listing}</ul>' if bangumi else ""}
        <div class="header2"><span class="header2-text">搜索结果</span></div>
        <div class="episode-table"><table class="table"><tbody>{torrents}</tbody></table></div>
      </div></body></html>""".encode()


class _Trickle:
    """A response that hands a page out a little at a time, as Mikan does while rendering it."""

    def __init__(self, page, step=256):
        self.page, self.step, self.sent = page, step, 0

    def read1(self, n=-1):
        chunk = self.page[self.sent : self.sent + min(n, self.step)]
        self.sent += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _search(page, query="福星"):
    response = _Trickle(page)
    http = Http(direct=True, rate_limit=False)
    http.opener = mock.Mock(open=lambda req, timeout=None: response)
    with mock.patch.object(feeds, "_mikan_http", lambda config: http):
        items = feeds.search_mikan(query, {"mikan_base_url": "https://mikanani.me"}, mode="live")
    return items, response.sent


def test_mikan_search_stops_reading_after_the_bangumi_list():
    # 「福星」 matched 2 bangumi and 410 torrents; Mikan took up to two minutes to send them.
    page = _mikan_search_page([("2844", "福星小子"), ("3269", "福星小子 第二季")], rows=410)
    items, sent = _search(page)
    assert [(i["mikan_bangumi_id"], i["title"]) for i in items] == [
        ("2844", "福星小子"),
        ("3269", "福星小子 第二季"),
    ]
    assert items[0]["poster"] == "https://mikanani.me/images/Bangumi/202210/2844.jpg?width=400&height=400"
    list_end = page.find(b"</ul>", page.find(b"an-ul")) + len(b"</ul>")
    assert list_end <= sent < list_end + 256


def test_mikan_search_without_bangumi_stops_at_the_torrent_table():
    page = _mikan_search_page([], rows=200)
    items, sent = _search(page, "LoliHouse")
    assert items == []
    assert sent < page.find(b"episode-table") + 256

    # A page with neither part (nothing matched at all) is short and read to the end.
    empty = b"<html><body><div class='central-container'></div></body></html>"
    assert _search(empty, "zzqxyw") == ([], len(empty))


@pytest.mark.parametrize(
    "title, tags",
    [
        ("[桜都字幕组] 冰之城墙 [22][1080P][繁体内嵌]", ["1080p", "繁", "内嵌"]),
        ("[ToonsHub] Show - 01 [1080P][DUAL][CHS&CHT&JP&EN][MKV]", ["1080p", "简", "繁", "日", "英"]),
        ("[ANi] 春日环线 - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]", ["1080p", "繁"]),
        ("[喵萌奶茶屋] 日常 - 01 [4K][简日双语]", ["4K", "简", "日"]),
        ("Show without tags", []),
    ],
)
def test_release_tags(title, tags):
    assert feeds.release_tags(title) == tags


def test_demo_subgroups_carry_releases(tmp_path):
    groups = feeds.mikan_subgroups("9004", {"mikan_base_url": "https://mikanani.me"}, mode="demo")
    assert groups and all(g["releases"] for g in groups)
    first = groups[0]
    assert first["latest_episode"] == 2
    assert [r["published"] for r in first["releases"]] == sorted(
        (r["published"] for r in first["releases"]), reverse=True
    )


# --- 3. 追番目录 -----------------------------------------------------------------------


def _roots(tmp_path):
    cfg = {
        "download_root": str(tmp_path / "downloads"),
        "tv_root": str(tmp_path / "Anime"),
        "movie_root": str(tmp_path / "AnimeMovie"),
        "font_root": str(tmp_path / "Fonts"),
    }
    return cfg


def test_tracking_root_validation(tmp_path):
    app, _ = _make_demo_app(tmp_path)
    base = {**app.state.library.config(), **_roots(tmp_path)}
    assert base["tracking_root"] == ""
    assert validated(base, {"tracking_root": "  "})["tracking_root"] == ""
    ok = validated(base, {"tracking_root": str(tmp_path / "Bangumi") + " "})
    assert ok["tracking_root"] == str(tmp_path / "Bangumi")
    # Same folder as the Plex TV library just means "no separate folder".
    assert validated(base, {"tracking_root": base["tv_root"]})["tracking_root"] == base["tv_root"]
    for bad in (
        "Bangumi",
        str(tmp_path / "Anime" / "Bangumi"),
        str(tmp_path / "downloads" / "Bangumi"),
        str(tmp_path),
        str(Path(tmp_path.anchor)),
    ):
        with pytest.raises(HTTPException) as exc:
            validated(base, {"tracking_root": bad})
        assert exc.value.status_code == 422 and "追番目录" in exc.value.detail
    with pytest.raises(HTTPException) as fonts:
        validated(base, {"tracking_root": str(tmp_path / "Bangumi"), "font_root": str(tmp_path / "Bangumi" / "Fonts")})
    assert "追番目录" in fonts.value.detail


def test_library_root_for_and_collection_pinned_root():
    cfg = {"tv_root": "/v/Anime", "movie_root": "/v/Movie", "tracking_root": ""}
    assert library_root_for(cfg, "tv", tracking=True) == "/v/Anime"
    cfg["tracking_root"] = "/v/Bangumi"
    assert library_root_for(cfg, "tv", tracking=True) == "/v/Bangumi"
    assert library_root_for(cfg, "tv") == "/v/Anime"
    assert library_root_for(cfg, "movie", tracking=True) == "/v/Movie"
    collection = {"work": {"kind": "tv"}, "library_root": "/v/Bangumi"}
    assert library_root(cfg, collection) == Path("/v/Bangumi").resolve()
    assert library_root(cfg, {"work": {"kind": "tv"}}) == Path("/v/Anime").resolve()


def test_tracked_episodes_are_published_into_tracking_root(tmp_path):
    app, _ = _make_demo_app(tmp_path, clock=ManualClock(1_791_000_000.0))
    client = TestClient(app)
    library: Library = app.state.library
    bangumi = tmp_path / "Bangumi"
    saved = client.put("/api/settings", json={"tracking_root": str(bangumi)})
    assert saved.status_code == 200, saved.text

    res = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]})
    assert res.status_code == 200, res.text
    collection = res.json()["collection"]
    assert Path(collection["library_root"]) == bangumi
    cid = collection["id"]

    assert client.post(f"/api/collections/{cid}/subscription/poll").json()["submitted"] == 2
    library._work_once()
    col = client.get(f"/api/collections/{cid}").json()
    assert col["progress"]["published"] == 2
    for row in col["report"]["rows"]:
        if row.get("published"):
            dest = Path(row["destination"])
            assert dest.is_relative_to(bangumi), dest
            assert dest.read_bytes() == SAMPLE_MKV.read_bytes()
    tv_root = Path(library.config()["tv_root"])
    assert not any(p.suffix == ".mkv" for p in tv_root.rglob("*"))

    # The tracking folder can be tested like the other library folders.
    probe = client.post("/api/settings/test", json={"service": "tracking_root", "draft": {}})
    assert probe.status_code == 200 and probe.json()["ok"] is True


def test_existing_season_collection_keeps_its_folder(tmp_path):
    app, _ = _make_demo_app(tmp_path)
    client = TestClient(app)
    library: Library = app.state.library
    archive = library.create(**selection.resolve(library, SEASON))
    tv_root = library.config()["tv_root"]
    assert archive["library_root"] == tv_root

    client.put("/api/settings", json={"tracking_root": str(tmp_path / "Bangumi")})
    res = client.post("/api/subscriptions", json={**SEASON, "feeds": [FEED]})
    assert res.status_code == 200, res.text
    assert res.json()["collection"]["id"] == archive["id"]
    assert res.json()["collection"]["library_root"] == tv_root

    # Without a separate folder the directory test explains where tracked shows go.
    client.put("/api/settings", json={"tracking_root": ""})
    probe = client.post("/api/settings/test", json={"service": "tracking_root", "draft": {}})
    assert probe.json() == {
        "ok": True,
        "message": "未单独设置追番目录，将使用「设置 → 目录与入库」中的剧集库目录",
    }
