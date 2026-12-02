import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from .release_groups import GROUP_NAMES

SECRET_FIELDS = {
    "tmdb_token",
    "tvdb_key",
    "tvdb_pin",
    "qb_password",
    "qb_api_key",
    "plex_token",
    "proxy_url",
    "prowlarr_key",
    "opensubtitles_key",
    "opensubtitles_password",
}

PROXY_HOSTS = {
    "api.bgm.tv": "bangumi",
    "api.themoviedb.org": "tmdb",
    "api4.thetvdb.com": "tvdb",
    "nyaa.si": "nyaa",
    "share.dmhy.org": "dmhy",
    "bbs.acgrip.com": "subtitles",
}

BOOL_FIELDS = {"bd_tracking_enabled", "auto_download_private"}
INT_FIELDS = {"bd_disk_budget_gb", "quarantine_hours", "private_seed_hours"}
FLOAT_FIELDS = {"private_seed_ratio"}
LIST_FIELDS = {"path_mappings", "proxy_services", "plex_path_mappings"}
NON_STRING_FIELDS = BOOL_FIELDS | INT_FIELDS | FLOAT_FIELDS | LIST_FIELDS
BD_TRACKING_MODES = {"full_auto", "auto_download_manual_swap", "notify_only"}


def _parse_env_bool(raw, fallback):
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return fallback


def resolve_private_retention(config):
    """Map private-torrent seeding thresholds to transfer retention settings.

    Option A semantics: 0 disables that dimension; when both ratio and hours are 0,
    no seeding is performed (`retire_on_publish`).
    """
    ratio = float(config.get("private_seed_ratio", 0.0) or 0.0)
    hours = int(config.get("private_seed_hours", 0) or 0)
    if ratio <= 0 and hours <= 0:
        return {"retention_mode": "retire_on_publish", "seed_ratio": 0.0, "seed_hours": 0}
    return {
        "retention_mode": "seed_until",
        "seed_ratio": max(0.0, ratio),
        "seed_hours": max(0, hours),
    }


def proxy_address(config):
    mode = config.get("proxy_mode", "inherit")
    if mode == "inherit":
        return os.environ.get("ANIMEBD_BANGUMI_PROXY", "")
    return config.get("proxy_url", "") if mode == "custom" else ""


def display_address(value):
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname:
            return ""
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        return f"{url.scheme}://{host}" + (f":{url.port}" if url.port else "")
    except ValueError:
        return ""


def _endpoint_key(value):
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname:
            return ""
        scheme = url.scheme.lower()
        port = url.port or (443 if scheme == "https" else 80)
        path = url.path.rstrip("/")
        return f"{scheme}://{url.hostname.lower()}:{port}{path}"
    except ValueError:
        return ""


def defaults(folder: Path, mode: str):
    data = (
        folder
        if mode == "demo"
        else Path(os.environ.get("ANIMEBD_MEDIA_DIR", folder)).resolve()
    )
    values = dict(
        mode=mode,
        default_provider="tmdb",
        release_type="bdrip",
        release_resolution="",
        release_group="",
        tmdb_token="",
        tvdb_key="",
        tvdb_pin="",
        qb_url="",
        qb_username="",
        qb_password="",
        qb_api_key="",
        plex_url="",
        plex_token="",
        proxy_mode="inherit",
        proxy_url="",
        proxy_services=["bangumi", "nyaa", "dmhy"],
        prowlarr_url="",
        prowlarr_key="",
        u2_indexer="",
        opensubtitles_key="",
        opensubtitles_username="",
        opensubtitles_password="",
        download_root=str(data / "downloads"),
        tv_root=str(data / "TV Shows"),
        movie_root=str(data / "Movies"),
        font_root=str(data / "Fonts"),
        path_mappings=[],
        plex_path_mappings=[],
        bd_tracking_enabled=False,
        bd_tracking_mode="full_auto",
        bd_disk_budget_gb=0,
        quarantine_hours=72,
        auto_download_private=False,
        private_seed_ratio=0.0,
        private_seed_hours=0,
        ffprobe=os.environ.get("FFPROBE_PATH", ""),
    )
    for key in values.keys() - {"mode", *LIST_FIELDS}:
        setting = os.environ.get("ANIMEBD_" + key.upper())
        if setting is None:
            continue
        if key in BOOL_FIELDS:
            values[key] = _parse_env_bool(setting, values[key])
        elif key in INT_FIELDS:
            try:
                values[key] = int(setting)
            except ValueError:
                pass
        elif key in FLOAT_FIELDS:
            try:
                values[key] = float(setting)
            except ValueError:
                pass
        else:
            values[key] = setting
    return values


def public_settings(config):
    return {
        **{
            k: v
            for k, v in config.items()
            if k not in SECRET_FIELDS and k != "qb_username"
        },
        "configured": {key: bool(config.get(key)) for key in sorted(SECRET_FIELDS)},
        "supported_release_groups": GROUP_NAMES,
        "proxy_inherited_address": display_address(
            os.environ.get("ANIMEBD_BANGUMI_PROXY", "")
        ),
        "proxy_custom_address": display_address(config.get("proxy_url", "")),
    }


def validated(config, patch):
    for key in patch:
        # The probe executable is chosen by the deployment (FFPROBE_PATH): a web session
        # must not be able to point the application at an arbitrary program.
        if key not in config or key in {"mode", "ffprobe"}:
            raise HTTPException(422, "未知或只读设置字段")
    value = {**config, **patch}
    if value["default_provider"] not in ("tmdb", "tvdb"):
        raise HTTPException(422, "元数据源无效")
    for key, item in value.items():
        if key not in NON_STRING_FIELDS and not isinstance(item, str):
            raise HTTPException(422, f"{key} 需要文本")
    for key in BOOL_FIELDS:
        if not isinstance(value[key], bool):
            raise HTTPException(422, f"{key} 需要布尔开关")
    for key in INT_FIELDS:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, int):
            raise HTTPException(422, f"{key} 需要整数")
    for key in FLOAT_FIELDS:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise HTTPException(422, f"{key} 需要有效数值")
        value[key] = float(item)
    if value["bd_tracking_mode"] not in BD_TRACKING_MODES:
        raise HTTPException(422, "BD 追踪模式无效")
    if value["bd_disk_budget_gb"] < 0 or value["bd_disk_budget_gb"] > 100000:
        raise HTTPException(422, "BD 自动下载磁盘预算须在 0 至 100000 GB 之间")
    if value["quarantine_hours"] < 0 or value["quarantine_hours"] > 720:
        raise HTTPException(422, "隔离区保留时长须在 0 至 720 小时之间")
    if value["private_seed_ratio"] < 0 or value["private_seed_ratio"] > 100:
        raise HTTPException(422, "私种分享率上限须在 0 至 100 之间")
    if value["private_seed_hours"] < 0 or value["private_seed_hours"] > 8760:
        raise HTTPException(422, "私种保种时长须在 0 至 8760 小时之间")
    services = value["proxy_services"]
    if (
        value["proxy_mode"] not in {"inherit", "custom", "off"}
        or not isinstance(services, list)
        or not all(
            isinstance(service, str) and service in PROXY_HOSTS.values()
            for service in services
        )
    ):
        raise HTTPException(422, "请选择有效的代理模式和服务")
    value["proxy_services"] = list(dict.fromkeys(services))
    if value["proxy_url"] or value["proxy_mode"] == "custom":
        address = value["proxy_url"]
        if not display_address(address) or any(ch.isspace() for ch in address):
            raise HTTPException(422, "请输入完整的 HTTP 或 HTTPS 代理地址")
        endpoint = urlsplit(address)
        if endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
            raise HTTPException(
                422, "代理地址可包含端口和认证信息，请移除路径、查询和片段"
            )
    if value["qb_api_key"] and "qb_api_key" in patch:
        value["qb_api_key"] = value["qb_api_key"].strip()
        if not re.fullmatch(r"qbt_[A-Za-z0-9]{28}", value["qb_api_key"]):
            raise HTTPException(422, "请输入 qBittorrent WebUI 生成的 32 位 API Key")
        value["qb_username"] = value["qb_password"] = ""
    if value["release_type"] not in {"bdrip", "remux"} or value[
        "release_resolution"
    ] not in {"", "2160p", "1080p", "720p", "480p"}:
        raise HTTPException(422, "片源类型或分辨率偏好无效")
    for name in ("qb_url", "prowlarr_url", "plex_url"):
        if value[name]:
            if not display_address(value[name]) or any(
                c.isspace() for c in value[name]
            ):
                raise HTTPException(422, f"{name} 需要完整的 HTTP(S) 地址")
            url = urlsplit(value[name])
            if url.username or url.password or url.query or url.fragment:
                raise HTTPException(
                    422, f"{name} 需要独立的 HTTP(S) 地址，凭据填写在对应字段"
                )
    # A saved credential belongs to the address it was entered for. Testing or saving a
    # different address (or subpath) must not send it there.
    for name, secrets in {
        "plex_url": ("plex_token",),
        "qb_url": ("qb_api_key", "qb_username", "qb_password"),
        "prowlarr_url": ("prowlarr_key",),
    }.items():
        if name in patch and _endpoint_key(value[name]) != _endpoint_key(config[name]):
            for secret in secrets:
                if secret not in patch:
                    value[secret] = ""
    if "plex_token" in patch:
        value["plex_token"] = value["plex_token"].strip()
        if any(not 33 <= ord(ch) <= 126 for ch in value["plex_token"]):
            raise HTTPException(422, "Plex 访问令牌格式无效")
    roots = []
    for name in ("download_root", "tv_root", "movie_root"):
        raw = Path(value[name])
        if not raw.is_absolute():
            raise HTTPException(422, "下载与媒体库目录须为具体的绝对目录")
        path = raw.resolve()
        if path == Path(path.anchor):
            raise HTTPException(422, "下载与媒体库目录须为具体的绝对目录")
        roots.append(path)
    for index, path in enumerate(roots):
        if any(
            path.is_relative_to(other) or other.is_relative_to(path)
            for other in roots[index + 1 :]
        ):
            raise HTTPException(422, "剧集、电影、下载目录需彼此独立")
    fonts = None
    if "font_root" in patch or value.get("font_root"):
        raw_fonts = Path(value["font_root"])
        if not raw_fonts.is_absolute():
            raise HTTPException(422, "字体目录须为具体的绝对目录")
        fonts = raw_fonts.resolve()
        if fonts == Path(fonts.anchor):
            raise HTTPException(422, "字体目录须为具体的绝对目录")
        if any(
            fonts.is_relative_to(other) or other.is_relative_to(fonts)
            for other in roots[1:]
        ):
            raise HTTPException(422, "字体目录需独立于剧集库和电影库")
        if fonts.is_relative_to(roots[0]) or roots[0].is_relative_to(fonts):
            raise HTTPException(422, "字体目录不能与下载目录互相包含")
    mappings = value["path_mappings"]
    if not isinstance(mappings, list):
        raise HTTPException(422, "目录映射需要 remote 和本地绝对目录 local")
    library_dirs = [*roots[1:], *([fonts] if fonts is not None else [])]
    for m in mappings:
        if (
            not isinstance(m, dict)
            or not isinstance(m.get("remote"), str)
            or not m["remote"]
            or not isinstance(m.get("local"), str)
            or not Path(m["local"]).is_absolute()
        ):
            raise HTTPException(422, "目录映射需要 remote 和本地绝对目录 local")
        local = Path(m["local"]).resolve()
        if local == Path(local.anchor):
            raise HTTPException(422, "目录映射的本地路径不能为根目录")
        if any(
            local.is_relative_to(lib) or lib.is_relative_to(local)
            for lib in library_dirs
        ):
            raise HTTPException(422, "目录映射的本地路径不能与媒体库或字体目录重叠")
    plex_mappings = value["plex_path_mappings"]
    if not isinstance(plex_mappings, list):
        raise HTTPException(422, "Plex 目录映射需要 remote 和本地绝对目录 local")
    for m in plex_mappings:
        if (
            not isinstance(m, dict)
            or not isinstance(m.get("remote"), str)
            or not m["remote"]
            or not isinstance(m.get("local"), str)
            or not Path(m["local"]).is_absolute()
        ):
            raise HTTPException(422, "Plex 目录映射需要 remote 和本地绝对目录 local")
        local = Path(m["local"]).resolve()
        if local == Path(local.anchor):
            raise HTTPException(422, "Plex 目录映射的本地路径不能为根目录")
    return value
