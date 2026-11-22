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
        path_mappings=[],
        ffprobe=os.environ.get("FFPROBE_PATH", ""),
    )
    for key in values.keys() - {"mode", "path_mappings", "proxy_services"}:
        setting = os.environ.get("ANIMEBD_" + key.upper())
        if setting is not None:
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
        if key not in config or key == "mode":
            raise HTTPException(422, "未知或只读设置字段")
    value = {**config, **patch}
    if value["default_provider"] not in ("tmdb", "tvdb"):
        raise HTTPException(422, "元数据源无效")
    for key, item in value.items():
        if key not in {"path_mappings", "proxy_services"} and not isinstance(item, str):
            raise HTTPException(422, f"{key} 需要文本")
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
    if "plex_url" in patch and "plex_token" not in patch and display_address(value["plex_url"]) != display_address(config["plex_url"]):
        value["plex_token"] = ""
    if "plex_token" in patch:
        value["plex_token"] = value["plex_token"].strip()
        if any(not 33 <= ord(ch) <= 126 for ch in value["plex_token"]):
            raise HTTPException(422, "Plex 访问令牌格式无效")
    roots = []
    for name in ("download_root", "tv_root", "movie_root"):
        path = Path(value[name])
        if not path.is_absolute() or path == Path(path.anchor):
            raise HTTPException(422, "下载与媒体库目录须为具体的绝对目录")
        roots.append(path.resolve())
    for index, path in enumerate(roots):
        if any(
            path.is_relative_to(other) or other.is_relative_to(path)
            for other in roots[index + 1 :]
        ):
            raise HTTPException(422, "剧集、电影、下载目录需彼此独立")
    mappings = value["path_mappings"]
    if not isinstance(mappings, list) or any(
        not isinstance(m, dict)
        or not isinstance(m.get("remote"), str)
        or not m["remote"]
        or not isinstance(m.get("local"), str)
        or not Path(m["local"]).is_absolute()
        for m in mappings
    ):
        raise HTTPException(422, "目录映射需要 remote 和本地绝对目录 local")
    return value
