"""行为快照：拆分 collection_library_summaries 和 validated 之前，先钉住它们现在的行为。

这里只记录现状（返回值、报错文案和报错先后顺序），不代表这些行为都是刻意设计的。
"""

import json
import sqlite3
from itertools import pairwise

import pytest
from fastapi import HTTPException

from backend.db import TRANSFER
from backend.media import ledger
from backend.media.subtitles import database as operations_db
from backend.schemas.errors import SettingsError
from backend.settings import defaults, validated

# --- collection_library_summaries ---------------------------------------------


def _proof(db, collection, tid, result):
    db.execute(
        "INSERT INTO requests(collection, id, state, result, updated) VALUES(?,?,'done',?,0)",
        (
            collection,
            "source-proof:" + tid,
            result if isinstance(result, str) else json.dumps(result),
        ),
    )


def _transfer_db(folder, rows):
    conn = sqlite3.connect(folder / TRANSFER)
    try:
        conn.execute("CREATE TABLE transfers (id TEXT PRIMARY KEY, title TEXT, tier TEXT)")
        conn.executemany("INSERT INTO transfers VALUES(?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_summaries_per_episode_receipts_transfers_and_destinations(tmp_path):
    cid = "c-proofs"
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/dl/a01.mkv", dest="/tv/Show/S01E01.mkv"
        )
        # 按输出路径对上的回执。
        _proof(db, cid, "tp_out", {"outputs": {"/tv/Show/S01E01.mkv": "x"}, "keys": ["S01E01"]})
        # 只按集号对上、且只有一个传输覆盖这一集的回执。
        _proof(db, cid, "t_key", {"keys": ["S01E02"]})
        # 下面三条都不算数：空传输 ID、内容不是对象、keys 不是列表。
        db.execute(
            "INSERT INTO requests(collection, id, state, result, updated) VALUES(?,?,'done',?,0)",
            (cid, "source-proof:", json.dumps({"keys": ["S01E02"]})),
        )
        _proof(db, cid, "t_bad", '["S01E02"]')
        _proof(db, cid, "t_k", {"keys": "S01E02"})
    _transfer_db(
        tmp_path,
        [
            ("t_key", "Some Show 02", "bdrip"),
            ("t_merge", "DB title", "remux"),
            ("t_cov", "[Sub] Show - 04 [WEB-DL]", None),
        ],
    )
    collection = {
        "id": cid,
        "kind": "archive",
        "report": {
            "transfers": [
                {"id": "tp_out", "title": "[Group] Show [WEB-DL 1080p]"},
                {"id": "t_merge", "title": "Plain Title"},
                {"id": "t_rep", "title": "[Sub] Show - 04 [WEB-DL]"},
            ],
            "rows": [
                "junk",
                {"key": "S01E02", "published": True},
                {
                    "key": "S01E03",
                    "published": True,
                    "transfer_id": "t_merge",
                    "destination": " /tv/Show/S01E03.mkv ",
                },
                {"key": "S01E04", "published": True, "covering_transfers": ["t_rep", ""]},
                {"key": "S01E05", "published": True, "covering_transfers": ["t_a", "t_b"]},
                {
                    "key": "S01E06",
                    "published": True,
                    "mapping": "previous",
                    "covering_transfers": ["t_rep"],
                },
                # 只出现在 covering_transfers 里的传输不会去传输数据库里查。
                {"key": "S01E07", "published": True, "covering_transfers": ["t_cov"]},
            ],
        },
    }

    summaries = ledger.collection_library_summaries(tmp_path, [collection])

    assert summaries == {
        cid: {
            "installed_keys": [
                "S01E01", "S01E02", "S01E03", "S01E04", "S01E05", "S01E06", "S01E07",
            ],
            "published_count": 7,
            "source_tier": "mixed",
            "episode_tiers": {
                "S01E01": "web",
                "S01E02": "bd",
                "S01E03": "bd",
                "S01E04": "web",
                "S01E05": "unknown",
                "S01E06": "unknown",
                "S01E07": "unknown",
            },
            "episode_dests": {
                "S01E01": "/tv/Show/S01E01.mkv",
                "S01E03": "/tv/Show/S01E03.mkv",
            },
        }
    }
    assert ledger.collection_source_tiers(tmp_path, [collection]) == {cid: "mixed"}


def test_summaries_ledger_rows_and_untrusted_report_rows(tmp_path):
    cid = "c-ledger"
    with operations_db(tmp_path) as db:
        ledger.record_installed_version(
            db, cid, "S01E01", source="/dl/x01.mkv", dest="/tv/X/S01E01.mkv", tier="web",
        )
        ledger.record_installed_version(
            db, cid, "S01E02", source="/dl/x02.mkv", dest="/tv/X/S01E02.mkv",
        )
        ledger.record_installed_version(
            db, cid, "S01E03", source="/dl/x03.mkv", dest="/tv/X/S01E03.mkv",
            transfer_id="t_ev",
        )
        db.execute(
            "INSERT INTO replaced(collection, item, tier) VALUES(?,?,?)",
            (cid, "S01E04", "bdrip"),
        )
        db.execute(
            "INSERT INTO replaced(collection, item, tier) VALUES(?,?,?)",
            (cid, "extra:S01E99", "bdrip"),
        )
    collection = {
        "id": cid,
        "kind": "tracking",
        "library_root": "/tv/X",
        "report": json.dumps(
            {
                "progress": {"published": 9},
                "transfers": [{"id": "t_ev", "title": "[VCB-Studio] X [BDRip 1080p]", "tier": ""}],
                "rows": [
                    # 来源和账本不一致的行不可信，不能用它的片源。
                    {"key": "S01E02", "published": True, "source": "/dl/other.mkv", "tier": "bdrip"},
                    {"key": "S01E04", "published": True, "tier": "bdrip"},
                    {"key": "S01E05", "published": True, "status": "mapping_conflict", "tier": "bdrip"},
                    {"key": "S01E06", "published": True, "replaced": True},
                    {"key": "S01E07", "published": True, "relative": "[VCB-Studio] X 07 [BDRip].mkv"},
                ],
            }
        ),
    }

    summaries = ledger.collection_library_summaries(tmp_path, [collection], roots=["/dl"])

    assert summaries == {
        cid: {
            "installed_keys": ["S01E01", "S01E02", "S01E03", "S01E05", "S01E07"],
            "published_count": 7,
            "source_tier": "mixed",
            "episode_tiers": {
                "S01E01": "web",
                "S01E02": "web",
                "S01E03": "bd",
                "S01E05": "web",
                "S01E07": "bd",
            },
            "episode_dests": {
                "S01E01": "/tv/X/S01E01.mkv",
                "S01E02": "/tv/X/S01E02.mkv",
                "S01E03": "/tv/X/S01E03.mkv",
            },
        }
    }


def test_summaries_report_only_published_count_fallbacks(tmp_path):
    collections = [
        {"id": "r-bd", "kind": "archive", "report": {"progress": {"published": 3}, "source_tier": "bd"}},
        {
            "id": "r-track",
            "kind": "tracking",
            "report": json.dumps({"progress": {"published": 2}, "source_tier": "bogus"}),
        },
        {"id": "r-arch", "report": {"progress": {"published": 1}}},
        {
            "id": "r-gone",
            "report": {
                "progress": {"published": 1},
                "rows": [{"key": "S01E01", "published": True, "replaced": True}],
            },
        },
        {
            "id": "r-gone-partial",
            "report": {
                "progress": {"published": 3},
                "source_tier": "web",
                "rows": [{"key": "S01E01", "replaced": True}, {"key": "S01E02"}],
            },
        },
        {"id": "r-badprog", "report": {"progress": 5, "rows": {"S01E01": {}}}},
        {"id": "r-none", "report": None},
    ]

    summaries = ledger.collection_library_summaries(tmp_path, collections)

    def empty(count, tier):
        return {
            "installed_keys": [],
            "published_count": count,
            "source_tier": tier,
            "episode_tiers": {},
            "episode_dests": {},
        }

    assert summaries == {
        "r-bd": empty(3, "bd"),
        "r-track": empty(2, "web"),
        "r-arch": empty(1, "unknown"),
        "r-gone": empty(0, None),
        "r-gone-partial": empty(2, "web"),
        "r-badprog": empty(0, None),
        "r-none": empty(0, None),
    }
    assert ledger.collection_library_summaries(tmp_path, []) == {}
    assert ledger.collection_library_summaries(tmp_path, None) == {}


# --- validated ------------------------------------------------------------------


@pytest.fixture
def base(tmp_path):
    return defaults(tmp_path, "demo")


def _error_cases(base):
    """单项非法修改及其报错，按 validated 里的检查先后排列。"""
    dl, tv, movie = base["download_root"], base["tv_root"], base["movie_root"]
    return [
        ({"nope": 1}, "未知或只读设置字段"),
        ({"mode": "live"}, "未知或只读设置字段"),
        ({"ffprobe": "/bin/sh"}, "未知或只读设置字段"),
        ({"default_provider": "bangumi"}, "元数据源无效"),
        ({"title_logo": "fr"}, "标题 Logo 语言无效"),
        ({"qb_url": 5}, "qb_url 需要文本"),
        ({"upgrade_bd": "yes"}, "upgrade_bd 需要布尔开关"),
        (
            {"mikan_base_url": "http://mikanani.me"},
            "Mikan 镜像地址仅允许官方 HTTPS 域名（mikanani.me / mikanime.tv）",
        ),
        (
            {"rss_global_exclude": "(a+)+"},
            "全局排除正则无效：正则表达式包含嵌套量词，存在回溯性能风险，请简化表达式",
        ),
        ({"rss_default_category": "x" * 65}, "追番默认分类长度不能超过 64 字符且不能含控制字符"),
        ({"rss_default_category": "a\x07b"}, "追番默认分类长度不能超过 64 字符且不能含控制字符"),
        ({"proxy_mode": "socks"}, "请选择有效的代理模式和服务"),
        ({"proxy_services": ["bangumi", "unknown"]}, "请选择有效的代理模式和服务"),
        ({"proxy_services": "bangumi"}, "请选择有效的代理模式和服务"),
        ({"proxy_mode": "custom", "proxy_url": ""}, "请输入完整的 HTTP 或 HTTPS 代理地址"),
        ({"proxy_url": "http://proxy:8080/path"}, "代理地址可包含端口和认证信息，请移除路径、查询和片段"),
        ({"qb_api_key": "bad"}, "请输入 qBittorrent WebUI 生成的 32 位 API Key"),
        ({"release_type": "web"}, "片源类型或分辨率偏好无效"),
        ({"release_resolution": "1440p"}, "片源类型或分辨率偏好无效"),
        ({"upgrade_web": "maybe"}, "WEB 洗版方式无效"),
        (
            {"upgrade_groups": ", ".join(f"Group{i}" for i in range(21))},
            "指定压制组最多 20 个，每个组名不超过 64 字",
        ),
        ({"upgrade_groups": "x" * 65}, "指定压制组最多 20 个，每个组名不超过 64 字"),
        ({"upgrade_web": "groups"}, "请先填写洗版要换成的指定压制组"),
        ({"upgrade_bd": True}, "请先填写洗版要换成的指定压制组"),
        ({"tv_folder_format": "bogus"}, "剧集文件夹格式无效"),
        ({"tv_episode_template": "   "}, "文件名模板不能为空"),
        ({"movie_folder_format": "bogus"}, "电影文件夹格式无效"),
        ({"qb_url": "ftp://qb"}, "qb_url 需要完整的 HTTP(S) 地址"),
        ({"prowlarr_url": "http://pr owlarr"}, "prowlarr_url 需要完整的 HTTP(S) 地址"),
        ({"plex_url": "http://u:p@plex:32400"}, "plex_url 需要独立的 HTTP(S) 地址，凭据填写在对应字段"),
        ({"plex_web_url": "http://plex/web?x=1"}, "plex_web_url 需要独立的 HTTP(S) 地址，凭据填写在对应字段"),
        ({"plex_token": "abc def"}, "Plex 访问令牌格式无效"),
        ({"plex_section_tiers": []}, "Plex 媒体库片源规则需要是键值对映射"),
        ({"plex_section_tiers": {"abc": "bd"}}, "Plex 媒体库标识无效"),
        ({"plex_section_tiers": {"1": 2}}, "Plex 媒体库片源仅支持 auto、bd 或 web"),
        ({"plex_section_tiers": {"1": "remux"}}, "Plex 媒体库片源仅支持 auto、bd 或 web"),
        ({"plex_tracking_root": "/plex/\x01tv"}, "Plex 侧追番目录不能包含控制字符"),
        ({"plex_tracking_root": "relative/tv"}, "Plex 侧追番目录须为具体的绝对目录"),
        ({"plex_tracking_root": "//"}, "Plex 侧追番目录须为具体的绝对目录"),
        ({"plex_tracking_root": "C:\\"}, "Plex 侧追番目录须为具体的绝对目录"),
        ({"download_root": "relative/downloads"}, "下载与媒体库目录须为具体的绝对目录"),
        ({"tv_root": "/"}, "下载与媒体库目录须为具体的绝对目录"),
        ({"movie_root": tv + "/Movies"}, "剧集、电影、下载目录需彼此独立"),
        ({"tracking_root": "relative"}, "追番目录须为具体的绝对目录"),
        ({"tracking_root": "/"}, "追番目录须为具体的绝对目录"),
        (
            {"tracking_root": dl + "/track"},
            "追番目录需独立于下载、剧集和电影目录，留空则与 Plex 剧集库目录相同",
        ),
        ({"font_root": "fonts"}, "字体目录须为具体的绝对目录"),
        ({"font_root": ""}, "字体目录须为具体的绝对目录"),
        ({"font_root": "/"}, "字体目录须为具体的绝对目录"),
        ({"font_root": tv + "/Fonts"}, "字体目录需独立于剧集库、电影库和追番目录"),
        ({"font_root": dl + "/Fonts"}, "字体目录不能与下载目录互相包含"),
        ({"path_mappings": {}}, "目录映射需要 remote 和本地绝对目录 local"),
        ({"path_mappings": ["x"]}, "目录映射需要 remote 和本地绝对目录 local"),
        ({"path_mappings": [{"remote": "", "local": "/x"}]}, "目录映射需要 remote 和本地绝对目录 local"),
        ({"path_mappings": [{"remote": "/r", "local": "rel"}]}, "目录映射需要 remote 和本地绝对目录 local"),
        ({"path_mappings": [{"remote": "/r", "local": "/"}]}, "目录映射的本地路径不能为根目录"),
        (
            {"path_mappings": [{"remote": "/r", "local": movie + "/sub"}]},
            "目录映射的本地路径不能与媒体库或字体目录重叠",
        ),
        (
            {"path_mappings": [{"remote": "/r", "local": base["font_root"]}]},
            "目录映射的本地路径不能与媒体库或字体目录重叠",
        ),
    ]


def _detail(config, patch):
    with pytest.raises(HTTPException) as exc:
        validated(config, patch)
    assert exc.value.status_code == 422
    return exc.value.detail


def test_validated_single_field_error_messages(base):
    for patch, message in _error_cases(base):
        assert _detail(base, patch) == message, patch


def test_validated_reports_the_first_failing_check(base):
    # 相邻检查的优先级不随请求中字段的先后顺序改变。
    for (first, message), (second, later) in pairwise(_error_cases(base)):
        if first.keys() & second.keys() or message == later:
            continue
        for patch in (first | second, second | first):
            assert _detail(base, patch) == message, patch

    # 关联字段共用错误文案，直接检查表单会定位到哪一项。
    for patch, field in (
        ({"proxy_services": ["unknown"], "proxy_mode": "socks"}, "proxy_mode"),
        ({"release_resolution": "1440p", "release_type": "web"}, "release_type"),
        ({"tv_root": "/", "download_root": "relative"}, "download_root"),
    ):
        with pytest.raises(SettingsError) as exc:
            validated(base, patch)
        assert exc.value.metadata["field"] == field


def test_validated_normalizes_and_returns_full_config(base, tmp_path):
    patch = {
        "mikan_base_url": " https://mikanime.tv/ ",
        "rss_global_exclude": "",
        "rss_default_category": "  anime ",
        "proxy_services": ["tmdb", "tmdb", "rss"],
        "upgrade_web": "groups",
        "upgrade_groups": "VCB-Studio, vcb-studio , Moozzi2",
        "tv_episode_template": "  " + base["tv_episode_template"] + " ",
        "movie_file_template": " " + base["movie_file_template"] + "  ",
        "plex_web_url": " http://plex.local:32400 ",
        "plex_section_tiers": {" 1 ": " BD ", "2": "auto", "3": "Web"},
        "plex_tracking_root": " /plex/track ",
        "tracking_root": "  ",
        "path_mappings": [
            {"remote": "/r", "local": str(tmp_path / "elsewhere")},
            {"remote": "/r2", "local": str(tmp_path / "other")},
        ],
    }
    result = validated(base, patch)
    assert result == {
        **base,
        **patch,
        "mikan_base_url": "https://mikanime.tv",
        "rss_default_category": "anime",
        "proxy_services": ["tmdb", "rss"],
        "upgrade_groups": "VCB-Studio, Moozzi2",
        "tv_episode_template": base["tv_episode_template"],
        "movie_file_template": base["movie_file_template"],
        "plex_web_url": "http://plex.local:32400",
        "plex_section_tiers": {"1": "bd", "3": "web"},
        "plex_tracking_root": "/plex/track",
        "tracking_root": "",
    }
    assert result["path_mappings"] is patch["path_mappings"]
    # 未改动的设置原样返回，入参不被修改。
    assert validated(base, {}) == base
    assert base["mikan_base_url"] == "https://mikanani.me"


def test_validated_qb_api_key_and_address_bound_credentials(base):
    key = "qbt_" + "A1" * 14
    saved = {
        **base,
        "qb_url": "http://qb:8080",
        "qb_username": "admin",
        "qb_password": "pw",
        "plex_url": "http://plex:32400",
        "plex_token": "tok",
        "plex_section_tiers": {"1": "bd"},
        "plex_tracking_root": "/plex/tv",
        "prowlarr_url": "http://prowlarr:9696",
        "prowlarr_key": "pk",
    }
    assert validated(saved, {"qb_api_key": f"  {key} "}) == {
        **saved,
        "qb_api_key": key,
        "qb_username": "",
        "qb_password": "",
    }
    # 空 API Key 不清空用户名密码；地址只改写法（端口默认值、末尾斜杠）不算换地址。
    assert validated(saved, {"qb_api_key": "", "qb_url": "http://qb:8080/"}) == {
        **saved,
        "qb_url": "http://qb:8080/",
    }
    assert validated(saved, {"qb_url": "http://qb2:8080", "qb_password": "new"}) == {
        **saved,
        "qb_url": "http://qb2:8080",
        "qb_username": "",
        "qb_password": "new",
    }
    assert validated(saved, {"prowlarr_url": ""}) == {**saved, "prowlarr_url": "", "prowlarr_key": ""}
    # 从已有 Plex 服务器换走：即使同时提交了媒体库规则也一并清掉。
    assert validated(
        saved, {"plex_url": "http://plex2:32400", "plex_section_tiers": {"2": "web"}}
    ) == {
        **saved,
        "plex_url": "http://plex2:32400",
        "plex_token": "",
        "plex_section_tiers": {},
        "plex_tracking_root": "",
    }
    assert validated(
        saved,
        {"plex_url": "http://plex2:32400", "plex_token": " tok2 ", "plex_tracking_root": "/p/t"},
    ) == {
        **saved,
        "plex_url": "http://plex2:32400",
        "plex_token": "tok2",
        "plex_section_tiers": {},
        "plex_tracking_root": "/p/t",
    }
    # 第一次填写 Plex 地址时，同一次提交的媒体库规则保留。
    first = {**base, "plex_section_tiers": {"9": "bd"}, "plex_tracking_root": "/plex/old"}
    assert validated(
        first, {"plex_url": "http://plex:32400", "plex_section_tiers": {"1": "web"}}
    ) == {
        **first,
        "plex_url": "http://plex:32400",
        "plex_section_tiers": {"1": "web"},
        "plex_tracking_root": "",
    }
    assert validated(first, {"plex_url": "http://plex:32400"}) == {
        **first,
        "plex_url": "http://plex:32400",
        "plex_section_tiers": {},
        "plex_tracking_root": "",
    }


def test_validated_directory_rules(base, tmp_path):
    # 追番目录与剧集库相同等于「不单独设」。
    assert validated(base, {"tracking_root": base["tv_root"]})["tracking_root"] == base["tv_root"]
    # 字体目录为空且本次不改它时不检查；目录映射也就不再和它比较。
    no_fonts = {**base, "font_root": ""}
    mapping = [{"remote": "/r", "local": str(tmp_path / "Fonts")}]
    assert validated(no_fonts, {"path_mappings": mapping})["path_mappings"] == mapping
    # 追番目录参与字体目录和目录映射的重叠检查。
    track = str(tmp_path / "Track")
    assert (
        _detail(base, {"tracking_root": track, "font_root": track + "/Fonts"})
        == "字体目录需独立于剧集库、电影库和追番目录"
    )
    assert (
        _detail(base, {"tracking_root": track, "path_mappings": [{"remote": "/r", "local": track}]})
        == "目录映射的本地路径不能与媒体库或字体目录重叠"
    )
    # 目录映射允许落在下载目录里。
    inside_downloads = [{"remote": "/r", "local": base["download_root"] + "/remote"}]
    assert validated(base, {"path_mappings": inside_downloads})["path_mappings"] == inside_downloads
    for ok in ("/plex/tv", "C:\\Plex\\TV", "\\\\nas\\share", "//nas/share/tv"):
        assert validated(base, {"plex_tracking_root": ok})["plex_tracking_root"] == ok
