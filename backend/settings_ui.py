"""设置页的跳转目标和中文路径。分区、面板键与前端路由共用。"""

from .settings import SETTINGS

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

# 每个分区的面板，先后与设置页一致。
PANELS = {
    "metadata": ("preferences", "tmdb", "tvdb", "logo", "poster"),
    "download": ("qbittorrent", "openlist", "baidu", "u2", "autofill", "opensubtitles"),
    "library": ("roots", "mappings", "naming", "cleanup"),
    "plex": ("connection", "scan", "index", "webhook", "sections", "import"),
    "bangumi": ("catalog", "account", "watched"),
    "tracking": ("mikan", "filters", "revisions", "season_end"),
    "release": ("preferences", "upgrade", "overview"),
    "proxy": ("proxy", "services", "sites"),
    "system": ("update", "source"),
    "account": ("password", "tokens"),
}
# 不是设置项、出错时也要指到设置页的字段。OpenList、海报墙定时更新和改密各有独立的请求体。
# U2 的登录会话单独保存（PUT /api/u2），u2_session 只用来把「请登录 U2」指到这张卡片。
_OTHER_FIELDS = {
    ("download", "baidu"): ("baidu_url", "baidu_folder", "baidu_token"),
    ("download", "openlist"): ("url", "folder", "token"),
    ("download", "u2"): ("u2_session",),
    ("bangumi", "catalog"): ("days",),
    ("account", "password"): ("current_password", "new_password", "confirm_password"),
}
# 各面板上的字段：设置项按登记表（settings.SETTINGS）归到自己的面板。只读面板没有字段。
PANEL_FIELDS = {
    (section, panel): (
        *_OTHER_FIELDS.get((section, panel), ()),
        *(setting.name for setting in SETTINGS if setting.panel == (section, panel)),
    )
    for section, panels in PANELS.items()
    for panel in panels
}
_TARGETS = {field: target for target, fields in PANEL_FIELDS.items() for field in fields}
_PANEL_LABELS = {
    "tmdb": "TMDB",
    "tvdb": "TVDB",
    "qbittorrent": "qBittorrent",
    "baidu": "百度网盘 · OpenList",
    "openlist": "115 云下载 · OpenList",
    "u2": "U2 分享园",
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
