import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .release_groups import GROUP_NAMES
from .schemas.errors import SettingsError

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
    "bangumi_token",
}

PROXY_HOSTS = {
    "api.bgm.tv": "bangumi",
    "api.themoviedb.org": "tmdb",
    # Bangumi 条目和 TMDB 作品的对照表发布在 GitHub Releases 上。没有它就对不上 TMDB，
    # 首页也拿不到标题 Logo 和横幅图，所以它和 TMDB 走同一条路。
    "github.com": "tmdb",
    # 应用内更新自己决定路由（backend/selfupdate/releases.py）：它访问的 github.com 和下载
    # 跳转到的域名都看 github 这一项，不看上面给对照表用的 tmdb。
    "api.github.com": "github",
    "objects.githubusercontent.com": "github",
    "release-assets.githubusercontent.com": "github",
    "api4.thetvdb.com": "tvdb",
    "nyaa.si": "nyaa",
    "share.dmhy.org": "dmhy",
    "u2.dmhy.org": "u2",
    "bbs.acgrip.com": "subtitles",
    "mikanani.me": "mikan",
    "mikanime.tv": "mikan",
    "anibt.net": "anibt",
    "api.animes.garden": "animegarden",
    "animes.garden": "animegarden",
}
PROXY_SERVICES = set(PROXY_HOSTS.values()) | {"rss"}
MIKAN_ALLOWED_BASES = ("https://mikanani.me", "https://mikanime.tv")
_MASKED_QUERY_KEYS = frozenset(
    {"token", "apikey", "api_key", "key", "passkey", "auth", "secret"}
)

BOOL_FIELDS = {
    "rss_v2_enabled",
    "tracking_season_end",
    "upgrade_bd",
    "plex_scan",
    "bangumi_sync_watched",
    "subtitle_pack_autofill",
}
UPGRADE_WEB_MODES = {"off", "any", "groups"}
# 洗版下载卡住多久（下载器里实际在下的小时数）换下一个发行包；"0" 是不自动换。
UPGRADE_STALL_HOURS = ("0", "24", "48", "72", "168")
LIST_FIELDS = {"path_mappings", "proxy_services"}
DICT_FIELDS = {"plex_section_tiers"}
NON_STRING_FIELDS = BOOL_FIELDS | LIST_FIELDS | DICT_FIELDS


def known_media_roots(config) -> list[str]:
    """Return configured media/download/tracking root folders for path isolation."""
    if not isinstance(config, dict):
        return []
    return [
        str(config[k]).strip()
        for k in (
            "download_root",
            "tv_root",
            "movie_root",
            "tracking_root",
            "plex_tracking_root",
        )
        if config.get(k) and str(config[k]).strip()
    ]


def mask_feed_url(url: str) -> str:
    """Mask sensitive query tokens/apikeys and embedded credentials in RSS URLs."""
    text = str(url or "")
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return re.sub(
            r"(?i)([?&](?:token|apikey|api_key|key|passkey|auth|secret)=)[^&#]*",
            r"\1***",
            text,
        )
    netloc = parts.netloc
    if parts.username or parts.password:
        host = f"[{parts.hostname}]" if parts.hostname and ":" in parts.hostname else (parts.hostname or "")
        port = f":{parts.port}" if parts.port else ""
        netloc = f"***@{host}{port}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        masked = [
            (k, "***" if k.lower() in _MASKED_QUERY_KEYS and v else v)
            for k, v in pairs
        ]
        query = urlencode(masked, safe="*")
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def feed_url_has_secret(url: str) -> bool:
    """Return True if the RSS URL carries embedded credentials or a sensitive query token."""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return bool(
            re.search(
                r"(?i)[?&](?:token|apikey|api_key|key|passkey|auth|secret)=[^&#]+",
                text,
            )
        )
    if parts.username or parts.password:
        return True
    if parts.query:
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k.lower() in _MASKED_QUERY_KEYS and v:
                return True
    return False


try:
    from re import _parser as _re_parser  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - Python <3.11 fallback
    import sre_parse as _re_parser  # type: ignore[no-redef]


def _branch_head_signature(seq):
    """Return (nullable, wildcard_or_class, literal_ints) describing a branch's leading match."""
    if not seq:
        return True, False, set()
    op, av = seq[0]
    if op == _re_parser.SUBPATTERN:
        return _branch_head_signature(av[3])
    if op in (_re_parser.MAX_REPEAT, _re_parser.MIN_REPEAT):
        min_r, _max_r, sub = av
        sub_null, sub_wild, sub_lits = _branch_head_signature(sub)
        return (min_r == 0 or sub_null), sub_wild, sub_lits
    if op == _re_parser.BRANCH:
        any_null = False
        any_wild = False
        lits: set[int] = set()
        for alt in av[1]:
            n, w, s = _branch_head_signature(alt)
            any_null = any_null or n
            any_wild = any_wild or w
            lits.update(s)
        return any_null, any_wild, lits
    if op == _re_parser.LITERAL:
        return False, False, {int(av)}
    if op == _re_parser.NOT_LITERAL:
        return False, True, set()
    if op in (_re_parser.ANY, _re_parser.CATEGORY, _re_parser.IN):
        return False, True, set()
    if op in (_re_parser.AT, _re_parser.ASSERT, _re_parser.ASSERT_NOT):
        return _branch_head_signature(seq[1:])
    return False, True, set()


def _check_regex_ast(parsed, *, in_repeat: bool = False) -> None:
    for op, av in parsed:
        if op in (_re_parser.MAX_REPEAT, _re_parser.MIN_REPEAT):
            _min_r, max_r, sub = av
            unbounded_or_multi = max_r == _re_parser.MAXREPEAT or int(max_r) > 1
            if unbounded_or_multi and in_repeat:
                raise ValueError("正则表达式包含嵌套量词，存在回溯性能风险，请简化表达式")
            _check_regex_ast(sub, in_repeat=in_repeat or unbounded_or_multi)
        elif op == _re_parser.SUBPATTERN:
            _check_regex_ast(av[3], in_repeat=in_repeat)
        elif op in (_re_parser.ASSERT, _re_parser.ASSERT_NOT):
            _check_regex_ast(av[1], in_repeat=in_repeat)
        elif op == _re_parser.BRANCH:
            alts = av[1]
            if in_repeat and len(alts) > 1:
                seen_lits: set[int] = set()
                has_wild = False
                for alt in alts:
                    nullable, wild, lits = _branch_head_signature(alt)
                    if nullable:
                        raise ValueError("重复分组内不允许可空分支，存在回溯风险")
                    if wild and (has_wild or seen_lits):
                        raise ValueError("重复分组内存在重叠通配分支，存在回溯风险")
                    if has_wild and lits:
                        raise ValueError("重复分组内存在重叠分支，存在回溯风险")
                    if seen_lits.intersection(lits):
                        raise ValueError("重复分组内存在相同前缀的重叠分支（如 (a|aa)+），存在回溯风险")
                    has_wild = has_wild or wild
                    seen_lits.update(lits)
            for alt in alts:
                _check_regex_ast(alt, in_repeat=in_repeat)
        elif op == _re_parser.GROUPREF and in_repeat:
            raise ValueError("重复分组内不支持反向引用，存在回溯风险")


def validate_safe_regex(pattern: str, *, max_len: int = 500, flags: int = re.IGNORECASE):
    """Validate regex length, syntax, and absence of catastrophic ReDoS backtracking."""
    text = str(pattern or "").strip()
    if not text:
        return None
    if len(text) > max_len:
        raise ValueError(f"正则表达式长度不能超过 {max_len} 字符")
    try:
        ast = _re_parser.parse(text, flags)
    except re.error:
        raise ValueError("正则表达式语法无效") from None
    _check_regex_ast(ast, in_repeat=False)
    try:
        return re.compile(text, flags)
    except re.error:
        raise ValueError("正则表达式语法无效") from None


def _parse_env_bool(raw, fallback):
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return fallback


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
    # Imported here: the media package imports this module.
    from .media.naming import (
        DEFAULT_EPISODE_TEMPLATE,
        DEFAULT_FOLDER_FORMAT,
        DEFAULT_MOVIE_TEMPLATE,
    )

    data = (
        folder
        if mode == "demo"
        else Path(os.environ.get("ANIMEBD_MEDIA_DIR", folder)).resolve()
    )
    values = dict(
        mode=mode,
        default_provider="tmdb",
        # Which language of title logo to prefer; "off" keeps plain text titles.
        title_logo="zh",
        # Which language of poster the poster wall and the library show, where one exists.
        poster_language="zh",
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
        plex_section_tiers={},
        plex_tracking_root="",
        plex_web_url="",
        # 入库后请 Plex 扫描写入的作品目录，不必等它自己发现新文件。
        plex_scan=True,
        proxy_mode="inherit",
        proxy_url="",
        proxy_services=["bangumi", "nyaa", "dmhy", "mikan", "anibt", "animegarden", "github"],
        prowlarr_url="",
        prowlarr_key="",
        u2_indexer="",
        u2_mode="direct",
        u2_retention="keep_seeding",
        u2_seed_ratio="1.5",
        u2_seed_hours="72",
        opensubtitles_key="",
        opensubtitles_username="",
        opensubtitles_password="",
        # 后台给缺字幕的片单去 VCB 字幕论坛和喵萌奶茶屋找整季字幕包，对得上就下载选用。
        subtitle_pack_autofill=True,
        # Bangumi 个人令牌：海报墙标出收藏，首页列出在看；勾选后把 Plex 看完的集标为看过。
        bangumi_token="",
        bangumi_sync_watched=False,
        download_root=str(data / "downloads"),
        tv_root=str(data / "TV Shows"),
        movie_root=str(data / "Movies"),
        # Empty: tracked shows are published into tv_root like everything else.
        tracking_root="",
        font_root=str(data / "Fonts"),
        tv_folder_format=DEFAULT_FOLDER_FORMAT,
        tv_episode_template=DEFAULT_EPISODE_TEMPLATE,
        movie_folder_format=DEFAULT_FOLDER_FORMAT,
        movie_file_template=DEFAULT_MOVIE_TEMPLATE,
        path_mappings=[],
        mikan_base_url="https://mikanani.me",
        rss_global_exclude="720p|合集|BIG5|招募",
        rss_default_category="",
        rss_v2_enabled=False,
        # 季度完结处理：下完的追番在新季度开始时（或下完 7 天后）取消订阅、移到剧集库目录。
        tracking_season_end=False,
        # 自动洗版。upgrade_web：已入库的 WEB 扫到 BD 整季包时怎么办（off 不换 / any 任意 BD /
        # groups 只换成指定压制组）。upgrade_bd：已入库的 BD 换成排名更靠前的指定压制组。
        # upgrade_groups：指定压制组，逗号分隔，越靠前越优先。
        # upgrade_stall_hours：洗版下载卡住多久换下一个发行包（小时，"0" 不换）。
        upgrade_web="off",
        upgrade_bd=False,
        upgrade_groups="",
        upgrade_stall_hours="48",
        # 应用内更新：stable 只看正式版，prerelease 也看预发布版。镜像前缀拼在 GitHub 下载地址前。
        update_channel="stable",
        update_mirror="",
        ffprobe=os.environ.get("FFPROBE_PATH", ""),
    )
    for key in values.keys() - {"mode", *LIST_FIELDS, *DICT_FIELDS}:
        setting = os.environ.get("ANIMEBD_" + key.upper())
        if setting is None:
            continue
        if key in BOOL_FIELDS:
            values[key] = _parse_env_bool(setting, values[key])
        else:
            values[key] = setting
    if values["prowlarr_url"] and "ANIMEBD_U2_MODE" not in os.environ:
        values["u2_mode"] = "prowlarr"
    return values


def library_root_for(config, work_kind, *, tracking=False):
    """Folder a new collection is published into. RSS-tracked series use 追番目录 when set."""
    if tracking and work_kind != "movie" and (config.get("tracking_root") or "").strip():
        return config["tracking_root"].strip()
    return config["movie_root" if work_kind == "movie" else "tv_root"]


def public_settings(config):
    from .media.naming import DEFAULT_EPISODE_TEMPLATE, DEFAULT_MOVIE_TEMPLATE

    return {
        **{
            k: v
            for k, v in config.items()
            if k not in SECRET_FIELDS and k != "qb_username"
        },
        "configured": {key: bool(config.get(key)) for key in sorted(SECRET_FIELDS)},
        "supported_release_groups": GROUP_NAMES,
        "default_episode_template": DEFAULT_EPISODE_TEMPLATE,
        "default_movie_template": DEFAULT_MOVIE_TEMPLATE,
        "proxy_inherited_address": display_address(
            os.environ.get("ANIMEBD_BANGUMI_PROXY", "")
        ),
        "proxy_custom_address": display_address(config.get("proxy_url", "")),
    }


def library_naming_examples(config):
    """Example episode paths for the TV naming settings; 422 when they are unusable."""
    from .media.core import MediaError
    from .media.naming import preview_naming

    try:
        return preview_naming(config["tv_folder_format"], config["tv_episode_template"])
    except MediaError as exc:
        field = "tv_folder_format" if exc.code == "NAMING_FOLDER" else "tv_episode_template"
        raise SettingsError(exc.message, field) from None


def movie_naming_examples(config):
    """Example movie paths for the movie naming settings; 422 when they are unusable."""
    from .media.core import MediaError
    from .media.naming import preview_movie_naming

    try:
        return preview_movie_naming(
            config["movie_folder_format"], config["movie_file_template"]
        )
    except MediaError as exc:
        field = "movie_folder_format" if exc.code == "NAMING_FOLDER" else "movie_file_template"
        raise SettingsError(exc.message, field) from None


def _reject_unknown_fields(config, patch):
    """只允许修改已有且可写的设置字段。"""
    for key in patch:
        # The probe executable is chosen by the deployment (FFPROBE_PATH): a web session
        # must not be able to point the application at an arbitrary program.
        if key not in config or key in {"mode", "ffprobe"}:
            raise SettingsError("未知或只读设置字段", key, unknown=True)


def _check_choices_and_types(value, patch):
    """元数据源、标题 Logo 和海报语言是否可选，文本字段是否为文本、开关字段是否为布尔值。"""
    if value["default_provider"] not in ("tmdb", "tvdb"):
        raise SettingsError("元数据源无效", "default_provider")
    if value["title_logo"] not in ("zh", "ja", "en", "off"):
        raise SettingsError("标题 Logo 语言无效", "title_logo")
    if value["poster_language"] not in ("zh", "ja", "en"):
        raise SettingsError("海报语言无效", "poster_language")
    for key, item in value.items():
        # 旧版保存的 Plex 侧路径可能不符合现行规则，无关修改不应被它拦下。
        if key == "plex_tracking_root" and key not in patch:
            continue
        if key not in NON_STRING_FIELDS and not isinstance(item, str):
            raise SettingsError(f"{key} 需要文本", key)
    for key in BOOL_FIELDS:
        if not isinstance(value[key], bool):
            raise SettingsError(f"{key} 需要布尔开关", key)


def _mikan_base_url(raw):
    """去掉首尾空白和末尾斜杠，只允许官方 HTTPS 域名。"""
    url = raw.strip().rstrip("/")
    if url not in MIKAN_ALLOWED_BASES:
        raise SettingsError("Mikan 镜像地址仅允许官方 HTTPS 域名（mikanani.me / mikanime.tv）", "mikan_base_url")
    return url


def _check_global_exclude(pattern):
    """全局排除正则留空可以；填了须能安全编译。"""
    if pattern:
        try:
            validate_safe_regex(pattern, max_len=500)
        except ValueError as exc:
            raise SettingsError(f"全局排除正则无效：{exc}", "rss_global_exclude") from None


def _rss_default_category(raw):
    """去掉首尾空白后的追番默认分类，限长且不能含控制字符。"""
    category = raw.strip()
    if len(category) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in category):
        raise SettingsError("追番默认分类长度不能超过 64 字符且不能含控制字符", "rss_default_category")
    return category


def _proxy_services(mode, services):
    """校验代理模式和走代理的服务，返回去重后的服务列表。"""
    message = "请选择有效的代理模式和服务"
    if mode not in {"inherit", "custom", "off"}:
        raise SettingsError(message, "proxy_mode")
    if not isinstance(services, list):
        raise SettingsError(message, "proxy_services")
    for index, service in enumerate(services):
        if not isinstance(service, str) or service not in PROXY_SERVICES:
            raise SettingsError(message, "proxy_services", index=index)
    return list(dict.fromkeys(services))


def _check_proxy_url(mode, address):
    """填了代理地址或选了自定义代理时，地址须是只含主机、端口和认证信息的 HTTP(S) 地址。"""
    if address or mode == "custom":
        if not display_address(address) or any(ch.isspace() for ch in address):
            related = ("proxy_mode",) if not address else ()
            raise SettingsError("请输入完整的 HTTP 或 HTTPS 代理地址", "proxy_url", *related)
        endpoint = urlsplit(address)
        if endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
            raise SettingsError("代理地址可包含端口和认证信息，请移除路径、查询和片段", "proxy_url")


def _qb_api_key(raw):
    """去掉首尾空白后的 qBittorrent API Key，须是 WebUI 生成的格式。"""
    key = raw.strip()
    if not re.fullmatch(r"qbt_[A-Za-z0-9]{28}", key):
        raise SettingsError("请输入 qBittorrent WebUI 生成的 32 位 API Key", "qb_api_key")
    return key


def _check_release_preferences(release_type, resolution):
    """片源类型和分辨率偏好须在可选范围内。"""
    message = "片源类型或分辨率偏好无效"
    if release_type not in {"bdrip", "remux"}:
        raise SettingsError(message, "release_type")
    if resolution not in {"", "2160p", "1080p", "720p", "480p"}:
        raise SettingsError(message, "release_resolution")


def _upgrade_groups(upgrade_web, upgrade_bd, raw_groups, stall_hours):
    """校验自动洗版方式、卡住换下一个的时长和指定压制组，返回规范化后的压制组文本。"""
    if upgrade_web not in UPGRADE_WEB_MODES:
        raise SettingsError("WEB 洗版方式无效", "upgrade_web")
    if stall_hours not in UPGRADE_STALL_HOURS:
        raise SettingsError("洗版下载卡住多久换下一个的时长无效", "upgrade_stall_hours")
    from .upgrade.rules import parse_groups

    wanted_groups = parse_groups(raw_groups)
    if len(wanted_groups) > 20 or any(len(name) > 64 for name in wanted_groups):
        raise SettingsError("指定压制组最多 20 个，每个组名不超过 64 字", "upgrade_groups")
    if not wanted_groups and (upgrade_web == "groups" or upgrade_bd):
        related = []
        if upgrade_web == "groups":
            related.append("upgrade_web")
        if upgrade_bd:
            related.append("upgrade_bd")
        raise SettingsError("请先填写洗版要换成的指定压制组", "upgrade_groups", *related)
    return ", ".join(wanted_groups)


def u2_retention(config):
    """校验设置并转换为任务保种策略。只启用一个达标条件，避免另一个条件提前触发清理。"""
    policy = config.get("u2_retention", "keep_seeding")
    if policy not in ("keep_seeding", "ratio", "hours", "retire_on_publish"):
        raise SettingsError("请选择有效的 U2 保种方式", "u2_retention")
    ratio = config.get("u2_seed_ratio", "1.5")
    hours = config.get("u2_seed_hours", "72")
    if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", ratio) or not 0 < float(ratio) <= 100:
        raise SettingsError("U2 分享率须大于 0 且不超过 100", "u2_seed_ratio")
    if not re.fullmatch(r"[0-9]{1,4}", hours) or not 1 <= int(hours) <= 8760:
        raise SettingsError("U2 保种时长须为 1 至 8760 的整数小时", "u2_seed_hours")
    if policy == "ratio":
        return "seed_until", float(ratio), 0
    if policy == "hours":
        return "seed_until", 0.0, int(hours)
    return policy, 0.0, 0


def _update_mirror(raw):
    """去掉首尾空白和末尾斜杠；只接受 HTTPS，因为它决定更新包从哪里下载。"""
    mirror = raw.strip().rstrip("/")
    if mirror:
        _check_service_url("update_mirror", mirror)
        if urlsplit(mirror).scheme != "https":
            raise SettingsError("下载镜像需要 HTTPS 地址", "update_mirror")
    return mirror


def _check_service_url(name, address):
    """服务地址留空可以；填了就须是完整、不含凭据、查询和片段的 HTTP(S) 地址。"""
    if not address:
        return
    if not display_address(address) or any(c.isspace() for c in address):
        raise SettingsError(f"{name} 需要完整的 HTTP(S) 地址", name)
    url = urlsplit(address)
    if url.username or url.password or url.query or url.fragment:
        raise SettingsError(f"{name} 需要独立的 HTTP(S) 地址，凭据填写在对应字段", name)


def _credentials_to_clear(config, patch, value):
    """换了服务地址时要清空的已存凭据（以及 Plex 的媒体库规则和追番目录）。"""
    cleared = {}
    # A saved credential belongs to the address it was entered for. Testing or saving a
    # different address (or subpath) must not send it there.
    for name, secrets in {
        "plex_url": ("plex_token",),
        "qb_url": ("qb_api_key", "qb_username", "qb_password"),
        "prowlarr_url": ("prowlarr_key",),
    }.items():
        if name not in patch or _endpoint_key(value[name]) == _endpoint_key(config[name]):
            continue
        for secret in secrets:
            if secret not in patch:
                cleared[secret] = ""
        if name == "plex_url":
            # Switching from an existing Plex server always discards old server section rules
            # even if the client sent stale plex_section_tiers in the same PUT.
            if config[name] or "plex_section_tiers" not in patch:
                cleared["plex_section_tiers"] = {}
            if "plex_tracking_root" not in patch:
                cleared["plex_tracking_root"] = ""
    return cleared


def _bangumi_token(raw):
    """去掉首尾空白后的 Bangumi 个人令牌，限长 256 且只能含可见 ASCII 字符。"""
    token = raw.strip()
    if len(token) > 256 or any(not 33 <= ord(ch) <= 126 for ch in token):
        raise SettingsError("Bangumi 个人令牌格式无效", "bangumi_token")
    return token


def _plex_token(raw):
    """去掉首尾空白后的 Plex 访问令牌，只能含可见 ASCII 字符。"""
    token = raw.strip()
    if any(not 33 <= ord(ch) <= 126 for ch in token):
        raise SettingsError("Plex 访问令牌格式无效", "plex_token")
    return token


def _plex_section_tiers(raw_section_tiers):
    """校验 Plex 媒体库片源规则，只保留明确指定为 bd / dvd / web 的媒体库。"""
    if not isinstance(raw_section_tiers, dict):
        raise SettingsError("Plex 媒体库片源规则需要是键值对映射", "plex_section_tiers")
    clean_section_tiers = {}
    for sec_key, sec_tier in raw_section_tiers.items():
        if not isinstance(sec_key, str) or not sec_key.strip().isdecimal():
            raise SettingsError("Plex 媒体库标识无效", "plex_section_tiers")
        if not isinstance(sec_tier, str):
            raise SettingsError("Plex 媒体库片源仅支持 auto、bd、dvd 或 web", "plex_section_tiers")
        normalized_tier = sec_tier.strip().lower()
        if normalized_tier not in {"auto", "bd", "dvd", "web"}:
            raise SettingsError("Plex 媒体库片源仅支持 auto、bd、dvd 或 web", "plex_section_tiers")
        if normalized_tier in {"bd", "dvd", "web"}:
            clean_section_tiers[sec_key.strip()] = normalized_tier
    return clean_section_tiers


def _plex_tracking_root(raw):
    """Plex 那一侧看到的追番目录：留空可以，填了须是具体的 POSIX、Windows 或 UNC 绝对目录。"""
    ptr = raw.strip()
    if ptr:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in ptr):
            raise SettingsError("Plex 侧追番目录不能包含控制字符", "plex_tracking_root")
        is_posix_abs = (
            ptr.startswith("/")
            and not ptr.startswith("//")
            and bool(ptr.rstrip("/"))
        )
        is_win_abs = bool(
            re.match(r"^[A-Za-z]:[/\\].+", ptr)
            and len(ptr.replace("\\", "/").rstrip("/")) > 2
        )
        is_unc_abs = bool(
            re.match(r"^(?:\\\\|//)[^/\\]+[/\\][^/\\]+", ptr)
        )
        if not (is_posix_abs or is_win_abs or is_unc_abs):
            raise SettingsError("Plex 侧追番目录须为具体的绝对目录", "plex_tracking_root")
    return ptr


def _absolute_dir(raw, field, message, *, index=None):
    """相对路径、无法解析的路径和根目录均不接受。"""
    raw_path = Path(raw)
    # Windows 上单独的 / 没有盘符，解析后也是根目录，应提示不能选根目录。
    if not raw_path.is_absolute() and raw_path != Path("/"):
        raise SettingsError(message, field, index=index)
    try:
        path = raw_path.resolve()
    except (OSError, ValueError, RuntimeError):
        raise SettingsError(message, field, index=index) from None
    if path == Path(path.anchor):
        if field == "path_mappings":
            message = "目录映射的本地路径不能为根目录"
        raise SettingsError(message, field, index=index)
    return path


def _overlaps(path, other):
    return path.is_relative_to(other) or other.is_relative_to(path)


def _check_independent(field, path, others, patch, message, *, fields=None):
    """优先定位到本次修改的冲突目录，其余参与校验的目录也列入 fields。"""
    for name, other in others.items():
        if other is not None and _overlaps(path, other):
            primary = name if name in patch and field not in patch else field
            related = fields or (field, *others)
            raise SettingsError(message, primary, *(key for key in related if key != primary))


def _library_roots(value, patch):
    """下载、剧集、电影三个目录，须为具体的绝对目录且彼此不包含。"""
    roots = {
        name: _absolute_dir(value[name], name, "下载与媒体库目录须为具体的绝对目录")
        for name in ("download_root", "tv_root", "movie_root")
    }
    remaining = roots.copy()
    for name, path in roots.items():
        remaining.pop(name)
        _check_independent(name, path, remaining, patch, "剧集、电影、下载目录需彼此独立", fields=roots)
    return roots


def _tracking_dir(tracking_root, roots, patch):
    """追番目录，留空时为 None；须独立于三个目录，但可以就是剧集库目录。"""
    if not tracking_root:
        return None
    tracking = _absolute_dir(tracking_root, "tracking_root", "追番目录须为具体的绝对目录")
    if tracking != roots["tv_root"]:
        _check_independent(
            "tracking_root", tracking, roots, patch,
            "追番目录需独立于下载、剧集和电影目录，留空则与 Plex 剧集库目录相同",
        )
    return tracking


def _font_dir(font_root, library_dirs, download_root, patch):
    """字体目录，须独立于剧集库、电影库、追番目录和下载目录。"""
    fonts = _absolute_dir(font_root, "font_root", "字体目录须为具体的绝对目录")
    _check_independent(
        "font_root", fonts, library_dirs, patch, "字体目录需独立于剧集库、电影库和追番目录"
    )
    _check_independent(
        "font_root", fonts, {"download_root": download_root}, patch, "字体目录不能与下载目录互相包含"
    )
    return fonts


def _check_path_mappings(mappings, library_dirs):
    """目录映射的本地路径须为绝对目录，且不能是根目录或与媒体库、字体目录重叠。"""
    message = "目录映射需要 remote 和本地绝对目录 local"
    if not isinstance(mappings, list):
        raise SettingsError(message, "path_mappings")
    for index, m in enumerate(mappings):
        if (
            not isinstance(m, dict)
            or not isinstance(m.get("remote"), str)
            or not m["remote"]
            or not isinstance(m.get("local"), str)
        ):
            raise SettingsError(message, "path_mappings", index=index)
        local = _absolute_dir(m["local"], "path_mappings", message, index=index)
        if any(_overlaps(local, path) for path in library_dirs if path is not None):
            raise SettingsError(
                "目录映射的本地路径不能与媒体库或字体目录重叠", "path_mappings", index=index
            )


def validated(config, patch):
    """所有设置写入共用的校验：按固定顺序逐项检查，返回合并、规范化后的完整设置。

    任何一项不合格都抛出 422，并且只报最先检查到的那一项。
    """
    _reject_unknown_fields(config, patch)
    value = {**config, **patch}
    _check_choices_and_types(value, patch)
    value["mikan_base_url"] = _mikan_base_url(value["mikan_base_url"])
    _check_global_exclude(value["rss_global_exclude"])
    value["rss_default_category"] = _rss_default_category(value["rss_default_category"])
    value["proxy_services"] = _proxy_services(value["proxy_mode"], value["proxy_services"])
    _check_proxy_url(value["proxy_mode"], value["proxy_url"])
    if value["qb_api_key"] and "qb_api_key" in patch:
        value["qb_api_key"] = _qb_api_key(value["qb_api_key"])
        value["qb_username"] = value["qb_password"] = ""
    _check_release_preferences(value["release_type"], value["release_resolution"])
    value["upgrade_groups"] = _upgrade_groups(
        value["upgrade_web"],
        value["upgrade_bd"],
        value["upgrade_groups"],
        value["upgrade_stall_hours"],
    )
    if value["u2_mode"] not in ("direct", "prowlarr"):
        raise SettingsError("请选择 U2 直连或 Prowlarr", "u2_mode")
    u2_retention(value)
    value["tv_episode_template"] = value["tv_episode_template"].strip()
    if "tv_folder_format" in patch or "tv_episode_template" in patch:
        library_naming_examples(value)
    value["movie_file_template"] = value["movie_file_template"].strip()
    if "movie_folder_format" in patch or "movie_file_template" in patch:
        movie_naming_examples(value)
    value["plex_web_url"] = str(value["plex_web_url"]).strip()
    for name in ("qb_url", "prowlarr_url", "plex_url", "plex_web_url"):
        _check_service_url(name, value[name])
    if value["update_channel"] not in ("stable", "prerelease"):
        raise SettingsError("请选择有效的更新渠道", "update_channel")
    value["update_mirror"] = _update_mirror(value["update_mirror"])
    value.update(_credentials_to_clear(config, patch, value))
    if "bangumi_token" in patch:
        value["bangumi_token"] = _bangumi_token(value["bangumi_token"])
    if "plex_token" in patch:
        value["plex_token"] = _plex_token(value["plex_token"])
    value["plex_section_tiers"] = _plex_section_tiers(value["plex_section_tiers"])
    if "plex_tracking_root" in patch:
        value["plex_tracking_root"] = _plex_tracking_root(value["plex_tracking_root"])
    roots = _library_roots(value, patch)
    value["tracking_root"] = value["tracking_root"].strip()
    tracking = _tracking_dir(value["tracking_root"], roots, patch)
    library_dirs = {
        "tv_root": roots["tv_root"],
        "movie_root": roots["movie_root"],
        "tracking_root": tracking,
    }
    if "font_root" in patch or value.get("font_root"):
        library_dirs["font_root"] = _font_dir(
            value["font_root"], library_dirs, roots["download_root"], patch
        )
    _check_path_mappings(value["path_mappings"], library_dirs.values())
    return value
