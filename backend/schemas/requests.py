"""JSON 请求体模型。

``JsonBody`` 的字段通常使用 ``SkipValidation``：类型和说明只写进文档，取值由处理函数和下游服务自己校验
（见 ``base.JsonBody``）。字段默认值也只是文档，说明缺省时服务端按什么处理。
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SkipValidation, StrictBool

from .base import JsonBody, Shape

# ---- 共用的嵌套结构 ----


class WorkRef(Shape):
    """元数据库里的一部作品。"""

    provider: Literal["tmdb", "tvdb"]
    kind: Literal["tv", "movie"]
    source_id: str | int = Field(description="元数据库里的作品 ID（纯数字）")


class DownloadPolicy(Shape):
    """下载偏好，值都是布尔开关；season_pack 由服务端按作品类型决定。"""

    preview: bool = False
    strict_simplified: bool = False
    text_only: bool = False
    allow_traditional: bool = True


class PathMapping(Shape):
    remote: str = Field(description="下载器或 Plex 看到的路径前缀")
    local: str = Field(description="本应用看到的绝对路径")


# dmhy、nyaa 已不在订阅面板里提供，只为旧订阅保留。
FeedType = Literal["mikan", "anibt", "animegarden", "dmhy", "nyaa", "custom_rss"]


class FeedSpec(Shape):
    """一个订阅源。mikan 用 bangumi_id/subgroup_id 或 url；anibt、animegarden（以及旧订阅的
    dmhy、nyaa）用 keyword；custom_rss 用 url。"""

    type: FeedType
    bangumi_id: str | None = None
    subgroup_id: str | None = None
    subgroup_name: str | None = None
    url: str | None = Field(None, description="RSS 地址；已保存的密钥以 *** 显示，原样发回即保留")
    keyword: str | None = Field(None, description="关键词订阅的搜索词，1–200 字符")
    etag: str | None = Field(None, description="已保存订阅源的缓存标记，原样发回")
    last_modified: str | None = Field(None, description="已保存订阅源的缓存标记，原样发回")
    backup: bool | None = Field(
        None,
        description="备用字幕组：主字幕组还没发布某集时先下这个源的，主字幕组发布后再换成主字幕组的版本。"
        "至少要有一个不是备用的源",
    )


class TrackingRules(Shape):
    include_regex: str = ""
    exclude_regex: str = ""
    resolution: Literal["", "2160p", "1080p", "720p"] = ""
    release_group: str = ""
    skip_batches: bool = True
    season: int | None = Field(
        None,
        description="手动指定的季号，须是所订的那一季；标题和文件名写的季号不再采用。省略时按标题识别",
    )


class _Selection(JsonBody):
    """作品选季：新建片单、追番订阅和下载前搜索共用（backend/selection.py）。"""

    work_ref: SkipValidation[WorkRef | None] = Field(None, description="作品；旧客户端用 work")
    work: SkipValidation[WorkRef | None] = Field(None, description="work_ref 的旧名")
    order: SkipValidation[str] = Field(
        "aired",
        description='集序：aired；dvd 只用于 TheTVDB 剧集；"group:<剧集组 ID>" 是 TMDB 剧集的剧集组',
    )
    keys: SkipValidation[list[str] | None] = Field(
        None,
        description="电影填 movie，剧集填集号（如 S01E01）。BD 可选多个整季，WEB 和追番可选单季或海报条目已核实的播出季",
    )
    targets: SkipValidation[list[str] | None] = Field(None, description="keys 的旧名")
    subject_id: SkipValidation[int | str | None] = Field(
        None, description="从海报墙进来时的 Bangumi 条目 ID"
    )
    policy: SkipValidation[DownloadPolicy | None] = Field(None, description="下载偏好")


# ---- 片单 ----


class CollectionCreate(_Selection):
    """新建片单。"""


class AccessTokenCreate(BaseModel):
    """新建访问令牌。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40, description="用途，例如「家里的 Claude」")
    scope: Literal["read", "operate", "full"] = Field(
        description="read 只读；operate 可操作片单、下载和订阅；full 完全控制"
    )
    expires_days: int | None = Field(90, ge=1, le=3650, description="有效天数，null 为不过期")


class SubjectFavorite(JsonBody):
    """设置海报墙条目的本地收藏状态。"""

    favorite: StrictBool


WebSubtitles = Literal["hardsub_zh_hans", "hardsub_zh_hant", "detect"]


class WorkImport(_Selection):
    """在作品页直接提交磁力或原始种子。"""

    downloader: SkipValidation[Literal["qb", "115"]] = "qb"
    public_confirmed: SkipValidation[bool] = False
    magnet: SkipValidation[str | None] = None
    torrent_base64: SkipValidation[str | None] = None
    subtitle_assumption: SkipValidation[WebSubtitles | None] = None
    role: SkipValidation[Literal["pack", "episode"]] = "pack"
    target_keys: SkipValidation[list[str] | None] = None
    episode_offset: SkipValidation[int] = 0
    files: SkipValidation[dict[str, str] | None] = Field(
        None, description="逐个文件定下的集号，空字符串表示不入库"
    )


class WorkInspect(WorkImport):
    """建片单之前核对文件清单：给搜索编号和选中的发行包，或者磁力、种子。"""

    search_id: SkipValidation[str | None] = None
    release_id: SkipValidation[str | None] = None
    origin_id: SkipValidation[str | None] = None


class ArchiveExpansion(JsonBody):
    """复用片单的下载任务，按集或整季追加，也可保留原范围。"""

    token: SkipValidation[str | None] = None
    seasons: SkipValidation[list[int] | None] = None
    mappings: SkipValidation[dict[str, str] | None] = None
    review: SkipValidation[dict[str, str] | None] = Field(
        None, description="待核对文件 ID 对应的目标集号、extra（附属视频）或 ignore（忽略）"
    )
    dismiss: SkipValidation[bool] = False


class FilmShare(JsonBody):
    """把下载里的另一部电影收进它自己的片单：没有就新建，两张片单共用这个下载。"""

    asset_id: SkipValidation[str | None] = Field(None, description="报告 videos 里的文件")
    work_ref: SkipValidation[dict | None] = Field(
        None, description="那部电影：provider、kind=movie、source_id"
    )


class SourceCleanupPreview(JsonBody):
    ids: SkipValidation[list[str] | None] = Field(None, description="要清理源文件的片单 ID")


class SourceCleanupRun(JsonBody):
    ids: SkipValidation[list[str] | None] = Field(None, description="要清理源文件的片单 ID")
    token: SkipValidation[str | None] = Field(
        None, description="预览返回的 token；文件有变化时返回 409"
    )
    keep: SkipValidation[list[str] | None] = Field(
        None, description="要留在下载目录的文件，用预览里 ``protected`` 的 ``id``"
    )


class CompareOrderRequest(JsonBody):
    """换集序或换目标库前的对比（不改动片单）。"""

    provider: SkipValidation[Literal["tmdb", "tvdb"] | None] = Field(
        None, description="缺省为片单当前的元数据源"
    )
    source_id: SkipValidation[str | int | None] = Field(
        None, description="目标库作品 ID；同一元数据源时缺省为当前作品"
    )
    order: SkipValidation[str] = Field(
        "aired", description='aired、dvd（TheTVDB）或 "group:<剧集组 ID>"（TMDB 剧集组）'
    )


class ConflictPick(Shape):
    """一处目标冲突里的两个文件，取自 GET /collections/{cid}/conflicts。"""

    source_identity: str = Field(description="新下载的文件的标识")
    existing_identity: str = Field(description="媒体库里现有文件的标识")


class LibraryFilePick(Shape):
    """入库预览 summary.library_files 里的一个旧文件；任何一边的文件变了，这个选择就失效。"""

    path: str
    identity: str
    source_identity: str
    replace: bool = Field(description="true 换掉，false 保留")


class IssueDecision(JsonBody):
    """处理片单问题。waive 放行字幕要求、hard_sub 确认硬字幕、subtitle 选定字幕候选、
    map 指定文件对应的集号、resequence 把一组文件依次对到连续的集上、
    replace_existing 用新下载的文件换掉媒体库里占着位置的文件、keep_existing 保留现有文件、
    replace_subtitle 和 keep_subtitle 对同名字幕做同样的选择、keep_extras 和 remove_extras
    决定旧版特典是留下还是随旧版移除、replace_files 选择预览里列出的哪些旧文件由新下载的换掉、
    skip_sidecars 和 attach_sidecars 决定视频已有内封轨的语言还要不要附带外挂字幕、
    leave_out 把实际没有的一集移出目标集、restore 把它加回来。"""

    action: SkipValidation[
        Literal[
            "waive",
            "hard_sub",
            "subtitle",
            "map",
            "resequence",
            "replace_existing",
            "keep_existing",
            "replace_subtitle",
            "keep_subtitle",
            "keep_extras",
            "remove_extras",
            "replace_files",
            "skip_sidecars",
            "attach_sidecars",
            "leave_out",
            "restore",
        ]
        | None
    ] = None
    key: SkipValidation[str | None] = Field(None, description="目标集，例如 S01E03")
    version_id: SkipValidation[str | None] = Field(
        None, description="页面看到的版本；给了且与当前不符时返回 409"
    )
    source_identity: SkipValidation[str | None] = Field(None, description="hard_sub：确认的视频标识")
    candidate_id: SkipValidation[str | None] = Field(None, description="subtitle：字幕候选 ID")
    language: SkipValidation[Literal["zh-Hans", "zh-Hant", "zh"] | None] = Field(
        None, description="subtitle：纠正这份字幕的语言，写入时用在文件名上"
    )
    relative: SkipValidation[str | None] = Field(None, description="map：下载目录里的相对路径")
    keys: SkipValidation[list[str] | None] = Field(None, description="map：这个文件对应的集")
    files: SkipValidation[list[str] | None] = Field(
        None,
        description="resequence：按先后排好的文件，用报告 videos 里的 asset_id；"
        "keep_extras、remove_extras：旧版特典的完整路径，取自入库预览的 summary.old_extras",
    )
    start: SkipValidation[str | None] = Field(
        None,
        description="resequence：第一个文件对应的集，后面的文件按片单集序顺延；"
        "不给则清除这些文件的手动对应",
    )
    mappings: SkipValidation[dict[str, list[str]] | None] = Field(
        None,
        description="resequence：逐个指定时用它代替 files 和 start，"
        "asset_id 对应到集；空列表表示忽略这个文件",
    )
    extras: SkipValidation[list[str] | None] = Field(
        None,
        description="resequence：mappings 里没有对应集的文件中，哪些作为花絮放进 Other，其余的忽略",
    )
    parts: SkipValidation[dict[str, list[str]] | None] = Field(
        None,
        description="resequence：mappings 里有几个文件对应同一集、又是它的连续几段时，"
        "逐集写明播放顺序；没写明的重复对应不接受",
    )
    conflicts: SkipValidation[list[ConflictPick] | None] = Field(
        None,
        description="replace_existing、keep_existing、replace_subtitle、keep_subtitle："
        "要处理的冲突；任何一处的文件有变化时"
        "整批返回 409",
    )
    replacements: SkipValidation[list[LibraryFilePick] | None] = Field(
        None, description="replace_files：预览 summary.library_files 里要改动的旧文件"
    )


class PlanApply(JsonBody):
    plan_version: SkipValidation[str | None] = Field(
        None, description="预览整理计划时的版本；片单有变化时返回 409"
    )


class MediaCheckRequest(JsonBody):
    """媒体健康检查。默认只做轻量检查（容器、元数据与字幕时间轴，不解码视频）。"""

    level: SkipValidation[Literal["light", "sampled"]] = Field(
        "light",
        description="light 仅做轻量检查；sampled 在指定 keys 时抽样解码片头/中段/片尾，未指定时仅对轻量检查标出容器异常的文件升级抽样解码",
    )
    keys: SkipValidation[list[str] | None] = Field(
        None, description="可选：只检查指定的集号（如 S01E01、movie）"
    )


class MoviePartSubtitles(JsonBody):
    """给分段电影的几段各写一份字幕。全部核对通过才写。"""

    choices: SkipValidation[dict[str, str]] = Field(description="视频路径 → 字幕包预览里的字幕 ID")
    replace: SkipValidation[bool] = Field(False, description="覆盖已有的同名字幕")


class SubtitleTimingApply(JsonBody):
    """确认把一份字幕整体平移，或把正片之后的对白写到选定的独立片尾旁边。"""

    key: SkipValidation[str]
    file: SkipValidation[str] = Field(description="预览里的字幕文件名")
    identity: SkipValidation[str] = Field(description="预览时的文件标识，变了就要重新预览")
    offset: SkipValidation[float | None] = Field(None, description="平移的秒数，正数是延后")
    ending: SkipValidation[str | None] = Field(
        None, description="片尾视频的路径；给了它就不平移正片字幕"
    )


class AudioNote(JsonBody):
    """听过以后记下一条音轨是什么语言。不改写视频。"""

    key: SkipValidation[str]
    index: SkipValidation[int] = Field(description="音轨在视频里的流编号")
    language: SkipValidation[Literal["ja", "zh", "yue", "en", "ko", "other"] | None] = Field(
        None, description="听到的语言；不给就删掉备注"
    )
    text: SkipValidation[str] = Field("", description="判断的依据，不超过 200 字")


class SubtitleInputJson(JsonBody):
    """JSON 形式的字幕操作：renew_candidate_id 重新获取授权，search_forum 搜索字幕论坛。

    单份字幕文件请用 multipart/form-data 上传（file 字段）；filename + content_base64
    的 JSON 上传已弃用，只为兼容旧页面保留。字幕包请走整季预览接口。
    """

    renew_candidate_id: SkipValidation[str | None] = None
    search_forum: SkipValidation[bool | None] = None
    page: SkipValidation[int] = Field(1, description="search_forum 的页码")
    filename: SkipValidation[str | None] = Field(None, description="已弃用：字幕文件名")
    content_base64: SkipValidation[str | None] = Field(
        None, description="已弃用：base64 编码的字幕内容，编码后不超过 48 MiB"
    )


# ---- 设置 ----


class SettingsPatch(JsonBody):
    """要修改的设置项，只发改动的键。密钥类字段读取时不返回，留空不发即保持原值。

    未知或只读的键（mode、ffprobe）返回 422。
    """

    # 文档写成不接受额外字段：处理函数会以 422 拒绝它们。
    model_config = ConfigDict(json_schema_extra={"additionalProperties": False})

    default_provider: SkipValidation[Literal["tmdb", "tvdb"] | None] = None
    title_logo: SkipValidation[Literal["zh", "ja", "en", "off"] | None] = None
    poster_language: SkipValidation[Literal["zh", "ja", "en"] | None] = None
    release_type: SkipValidation[Literal["bdrip", "remux"] | None] = None
    release_resolution: SkipValidation[
        Literal["", "2160p", "1080p", "720p", "480p"] | None
    ] = None
    release_group: SkipValidation[str | None] = None
    tmdb_token: SkipValidation[str | None] = None
    tvdb_key: SkipValidation[str | None] = None
    tvdb_pin: SkipValidation[str | None] = None
    qb_url: SkipValidation[str | None] = None
    qb_username: SkipValidation[str | None] = None
    qb_password: SkipValidation[str | None] = None
    qb_api_key: SkipValidation[str | None] = None
    plex_url: SkipValidation[str | None] = None
    plex_token: SkipValidation[str | None] = None
    plex_section_tiers: SkipValidation[dict[str, Literal["auto", "bd", "dvd", "web"]] | None] = Field(
        None, description="Plex 媒体库 ID → 片源标注"
    )
    plex_tracking_root: SkipValidation[str | None] = None
    plex_web_url: SkipValidation[str | None] = None
    plex_scan: SkipValidation[bool | None] = Field(None, description="入库后通知 Plex 扫描对应文件夹")
    proxy_mode: SkipValidation[Literal["inherit", "custom", "off"] | None] = None
    proxy_url: SkipValidation[str | None] = None
    # 列表由 Pydantic 检查结构并保留下标，服务名和路径仍由 validated 校验。
    proxy_services: list[str] | None = None
    prowlarr_url: SkipValidation[str | None] = None
    prowlarr_key: SkipValidation[str | None] = None
    u2_indexer: SkipValidation[str | None] = None
    u2_mode: SkipValidation[Literal["direct", "prowlarr"] | None] = None
    u2_retention: SkipValidation[Literal["keep_seeding", "ratio", "hours", "retire_on_publish"] | None] = None
    u2_seed_ratio: SkipValidation[str | None] = Field(None, description="U2 保种分享率，大于 0 且不超过 100")
    u2_seed_hours: SkipValidation[str | None] = Field(None, description="U2 保种时长，1 至 8760 整数小时")
    opensubtitles_key: SkipValidation[str | None] = None
    opensubtitles_username: SkipValidation[str | None] = None
    opensubtitles_password: SkipValidation[str | None] = None
    subtitle_pack_autofill: SkipValidation[bool | None] = Field(
        None, description="后台自动去 VCB 字幕论坛和喵萌奶茶屋找整季字幕包补全缺的字幕"
    )
    download_root: SkipValidation[str | None] = None
    tv_root: SkipValidation[str | None] = None
    movie_root: SkipValidation[str | None] = None
    tracking_root: SkipValidation[str | None] = None
    font_root: SkipValidation[str | None] = None
    tv_folder_format: SkipValidation[str | None] = None
    tv_episode_template: SkipValidation[str | None] = None
    movie_folder_format: SkipValidation[str | None] = None
    movie_file_template: SkipValidation[str | None] = None
    path_mappings: list[PathMapping] | None = None
    mikan_base_url: SkipValidation[str | None] = None
    rss_global_exclude: SkipValidation[str | None] = None
    rss_default_category: SkipValidation[str | None] = None
    rss_v2_enabled: SkipValidation[bool | None] = None
    tracking_season_end: SkipValidation[bool | None] = Field(
        None, description="季度完结处理：下完的追番取消订阅，并从追番目录移到剧集库目录"
    )
    upgrade_web: SkipValidation[Literal["off", "any", "groups"] | None] = None
    upgrade_bd: SkipValidation[bool | None] = None
    upgrade_groups: SkipValidation[str | None] = Field(
        None, description="洗版要换成的压制组，逗号分隔，越靠前越优先"
    )
    upgrade_stall_hours: SkipValidation[Literal["0", "24", "48", "72", "168"] | None] = Field(
        None, description="洗版下载卡住多久（下载器里实际在下的小时数）换下一个发行包；0 不换"
    )
    bangumi_token: SkipValidation[str | None] = Field(None, description="Bangumi 个人令牌")
    bangumi_sync_watched: SkipValidation[bool | None] = Field(
        None, description="把 Plex 里看过的集同步到 Bangumi"
    )
    update_channel: SkipValidation[Literal["stable", "prerelease"] | None] = None
    update_mirror: SkipValidation[str | None] = Field(
        None, description="更新包下载镜像的前缀（HTTPS），拼在 GitHub 下载地址前；留空直接下载"
    )


class UpdateInstall(BaseModel):
    """开始应用内更新。只收版本号，下载地址由服务端拼出。"""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(max_length=100, description="检查更新得到的版本号，例如 1.2.0")
    backup: bool = Field(True, description="换槽前备份数据库，新版本起不来时用它还原")
    when: Literal["idle", "now"] | None = Field(
        None, description="有任务在处理时：idle 等手头的做完，now 尽快重启；不填则返回 409"
    )


class NamingPreviewRequest(JsonBody):
    """命名预览：发剧集或电影的一对格式。"""

    kind: SkipValidation[Literal["tv", "movie"] | None] = None
    tv_folder_format: SkipValidation[str | None] = None
    tv_episode_template: SkipValidation[str | None] = None
    movie_folder_format: SkipValidation[str | None] = None
    movie_file_template: SkipValidation[str | None] = None


class SiteTest(JsonBody):
    draft: SkipValidation[dict[str, Any]] = Field(
        default_factory=dict, description="尚未保存的设置改动，按 PUT /api/settings 的字段"
    )


class ConnectionTest(JsonBody):
    service: SkipValidation[str | None] = Field(
        None,
        description="plex、bangumi、proxy、qb、u2、prowlarr、nyaa、dmhy、mikan、tmdb、tvdb，"
        "或 download_root、tv_root、movie_root、tracking_root、font_root 目录",
    )
    draft: SkipValidation[dict[str, Any]] = Field(
        default_factory=dict, description="尚未保存的设置改动，按 PUT /api/settings 的字段"
    )
    confirm: SkipValidation[bool | None] = Field(
        None, description="目录标记丢失时，确认重新登记正在使用的目录"
    )


# ---- 追番 ----


class _SubscriptionFields(JsonBody):
    feeds: SkipValidation[list[FeedSpec] | None] = Field(None, description="订阅源，1–8 个")
    rules: SkipValidation[TrackingRules | None] = None
    episode_offset: SkipValidation[int | None] = Field(None, description="集号偏移，-200 至 2000")
    start_episode: SkipValidation[int | None] = Field(None, description="从第几集开始，1 至 2000")
    skip_specials: SkipValidation[bool | None] = None
    allow_v2_replace: SkipValidation[bool | None] = None


class SubscriptionUpsert(_SubscriptionFields, _Selection):
    """新建或修改追番订阅。新建时按作品选季（同 POST /api/collections）；修改时只发
    要改的字段，没发的保持原值。"""

    expected_total: SkipValidation[int | None] = Field(None, description="预计总集数，1 至 2000")
    air_weekday: SkipValidation[int | None] = Field(None, description="放送星期，0（周一）至 6")
    auto_complete_days: SkipValidation[int | None] = Field(
        None, description="多少天没有新集就停订，3 至 180"
    )
    subtitle_assumption: SkipValidation[
        Literal["hardsub_zh_hans", "hardsub_zh_hant", "detect"] | None
    ] = None
    enabled: SkipValidation[bool | None] = None


class SubscriptionPreviewRequest(_SubscriptionFields, _Selection):
    """订阅预览：试拉一次，不保存。给了 feeds（主订阅源加备用字幕组）就一起拉、一起判定，
    否则只拉 feed。给 collection_id 时按已有片单预览，否则按作品选季。"""

    feed: SkipValidation[FeedSpec | None] = None
    collection_id: SkipValidation[str | None] = None


class DemoTrackingAdvance(JsonBody):
    """演示模式：推进时钟或往演示订阅源里放新集。"""

    action: SkipValidation[str] = Field(
        "next_episode",
        description="reset_clock、advance_clock，或演示订阅源的动作 next_episode、fin、v2、set（配合 entries）、reset",
    )
    collection_id: SkipValidation[str | None] = None
    seconds: SkipValidation[float | None] = None
    days: SkipValidation[float | None] = None
    group: SkipValidation[str | None] = None
    episode: SkipValidation[int | None] = None
    fin: SkipValidation[bool] = False
    entries: SkipValidation[list[dict[str, Any]] | None] = None
    poll: SkipValidation[bool] = True
    run_worker: SkipValidation[bool] = False


# ---- 片源搜索与下载 ----


class SearchStart(JsonBody):
    target: SkipValidation[Literal["bd", "web"]] = "bd"
    bangumi_id: SkipValidation[str | None] = None
    subgroup_id: SkipValidation[str | None] = None
    sources: SkipValidation[list[Literal["nyaa", "dmhy", "u2", "mikan"]] | None] = Field(
        None, description="BD 默认全部。WEB 可多选 Nyaa、动漫花园、蜜柑，省略时默认动漫花园。选蜜柑时须指定作品和字幕组"
    )
    query: SkipValidation[str | None] = Field(None, description="自定义搜索词，不超过 200 字")


class SearchMore(JsonBody):
    source: SkipValidation[Literal["nyaa", "dmhy", "u2", "mikan"] | None] = None


class WorkSearchStart(SearchStart, _Selection):
    """在创建片单前搜索电影或所选季的片源，选择范围同 POST /api/collections。"""


class WorkSearchDownload(JsonBody):
    downloader: SkipValidation[Literal["qb", "115"]] = "qb"
    release_id: SkipValidation[str | None] = None
    origin_id: SkipValidation[str | None] = None
    policy: SkipValidation[DownloadPolicy | None] = None
    confirm_season_pack: SkipValidation[bool | None] = Field(
        None, description="核对过文件清单后确认整季覆盖"
    )
    target_keys: SkipValidation[list[str] | None] = Field(None, description="这次只收哪几集；省略时收所选的全部")
    episode_offset: SkipValidation[int] = Field(0, description="目标集号减去发布集号")
    files: SkipValidation[dict[str, str] | None] = Field(
        None, description="逐个文件定下的集号，空字符串表示不入库"
    )


class WebPick(Shape):
    release_id: str
    origin_id: str
    target_key: str | None = Field(None, description="整包省略，单集填写目标集号")
    episode_offset: int | None = Field(
        None, ge=-999, le=999,
        description="手动匹配单集时可指定目标集号减发布集号，覆盖全局偏移。已核实的分段仍按分段换算。",
    )


class WebDownload(JsonBody):
    picks: SkipValidation[list[WebPick]] = Field(default_factory=list, description="一部电影、一个整季包或多个单集")
    episode_offset: SkipValidation[int] = 0
    downloader: SkipValidation[Literal["qb", "115"]] = "qb"
    subtitle_assumption: SkipValidation[WebSubtitles] = "hardsub_zh_hans"
    policy: SkipValidation[DownloadPolicy | None] = None


class TransferSubmit(JsonBody):
    """给片单添加下载任务：release_id（搜索结果）、magnet、torrent_base64 三选一。

    请求头 Idempotency-Key 会覆盖 idempotency_key。种子文件很小，又要和幂等键放在同一份
    JSON 里提交，所以仍用 base64，没有改成 multipart。
    """

    downloader: SkipValidation[Literal["qb", "115"]] = "qb"
    public_confirmed: SkipValidation[bool] = False
    role: SkipValidation[Literal["pack", "episode"]] = "pack"
    subtitle_assumption: SkipValidation[WebSubtitles | None] = Field(None, description="手动导入 WEB 电影或完结剧集时指定")
    release_id: SkipValidation[str | None] = None
    origin_id: SkipValidation[str | None] = None
    magnet: SkipValidation[str | None] = None
    torrent_base64: SkipValidation[str | None] = Field(None, description="种子文件，最大 16 MiB")
    filename: SkipValidation[str | None] = Field(
        None, description="种子的文件名；页面随种子一起发送，服务端不使用"
    )
    title: SkipValidation[str | None] = None
    target_keys: SkipValidation[list[str] | None] = Field(
        None, description="role=episode 时必须恰好一集；整包下载时只收这几集，省略则按整张片单核对"
    )
    files: SkipValidation[dict[str, str] | None] = Field(
        None, description="逐个文件定下的集号，空字符串表示不入库"
    )
    replace_published: SkipValidation[bool] = Field(
        False, description="指定的集已经入库时也下载，入库前先预览"
    )
    episode_offset: SkipValidation[int] = 0
    revision: SkipValidation[int | None] = None
    release_group: SkipValidation[str | None] = None
    tier: SkipValidation[str | None] = Field(
        None, description="tv、web、bdrip、remux、disc；缺省按标题判断"
    )
    retention_mode: SkipValidation[
        Literal["retire_on_publish", "seed_until", "keep_seeding"]
    ] = "retire_on_publish"
    seed_ratio: SkipValidation[float] = Field(0.0, description="0 至 100")
    seed_hours: SkipValidation[int] = Field(0, description="0 至 8760")
    qb_category: SkipValidation[str] = ""
    idempotency_key: SkipValidation[str | None] = None
    confirm_season_pack: SkipValidation[bool | None] = None
    policy: SkipValidation[DownloadPolicy | None] = Field(
        None,
        description="只看 preview：片单自动入库时，为 true 表示这次下载先预览再入库，片单设置不变",
    )
    demo_recipe: SkipValidation[str | None] = Field(None, description="仅演示模式")


class OpenListConnection(Shape):
    url: str = ""
    folder: str = ""
    token: str = ""


class CloudBoostMany(JsonBody):
    ids: SkipValidation[list[str] | None] = Field(None, description="要用 115 加速的片单 ID")


class TransferBatch(JsonBody):
    ids: SkipValidation[list[str]] = Field(default_factory=list, description="本片单中选中的下载任务 ID")


class CloudDownloadAction(JsonBody):
    action: SkipValidation[Literal["boost", "retry", "fallback", "cancel"]]


class TransferReconcile(JsonBody):
    remote_hash: SkipValidation[str | None] = Field(None, description="下载器里对应任务的 hash")
    confirm_resubmit: SkipValidation[bool | None] = Field(None, description="确认重新提交")


class SeasonManifestConfirm(JsonBody):
    confirm_season_pack: SkipValidation[bool | None] = Field(
        None, description="必须为 true：核对过文件"
    )
    target_keys: SkipValidation[list[str] | None] = Field(
        None, description="只收这几集，其余保持原样；省略时确认覆盖整季"
    )
    episode_offset: SkipValidation[int | None] = Field(None, description="目标集号减去发布集号")
    files: SkipValidation[dict[str, str] | None] = Field(
        None, description="逐个文件定下的集号，空字符串表示不入库"
    )


class ManifestFetch(JsonBody):
    torrent_base64: SkipValidation[str | None] = Field(
        None, description="改用自己找到的原始种子；省略时从同一发行的其他入口查找"
    )


class UpgradeToggle(JsonBody):
    disabled: SkipValidation[bool | None] = Field(None, description="true 表示这张片单不参与自动洗版")


class PlexImportStart(JsonBody):
    ids: SkipValidation[list[str] | None] = Field(
        None, description="要认领的单位 ID，取自 GET /api/plex/import 的 units[].id"
    )
    hold_upgrade: SkipValidation[bool | None] = Field(
        None,
        description="true 时这一批片单先标成「这部不洗」，自动洗版不动它们，之后可以逐张恢复",
    )
    snapshot_id: SkipValidation[str | None] = Field(
        None,
        description="清单快照编号；若已过期或目标文件变化则拒绝提交，禁止旧快照授权覆盖",
    )


class EpisodeRelinkApply(JsonBody):
    """H18：确认同作品、同集号且内容一致后，将单集登记更新到更换容器后的新成品。"""

    path: SkipValidation[str | None] = Field(None, description="新成品在媒体库中的绝对路径")
    confirm_same_content: SkipValidation[bool] = Field(
        False, description="确认新成品与本集内容一致（必须为 true）"
    )
    confirm_hardsub: SkipValidation[bool] = Field(
        False, description="单独确认新成品带有画面字幕"
    )


class SeasonRemapPreviewRequest(JsonBody):
    """H43：错季改号只读预览请求。"""

    unit_id: SkipValidation[str | None] = Field(None, description="Plex 认领单位 ID")
    target_season: SkipValidation[int | None] = Field(None, description="改号后的目标季号")
    first_episode: SkipValidation[int | None] = Field(
        None, description="目标首集的集号，其余各集顺延；不填时自动推算"
    )
    watch_policy: SkipValidation[
        Literal["keep_on_old_season", "manual_in_plex", "recheck_after_scan"] | None
    ] = Field("keep_on_old_season", description="原季播放记录处理方式")


class SeasonRemapApplyRequest(JsonBody):
    """H43：确认错季改号预览后执行改名。"""

    unit_id: SkipValidation[str | None] = None
    target_season: SkipValidation[int | None] = None
    first_episode: SkipValidation[int | None] = None
    watch_policy: SkipValidation[
        Literal["keep_on_old_season", "manual_in_plex", "recheck_after_scan"] | None
    ] = "keep_on_old_season"
    preview_token: SkipValidation[str | None] = Field(None, description="错季改号预览返回的令牌")
    confirm: SkipValidation[bool] = Field(False, description="明确确认执行改号（必须为 true）")


class InventoryPairingPreviewRequest(JsonBody):
    """H44：特别篇/剧集视频与字幕分开改名或重新配对预览。"""

    unit_id: SkipValidation[str | None] = None
    mode: SkipValidation[Literal["rename_only", "re_pair"] | None] = Field(
        "re_pair", description="rename_only 仅改名，re_pair 视频与字幕分别指定集号并重新配对"
    )
    video_assignments: SkipValidation[dict[str, str] | None] = Field(
        None, description="视频路径或文件名 → 目标集号（如 S00E01）"
    )
    subtitle_assignments: SkipValidation[dict[str, str] | None] = Field(
        None,
        description="字幕路径或文件名 → 目标集号（如 S00E01）；仅改名时没写的同名字幕跟着视频改",
    )


class InventoryPairingApplyRequest(InventoryPairingPreviewRequest):
    """H44：确认双时间轴预览后执行视频与字幕改名/配对。"""

    preview_token: SkipValidation[str | None] = None
    confirm: SkipValidation[bool] = False
    confirm_unpaired: SkipValidation[bool] = Field(
        False, description="预览列出了会和视频脱开的字幕时，确认仍要这样改"
    )


class InventoryReorgUndoRequest(JsonBody):
    """H44：撤销整组改名或配对变更。"""

    batch_id: SkipValidation[str | None] = Field(None, description="应用变更返回的批次编号")


class EditionCompareRequest(JsonBody):
    """H48：版本特征与发行清单只读比对。"""

    transfer_id: SkipValidation[str | None] = Field(None, description="选用片单内已有下载任务的清单")
    episode_offset: SkipValidation[int | None] = Field(
        None, description="跨季/跨分段集号偏移量，例如发行 01–25 对应库内 26–50 时填 25"
    )
    release_title: SkipValidation[str | None] = Field(None, description="发行清单名称（可选）")
    manifest: SkipValidation[list[dict[str, Any]] | None] = Field(
        None, description="手动提供的发行清单条目 [{name, size}]"
    )


# ---- 整季字幕包 ----


class PackPreviewJson(JsonBody):
    """整季字幕预览：source 为 vcb、nekomoe 时下载在线字幕包，demo 用演示字幕包。

    上传 ZIP、7z、RAR 字幕包请用 multipart/form-data（file 字段，加密时另带 password
    字段）；source=upload 加 filename、content_base64 的 JSON 上传已弃用，只为兼容旧页面保留。
    """

    source: SkipValidation[Literal["vcb", "nekomoe", "demo", "upload"] | None] = None
    post: SkipValidation[str] = Field("", description="在线字幕包所在的帖子")
    url: SkipValidation[str | None] = Field(None, description="在线字幕包地址")
    filename: SkipValidation[str | None] = Field(None, description="已弃用：上传的文件名")
    content_base64: SkipValidation[str | None] = Field(
        None, description="已弃用：base64 编码的字幕包，编码后不超过 48 MiB"
    )
    password: SkipValidation[str | None] = Field(
        None, description="解压密码：字幕包加密时填写，最多 127 个字符，只用于这次请求，不保存"
    )


class PackConfirm(JsonBody):
    id: SkipValidation[str | None] = Field(None, description="预览 ID")
    choices: SkipValidation[dict[str, str] | None] = Field(None, description="集 → 选中的字幕条目 ID")
    overrides: SkipValidation[list[str]] = Field(
        default_factory=list, description="明知与预览判断不同仍要采用的集"
    )
    keep_old: SkipValidation[list[str]] = Field(
        default_factory=list, description="片库以前写入的同语言字幕也留着的集；其余的集换掉旧件"
    )
    languages: SkipValidation[dict[str, Literal["zh-Hans", "zh-Hant", "zh"]] | None] = Field(
        None, description="字幕条目 ID → 用户指定的语言，写入时用在文件名上"
    )


class VolumeConfirm(JsonBody):
    """批量确认合并视频（一卷多集）的连续集号范围。"""

    mappings: SkipValidation[dict[str, list[str]] | None] = Field(
        None, description="文件 asset_id → 同一季内连续的集号列表，例如 ['S01E01', ..., 'S01E09']"
    )


class SubtitleExport(JsonBody):
    """把没标语言的内封中文轨另存为带语言标记的外挂字幕，视频不动。"""

    key: SkipValidation[str] = Field(description="目标集，电影为 movie")
    candidate_id: SkipValidation[str] = Field(description="``candidates`` 里内封轨的 ID")


class SubtitleRepair(JsonBody):
    """把视频旁边一份播放器打不开的字幕原位修好，只改文件头或编码。"""

    video_path: SkipValidation[str] = Field(description="媒体库里视频的绝对路径")
    name: SkipValidation[str] = Field(description="``unplayable_subtitles`` 里列出的字幕文件名")


class SubtitleOnlyJson(JsonBody):
    """只补单集或特别篇（S00）字幕：选用当前字幕包预览条目或字幕池候选，写入已有视频旁。

    上传单份 ASS、SSA、SRT 字幕请用 multipart/form-data（file 字段，连同 key、video_path 等表单字段）。
    """

    key: SkipValidation[str | None] = Field(None, description="目标集号，例如 S00E01、S01E05 或 movie")
    video_path: SkipValidation[str | None] = Field(
        None, description="媒体库里已有视频的绝对路径；自动唯一匹配时可省略"
    )
    draft_item_id: SkipValidation[str | None] = Field(
        None, description="当前字幕包预览里的字幕条目 ID"
    )
    candidate_id: SkipValidation[str | None] = Field(
        None, description="片单字幕池里的字幕候选 ID"
    )
    language: SkipValidation[Literal["zh-Hans", "zh-Hant", "zh"] | None] = Field(
        None, description="纠正写入时的字幕语言标签"
    )
    replace: SkipValidation[bool] = Field(False, description="目标位置已有同名字幕时是否覆盖")


class OtherExtractPreviewRequest(JsonBody):
    """H69/H70：预览将 Other 目录中的独立电影或独立剧集移入目标库。"""

    unit_id: SkipValidation[str | None] = Field(None, description="来源 Plex 认领单位 ID")
    items: SkipValidation[list[dict[str, Any]]] = Field(
        default_factory=list,
        description="待移动项 [{source_path, target_kind, provider, source_id, target_key, normalize_subtitle_lang}]",
    )
    allow_excluded: SkipValidation[bool] = Field(
        False, description="是否允许强选被排除的普通附加项（正片章节关联片段始终阻止）"
    )


class OtherExtractApplyRequest(OtherExtractPreviewRequest):
    """H69/H70：确认预览并执行跨库转移。"""

    confirm: SkipValidation[bool] = Field(False, description="明确确认执行移动")
    preview_token: SkipValidation[str | None] = Field(None, description="预览返回的校验令牌")
