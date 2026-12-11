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


def validated(config, patch):
    for key in patch:
        # The probe executable is chosen by the deployment (FFPROBE_PATH): a web session
        # must not be able to point the application at an arbitrary program.
        if key not in config or key in {"mode", "ffprobe"}:
            raise HTTPException(422, "未知或只读设置字段")
    value = {**config, **patch}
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
    value["mikan_base_url"] = value["mikan_base_url"].strip().rstrip("/")
    if value["mikan_base_url"] not in MIKAN_ALLOWED_BASES:
        raise HTTPException(422, "Mikan 镜像地址仅允许官方 HTTPS 域名（mikanani.me / mikanime.tv）")
    if value["rss_global_exclude"]:
        try:
            validate_safe_regex(value["rss_global_exclude"], max_len=500)
        except ValueError as exc:
            raise HTTPException(422, f"全局排除正则无效：{exc}") from None
    value["rss_default_category"] = value["rss_default_category"].strip()
    if len(value["rss_default_category"]) > 64 or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in value["rss_default_category"]
    ):
        raise HTTPException(422, "追番默认分类长度不能超过 64 字符且不能含控制字符")
    services = value["proxy_services"]
    if (
        value["proxy_mode"] not in {"inherit", "custom", "off"}
        or not isinstance(services, list)
        or not all(
            isinstance(service, str) and service in PROXY_SERVICES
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
    if value["upgrade_web"] not in UPGRADE_WEB_MODES:
        raise HTTPException(422, "WEB 洗版方式无效")
    from .upgrade.rules import parse_groups

    wanted_groups = parse_groups(value["upgrade_groups"])
    if len(wanted_groups) > 20 or any(len(name) > 64 for name in wanted_groups):
        raise HTTPException(422, "指定压制组最多 20 个，每个组名不超过 64 字")
    value["upgrade_groups"] = ", ".join(wanted_groups)
    if not wanted_groups and (value["upgrade_web"] == "groups" or value["upgrade_bd"]):
        raise HTTPException(422, "请先填写洗版要换成的指定压制组")
    value["tv_episode_template"] = value["tv_episode_template"].strip()
    if "tv_folder_format" in patch or "tv_episode_template" in patch:
        library_naming_examples(value)
    value["movie_file_template"] = value["movie_file_template"].strip()
    if "movie_folder_format" in patch or "movie_file_template" in patch:
        movie_naming_examples(value)
    value["plex_web_url"] = str(value["plex_web_url"]).strip()
    for name in ("qb_url", "prowlarr_url", "plex_url", "plex_web_url"):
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
            if name == "plex_url":
                # Switching from an existing Plex server always discards old server section rules
                # even if the client sent stale plex_section_tiers in the same PUT.
                if config[name] or "plex_section_tiers" not in patch:
                    value["plex_section_tiers"] = {}
                if "plex_tracking_root" not in patch:
                    value["plex_tracking_root"] = ""
    if "bangumi_token" in patch:
        value["bangumi_token"] = value["bangumi_token"].strip()
        if len(value["bangumi_token"]) > 256 or any(
            not 33 <= ord(ch) <= 126 for ch in value["bangumi_token"]
        ):
            raise HTTPException(422, "Bangumi 个人令牌格式无效")
    if "plex_token" in patch:
        value["plex_token"] = value["plex_token"].strip()
        if any(not 33 <= ord(ch) <= 126 for ch in value["plex_token"]):
            raise HTTPException(422, "Plex 访问令牌格式无效")
    raw_section_tiers = value["plex_section_tiers"]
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
    value["plex_section_tiers"] = clean_section_tiers
    value["plex_tracking_root"] = value["plex_tracking_root"].strip()
    if value["plex_tracking_root"]:
        ptr = value["plex_tracking_root"]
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
    tracking = None
    value["tracking_root"] = value["tracking_root"].strip()
    if value["tracking_root"]:
        raw_tracking = Path(value["tracking_root"])
        if not raw_tracking.is_absolute():
            raise HTTPException(422, "追番目录须为具体的绝对目录")
        tracking = raw_tracking.resolve()
        if tracking == Path(tracking.anchor):
            raise HTTPException(422, "追番目录须为具体的绝对目录")
        # Pointing it at the Plex TV library itself simply means "no separate folder".
        if tracking != roots[1] and any(
            tracking.is_relative_to(other) or other.is_relative_to(tracking)
            for other in roots
        ):
            raise HTTPException(
                422, "追番目录需独立于下载、剧集和电影目录，留空则与 Plex 剧集库目录相同"
            )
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
            for other in [*roots[1:], *([tracking] if tracking else [])]
        ):
            raise HTTPException(422, "字体目录需独立于剧集库、电影库和追番目录")
        if fonts.is_relative_to(roots[0]) or roots[0].is_relative_to(fonts):
            raise HTTPException(422, "字体目录不能与下载目录互相包含")
    mappings = value["path_mappings"]
    if not isinstance(mappings, list):
        raise HTTPException(422, "目录映射需要 remote 和本地绝对目录 local")
    library_dirs = [
        *roots[1:],
        *([tracking] if tracking is not None else []),
        *([fonts] if fonts is not None else []),
    ]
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
    return value
