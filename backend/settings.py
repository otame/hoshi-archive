import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
    "bangumi_token",
}

PROXY_HOSTS = {
    "api.bgm.tv": "bangumi",
    "api.themoviedb.org": "tmdb",
    # Bangumi 条目和 TMDB 作品的对照表发布在 GitHub Releases 上。没有它就对不上 TMDB，
    # 首页也拿不到标题 Logo 和横幅图，所以它和 TMDB 走同一条路。
    "github.com": "tmdb",
    "api4.thetvdb.com": "tvdb",
    "nyaa.si": "nyaa",
    "share.dmhy.org": "dmhy",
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

BOOL_FIELDS = {"rss_v2_enabled", "upgrade_bd", "plex_scan", "bangumi_sync_watched"}
UPGRADE_WEB_MODES = {"off", "any", "groups"}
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
        proxy_services=["bangumi", "nyaa", "dmhy", "mikan", "anibt", "animegarden"],
        prowlarr_url="",
        prowlarr_key="",
        u2_indexer="",
        opensubtitles_key="",
        opensubtitles_username="",
        opensubtitles_password="",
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
        # 自动洗版。upgrade_web：已入库的 WEB 扫到 BD 整季包时怎么办（off 不换 / any 任意 BD /
        # groups 只换成指定压制组）。upgrade_bd：已入库的 BD 换成排名更靠前的指定压制组。
        # upgrade_groups：指定压制组，逗号分隔，越靠前越优先。
        upgrade_web="off",
        upgrade_bd=False,
        upgrade_groups="",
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
        raise HTTPException(422, exc.message) from None


def movie_naming_examples(config):
    """Example movie paths for the movie naming settings; 422 when they are unusable."""
    from .media.core import MediaError
    from .media.naming import preview_movie_naming

    try:
        return preview_movie_naming(
            config["movie_folder_format"], config["movie_file_template"]
        )
    except MediaError as exc:
        raise HTTPException(422, exc.message) from None


def _reject_unknown_fields(config, patch):
    """只允许修改已有且可写的设置字段。"""
    for key in patch:
        # The probe executable is chosen by the deployment (FFPROBE_PATH): a web session
        # must not be able to point the application at an arbitrary program.
        if key not in config or key in {"mode", "ffprobe"}:
            raise HTTPException(422, "未知或只读设置字段")


def _check_choices_and_types(value):
    """元数据源和标题 Logo 语言是否可选，文本字段是否为文本、开关字段是否为布尔值。"""
    if value["default_provider"] not in ("tmdb", "tvdb"):
        raise HTTPException(422, "元数据源无效")
    if value["title_logo"] not in ("zh", "ja", "en", "off"):
        raise HTTPException(422, "标题 Logo 语言无效")
    for key, item in value.items():
        if key not in NON_STRING_FIELDS and not isinstance(item, str):
            raise HTTPException(422, f"{key} 需要文本")
    for key in BOOL_FIELDS:
        if not isinstance(value[key], bool):
            raise HTTPException(422, f"{key} 需要布尔开关")


def _mikan_base_url(raw):
    """去掉首尾空白和末尾斜杠，只允许官方 HTTPS 域名。"""
    url = raw.strip().rstrip("/")
    if url not in MIKAN_ALLOWED_BASES:
        raise HTTPException(422, "Mikan 镜像地址仅允许官方 HTTPS 域名（mikanani.me / mikanime.tv）")
    return url


def _check_global_exclude(pattern):
    """全局排除正则留空可以；填了须能安全编译。"""
    if pattern:
        try:
            validate_safe_regex(pattern, max_len=500)
        except ValueError as exc:
            raise HTTPException(422, f"全局排除正则无效：{exc}") from None


def _rss_default_category(raw):
    """去掉首尾空白后的追番默认分类，限长且不能含控制字符。"""
    category = raw.strip()
    if len(category) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in category):
        raise HTTPException(422, "追番默认分类长度不能超过 64 字符且不能含控制字符")
    return category


def _proxy_services(mode, services):
    """校验代理模式和走代理的服务，返回去重后的服务列表。"""
    if (
        mode not in {"inherit", "custom", "off"}
        or not isinstance(services, list)
        or not all(
            isinstance(service, str) and service in PROXY_SERVICES
            for service in services
        )
    ):
        raise HTTPException(422, "请选择有效的代理模式和服务")
    return list(dict.fromkeys(services))


def _check_proxy_url(mode, address):
    """填了代理地址或选了自定义代理时，地址须是只含主机、端口和认证信息的 HTTP(S) 地址。"""
    if address or mode == "custom":
        if not display_address(address) or any(ch.isspace() for ch in address):
            raise HTTPException(422, "请输入完整的 HTTP 或 HTTPS 代理地址")
        endpoint = urlsplit(address)
        if endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
            raise HTTPException(
                422, "代理地址可包含端口和认证信息，请移除路径、查询和片段"
            )


def _qb_api_key(raw):
    """去掉首尾空白后的 qBittorrent API Key，须是 WebUI 生成的格式。"""
    key = raw.strip()
    if not re.fullmatch(r"qbt_[A-Za-z0-9]{28}", key):
        raise HTTPException(422, "请输入 qBittorrent WebUI 生成的 32 位 API Key")
    return key


def _check_release_preferences(release_type, resolution):
    """片源类型和分辨率偏好须在可选范围内。"""
    if release_type not in {"bdrip", "remux"} or resolution not in {
        "",
        "2160p",
        "1080p",
        "720p",
        "480p",
    }:
        raise HTTPException(422, "片源类型或分辨率偏好无效")


def _upgrade_groups(upgrade_web, upgrade_bd, raw_groups):
    """校验自动洗版方式和指定压制组，返回规范化后的压制组文本。"""
    if upgrade_web not in UPGRADE_WEB_MODES:
        raise HTTPException(422, "WEB 洗版方式无效")
    from .upgrade.rules import parse_groups

    wanted_groups = parse_groups(raw_groups)
    if len(wanted_groups) > 20 or any(len(name) > 64 for name in wanted_groups):
        raise HTTPException(422, "指定压制组最多 20 个，每个组名不超过 64 字")
    if not wanted_groups and (upgrade_web == "groups" or upgrade_bd):
        raise HTTPException(422, "请先填写洗版要换成的指定压制组")
    return ", ".join(wanted_groups)


def _check_service_url(name, address):
    """服务地址留空可以；填了就须是完整、不含凭据、查询和片段的 HTTP(S) 地址。"""
    if not address:
        return
    if not display_address(address) or any(c.isspace() for c in address):
        raise HTTPException(422, f"{name} 需要完整的 HTTP(S) 地址")
    url = urlsplit(address)
    if url.username or url.password or url.query or url.fragment:
        raise HTTPException(
            422, f"{name} 需要独立的 HTTP(S) 地址，凭据填写在对应字段"
        )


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
        raise HTTPException(422, "Bangumi 个人令牌格式无效")
    return token


def _plex_token(raw):
    """去掉首尾空白后的 Plex 访问令牌，只能含可见 ASCII 字符。"""
    token = raw.strip()
    if any(not 33 <= ord(ch) <= 126 for ch in token):
        raise HTTPException(422, "Plex 访问令牌格式无效")
    return token


def _plex_section_tiers(raw_section_tiers):
    """校验 Plex 媒体库片源规则，只保留明确指定为 bd / web 的媒体库。"""
    if not isinstance(raw_section_tiers, dict):
        raise HTTPException(422, "Plex 媒体库片源规则需要是键值对映射")
    clean_section_tiers = {}
    for sec_key, sec_tier in raw_section_tiers.items():
        if not isinstance(sec_key, str) or not sec_key.strip().isdecimal():
            raise HTTPException(422, "Plex 媒体库标识无效")
        if not isinstance(sec_tier, str):
            raise HTTPException(422, "Plex 媒体库片源仅支持 auto、bd 或 web")
        normalized_tier = sec_tier.strip().lower()
        if normalized_tier not in {"auto", "bd", "web"}:
            raise HTTPException(422, "Plex 媒体库片源仅支持 auto、bd 或 web")
        if normalized_tier in {"bd", "web"}:
            clean_section_tiers[sec_key.strip()] = normalized_tier
    return clean_section_tiers


def _plex_tracking_root(raw):
    """Plex 那一侧看到的追番目录：留空可以，填了须是具体的 POSIX、Windows 或 UNC 绝对目录。"""
    ptr = raw.strip()
    if ptr:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in ptr):
            raise HTTPException(422, "Plex 侧追番目录不能包含控制字符")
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
            raise HTTPException(422, "Plex 侧追番目录须为具体的绝对目录")
    return ptr


def _absolute_dir(raw, message):
    """解析成绝对目录；相对路径或根目录都用同一句 message 报错。"""
    raw_path = Path(raw)
    if not raw_path.is_absolute():
        raise HTTPException(422, message)
    path = raw_path.resolve()
    if path == Path(path.anchor):
        raise HTTPException(422, message)
    return path


def _overlaps(path, others):
    """path 与 others 中任一目录互相包含（含相同）。"""
    return any(path.is_relative_to(other) or other.is_relative_to(path) for other in others)


def _library_roots(value):
    """下载、剧集、电影三个目录，须为具体的绝对目录且彼此不包含。"""
    roots = [
        _absolute_dir(value[name], "下载与媒体库目录须为具体的绝对目录")
        for name in ("download_root", "tv_root", "movie_root")
    ]
    for index, path in enumerate(roots):
        if _overlaps(path, roots[index + 1 :]):
            raise HTTPException(422, "剧集、电影、下载目录需彼此独立")
    return roots


def _tracking_dir(tracking_root, roots):
    """追番目录，留空时为 None；须独立于三个目录，但可以就是剧集库目录。"""
    if not tracking_root:
        return None
    tracking = _absolute_dir(tracking_root, "追番目录须为具体的绝对目录")
    # Pointing it at the Plex TV library itself simply means "no separate folder".
    if tracking != roots[1] and _overlaps(tracking, roots):
        raise HTTPException(
            422, "追番目录需独立于下载、剧集和电影目录，留空则与 Plex 剧集库目录相同"
        )
    return tracking


def _font_dir(font_root, roots, tracking):
    """字体目录，须独立于剧集库、电影库、追番目录和下载目录。"""
    fonts = _absolute_dir(font_root, "字体目录须为具体的绝对目录")
    if _overlaps(fonts, [*roots[1:], *([tracking] if tracking else [])]):
        raise HTTPException(422, "字体目录需独立于剧集库、电影库和追番目录")
    if _overlaps(fonts, [roots[0]]):
        raise HTTPException(422, "字体目录不能与下载目录互相包含")
    return fonts


def _check_path_mappings(mappings, library_dirs):
    """目录映射的本地路径须为绝对目录，且不能是根目录或与媒体库、字体目录重叠。"""
    if not isinstance(mappings, list):
        raise HTTPException(422, "目录映射需要 remote 和本地绝对目录 local")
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
        if _overlaps(local, library_dirs):
            raise HTTPException(422, "目录映射的本地路径不能与媒体库或字体目录重叠")


def validated(config, patch):
    """所有设置写入共用的校验：按固定顺序逐项检查，返回合并、规范化后的完整设置。

    任何一项不合格都抛出 422，并且只报最先检查到的那一项。
    """
    _reject_unknown_fields(config, patch)
    value = {**config, **patch}
    _check_choices_and_types(value)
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
        value["upgrade_web"], value["upgrade_bd"], value["upgrade_groups"]
    )
    value["tv_episode_template"] = value["tv_episode_template"].strip()
    if "tv_folder_format" in patch or "tv_episode_template" in patch:
        library_naming_examples(value)
    value["movie_file_template"] = value["movie_file_template"].strip()
    if "movie_folder_format" in patch or "movie_file_template" in patch:
        movie_naming_examples(value)
    value["plex_web_url"] = str(value["plex_web_url"]).strip()
    for name in ("qb_url", "prowlarr_url", "plex_url", "plex_web_url"):
        _check_service_url(name, value[name])
    value.update(_credentials_to_clear(config, patch, value))
    if "bangumi_token" in patch:
        value["bangumi_token"] = _bangumi_token(value["bangumi_token"])
    if "plex_token" in patch:
        value["plex_token"] = _plex_token(value["plex_token"])
    value["plex_section_tiers"] = _plex_section_tiers(value["plex_section_tiers"])
    value["plex_tracking_root"] = _plex_tracking_root(value["plex_tracking_root"])
    roots = _library_roots(value)
    value["tracking_root"] = value["tracking_root"].strip()
    tracking = _tracking_dir(value["tracking_root"], roots)
    fonts = None
    if "font_root" in patch or value.get("font_root"):
        fonts = _font_dir(value["font_root"], roots, tracking)
    library_dirs = [
        *roots[1:],
        *([tracking] if tracking is not None else []),
        *([fonts] if fonts is not None else []),
    ]
    _check_path_mappings(value["path_mappings"], library_dirs)
    return value
