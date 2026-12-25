"""设置页的跳转目标和中文路径。分区、面板键与前端路由共用。"""

SECTIONS = {
    "metadata": "元数据",
    "download": "下载与字幕",
    "library": "目录与入库",
    "plex": "媒体服务器",
    "bangumi": "海报墙与收藏",
    "tracking": "新番追更",
    "release": "片源偏好与洗版",
    "proxy": "网络代理",
    "account": "账户管理",
    "system": "系统更新",
}

# 只读面板没有可保存字段。OpenList、海报墙定时更新和改密各有独立的请求体。
PANEL_FIELDS = {
    ("metadata", "preferences"): ("default_provider",),
    ("metadata", "tmdb"): ("tmdb_token",),
    ("metadata", "tvdb"): ("tvdb_key", "tvdb_pin"),
    ("metadata", "logo"): ("title_logo",),
    ("metadata", "poster"): ("poster_language",),
    ("download", "qbittorrent"): ("qb_url", "qb_username", "qb_password", "qb_api_key"),
    ("download", "baidu"): ("baidu_url", "baidu_folder", "baidu_token"),
    ("download", "openlist"): ("url", "folder", "token"),
    ("download", "prowlarr"): (
        "prowlarr_url", "prowlarr_key", "u2_indexer", "u2_mode", "u2_retention",
        "u2_seed_ratio", "u2_seed_hours",
    ),
    ("download", "opensubtitles"): (
        "opensubtitles_key", "opensubtitles_username", "opensubtitles_password",
    ),
    ("download", "autofill"): ("subtitle_pack_autofill",),
    ("library", "roots"): ("download_root", "tv_root", "movie_root", "tracking_root", "font_root"),
    ("library", "mappings"): ("path_mappings",),
    ("library", "naming"): (
        "tv_folder_format", "tv_episode_template", "movie_folder_format", "movie_file_template",
    ),
    ("library", "cleanup"): (),
    ("plex", "connection"): ("plex_url", "plex_token", "plex_web_url"),
    ("plex", "scan"): ("plex_scan", "plex_tracking_root"),
    ("plex", "index"): (),
    ("plex", "webhook"): (),
    ("plex", "sections"): ("plex_section_tiers",),
    ("plex", "import"): (),
    ("bangumi", "catalog"): ("days",),
    ("bangumi", "account"): ("bangumi_token",),
    ("bangumi", "watched"): ("bangumi_sync_watched",),
    ("tracking", "mikan"): ("mikan_base_url",),
    ("tracking", "filters"): ("rss_global_exclude", "rss_default_category"),
    ("tracking", "revisions"): ("rss_v2_enabled",),
    ("tracking", "season_end"): ("tracking_season_end",),
    ("release", "preferences"): ("release_type", "release_resolution", "release_group"),
    ("release", "upgrade"): ("upgrade_web", "upgrade_bd", "upgrade_groups", "upgrade_stall_hours"),
    ("release", "overview"): (),
    ("proxy", "proxy"): ("proxy_mode", "proxy_url"),
    ("proxy", "services"): ("proxy_services",),
    ("proxy", "sites"): (),
    ("system", "update"): (),
    ("system", "source"): ("update_channel", "update_mirror"),
    ("account", "password"): ("current_password", "new_password", "confirm_password"),
    ("account", "tokens"): (),
}
_TARGETS = {field: target for target, fields in PANEL_FIELDS.items() for field in fields}
_PANEL_LABELS = {
    "tmdb": "TMDB",
    "tvdb": "TVDB",
    "qbittorrent": "qBittorrent",
    "baidu": "百度网盘 · OpenList",
    "openlist": "115 云下载 · OpenList",
    "prowlarr": "U2 分享园",
    "opensubtitles": "OpenSubtitles",
}


def settings_path(field: str) -> str:
    """从字段生成引导文案。一个分区有多个服务时，补上服务名称。"""
    section, panel = _TARGETS[field]
    path = f"设置 → {SECTIONS[section]}"
    if panel in _PANEL_LABELS:
        path += f" → {_PANEL_LABELS[panel]}"
    return f"「{path}」"


def settings_metadata(
    field: str | None, *related: str, index: int | None = None, target: tuple[str, str] | None = None
) -> dict:
    """只输出有值的定位信息，列表首项的下标 0 也要保留。"""
    result = {}
    if field is not None:
        result.update(field=field, fields=[field, *related])
        target = _TARGETS.get(field)
    if index is not None:
        result["index"] = index
    if target in PANEL_FIELDS:
        section, panel = target
        result["settings"] = {"section": section, "panel": panel}
    return result
