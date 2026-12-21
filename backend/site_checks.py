"""One-click reachability check for every external site the archive talks to."""

import time
from concurrent.futures import ThreadPoolExecutor

from .catalog.common import CatalogError, http_json, read_url
from .settings import proxy_address

# (service key used by proxy_services, label shown to the user)
SITES = (
    ("bangumi", "Bangumi"),
    ("tmdb", "TMDB"),
    ("tvdb", "TheTVDB"),
    ("mikan", "Mikan（蜜柑计划）"),
    ("anibt", "AniBT"),
    ("animegarden", "AnimeGarden"),
    ("nyaa", "Nyaa"),
    ("dmhy", "动漫花园"),
    ("u2", "U2 分享园"),
    ("subtitles", "在线字幕（VCB、喵萌奶茶屋）"),
)
_REACHABLE_STATUSES = {401, 403, 404}


def _route(config, service):
    """Describe how a request for this service leaves the server."""
    if service in (config.get("proxy_services") or []) and proxy_address(config):
        return "代理"
    return "直连"


def _bangumi(config):
    row = http_json("https://api.bgm.tv/v0/subjects/10404", config=config, timeout=8)
    if row.get("id") == 10404:
        return True, "连通"
    return False, "上游返回了未知结果"


def _reachable(url, config):
    """Any HTTP answer proves the route works, even when credentials are missing."""
    try:
        read_url(url, config=config, timeout=8)
    except CatalogError as exc:
        if exc.status in _REACHABLE_STATUSES:
            return True, "可连通（未配置凭据，未验证授权）"
        raise
    return True, "可连通（未配置凭据，未验证授权）"


def _tmdb(config):
    from .catalog import metadata

    if not (config.get("tmdb_token") or "").strip():
        return _reachable("https://api.themoviedb.org/3/configuration", config)
    ok = metadata.tmdb(config, "/authentication").get("success") is True
    return ok, "连通，授权有效" if ok else "上游未确认授权"


def _tvdb(config):
    from .catalog import metadata

    if not config.get("tvdb_key"):
        return _reachable("https://api4.thetvdb.com/v4/series/424536", config)
    ok = bool(metadata.tvdb(config, "/series/424536").get("data"))
    return ok, "连通，授权有效" if ok else "上游未确认授权"


def _mikan(config):
    from .tracking.feeds import test_mikan_connection

    result = test_mikan_connection(config)
    return result["ok"], result["message"]


def _keyword_feed(service):
    def check(config):
        from .tracking.feeds import test_keyword_feed

        result = test_keyword_feed(service, config)
        return result["ok"], result["message"]

    return check


def _search_source(service):
    def check(config):
        from .transfers.service import test_connection

        result = test_connection(config, service)
        return result["ok"], "连通，" + result["message"]

    return check


def _u2(config):
    from .transfers import u2_auth

    u2_auth.reachable(config)
    return True, "连通（未验证登录状态）"


def _subtitles(config):
    from .media import network

    with network.online_routes(config):
        network._read(network.FORUM, {"bbs.acgrip.com"}, 3 * 1024**2)
    return True, "连通"


_CHECKS = {
    "bangumi": _bangumi,
    "tmdb": _tmdb,
    "tvdb": _tvdb,
    "mikan": _mikan,
    "anibt": _keyword_feed("anibt"),
    "animegarden": _keyword_feed("animegarden"),
    "nyaa": _search_source("nyaa"),
    "dmhy": _search_source("dmhy"),
    "u2": _u2,
    "subtitles": _subtitles,
}


def _run(service, label, config):
    started = time.monotonic()
    try:
        ok, message = _CHECKS[service](config)
    except Exception as exc:  # each site reports its own failure
        ok, message = False, getattr(exc, "message", None) or str(exc) or "检测失败"
    return {
        "service": service,
        "label": label,
        "ok": bool(ok),
        "message": message,
        "route": _route(config, service),
        "ms": int((time.monotonic() - started) * 1000),
    }


def check_sites(config, mode):
    config = {**config, "probe_timeout": 8}
    if mode == "demo":
        return {
            "items": [
                {
                    "service": service,
                    "label": label,
                    "ok": True,
                    "message": "演示模式使用本地夹具",
                    "route": _route(config, service),
                    "ms": 0,
                }
                for service, label in SITES
            ]
        }
    with ThreadPoolExecutor(max_workers=len(SITES), thread_name_prefix="site-check") as pool:
        futures = [pool.submit(_run, service, label, config) for service, label in SITES]
        items = [future.result() for future in futures]
    return {"items": items}
