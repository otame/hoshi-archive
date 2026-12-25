import base64
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_media import MOVIE, SRT
from test_transfers import bencode

from backend.app import create_app
from backend.media import apply_plan, build_plan
from backend.selection import resolve
from backend.transfers import manifests, service, sources
from backend.transfers.client import QBittorrent
from backend.transfers.commands import CommandLocks
from backend.transfers.store import db, dumps, load
from backend.transfers.torrents import TransferError, torrent_payload
from tests.transfer_fixtures import advance_downloads

REF = {"provider": "tmdb", "kind": "tv", "source_id": "900001"}
KEYS = [f"S01E{n:02d}" for n in range(1, 13)]


def torrent(title, paths, v2):
    info = {b"name": title.encode()}
    if v2:
        tree = {}
        for path in paths:
            branch = tree
            for part in path.split("/"):
                branch = branch.setdefault(part.encode(), {})
            branch[b""] = {b"length": 1}
        info.update({b"meta version": 2, b"file tree": tree})
    else:
        info.update(
            {
                b"pieces": b"x" * 20,
                b"files": [
                    {b"length": 1, b"path": [part.encode() for part in path.split("/")]}
                    for path in paths
                ],
            }
        )
    return base64.b64encode(bencode({b"info": info})).decode()


@pytest.mark.integration
def test_file_manifest_precedes_pack_claims_and_manual_override(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post(
            "/api/collections", json={"work_ref": REF, "keys": KEYS}
        ).json()
        endpoint = "/api/collections/" + order["id"] + "/transfers"

        def submit(paths, confirmed=False, *, v2=False):
            return api.post(
                endpoint,
                json={
                    "torrent_base64": torrent("Show S01 [01-12]", paths, v2),
                    "confirm_season_pack": confirmed,
                },
            )

        incomplete = [
            [f"Show S02E{n:02d}.mkv" for n in range(1, 13)],
            ["Show S01E01.mkv", "NCOP01.mkv", "特典/Show S01E02-E12.mkv"],
            ["Show S01E01.mkv", "Show S01E01 alternate.mkv"],
            ["extras/NCED01.mkv", "subtitles/01-12.ass"],
            ["S01 Complete/E01.mkv", "S01 Complete/ED E02-E12.mkv"],
        ]
        for paths in incomplete:
            # 目录层级用 v2 文件树，其余用 v1 文件列表。
            response = submit(paths, True, v2=any("/" in path for path in paths))
            assert (
                response.status_code == 422
                and response.json()["detail"]["code"] == "NOT_SEASON_PACK"
            ), paths
        assert api.get(endpoint).json()["items"] == []
        for paths in [
            ["Show S01E01-S01E12.mkv"],
            ["S01E01E02.mkv", "S01E03+E04.mkv", "S01E05-E12.mkv"],
            [f"Show 第{n}話.mkv" for n in range(1, 13)],
            [f"S01E{n:02d}.mkv" for n in range(1, 13)] + ["Season 2/01.mkv"],
        ]:
            assert submit(paths).status_code == 202, paths
        assert submit(["Season 01/[01–06].mkv", "Season 01/[07-12].mkv"], v2=True).status_code == 202
        unclear = ["Show feature A.mkv", "Show feature B.mkv"]
        assert submit(unclear).status_code == 202
        assert submit(unclear, True).status_code == 202


@pytest.mark.integration
def test_verified_split_cour_uses_local_numbering_only_after_review(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        selected = api.post(
            "/api/collections",
            json={"work_ref": REF, "subject_id": 3304, "keys": KEYS[6:]},
        )
        assert selected.status_code == 200
        endpoint = "/api/collections/" + selected.json()["id"] + "/transfers"
        body = {
            "torrent_base64": torrent(
                "Show Complete", [f"[{n:02d}].mkv" for n in range(1, 7)], False
            )
        }
        assert api.post(endpoint, json=body).status_code == 202
        assert (
            api.post(endpoint, json={**body, "confirm_season_pack": True}).status_code
            == 202
        )
        body["torrent_base64"] = torrent("Show Complete", ["Show S01E07-E12.mkv"], True)
        assert api.post(endpoint, json=body).status_code == 202
        body["torrent_base64"] = torrent("Show Complete", ["Show S02E07-E12.mkv"], True)
        assert (
            api.post(endpoint, json={**body, "confirm_season_pack": True}).status_code
            == 422
        )


@pytest.mark.integration
def test_chosen_episodes_are_checked_file_by_file_before_download(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post("/api/collections", json={"work_ref": REF, "keys": KEYS}).json()
        endpoint = "/api/collections/" + order["id"] + "/transfers"

        def check(paths, keys, **options):
            body = {"torrent_base64": torrent("Show S01", paths, False), "target_keys": keys, **options}
            listed = api.post(endpoint + "/inspect", json=body)
            assert listed.is_success, listed.text
            return listed.json(), body

        paths = [
            "Show S01E02.mkv", "Show S01E03.mkv", "Show S01E04.mkv", "Show S01E04 alternate.mkv",
            "Show S01E06.mkv", "Show S01E05.5.mkv", "Show S02E01.mkv", "Show S01E02.chs.ass",
        ]
        # 只核对一集：带上集号偏移，已经有的和别的集都不算缺。
        single, _ = check(["Show - 14.mkv"], ["S01E02"], role="episode", episode_offset=-12)
        assert single["ok"] and single["files"][0]["keys"] == ["S01E02"] and not single["missing"]
        # 提交时不接受的参数组合，核对时就说明。
        for path in ("", "/inspect"):
            mixed = api.post(endpoint + path, json={
                "release_id": "r", "origin_id": "o", "target_keys": KEYS[:1], "subtitle_assumption": "detect",
            })
            assert mixed.status_code == 400 and "subtitle_assumption" in mixed.text
        # 电影提交时定过的文件记在这个下载上。
        film = api.post("/api/collections", json={
            "work_ref": {"provider": "tmdb", "kind": "movie", "source_id": "900002"}, "keys": ["movie"],
        }).json()
        sent = api.post(f"/api/collections/{film['id']}/transfers", json={
            "torrent_base64": torrent("Avant-Title", ["Avant-Title.mkv"], False),
            "files": {"Avant-Title.mkv": "movie"},
        })
        assert sent.status_code == 202, sent.text
        row, = service.list_transfers(api.app.state.library.folder, {"mode": "demo"}, film["id"])
        assert service._link_meta(row)["selected"]["files"] == {"Avant-Title.mkv": "movie"}

        wrong, body = check(paths, KEYS[1:6])
        assert not wrong["ok"] and wrong["missing"] == ["S01E05"] and wrong["subtitles"] == 1
        # 不入库的视频不下载，三种体积分开报（夹具里每个文件 1 字节）。
        assert wrong["sizes"] == {
            "total": 8, "download": 4, "library": 3, "partial": True, "unused_videos": 4, "unused_bytes": 4,
        }
        assert [f["state"] for f in wrong["files"]] == [
            "match", "match", "duplicate", "duplicate", "match", "unknown", "outside",
        ]
        refused = api.post(endpoint, json=body)
        assert refused.status_code == 422
        assert refused.json()["detail"]["coverage"]["missing"] == ["S01E05"]
        # 定过集号也不能把小数集当正片，勾选确认同样不能越过缺集。
        forced, body = check(
            paths, KEYS[1:6], confirm_season_pack=True,
            files={"Show S01E05.5.mkv": "S01E05", "Show S02E01.mkv": "", "Show S01E04 alternate.mkv": ""},
        )
        assert [f["relative"] for f in forced["files"] if f["state"] == "conflict"] == ["Show S01E05.5.mkv"]
        assert api.post(endpoint, json=body).status_code == 422
        assert api.get(endpoint).json()["items"] == []

        # 一集拆成两个文件：说明先后以后算同一集，段数不连着时仍然拦下。
        halves = ["Show S01E02.mkv", "Show S01E03.mkv", "Show S01E04.mkv"]
        for split, ok in (((1, 2), True), ((1, 3), False), ((2,), False)):
            files = dict(zip(halves, (f"S01E02#{n}" for n in split)))
            joined, body = check(halves, KEYS[1:2], files={**dict.fromkeys(halves, ""), **files})
            assert joined["ok"] is ok, joined
            assert [f.get("part") for f in joined["files"]][: len(split)] == list(split)
            if not ok:
                assert "分段" in joined["message"] and api.post(endpoint, json=body).status_code == 422
        fits, body = check(
            [f"Show S01E{n:02d}.mkv" for n in range(2, 8)], KEYS[1:6], files={"Show S01E07.mkv": ""}
        )
        assert fits["ok"], fits
        assert api.post(endpoint, json=body).status_code == 202
        task, = api.get(endpoint).json()["items"]
        assert task["selected_keys"] == KEYS[1:6]

        # 后半季从 01 重新数：先提示偏移，设好以后只报真正缺的那一集。
        later = [f"Show [{n:02d}].mkv" for n in range(1, 7)]
        plain, _ = check(later, KEYS[6:])
        assert not plain["ok"] and plain["suggested_offset"] == 6
        shifted, body = check(later, KEYS[6:], episode_offset=6)
        assert shifted["ok"] and [f["keys"] for f in shifted["files"]] == [[k] for k in KEYS[6:]]
        short, _ = check(later[:2] + later[3:], KEYS[6:], episode_offset=6)
        assert not short["ok"] and short["missing"] == ["S01E09"]
        assert api.post(endpoint, json=body).status_code == 202


@pytest.mark.integration
def test_listing_tells_the_packs_subtitle_claim_from_each_videos_own_files(tmp_path):
    episodes = [f"TV/Show S01E{n:02d}.mkv" for n in range(1, 13)]
    credit_free = [f"TV NC/Show S01E{n:02d}.mkv" for n in (1, 2)]
    films = [f"Movies/Show Movie {n}.mkv" for n in (1, 2)]
    covered = [*episodes, *credit_free]
    subtitles = [p.replace(".mkv", f".{tag}.ass") for p in covered for tag in ("chs", "cht")]
    paths = [*covered, *films, *subtitles, "Subs/readme.ass"]
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post("/api/collections", json={"work_ref": REF, "keys": KEYS}).json()
        found = api.post(
            "/api/collections/" + order["id"] + "/transfers/inspect",
            json={"torrent_base64": torrent("Show S01 + Movie [简繁外挂]", paths, False)},
        ).json()["subtitle_files"]
    assert found["claim"] == "简繁、外挂"
    videos = {v["relative"]: v for v in found["videos"]}
    assert {tuple(videos[p]["languages"]) for p in covered} == {("zh-Hans", "zh-Hant")}
    assert [videos[p]["bonus"] for p in credit_free] == [True, True]
    # 标题写了「简繁」，电影自己没有外挂，不能算已齐。
    assert [videos[p]["languages"] for p in films] == [[], []]
    assert found["unmatched"] == ["Subs/readme.ass"]


@pytest.mark.integration
def test_unnumbered_and_decimal_specials_follow_the_users_choice_unless_contradicted(tmp_path):
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post(
            "/api/collections", json={"work_ref": REF, "keys": ["S00E01", "S00E02"]}
        ).json()
        title = next(t["title"] for t in order["targets"] if t["key"] == "S00E01")
        endpoint = "/api/collections/" + order["id"] + "/transfers"

        def submit(paths, **files):
            return api.post(endpoint, json={
                "torrent_base64": torrent("Show SP", paths, False), "target_keys": ["S00E02"],
                "files": {paths[0]: "S00E02"} if files.get("chosen", True) else None,
            })

        # 只有 SP 字样或小数集号时不猜，要用户指定；片名或正片集号对不上的，指定了也不收。
        assert submit(["Show SP 1080p.mkv"], chosen=False).status_code == 422
        for wrong in ([f"{title}.mkv"], ["Show S01E12.mkv"], ["Show SP.mkv", "Show SP v2.mkv"]):
            refused = submit(wrong)
            assert refused.status_code == 422, wrong
            assert refused.json()["detail"]["coverage"]["files"], wrong
        assert api.get(endpoint).json()["items"] == []
        assert submit(["Show SP 1080p.mkv"]).status_code == 202
        assert api.get(endpoint).json()["items"][0]["selected_keys"] == ["S00E02"]
        assert submit(["Show [24.5].mkv"]).status_code == 409, "已有下载占用这一集"


@pytest.mark.integration
def test_restarted_numbers_and_their_subtitles_publish_on_the_chosen_episodes(tmp_path):
    downloads = tmp_path / "downloads"
    config = {"mode": "demo", "download_root": str(downloads), "tv_root": str(tmp_path / "TV")}
    order = {
        "id": "later", "order": "aired", "policy": {"season_pack": True},
        "work": {"kind": "tv", "title": "Demo Show", "provider": "tmdb", "source_id": "900001", "year": 2024},
        "targets": [{"season": 1, "episode": n, "key": f"S01E{n:02d}"} for n in range(1, 15)],
    }
    scope = {"keys": ["S01E13", "S01E14"], "offset": 12, "files": {"[03].mkv": ""}}
    assets = []
    for name in ("[01].mkv", "[02].mkv", "[03].mkv", "[01].chs.srt", "[02].chs.srt"):
        path = downloads / "Demo Show" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SRT if name.endswith("srt") else MOVIE.read_bytes())
        assets.append({
            "relative": f"Demo Show/{name}", "path": str(path), "transfer_id": "pack",
            "release": "Demo Show Part 2", "selected": scope,
        })
    plan = build_plan(tmp_path, config, order, assets)
    assert not plan["issues"], plan["issues"]
    assert not apply_plan(tmp_path, config, order, plan)["issues"]
    done = build_plan(tmp_path, config, order, assets)
    rows = {r["key"]: r for r in done["rows"] if r["published"]}
    assert set(rows) == set(scope["keys"]) and all(r["subtitle"] for r in rows.values())


@pytest.mark.integration
@pytest.mark.parametrize("legacy", [False, True])
def test_contradictory_release_creates_no_transfer_or_empty_collection(
    tmp_path, legacy
):
    app = create_app(tmp_path, "demo", start_worker=False)
    lib = app.state.library
    selection = {"work_ref": REF, "keys": KEYS, "sources": ["nyaa"]}
    with TestClient(app) as api:
        if legacy:
            old = resolve(lib, selection)
            old["policy"].pop("season_pack")
            existing = lib.create(**old)
        sid = api.post("/api/work-searches", json=selection).json()["id"]
        with db(lib.folder, "demo") as conn:
            items = load(
                conn.execute(
                    "SELECT items FROM results WHERE search_id=?", (sid,)
                ).fetchone()[0]
            )
            hit = items[0]
            origin = hit["origins"][0]
            params = dict(parse_qsl(urlsplit(origin["_download"]).query))
            origin["_download"] = "magnet:?" + urlencode(
                {**params, "dn": "Show S01E01.mkv"}
            )
            conn.execute(
                "UPDATE results SET items=? WHERE search_id=?", (dumps(items), sid)
            )
        response = api.post(
            "/api/work-searches/" + sid + "/download",
            json={
                "release_id": hit["id"],
                "origin_id": origin["id"],
                "confirm_season_pack": True,
            },
        )
        assert response.status_code == 422
        assert len(api.get("/api/collections").json()["items"]) == int(legacy)
        if legacy:
            assert (
                api.get("/api/collections/" + existing["id"] + "/transfers").json()[
                    "items"
                ]
                == []
            )
            assert "season_pack" not in lib.collection(existing["id"])["policy"]


class FakeDownloader:
    def __init__(self):
        self.rows = []
        self.paths = []
        self.calls = []
        self.holds = []

    def torrents(self):
        return self.rows

    def files(self, ident):
        return [
            {"name": path, "priority": priority, "progress": 0.1, "index": index}
            for index, (path, priority) in enumerate(self.paths)
        ]

    def set_file_priority(self, ident, indexes, priority):
        for index in indexes:
            self.paths[index] = (self.paths[index][0], priority)

    def add(self, payload, tag):
        self.holds.append(payload.stop_at_metadata)
        self.rows.append(
            {
                "hash": payload.hashes[0],
                "tags": tag,
                "size": 10000,
                "amount_left": 9990,
                "state": "metaDL",
                "progress": 0.001,
                "private": False,
            }
        )

    def control(self, command, ident):
        self.calls.append(command)
        self.rows[0]["state"] = {"stop": "stoppedDL", "start": "downloading"}[command]


@pytest.mark.integration
@pytest.mark.parametrize("owner", ["exclusive", "external", "shared"])
def test_delayed_metadata_checks_only_selected_files_and_protects_other_users(
    tmp_path, monkeypatch, owner
):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    scope = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in range(1, 4)],
        "policy": {"season_pack": True},
    }
    ident = "b" * 40
    payload = {"magnet": "magnet:?xt=urn:btih:" + ident + "&dn=Show+S01+Complete"}
    q = FakeDownloader()
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    if owner == "external":
        q.rows.append(
            {
                "hash": ident,
                "tags": "outside",
                "state": "metaDL",
                "progress": 0.01,
                "private": False,
            }
        )
    service.submit(tmp_path, config, scope, payload)
    if owner == "shared":
        service.submit(
            tmp_path,
            config,
            {"id": "other", "policy": {}, "targets": scope["targets"][:1]},
            payload,
        )
    assert not advance_downloads(tmp_path, config, scope)["assets"]
    assert q.holds == {"exclusive": [True], "external": [], "shared": [False]}[owner]
    q.rows[0]["state"] = "downloading"
    q.paths = [("Show S01E01.mkv", 1), ("NCOP.mkv", 1), ("Show S01E02-E03.mkv", 0)]
    invalid = advance_downloads(tmp_path, config, scope)
    assert (
        invalid["assets"] == []
        and invalid["transfers"][0]["status"] == "pack_incomplete"
    )
    assert q.calls == (["stop"] if owner == "exclusive" else [])
    q.rows[0]["state"] = "stoppedDL"
    q.paths = [("Show S01E01-E03.mkv", 1)]
    advance_downloads(tmp_path, config, scope)
    assert q.calls == (["stop", "start"] if owner == "exclusive" else [])
    # After passing the metadata hold, a manual pause stays paused.
    q.rows[0]["state"] = "stoppedDL"
    advance_downloads(tmp_path, config, scope)
    assert q.calls == (["stop", "start"] if owner == "exclusive" else [])


@pytest.mark.integration
def test_uncertain_delayed_pack_requires_confirmation_and_missing_cannot_be_overridden(
    tmp_path, monkeypatch
):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    scope = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in (1, 2)],
        "policy": {"season_pack": True},
    }
    q = FakeDownloader()
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    t = service.submit(
        tmp_path,
        config,
        scope,
        {"magnet": "magnet:?xt=urn:btih:" + "e" * 40 + "&dn=Show+Complete"},
    )
    advance_downloads(tmp_path, config, scope)
    q.rows[0]["state"] = "stoppedDL"
    names = [f"Feature {n:03d}.mkv" for n in range(250)]
    q.paths = [(name, 1) for name in names]
    pending = advance_downloads(tmp_path, config, scope)
    assert pending["transfers"][0]["status"] == "pack_review"
    issue, = pending["issues"]
    assert (issue["code"], issue["message"]) == (
        "CHECK_SEASON_PACK",
        "文件清单的集号或分季方式需要核对，请查看来源并确认覆盖整季",
    )
    assert issue["assets"] == [{"relative": n} for n in names[:200]]
    assert q.calls == []
    # 核对期间 qB 意外开始下载，必须先停下，等人工确认后才能启动。
    q.rows[0]["state"] = "downloading"
    assert advance_downloads(tmp_path, config, scope)["issues"] == [issue]
    assert q.calls == ["stop"]
    with db(tmp_path, "live") as conn:
        assert conn.execute("SELECT transfer_id FROM season_metadata_holds").fetchone()[0] == t["id"]
    service.confirm_manifest(tmp_path, config, scope, t["id"])
    advance_downloads(tmp_path, config, scope)
    assert q.calls == ["stop", "start"]
    q.paths = [("E01.mkv", 1), ("Ending.mkv", 1)]
    assert (
        advance_downloads(tmp_path, config, scope)["transfers"][0]["status"]
        == "pack_incomplete"
    )
    assert q.calls == ["stop", "start", "stop"]


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    """一个等过元数据的整季任务，``files`` 给出下载器随后列出的文件。"""
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}

    def start(targets, title="Show Complete", ident="c" * 40):
        q, root = FakeDownloader(), tmp_path / title / ident
        monkeypatch.setattr(service, "QBittorrent", lambda _: q)
        scope = {"id": "season", "targets": targets, "policy": {"season_pack": True}}
        magnet = f"magnet:?xt=urn:btih:{ident}&dn=" + title.replace(" ", "+")
        task = service.submit(root, config, scope, {"magnet": magnet})
        advance_downloads(root, config, scope)

        def files(names):
            q.rows[0]["state"] = "stoppedDL"
            q.paths = [(name, 1) for name in names]
            return advance_downloads(root, config, scope)["transfers"][0]

        def confirm(**body):
            service.confirm_manifest(root, config, scope, task["id"], body)
            return advance_downloads(root, config, scope)["transfers"][0]

        return SimpleNamespace(
            id=task["id"], files=files, confirm=confirm, qb=q, root=root, config=config
        )

    return start


@pytest.mark.integration
def test_incomplete_pack_continues_with_the_episodes_it_has(waiting):
    task = waiting([{"season": 1, "episode": n} for n in (1, 2, 3)])
    held = task.files(["Show/Show S01E01.mkv", "Show/Show S01E03.mkv"])
    assert held["status"] == "pack_incomplete" and held["coverage"]["missing"] == ["S01E02"]
    with pytest.raises(TransferError, match="缺 S01E02"):
        task.confirm(target_keys=["S01E01", "S01E02"], files={"Show/Show S01E03.mkv": ""})
    assert task.qb.calls == []
    resumed = task.confirm(target_keys=["S01E01", "S01E03"])
    assert resumed["selected_keys"] == ["S01E01", "S01E03"]
    assert not resumed.get("coverage") and task.qb.calls == ["start"]


@pytest.mark.integration
def test_left_out_videos_are_not_downloaded_until_the_range_includes_them(waiting):
    """只收几集时，qB 里只留要用的文件。改选以后收回来，用户自己取消的文件始终不动。"""
    task = waiting([{"season": 1, "episode": n} for n in (1, 2, 3)])
    names = [f"Show/Show S01E0{n}.mkv" for n in (1, 2, 3)]
    task.files([*names, "Show/Sample.txt"])
    task.qb.paths[3] = ("Show/Sample.txt", 0)

    def wanted():
        return [priority for _, priority in task.qb.paths]

    task.confirm(target_keys=["S01E01"], files={names[1]: "", names[2]: ""})
    assert wanted() == [1, 0, 0, 0]
    listed = task.confirm(target_keys=["S01E01", "S01E03"], files={names[1]: ""})
    assert wanted() == [1, 0, 1, 0]
    assert listed["status"] not in ("pack_incomplete", "pack_review")
    # 先改好文件再放行，不会先把不要的文件下载下来。
    assert task.qb.calls.count("start") == 1


@pytest.mark.integration
def test_single_target_and_single_file_need_only_one_confirmation(waiting):
    # 两个同名文件分不出是哪一个，要由用户指定。
    target, same = [{"season": 0, "episode": 1}], ["Show/A/Show.mkv", "Show/B/Show.mkv"]
    task = waiting(target, "Show SP")
    assert task.files(same)["status"] == "pack_review"
    with pytest.raises(TransferError) as unclear:
        task.confirm()
    assert [f["relative"] for f in unclear.value.coverage["files"]] == same
    assert task.qb.calls == []

    task = waiting(target, "Show TVSP")
    assert task.files(["Show/Show TVSP.mkv"])["status"] == "pack_review"
    settled = task.confirm()
    assert settled["selected_keys"] == ["S00E01"] and task.qb.calls == ["start"]
    with db(task.root, "live") as conn:
        saved = load(conn.execute("SELECT selection FROM season_pack_links").fetchone()[0])
    assert saved["selected"]["files"] == {"Show/Show TVSP.mkv": "S00E01"}


@pytest.mark.integration
def test_missing_metadata_is_taken_from_the_same_torrent_only(waiting, monkeypatch):
    raw = torrent("Show Complete", ["Show S01E01.mkv", "Show S01E02.mkv"], False)
    other = torrent("Show Complete", ["Show S01E01.mkv", "Show S01E02 v2.mkv"], False)
    ident = torrent_payload(base64.b64decode(raw)).hashes[0]
    task = waiting([{"season": 1, "episode": n} for n in (1, 2)], ident=ident)
    library = SimpleNamespace(
        folder=task.root, config=lambda: task.config, runnable=lambda _: True,
        download_commands=CommandLocks(),
    )
    sent = []
    monkeypatch.setattr(task.qb, "add", lambda payload, tag: sent.append((payload.raw, tag)))
    monkeypatch.setattr(manifests, "QBittorrent", lambda _: task.qb)
    with pytest.raises(TransferError) as changed:
        manifests.fetch(library, "season", task.id, other)
    assert changed.value.code == "HASH_CONFLICT" and not sent

    listed = sources.make_item(
        "nyaa", "Show Complete", "https://nyaa.si/view/1", "magnet:?xt=urn:btih:" + ident
    )
    monkeypatch.setattr(
        manifests, "query_source", lambda source, *_: ([listed] if source == "nyaa" else [], False)
    )
    served = [base64.b64decode(other), base64.b64decode(raw)]
    monkeypatch.setattr(
        manifests, "source_http", lambda *_: SimpleNamespace(get=lambda link: served.pop(0))
    )
    with pytest.raises(TransferError) as changed:
        manifests.fetch(library, "season", task.id)
    assert changed.value.code == "HASH_CONFLICT" and not sent

    # 新版 qB 对已有的任务答 409：读原来的任务说明结果，不报外部错误让人反复提交。
    def conflict(payload, tag):
        sent.append((payload.raw, tag))
        raise TransferError("UPSTREAM_HTTP", "外部服务返回 HTTP 409", 502, http_status=409)

    monkeypatch.setattr(task.qb, "add", conflict)
    task.qb.rows[0].update(save_path="/downloads", content_path="")
    found = manifests.fetch(library, "season", task.id)
    assert (found["source"], found["videos"]) == ("nyaa", 2)
    assert found["state"] == "waiting" and "不用重复提交" in found["message"]
    row, = service.list_transfers(task.root, task.config, "season")
    assert row["id"] == task.id and sent == [(base64.b64decode(raw), row["tag"])]
    with pytest.raises(TransferError, match="没有在等文件清单"):
        manifests.fetch(library, "season", task.id)


@pytest.mark.integration
def test_blocked_torrent_host_is_explained_without_touching_the_waiting_download(waiting, monkeypatch):
    ident = "d" * 40
    task = waiting([{"season": 1, "episode": 1}], ident=ident)
    library = SimpleNamespace(
        folder=task.root, config=lambda: task.config, runnable=lambda _: True,
        download_commands=CommandLocks(),
    )
    monkeypatch.setattr(manifests, "QBittorrent", lambda _: task.qb)
    page = "https://share.dmhy.org/topics/view/1_show.html"
    listed = sources.make_item("dmhy", "Show Complete", page, "magnet:?xt=urn:btih:" + ident)
    monkeypatch.setattr(
        manifests, "query_source", lambda source, *_: ([listed] if source == "dmhy" else [], False)
    )
    body = {"html": f'<a href="//dl.dmhy.org/2026/01/01/{ident}.torrent">'}
    monkeypatch.setattr(
        manifests, "source_http",
        lambda *_: SimpleNamespace(get=lambda _url: body["html"].encode()),
    )
    answers = {"ip": "198.18.0.7"}  # 代理的虚拟 IP，属于保留地址

    def resolve_host(*_args, **_kwargs):
        if not answers["ip"]:
            raise OSError("no such host")
        return [(2, 1, 6, "", (answers["ip"], 443))]

    monkeypatch.setattr("backend.tracking.feeds.socket.getaddrinfo", resolve_host)
    before = service.list_transfers(task.root, task.config, "season")

    def refused():
        with pytest.raises(TransferError) as found:
            manifests.fetch(library, "season", task.id)
        text = found.value.message
        assert "自定义 RSS" not in text and "dl.dmhy.org" not in text and ident not in text
        assert "会继续等待元数据" in text and "动漫花园" in text
        return found.value.code, text

    code, text = refused()
    assert code == "MANIFEST_ADDRESS_BLOCKED" and "保留地址" in text and "代理" in text
    answers["ip"] = ""
    assert refused()[0] == "MANIFEST_SOURCE_UNAVAILABLE"
    body["html"] = "<p>只有磁力链接</p>"
    assert refused()[0] == "NO_MANIFEST"
    assert service.list_transfers(task.root, task.config, "season") == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "case", ["unknown", "complete", "external", "legacy_confirmed"]
)
def test_raw_torrent_first_add_and_review(tmp_path, monkeypatch, case):
    config = {"mode": "live", "qb_url": "http://127.0.0.1:19876"}
    selection = {
        "id": "season",
        "targets": [{"season": 1, "episode": n} for n in (1, 2)],
        "policy": {"season_pack": True},
    }
    names = (
        ["S01E01.mkv", "S01E02.mkv"]
        if case == "complete"
        else ["Feature A.mkv", "Feature B.mkv"]
    )
    encoded = torrent("Show BDRip", names, False)
    payload = torrent_payload(base64.b64decode(encoded))
    sent = []
    wire = QBittorrent(config)
    monkeypatch.setattr(
        wire.http, "send", lambda url, data, headers: sent.append(data) or b"Ok."
    )
    q = FakeDownloader()
    q.paths = [(name, 1) for name in names]

    def add(p, tag):
        wire.add(p, tag)
        q.rows.append(
            {
                "hash": p.hashes[0],
                "tags": tag,
                "state": "stoppedDL" if p.start_stopped else "downloading",
                "progress": 0,
                "private": False,
            }
        )

    monkeypatch.setattr(q, "add", add)
    monkeypatch.setattr(service, "QBittorrent", lambda _: q)
    if case == "external":
        q.rows.append(
            {
                "hash": payload.hashes[0],
                "tags": "outside",
                "state": "stoppedDL",
                "progress": 0,
                "private": False,
            }
        )
    body = {"torrent_base64": encoded, "idempotency_key": "retry"}
    if case == "legacy_confirmed":
        body["confirm_season_pack"] = True
    receipt = service.submit(tmp_path, config, selection, body)
    report = advance_downloads(tmp_path, config, selection)
    if case == "external":
        assert sent == []
    else:
        assert len(sent) == 1 and payload.raw in sent[0]
        assert (b'name="stopped"\r\n\r\ntrue' in sent[0]) == (case == "unknown")
        assert b'name="stopCondition"' not in sent[0]
    assert q.calls == []
    if case in ("unknown", "external"):
        assert report["transfers"][0]["status"] == "pack_review"
        assert not service.list_transfers(tmp_path, config, selection["id"])[0][
            "pack_confirmed"
        ]
        assert service.submit(tmp_path, config, selection, body)["id"] == receipt["id"]
        assert (
            advance_downloads(tmp_path, config, selection)["transfers"][0]["status"]
            == "pack_review"
        )
        service.confirm_manifest(tmp_path, config, selection, receipt["id"])
        advance_downloads(tmp_path, config, selection)
        advance_downloads(tmp_path, config, selection)
        assert q.calls == (["start"] if case == "unknown" else [])
        assert q.rows[0]["state"] == (
            "downloading" if case == "unknown" else "stoppedDL"
        )
    else:
        assert report["transfers"][0]["status"] == "downloading"


@pytest.mark.integration
def test_dual_numbered_season_manifest_and_drift_check(tmp_path):
    from backend.transfers import season_pack

    s4 = {
        "work": {"kind": "tv", "title": "Slime Tale", "aliases": []},
        "policy": {"season_pack": True},
        "targets": [{"key": f"S04E{n:02d}", "season": 4, "episode": n} for n in range(1, 25)],
    }
    title = "[SubGroup] Slime Tale S04 01-24 (73-96) [BDRip 1080p]"
    assert season_pack.status(title, s4) == "season"
    paths = [f"[SubGroup] Slime Tale S04 - {n:02d}({72 + n}) [1080p].mkv" for n in range(1, 25)]
    inspected = service.inspect(
        tmp_path, {"mode": "demo"}, s4, {"torrent_base64": torrent(title, paths, False)}
    )
    assert inspected["ok"] and inspected["missing"] == []
    assert "01–24" in (inspected.get("title_note") or "") and "73–96" in inspected["title_note"]
    assert inspected["files"][0]["keys"] == ["S04E01"] and inspected["files"][0]["running"] == [73]
    assert inspected["files"][-1]["keys"] == ["S04E24"] and inspected["files"][-1]["running"] == [96]

    # 缺第 12 集时明确列出目标缺口。
    short = service.inspect(
        tmp_path,
        {"mode": "demo"},
        s4,
        {"torrent_base64": torrent(title, paths[:11] + paths[12:], False)},
    )
    assert not short["ok"] and short["missing"] == ["S04E12"]
    # 累计号差值突变（12 对应 99 而非 84）标为冲突并阻止通过。
    drifted = paths[:11] + ["[SubGroup] Slime Tale S04 - 12(99) [1080p].mkv"] + paths[12:]
    bad = service.inspect(
        tmp_path, {"mode": "demo"}, s4, {"torrent_base64": torrent(title, drifted, False)}
    )
    assert not bad["ok"] and bad["missing"] == ["S04E12"]
    assert any(f["relative"].endswith("12(99) [1080p].mkv") and f["state"] == "conflict" for f in bad["files"])
    # 完整 12 集的第二季（S02E01..E12）一次识别全部文件。
    s2 = {
        "work": {"kind": "tv", "title": "Slime Tale", "aliases": []},
        "policy": {"season_pack": True},
        "targets": [{"key": f"S02E{n:02d}", "season": 2, "episode": n} for n in range(1, 13)],
    }
    s2_paths = [f"[SubGroup] Slime Tale S02E{n:02d} [1080p].mkv" for n in range(1, 13)]
    s2_res = service.inspect(
        tmp_path, {"mode": "demo"}, s2, {"torrent_base64": torrent("Slime Tale S02 [01-12]", s2_paths, False)}
    )
    assert s2_res["ok"] and len(s2_res["files"]) == 12


@pytest.mark.integration
def test_movie_manifest_rejects_audio_or_archive_and_groups_encoding_variants(tmp_path, monkeypatch):
    movie_ref = {"provider": "tmdb", "kind": "movie", "source_id": "900002"}
    with TestClient(create_app(tmp_path, "demo", start_worker=False)) as api:
        order = api.post("/api/collections", json={"work_ref": movie_ref, "keys": ["movie"]}).json()
        base = "/api/collections/" + order["id"] + "/transfers"

        # 纯音频清单（4 首 / 1 首 FLAC）不能作为电影正片提交。
        for tracks in ([f"0{i} Theme.flac" for i in range(1, 5)], ["Theme Song.flac"]):
            body = {"torrent_base64": torrent("Moon Waltz 主題歌 [FLAC]", tracks, False)}
            check = api.post(base + "/inspect", json=body).json()
            assert check["content_kind"] == "audio" and not check["ok"]
            refused = api.post(base, json=body)
            assert refused.status_code == 422 and refused.json()["detail"]["code"] == "NO_VIDEO_IN_PACK"

        # 搜索结果里的磁力看不到清单，标题写明是主题曲的同样不提交。
        found = {"title": "Moon Waltz 主題歌「Theme」[Hi-Res]"}, {
            "source": "dmhy", "_download": "magnet:?xt=urn:btih:" + "c" * 40, "_hash": ""}
        monkeypatch.setattr(service.search, "resolve_item", lambda *_: found)
        refused = api.post(base, json={"release_id": "r", "origin_id": "o"})
        assert refused.status_code == 422 and refused.json()["detail"]["code"] == "NO_VIDEO_IN_PACK"

        # 未解压压缩包提示待核且不直接提交。
        arc_body = {"torrent_base64": torrent("Moon Waltz 主题曲.zip", ["Theme.zip"], False)}
        arc_check = api.post(base + "/inspect", json=arc_body).json()
        assert arc_check["content_kind"] == "archive" and not arc_check["ok"]
        assert api.post(base, json=arc_body).status_code == 422

        # 9 文件电影包：正片 3 种编码互为备选，舞台问候与观影礼仪各 3 份归入附加短片，不计入正片覆盖。
        nine = [
            "Moon Waltz [1080p HEVC FLAC].mkv",
            "Moon Waltz [1080p AVC FLAC].mkv",
            "Moon Waltz [1080p AV1 Opus].mkv",
            "Moon Waltz 舞台问候 [1080p HEVC].mkv",
            "Moon Waltz 舞台问候 [1080p AVC].mkv",
            "Moon Waltz 舞台问候 [1080p AV1].mkv",
            "Moon Waltz 观影礼仪短片 [1080p HEVC].mkv",
            "Moon Waltz 观影礼仪短片 [1080p AVC].mkv",
            "Moon Waltz 观影礼仪短片 [1080p AV1].mkv",
        ]
        pack_body = {"torrent_base64": torrent("Moon Waltz [BDRip 1080p]", nine, False)}
        pack_check = api.post(base + "/inspect", json=pack_body).json()
        assert pack_check["content_kind"] == "video" and not pack_check["ok"]
        assert len(pack_check["files"]) == 3 and all(f["state"] == "duplicate" for f in pack_check["files"])
        assert len(pack_check["bonus_files"]) == 6
        assert {b["kind"] for b in pack_check["bonus_files"]} == {"manner", "greeting"}
        picked = api.post(
            base + "/inspect",
            json={
                **pack_body,
                "files": {
                    "Moon Waltz [1080p HEVC FLAC].mkv": "movie",
                    "Moon Waltz [1080p AVC FLAC].mkv": "",
                    "Moon Waltz [1080p AV1 Opus].mkv": "",
                },
            },
        ).json()
        assert picked["ok"] and picked["missing"] == []

        # 带 FLAC 音轨的正片 MKV 仍可正常核对并提交。
        flac_mkv = {"torrent_base64": torrent("Moon Waltz [BDRip 1080p FLAC]", ["Moon Waltz [1080p HEVC FLAC].mkv"], False)}
        assert api.post(base + "/inspect", json=flac_mkv).json()["ok"]
        assert api.post(base, json=flac_mkv).status_code == 202
