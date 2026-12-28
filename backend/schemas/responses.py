"""主要 GET 接口的响应形状（前端读取的那些）。

只通过路由的 ``responses={200: ...}`` 写进文档，不过滤也不改写返回值。模型都允许额外
字段；可能为 null 或可能缺省的字段写成 Optional。tests/test_api_contract.py 用演示数据
的真实响应逐个核对，形状一变测试就会失败。
"""

from typing import Any, Literal

from pydantic import Field, create_model

from ..settings import CHOICE, FLAG, LIST, MAP, SETTINGS
from .base import SettingsLocation, SettingsTarget, Shape
from .requests import FeedType, TrackingRules

SourceTier = Literal["bd", "dvd", "web", "mixed", "unknown"]

# ---- 设置 ----


def _view_fields():
    """登记表里不是密钥的设置项，读取时每项都有。"""
    fields = {}
    for setting in SETTINGS:
        if setting.secret:
            continue
        if setting.view is not None:
            kind = setting.view
        elif setting.kind == LIST:
            kind = list[setting.item]
        elif setting.kind == MAP:
            kind = dict[str, str]
        elif setting.kind == CHOICE:
            kind = Literal[setting.choices]
        else:
            kind = bool if setting.kind == FLAG else str
        fields[setting.name] = (kind, Field(description=setting.view_about or None))
    return fields


# 各设置项来自设置项登记表（settings.SETTINGS）；mode 和后面几项是读取时另外算出来的。
class SettingsView(create_model("SettingsFields", __base__=Shape, **_view_fields())):
    """当前设置。密钥类字段不返回，只在 configured 里说明是否已填写。"""

    mode: Literal["demo", "live"]
    configured: dict[str, bool] = Field(description="各密钥字段是否已填写")
    supported_release_groups: list[str]
    default_episode_template: str
    default_movie_template: str
    proxy_inherited_address: str = Field(description="部署环境给的代理地址（隐去凭据）")
    proxy_custom_address: str = Field(description="自定义代理地址（隐去凭据）")


# ---- 应用内更新 ----


class UpdateAvailable(Shape):
    version: str
    channel: Literal["stable", "prerelease"]
    published_at: str
    notes: str = Field(description="更新说明，Markdown 原文")
    url: str = Field(description="GitHub 上的发行页面")
    download_size: int | None = Field(None, description="预计下载的字节数，本机已有的层不计")
    requires_full_upgrade: bool = Field(description="不能在应用内更新，要更新镜像或套件")
    full_upgrade_reason: str


class UpdateTask(Shape):
    key: str
    label: str
    count: int


class UpdateJob(Shape):
    version: str
    backup: bool = Field(description="换槽前是否备份数据库")
    phase: Literal[
        "verifying", "downloading", "extracting", "waiting", "backing_up", "restarting",
        "failed", "cancelled",
    ]
    done: int = Field(description="已下载的字节数")
    total: int
    waiting: list[UpdateTask] = Field(description="正在等哪些任务做完")
    error: str
    cancellable: bool


class UpdateResult(Shape):
    result: Literal["success", "rolled_back", "base", "incompatible"] = Field(
        description="success 更新成功；rolled_back 新版本起不来，已换回；"
        "base 底座更新后接管；incompatible 槽位和底座不兼容，已改用底座"
    )
    from_version: str
    to_version: str
    at: float
    reason: str | None = None
    backup: str | None = Field(None, description="升级前备份，相对状态文件夹")
    failed_state: str | None = Field(None, description="回滚时移开留证的数据文件夹")
    restore_error: str | None = Field(None, description="没能自动还原数据的原因")


class MediaQueue(Shape):
    publication: int
    review: int
    inspection: int


class UpdateStatus(Shape):
    supported: bool
    unsupported_reason: str
    install_method: Literal["docker", "spk", "source"]
    version: str
    base_version: str = Field(description="镜像或套件自带的版本")
    channel: Literal["stable", "prerelease"]
    available: UpdateAvailable | None = None
    checked_at: float | None = None
    check_error: str
    busy: list[UpdateTask]
    media_queue: MediaQueue | None = Field(None, description="已到期且尚未领取的片单数，查询失败时为空")
    job: UpdateJob | None = Field(None, description="本次进程里最近一次更新的进度")
    last: UpdateResult | None = Field(None, description="最近一次换版本的结果")
    confirming: bool = Field(description="刚换上新版本，引导器正在确认它能正常运行")


# ---- 片单 ----


class Work(Shape):
    provider: Literal["tmdb", "tvdb"]
    kind: Literal["tv", "movie"]
    source_id: str | int
    title: str
    original_title: str | None = None
    year: int | None = None
    date: str | None = None
    english_title: str | None = None
    romanized_titles: list[str] | None = None
    poster: str | None = None
    poster_fallback: str | None = Field(None, description="海报读不出来时用的备用图")
    overview: str | None = None
    aliases: list[str] | None = None
    orders: list[str] | None = None
    external_ids: dict[str, str] | None = Field(
        None, description="其他元数据库里的 ID，例如 tvdb、imdb、tmdb"
    )
    runtime: int | None = Field(None, description="电影片长（分钟），元数据未提供时为空")


class Target(Shape):
    key: str = Field(description="S01E01 这样的集号，电影为 movie")
    season: int | None = None
    episode: int | None = None
    title: str | None = None
    date: str | None = None
    runtime: int | None = Field(None, description="单集或电影的片长（分钟），元数据未提供时为空")
    provider_episode_id: str | int | None = None
    aired_key: str | None = Field(None, description="按剧集组排集序时，这一集在播出顺序里的集号")
    fixture_content: str | None = Field(None, description="仅演示数据：用来比对集序的内容标记")


class Progress(Shape):
    total: int
    downloaded: int
    subtitled: int
    published: int
    waived: int | None = None


BonusKind = Literal[
    "manner", "greeting", "recap", "menu", "interview", "preview", "credits", "comic", "short", "other"
]


class IssueAsset(Shape):
    relative: str = Field(description="下载目录里的相对路径")
    asset_id: str | None = None
    kind: BonusKind | None = Field(None, description="按文件名看像哪一类附加视频")
    duration_seconds: float | None = Field(None, description="实测片长")
    specials: list[str] | None = Field(None, description="片长对得上的特别篇")


class Issue(SettingsLocation):
    """一条待处理的问题：code 和 message 总有，其余字段视问题而定。"""

    code: str
    message: str
    key: str | None = Field(None, description="涉及的集号")
    relative: str | None = Field(None, description="涉及的下载文件相对路径")
    assets: list[IssueAsset] | None = Field(None, description="对应到同一集的多个文件")
    suggested: list[str] | None = Field(None, description="暂停预排时建议核对的目标集")
    arc: str | None = Field(None, description="跨季按篇名预排时涉及的篇名")


class ReportIssue(Issue):
    id: str = Field(description="问题 ID")
    asset_id: str | None = None
    transfer_id: str | None = Field(None, description="问题出在哪个下载任务的文件上")


class SubtitleCopy(Shape):
    """同一份字幕的一处：媒体库成品、下载文件，或片库保存的上传与下载记录。"""

    kind: Literal["library", "download", "record"]
    label: str
    path: str


class SubtitleCandidate(Shape):
    """一份可选的字幕（内封轨、同目录字幕、上传或在线获取的字幕）。"""

    id: str
    ref: str | None = Field(None, description="指向 report.subtitle_candidates 共享池的候选 ID")
    label: str | None = None
    name: str | None = Field(None, description="上传或下载得到的字幕文件名")
    has_preview: bool | None = Field(None, description="是否可按需拉取预览正文")
    source: str | None = Field(None, description="embedded、sidecar、upload、opensubtitles 等")
    key: str | None = None
    language: str | list[str] | None = None
    purpose: str | None = Field(None, description="dialogue、partial、unknown 等")
    trusted: bool | None = None
    format: str | None = None
    bitmap: bool | None = None
    preview: list[str] | None = Field(None, description="开头几句对白")
    end: float | None = Field(None, description="最后一条字幕的时间（秒）")
    language_source: str | None = Field(
        None,
        description="语言的依据：content 按对白内容识别，user 由用户指定，inherited 沿用同一份字幕以前"
        "确认的结果；其余来自文件名或轨道标签",
    )
    invalid: str | None = Field(None, description="不能用的原因，例如对白超出视频时长")
    warning: str | None = Field(None, description="可以用，但建议核对的地方，例如片尾说明超出时长")
    title_conflict: str | None = Field(None, description="字幕标题与目标集冲突的说明")
    needs_assignment: bool | None = Field(None, description="需用户手动指定后才会采用")
    dialogue_timeline: bool | None = None
    edition: str | None = Field(None, description="在线字幕对应的版本，BD 或 TV")
    attribution: str | None = Field(None, description="字幕的来源或作者")
    sha256: str | None = None
    default: bool | None = Field(None, description="内封轨在文件里标成默认；播放器按它或自己的设置选轨")
    dub: str | None = Field(None, description="名称里写明对应的配音版本，例如普通话")
    region: str | None = Field(None, description="名称里写明的地区版本，例如香港")
    written_as: str | None = Field(None, description="选用后写入媒体库的文件名后缀，例如 .zh.ass")
    copies: list[SubtitleCopy] | None = Field(
        None, description="内容和语言都相同的几份分别在哪里"
    )
    same_as: str | None = Field(None, description="内容和语言与另一个候选相同，列在它的 copies 里")
    language_conflict: str | None = Field(None, description="对白读出的简繁，与名称标的不同时才有")
    skipped: bool | None = Field(None, description="已选择只保留内封字幕，这份不附带")
    player_note: str | None = Field(None, description="对白是中文、封装却没标明时，提醒播放器里显示的语言会不同")
    converted_from: str | None = Field(None, description="导入时按原文转成了 UTF-8，这里是原来的编码")
    repaired_head: bool | None = Field(None, description="原文件的文件头损坏，导入时只修了文件头")
    broken_head: bool | None = Field(None, description="文件头损坏，播放器打不开")


class SubtitleReview(Shape):
    """片外还有对白、等用户核对的那份字幕。"""

    id: str = Field(description="候选字幕 id，确认正片完整时选用它")
    label: str
    reason: str = Field(description="片内对白到哪、片外还有几条、从几分几秒到几分几秒")


class AudioMux(Shape):
    """外挂音轨合入视频后的结果。"""

    added: int = Field(description="合入的音轨数")
    track: int = Field(description="默认播放第几条音轨")
    channels: int


class ReplacedVersion(Shape):
    """入库时会被这一集替换掉的旧版本。"""

    collection: str
    target: str
    tier: str | None = None


class SubtitleFile(Shape):
    """同名字幕冲突里的一份字幕。"""

    label: str
    size: int
    language: str = Field(description="按内容识别或文件名标明的语言，und 为认不出")
    preview: list[str] = Field(description="开头几句对白")
    problem: str | None = Field(None, description="这份字幕不能用的原因，例如空文件")
    managed: bool | None = Field(None, description="现有字幕是否由片库写入")


class SubtitleConflict(Shape):
    """匹配到的字幕要写的位置上已有另一份同名字幕，由用户选留哪份。"""

    path: str
    source_identity: str = Field(description="新匹配的字幕的标识")
    existing_identity: str = Field(description="媒体库里现有字幕的标识")
    existing: SubtitleFile
    incoming: SubtitleFile
    keep_blocked: str | None = Field(None, description="不能保留现有字幕的原因")


class MoviePartState(Shape):
    name: str
    duration: float | None = None
    satisfied: bool = Field(description="这一段已经有能用的中文字幕")
    relative: str | None = Field(None, description="这一段的下载文件；已入库的成品没有")
    subtitle: str | None = Field(None, description="给这一段选中的字幕")


class ReportRow(Shape):
    """一集的处理情况。"""

    key: str
    status: str | None = None
    title: str | None = None
    downloaded: bool | None = None
    published: bool | None = None
    subtitle_satisfied: bool | None = None
    subtitle_published: bool | None = Field(
        None, description="选中的字幕已在媒体库里；subtitle_satisfied 只说明匹配到了"
    )
    waived: bool | None = None
    destination: str | None = None
    tier: str | None = None
    revision: int | None = None
    release_group: str | None = None
    version_id: str | None = None
    candidates: list[SubtitleCandidate] | None = None
    issues: list[Issue] | None = None
    source: str | None = Field(None, description="选中的视频文件")
    relative: str | None = Field(None, description="视频在下载目录里的相对路径")
    source_identity: str | None = Field(None, description="视频版本的标识，确认硬字幕时用")
    transfer_id: str | None = None
    covering_transfers: list[str] | None = Field(None, description="含有这一集的下载任务")
    mapping: str | None = Field(None, description="文件对应到这一集的依据")
    subtitle: SubtitleCandidate | None = Field(None, description="选中的字幕")
    external_audio: list[str] | None = Field(None, description="外挂音轨的相对路径")
    audio_mux: AudioMux | None = Field(None, description="已合入外挂音轨时的结果")
    replaces: list[ReplacedVersion] | None = Field(None, description="入库时替换的旧版本")
    duration_seconds: float | str | None = Field(None, description="ffprobe 读出的时长")
    local_simplified: bool | None = Field(None, description="视频自带可信的简体中文字幕")
    audio_unmarked: int | None = Field(None, description="有几条音轨没标语言")
    subtitle_pending: bool | None = Field(
        None, description="找到了可能的中文字幕，语言、用途或对应关系还要确认；没找到时没有这一项"
    )
    subtitle_review: SubtitleReview | None = Field(
        None, description="正片有字幕，只是片尾之后还有几条，等用户核对；选用这份即表示正片完整"
    )
    subtitle_open: bool | None = Field(
        None, description="另有不同配音或地区版本的同语言字幕，选中的只是默认，不代表用户的选择"
    )
    subtitle_assumed: str | None = Field(None, description="WEB 片源按设定视为已有字幕")
    subtitle_assumption: str | None = None
    subtitle_replaces: list[str] | None = Field(
        None, description="新字幕写好以后换下的同语言旧字幕，都是片库以前写的"
    )
    parts: list[MoviePartState] | None = Field(None, description="分段的电影或单集的各段，按播放顺序")
    replaced: bool | None = Field(None, description="已被其他片单的 BD 版本替换")
    replaced_by: str | None = None
    conflict: str | None = Field(
        None, description="目标位置上另一个文件的标识；有值时由用户选留哪个，字幕还没检查"
    )
    subtitle_conflicts: list[SubtitleConflict] | None = Field(
        None, description="还没决定的同名字幕冲突；处理完之前这一集的字幕不会写入"
    )


class ConflictFile(Shape):
    """目标冲突里的一个文件。新下载的文件只在指定了集号时才读画面和字幕。"""

    path: str
    size: int
    tier: str | None = None
    release_group: str | None = None
    managed: bool | None = Field(None, description="现有文件是否登记在片库里")
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    fps: float | None = Field(None, description="视频帧率（如 23.976）")
    audio: list[str] | None = Field(None, description="各条音轨的语言、编码和声道")
    audio_channels: list[str] | None = Field(None, description="音轨声道布局列表（如 5.1、2.0）")
    subtitles: list[str] | None = Field(None, description="内封对白字幕的语言代码，und 为未标明")
    sidecars: list[str] | None = Field(None, description="旁边同名外挂字幕的语言代码")
    problem: str | None = Field(None, description="读不出画面信息的原因")


class HealthIssue(Shape):
    """单条媒体检查问题，按 container / decode / subtitle 严格分栏。"""

    kind: Literal["container", "decode", "subtitle"]
    code: str
    message: str
    segment: Literal["head", "middle", "tail"] | None = Field(
        None, description="抽样解码报错所在的片段：head 片头、middle 中段、tail 片尾"
    )
    detail: str | None = Field(None, description="关联的字幕文件名等补充信息")


class SampledWindow(Shape):
    """抽样解码的单个时间窗口（片头、中段或片尾）。"""

    segment: Literal["head", "middle", "tail"]
    start: float
    duration: float
    ok: bool
    frames: int | None = None
    error: str | None = None


class MediaMetadata(Shape):
    """ffprobe 读出的媒体流概要与外挂字幕语言。"""

    duration: float | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    fps: float | None = None
    audio: list[str]
    audio_channels: list[str]
    subtitles: list[str]
    sidecars: list[str]


class HealthIssues(Shape):
    """严格分栏的检查问题：容器异常、解码/帧错误、字幕时间轴问题。"""

    container: list[HealthIssue]
    decode: list[HealthIssue]
    subtitle: list[HealthIssue]


class DurationSource(Shape):
    source: Literal["plex", "container", "video", "audio"]
    seconds: float
    samples: int | None = Field(None, description="轨道里的样本数（视频是帧数）")
    path: str


class DurationCheck(Shape):
    """几处记录的时长对不对得上。对不上只说明有一处记录不可信，不等于内容缺失。"""

    sources: list[DurationSource]
    verdict: Literal["ok", "conflict", "check", "short", "long"] = Field(
        description="conflict 互相矛盾，check 一致但比资料短很多，short / long 只是和同季不同"
    )
    conclusion: str
    advice: str = Field(description="要不要换源、下一步怎么核对；没有要做的事时为空")


class MediaCheckItem(Shape):
    """单个媒体文件的检查结论。抽样解码始终标明仅抽样片头/中段/片尾，不标成全片解码通过。"""

    key: str
    path: str
    name: str
    size: int
    check_level: Literal["light", "sampled"]
    status: Literal["ok", "warning", "error"]
    summary: str
    checked_scope: list[str]
    sampled_windows: list[SampledWindow] | None = None
    can_sample: bool
    needs_sample: bool
    metadata: MediaMetadata | None = None
    durations: DurationCheck | None = None
    issues: HealthIssues


class MediaCheckCounts(Shape):
    total: int
    ok: int
    container: int
    decode: int
    subtitle: int
    duration: int
    light: int
    sampled: int


class MediaCheckReport(Shape):
    """片单媒体健康检查报告。"""

    collection_id: str
    requested_level: Literal["light", "sampled"]
    summary: str
    counts: MediaCheckCounts
    items: list[MediaCheckItem]


class Conflict(Shape):
    """新下载的文件要放的位置上已经有另一个文件。"""

    keys: list[str] = Field(description="这个下载文件包含的集")
    source_identity: str
    existing_identity: str
    incoming: ConflictFile
    existing: ConflictFile
    removes: list[str] = Field(description="换成新下载的时会删除的文件")
    replace_blocked: str | None = Field(None, description="不能替换的原因")
    keep_blocked: str | None = Field(None, description="不能保留的原因")


class ConflictList(Shape):
    items: list[Conflict]


class ManifestWait(Shape):
    """下载在等文件清单：清单核对通过后按原来的下载继续。"""

    since: float | None = Field(description="交给下载器的时间")
    attempts: int = Field(description="读取清单失败的次数")
    checked: float | None = Field(description="上次尝试读取清单的时间")
    reason: str


class PackFile(Shape):
    """清单里的一个视频和它对应的集。"""

    relative: str
    keys: list[str]
    state: Literal["match", "outside", "duplicate", "unknown", "conflict", "ignored"]
    numbers: list[int] = Field(description="文件名里写的集号")
    running: list[int] = Field(default_factory=list, description="与季内集号并列的累计集号，例如 01(73) 中的 73")
    season: int | None = Field(description="文件名里写的季号")
    special: bool = Field(description="集号来自 SP、OVA 这类标记")
    recap: bool = Field(description="小数集或总集篇")
    confirmed: bool = Field(description="由用户定下的")
    encoding: str | None = Field(None, description="从文件名读出的分辨率、编码或音轨摘要")
    size_bytes: int | None = Field(None, description="种子清单记录的文件字节数")
    variant_group: str | None = Field(None, description="去掉编码标记后的内容分组名")
    part: int | None = Field(None, description="一集由几个文件连续组成时，这是第几段")


class PackBonus(Shape):
    """电影清单里的观影礼仪、舞台问候、预告等附加短片，不参与正片覆盖率计算。"""

    relative: str
    kind: BonusKind
    group: str = Field(description="按内容分组的名称")
    encoding: str | None = None
    size_bytes: int | None = None


class PackCoverage(Shape):
    """清单和所选范围的对应：哪些集有文件，还缺哪几集。"""

    keys: list[str]
    offset: int
    files: list[PackFile]
    missing: list[str]
    suggested_offset: int | None = Field(None, description="集号像是从 01 重新数时，建议的偏移")
    already_published: list[str] = Field(default_factory=list, description="清单文件覆盖到的、已在媒体库里的集")
    bonus_files: list[PackBonus] = Field(default_factory=list, description="不计入正片覆盖率的附加短片")


class VideoSubtitles(Shape):
    """清单里一个视频自己的外挂字幕。``languages`` 为空时，内封或硬字幕要下载后才能核实。"""

    relative: str
    bonus: bool = Field(description="片头片尾、NC 版等附加视频")
    languages: list[str] = Field(description="每份外挂字幕一项，按文件名认出的语言")


class PackSubtitles(Shape):
    """整包说明和逐个文件实际覆盖的字幕。"""

    claim: str = Field(description="标题里关于字幕的说明，只代表整包，不代表每个文件")
    videos: list[VideoSubtitles]
    unmatched: list[str] = Field(description="对不上任何视频的字幕")


class PackSizes(Shape):
    """下单前的体积。不入库的视频在 qB 里设为不下载；115 离线会取回整包。"""

    total: int = Field(description="整个种子的字节数")
    download: int = Field(description="实际会下载的字节数")
    library: int = Field(description="对上了集、会入库的视频字节数，不含字幕和字体")
    partial: bool = Field(description="不入库的视频可以不下载")
    unused_videos: int = Field(description="不入库的视频有几个")
    unused_bytes: int


class PackCheck(PackCoverage):
    title: str
    sizes: PackSizes | None = Field(None, description="没有文件清单时没有")
    listed: bool = Field(description="有没有文件清单；磁力链接要等下载器取得")
    subtitles: int = Field(description="清单里的外挂字幕数")
    subtitle_files: PackSubtitles | None = Field(None, description="没有文件清单时没有")
    content_kind: Literal["video", "audio", "archive", "empty"] | None = Field(
        None, description="电影清单内容类型：正片视频、纯音频原声、未解压压缩包或空清单"
    )
    title_status: str | None = Field(None, description="仅按发行标题作出的判断，与文件清单分开")
    title_note: str | None = Field(None, description="仅按发行标题得出的说明")
    ok: bool
    message: str


class ManifestFetched(Shape):
    source: str
    videos: int
    size_bytes: int
    state: Literal["received", "waiting"] = Field(
        description="下载器里的原任务已经收到清单，还是仍在处理；两种都不用重复提交"
    )
    message: str


class ReportTransfer(Shape):
    """片单里的一个下载任务（检查时的快照）。"""

    id: str
    status: str
    message: str | None = None
    title: str | None = None
    source: str | None = None
    tier: str | None = None
    progress: float | None = None
    verified_keys: list[str] | None = Field(None, description="核实过包含的集")
    target_keys: list[str] | None = Field(None, description="单集下载指定的目标集")
    effective_keys: list[str] | None = Field(
        None, description="单集下载现在实际对应的集：改过集号以改过的为准，忽略的为空"
    )
    selected_keys: list[str] | None = Field(None, description="整包下载只收这几集")
    coverage: PackCoverage | None = Field(None, description="清单没通过核对时，逐个文件的对应结果")
    boostable: bool = Field(False, description="可发起 115 加速，实际执行时还会核对 qB 状态")
    manifest_wait: ManifestWait | None = Field(None, description="还没拿到文件清单时的等待情况")


class RemovalSkipped(Shape):
    id: str
    code: str
    reason: str


class TransferRemoval(Shape):
    removed: list[str]
    skipped: list[RemovalSkipped]
    message: str


class BoostSkipped(Shape):
    collection: str
    title: str | None
    reason: str


class TransferBoost(Shape):
    boosted: int
    skipped: list[BoostSkipped]


class EntryMode(Shape):
    """这张片单现在怎样入库。"""

    preview: bool = Field(description="整理好以后等你确认预览才写入媒体库")
    once: bool = Field(description="只有这次下载先预览，片单本身仍是自动入库")


class WebAccepted(Shape):
    collection_id: str
    transfers: list[ReportTransfer]
    entry: EntryMode


class ReleaseOrigin(Shape):
    id: str
    source: str
    detail_url: str


class PackPart(Shape):
    first: int
    last: int
    label: int | None = None


class ReleaseItem(Shape):
    id: str
    title: str
    type: str
    origins: list[ReleaseOrigin]
    sources: list[str]
    group: str | None = None
    groups: list[str]
    resolution: str | None = None
    size_bytes: int | None = None
    seeders: int | None = None
    published: str | None = None
    pack_status: str | None = None
    match_level: Literal["exact", "possible", "uncertain", "conflict"] | None = Field(
        None, description="BD 和 WEB 电影搜索的作品匹配程度，与整季覆盖检查相互独立"
    )
    match_reason: str | None = None
    match_fragment: str | None = Field(None, description="标题中实际命中的作品名片段")
    match_fields: list[str] | None = Field(None, description="影响匹配判断的具体字段")
    release_revision: str | None = Field(None, description="修订版标记，如 v2 / rev2 / REPACK")
    raw_episodes: list[int] | None = Field(None, description="标题解析出的原始集号列表")
    pack_note: str | None = Field(None, description="针对特别篇或原始集号的补充核对说明")
    coverage: str | None = Field(None, description="标题标注的集数范围，如 1–24")
    estimated_targets: int | None = Field(None, description="按标题估算覆盖的目标集数")
    codec: str | None = Field(None, description="标题里写的视频编码，如 HEVC、AV1")
    bit_depth: int | None = Field(None, description="标题写明 10bit 时为 10")
    coverage_verified: bool | None = Field(None, description="覆盖的集数是否已按文件清单核实，而不只是按标题估算")
    preference_matches: list[str] | None = Field(
        None, description="符合「下载偏好」的哪几项：片源类型、分辨率、发行组"
    )
    pack_part: PackPart | None = None
    partial_keys: list[str] | None = Field(None, description="pack_status 为 partial 时，标题写明的几集")
    pack_options: list[PackPart] | None = Field(None, description="本地编号的合集可按偏移选择的分段")
    fixed_offset: int | None = Field(None, description="标题明确指向某段时已核实的集号偏移")
    web_role: Literal["pack", "episode"] | None = None
    raw_episode: int | None = None
    target_key: str | None = None
    revision: int | None = None
    skip_reason: str | None = None


class ReleaseSource(Shape):
    source: str
    queries: list[str]
    status: str
    message: str
    has_more: bool


class OmittedRelease(Shape):
    id: str
    title: str
    type: str
    reason: str
    raw_episodes: list[int] = Field(default_factory=list)
    seasons: list[int] = Field(default_factory=list)


class CrossTypeHint(Shape):
    other_kind: Literal["tv", "movie"]
    related_works: list[str] = Field(default_factory=list)
    episode_keys: list[str] = Field(default_factory=list)
    existing_files: list[str] = Field(default_factory=list)
    already_collected: bool = False
    hint: str


class ReleaseSearch(Shape):
    id: str
    target: Literal["bd", "web"]
    collection_id: str
    items: list[ReleaseItem]
    sources: list[ReleaseSource]
    status: str
    omitted: list[OmittedRelease] | None = Field(None, description="被过滤掉的候选及省略原因")
    cross_type: CrossTypeHint | None = Field(None, description="电影与特别篇关联同一故事时的跨类型核对提示")
    occupied_keys: list[str] | None = Field(None, description="作品页搜索时，已有片单已下载或正在下载的集")
    subtitle_assumption: str | None = None


class ReportVideo(Shape):
    """下载到的一个视频，和它现在对应的集。附加视频也在里面，可以逐个忽略或改成某一集。"""

    relative: str = Field(description="下载目录里的相对路径")
    asset_id: str = Field(description="下载任务 ID 加相对路径，批量重排时用它指名文件")
    transfer_id: str | None = None
    keys: list[str] = Field(description="现在对应的集；没对上或已忽略时为空")
    mapping: str | None = Field(
        None, description="怎么对上的；manual 表示手动指定，film 表示是同一个下载里的另一部电影，"
        "extra 表示自动归入附加视频"
    )
    extra: bool | None = Field(None, description="放进 Other 的附加视频，自动归入或手动指定")
    bonus: BonusKind | None = Field(
        None, description="按文件名归入附加视频的类别；手动忽略或改成某一集以后仍然保留"
    )
    duration_seconds: float | None = Field(None, description="实测片长，仅没对上的电影文件有")
    segment: bool | None = Field(None, description="像是同一部电影拆开的一段，例如 CD1、Part 1")
    part: int | None = Field(None, description="一集由几个文件连续组成时，这是第几段")


class ReportExtra(Shape):
    """正片以外的文件：附加视频、字幕、字体、原盘等。"""

    relative: str = Field(description="下载目录里的相对路径")
    type: str | None = Field(None, description="extra、auxiliary、subtitle、fonts、disc 等")
    transfer_id: str | None = None
    destination: str | None = Field(None, description="整理到媒体库的位置")
    published: bool | None = None
    replaced: bool | None = Field(None, description="已被 BD 版本替换")
    source: str | None = None
    extra_season: int | str | None = None
    external_audio: list[str] | None = Field(None, description="外挂音轨的相对路径")
    audio_mux: AudioMux | None = None


class CleanedSources(Shape):
    """已经停止做种并清理完的下载，按下载去重。"""

    transfers: int
    files: int
    bytes: int


class SourceCleanup(Shape):
    """入库后清理下载源文件的结果（仅实际运行模式）。"""

    status: str = Field(description="completed、pending、seeding、legacy 等")
    message: str
    files: int = Field(description="status 所指的那部分：全部清理完时是已清理的，否则是还在等的")
    bytes: int
    cleaned: CleanedSources | None = Field(None, description="还有下载没清理时，已经清理完的部分")
    waiting: int | None = Field(None, description="部分清理完时，还没清理的下载数")


class FontPackage(Shape):
    """一个字体文件或字体包有没有收集到字体目录。"""

    relative: str = Field(description="下载目录里的相对路径")
    transfer_id: str | None = None
    status: Literal["collected", "pending", "failed"]
    reason: str = Field(description="没有收集的原因")
    fonts: int
    duplicates: int = Field(description="和别的包内容相同、不重复存放的字体个数")


class FontsSummary(Shape):
    """收集到字体目录的字体（仅实际运行模式）。"""

    files: int
    problems: list[str]
    packages: list[FontPackage] | None = Field(None, description="没有收集的字体和字体包")
    collected: int | None = Field(None, description="已收集的字体文件和字体包个数")
    duplicates: int | None = Field(None, description="内容重复、只保留一份的字体个数")
    directory: str | None = Field(None, description="字体目录用不了的原因，可用时为空")


class ScopeCandidate(Shape):
    asset_id: str
    relative: str
    season: int
    keys: list[str]


class ArchiveSeason(Shape):
    season: int
    targets: list[Target]
    files: list[ScopeCandidate]
    covered: int


class OtherFilmCollection(Shape):
    id: str
    title: str
    year: int | None = None
    provider: str
    source_id: str


class OtherFilm(Shape):
    """下载里不属于这张片单的另一部电影。"""

    asset_id: str
    relative: str = Field(description="下载目录里的相对路径")
    query: str = Field(description="从文件名取出的片名，用来搜索")
    collections: list[OtherFilmCollection] = Field(description="片库里片名对得上的电影片单")


class OtherFilms(Shape):
    items: list[OtherFilm]


class ArchiveOptions(Shape):
    token: str
    items: list[ArchiveSeason]
    unassigned: list[ScopeCandidate]
    occupied: list[str]


class SeasonPlanCount(Shape):
    """入库预览里单个季的匹配汇总。"""

    season: int
    total: int = Field(description="这一季在片单里的总集数")
    videos: int = Field(description="已匹配到待入库或已入库视频的集数")
    subtitles: int = Field(description="字幕已就绪（内封或外挂匹配）的集数")
    paused: int = Field(description="因缺集、重复占用或字幕标题冲突等暂停等待核对的集数")


class ArcMappingEntry(Shape):
    """跨季/篇目合集里一个篇目目录的预排结果。"""

    directory: str = Field(description="下载里的篇目子目录路径")
    arc: str = Field(description="识别出的篇名")
    season: int | None = Field(None, description="匹配到的目标季")
    target_keys: list[str] = Field(description="匹配到的目标集范围")
    expected: int = Field(description="目标篇目应有集数")
    videos: int = Field(description="该目录下已预排的视频数")
    subtitles: int = Field(description="该篇目已匹配字幕的集数")
    status: Literal["matched", "paused"] = Field(description="matched 预排就绪；paused 存在疑问已暂停")
    reason: str | None = Field(None, description="暂停原因代码")
    message: str | None = Field(None, description="暂停原因说明")
    paused_keys: list[str] = Field(default_factory=list, description="被暂停的目标集号")


class MappingProgress(Shape):
    """手动指定的集号保存了几个、报告按其中几个核对过。"""

    saved: int
    checked: int
    updating: bool = Field(description="正在按新的集号重新核对，报告还是上一份")


class CollectionReport(Shape):
    """后台最近一次检查的结果；新建的片单在第一次检查前是空对象。"""

    complete: bool | None = None
    plan_version: str | None = None
    mapping_stamp: str | None = Field(None, description="这份报告核对的是哪一版手动对应")
    progress: Progress | None = None
    rows: list[ReportRow] | None = None
    issues: list[ReportIssue] | None = None
    transfers: list[ReportTransfer] | None = None
    extras: list[ReportExtra] | None = None
    scope_candidates: list[ScopeCandidate] | None = None
    arc_mappings: list[ArcMappingEntry] | None = Field(
        None, description="跨季/篇目合集按篇名预排的结果；没有按篇名预排时省略"
    )
    videos: list[ReportVideo] | None = Field(
        None, description="下载到的全部正片视频，批量重排时从中选"
    )
    subtitle_candidates: dict[str, SubtitleCandidate] | None = Field(
        None, description="跨多集共享的字幕候选池，各集通过 ref 引用以减少重复传输"
    )
    subtitles_pending: list[str] | None = None
    publishing: list[str] | None = Field(None, description="本批已入库、待暂存结束后汇总记录的集号")
    later: list[str] | None = Field(
        None, description="这一季后面单独播出、还没开始收的集：不算缺片，不影响完成"
    )
    source_tier: SourceTier | None = None
    source_cleanup: SourceCleanup | None = None
    fonts: FontsSummary | None = None


class CloudFailure(Shape):
    """115 任务停在哪一步。"""

    stage: str = Field(description="失败时的阶段，取值同 CloudProgress.phase")
    code: str = Field(description="OFFLINE_FAILED、QB_RECHECK 等错误码，取不到时为空")
    expected: int = Field(description="需要回传的字节数")
    actual: int = Field(description="实际回传到本地的字节数")
    valid: float | None = Field(None, description="qB 校验后的有效进度，仅回传后校验失败时有")


class CloudProgress(Shape):
    kind: Literal["direct", "boost"] = Field(description="direct：115 直接下载；boost：给 qB 任务加速")
    phase: str = Field(description="queued/cloud/review/sync/installing/checking/restoring/failed")
    message: str
    progress: float = Field(description="115 云端下载的完成比例")
    done: int = Field(description="已回传到本地的字节数")
    total: int = Field(description="需要回传的字节数，云端完成前为 0")
    count: int = Field(description="这个片单里正在进行或失败的 115 任务数")
    failure: CloudFailure | None = Field(None, description="失败或正在恢复原文件时，停在哪一步")


class DownloadProgress(Shape):
    count: int
    known: int
    finished: int
    accelerable: int = Field(0, description="可以发起 115 加速的下载任务数（还需连接 OpenList）")
    cloud: CloudProgress | None = Field(None, description="进行中的 115 任务；没有时不给")
    completed_bytes: int
    total_bytes: int
    fraction: float | None = Field(description="全部任务大小已知时的完成比例")
    statuses: list[str]


class WatchState(Shape):
    state: Literal["unwatched", "watching", "watched"]
    watched: int
    available: int
    next: dict[str, Any] | None = None
    last_viewed: float | None = None


class EpisodeReadiness(Shape):
    key: str
    stage: Literal["waiting", "downloading", "organizing", "subtitle", "plex", "library", "ready"] = (
        Field(description="library：这张片单没有收，Plex 里原本就有")
    )
    watched: bool
    progress: float


class RequestedEpisodes(Shape):
    """只下单集的片单，这次指定的集完成了几集。"""

    done: int
    total: int
    keys: list[str]


class Readiness(Shape):
    """片单离「能在 Plex 里看」还有多远。"""

    total: int
    ready: int
    settled: int
    stages: dict[str, int]
    done: bool
    requested: RequestedEpisodes | None = Field(None, description="整季的进度仍看 ready 和 total")
    unaired: int | None = Field(None, description="stages.waiting 里还没播出的有几集；追更中，排在已定档的集后面、还没有日期的也算")
    unreleased: int | None = Field(
        None, description="追更中，stages.waiting 里播出不超过 14 天、可能还没有发布的有几集"
    )
    plex: Literal["off", "listed", "unseen"]
    watch: WatchState | None = None
    open_url: str
    episodes: list[EpisodeReadiness] | None = None


class _CollectionBase(Shape):
    id: str
    created: str
    updated: str
    library_root: str
    failure: str | None = None
    state: str = Field(description="active、paused、deleting")
    control_note: str
    work: Work
    targets: list[Target]
    policy: dict[str, bool]
    entry: EntryMode
    order: str = Field(description='aired、dvd 或 "group:<剧集组 ID>"（TMDB 剧集组）')
    link_source: int | str | None = None
    cancelled: bool
    kind: str = Field(description="archive 收藏，tracking 追番")
    lifecycle: str = Field(description="tracking、aired、collecting、archived")
    target_mode: str
    owner_key: str | None = None
    report: CollectionReport
    source_tier: SourceTier | None = None
    progress: Progress
    download_progress: DownloadProgress
    readiness: Readiness


class SubscriptionBrief(Shape):
    enabled: bool
    status: str
    subgroup: str
    air_weekday: int | None = None
    last_polled_at: float
    last_error: str


class CollectionSummary(_CollectionBase):
    """片库列表里的一项。为了让列表轻一些，report 里不带逐集的 rows、transfers 和 extras，
    要看逐集明细请读 GET /api/collections/{cid}。"""

    subscription: SubscriptionBrief | None = None
    awaiting_preview: bool = Field(
        description="开了「入库前预览」，有整理好、等你核对后才放进媒体库的集"
    )
    merged_into: str | None = Field(
        None,
        description="追更片单已经并进的收藏片单（见 CollectionSibling.merged_into）。"
        "只在同一批返回的片单之间找：片库页给全部片单；订阅页只给它提到的几张，"
        "那张收藏片单不在其中时为空",
    )


class TrackList(Shape):
    audio: list[str]
    audio_channels: list[str] | None = Field(None, description="音轨声道布局列表（如 5.1、2.0）")
    subtitles: list[str]
    subtitle_languages: list[str] | None = Field(None, description="内封对白字幕的语言代码")
    fps: float | None = Field(None, description="视频帧率（如 23.976）")


class ReplacedFile(Shape):
    path: str
    size: int
    tracks: TrackList | None = Field(None, description="读不出媒体信息时为空")


class PlanReplacement(Shape):
    """一集的旧版换成新版：路径、音轨和字幕各有什么变化。"""

    key: str
    destination: str
    old: list[ReplacedFile]
    tracks: TrackList | None = Field(None, description="新文件的音轨和内封字幕")
    old_subtitles: list[str]
    new_subtitles: list[str]


class OldExtra(Shape):
    """旧版的一个特典。"""

    path: str
    name: str
    size: int
    unique: bool = Field(description="新发行包里没有对应的特典")
    kept: bool = Field(description="已选择保留在媒体库")


class PlanExtra(Shape):
    """下载里的一个附加视频。"""

    relative: str = Field(description="下载目录里的相对路径")
    asset_id: str | None = Field(None, description="改动去留时用它指名文件")
    kind: BonusKind
    kept: bool = Field(description="放进 Other；false 表示已选择忽略，下载源文件也不会自动清理")
    destination: str | None = None
    subtitles: list[str] = Field(description="一起整理的字幕")


class LibraryFile(Shape):
    """这次入库的某一集，在媒体库里的另一个文件。"""

    key: str
    path: str
    size: int
    identity: str
    source_identity: str = Field(description="要换上的新文件")
    plex: bool | None = Field(None, description="Plex 里看得到；没有 Plex 数据时为空")
    replaced: bool = Field(description="已选择换掉")
    selectable: bool = Field(description="可以选择换掉")
    reason: str = Field(description="没有自动换掉的原因")
    subtitles: list[str] = Field(description="换掉时一起移除的字幕，特典不动")


class PlexAudio(Shape):
    language: str | None
    label: str = Field(description="Plex 显示的名称")
    selected: bool = Field(description="Plex 现在给这个账号选的音轨")


class AudioNoteState(Shape):
    language: str
    text: str
    stale: bool = Field(description="记备注以后视频文件变过，要重新核对")


class AudioTrack(Shape):
    index: int
    language: str | None = Field(description="文件标签里的语言，没标时为空")
    title: str
    codec: str
    channels: str
    default: bool = Field(description="文件里标成默认的音轨")
    plex: PlexAudio | None
    note: AudioNoteState | None
    state: Literal["unmarked", "conflict", "marked"] = Field(
        description="unmarked 没标语言，conflict 和发布说明或 Plex 不一致"
    )


class AudioTracks(Shape):
    """一集各条音轨的语言依据。片库不改写音轨。"""

    key: str
    file: str
    duration: float
    release: str = Field(description="下载任务的标题")
    claims: list[str] = Field(description="发布说明里写明的音轨语言")
    tracks: list[AudioTrack]
    plex_message: str = Field(description="没有 Plex 识别值时的原因")


class HeldSubtitle(Shape):
    """所属视频还没有对应到集的字幕：等着视频，不放进 Other。"""

    transfer_id: str | None = None
    relative: str = Field(description="字幕在下载或字幕包里的相对路径")
    video: str = Field(description="同名的视频")
    reason: Literal["waiting", "unready", "outside"] = Field(
        description="waiting 等待确认集号，unready 所属视频还没下载好，outside 所属视频不在这张片单里"
    )


class PlanSidecar(Shape):
    """视频已有同语言内封字幕时，下载里另带的一份外挂字幕。"""

    key: str
    label: str
    language: str
    format: str | None = None
    end: float | None = Field(None, description="最后一条字幕的时间（秒）")
    embedded: str = Field(description="同语言的内封轨")


class PlanSummary(Shape):
    """入库预览的汇总，同名和异名的替换都算在内。"""

    added: int = Field(description="新增的正片")
    replaced: int = Field(description="替换旧版的正片")
    kept: int = Field(description="已入库、这次不动的正片")
    conflicts: int = Field(description="等你选择保留哪个文件的集")
    paused: int = Field(0, description="因缺集、重复占用或字幕标题冲突等暂停等待核对的集")
    extras_added: int
    removed_files: int = Field(description="随旧版移除的文件，含旧片、字幕和特典")
    removed_bytes: int
    removed_subtitles: int
    seasons: list[SeasonPlanCount] = Field(
        default_factory=list, description="按季汇总的视频、字幕与暂停集数"
    )
    arc_mappings: list[ArcMappingEntry] = Field(
        default_factory=list, description="跨季/篇目合集按篇名预排的各篇目结果"
    )
    replacements: list[PlanReplacement]
    old_extras: list[OldExtra]
    extras: list[PlanExtra] = Field(default_factory=list, description="下载里的附加视频和去留")
    library_files: list[LibraryFile] = Field(
        default_factory=list, description="同一集在媒体库里没有自动换掉的其他文件"
    )
    held_subtitles: list[HeldSubtitle] = Field(
        default_factory=list, description="等所属视频确认集号的字幕，这次不写入"
    )
    sidecars: list[PlanSidecar] = Field(
        default_factory=list, description="与内封字幕同语言的外挂字幕"
    )
    audio_unmarked: list[str] = Field(
        default_factory=list, description="这次入库的视频里，有音轨没标语言的集"
    )
    sidecars_skipped: bool = Field(False, description="已选择只保留内封字幕，sidecars 不写入")


class EntryPlan(Shape):
    """入库预览。确认时把 plan_version 原样交回。"""

    id: str
    plan_version: str
    files: list[dict[str, Any]]
    issues: list[Issue]
    summary: PlanSummary | None = Field(None, description="只更新文件命名时没有")
    collection_id: str | None = None
    rows: list[dict[str, Any]] | None = Field(None, description="逐集的片源、字幕和入库状态")
    videos: list[dict[str, Any]] | None = Field(None, description="下载里认出的视频文件")
    swaps: list[dict[str, Any]] | None = Field(None, description="要被新文件替换的已入库文件")
    extras: list[dict[str, Any]] | None = Field(None, description="随正片入库的特典")
    progress: Progress | None = None
    required_bytes: int | None = Field(None, description="复制和封装要占用的空间")
    settings_stamp: str | None = Field(None, description="生成预览时的设置指纹，设置变了预览就过期")
    decision_stamp: str | None = Field(None, description="生成预览时的人工选择指纹")
    layout_changes: list[dict[str, Any]] | None = Field(
        None, description="只更新文件命名的预览：每个文件的旧路径和新路径"
    )
    held_subtitles: list[Any] | None = Field(None, description="因标题冲突等原因暂不入库的字幕")
    extra_cleanup: list[list[Any]] | None = Field(None, description="随旧版移除的特典")
    outside_extras: list[Any] | None = Field(None, description="片单目录之外、同一部作品的特典")
    kept_extras: list[Any] | None = Field(None, description="选择保留、不随旧版移除的特典")
    arc_mappings: list[Any] | None = Field(None, description="跨季按篇名预排的对应关系")
    sidecars_skipped: bool | None = Field(None, description="有随片附件时，是否选择了不带附件入库")


class PlanApplied(Shape):
    """确认入库的结果。整理繁忙时按原计划版本排队，``queued`` 里是任务。"""

    scheduled: bool = Field(description="已安排后台写入")
    renamed: int = Field(description="只改命名时，改了几个文件")
    queued: PlanTask | None = None


class PlanTask(Shape):
    """排队中的入库预览或入库确认。同一张片单重复提交得到同一个任务。"""

    task: str
    kind: Literal["preview", "apply"] = "preview"
    state: Literal["queued", "running", "done", "failed"]
    created: float
    position: int | None = Field(None, description="排在第几个，1 表示正在整理的片单之后就轮到")
    retry_after: int | None = Field(None, description="建议的下次检查秒数")
    held_by_other: bool | None = Field(None, description="当前是否有其他任务在占用整理资源")
    holder_title: str | None = Field(None, description="正在占用整理资源的作品名")
    last_progress_at: str | None = Field(None, description="本单最后一次进展时间")
    status: int | None = Field(None, description="失败时的 HTTP 状态码")
    message: str | None = Field(None, description="失败的原因")
    code: str | None = Field(None, description="失败的原因代码，例如 PLAN_STALE")
    plan: EntryPlan | None = None
    applied: PlanApplied | None = Field(None, description="排队的入库确认执行完的结果")


class CollectionList(Shape):
    collected_at: str = Field(description="这份列表读出来的时间。内容没有变化时接口答 304，不带新的时间")
    items: list[CollectionSummary]


class FeedEntry(Shape):
    type: FeedType
    url: str | None = None
    keyword: str | None = None
    bangumi_id: str | None = None
    subgroup_id: str | None = None
    subgroup_name: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    backup: bool | None = Field(
        None, description="备用字幕组的源：主字幕组没更新时才下，主字幕组出了再换掉"
    )
    has_secret: bool = Field(description="地址里带密钥；url 里的密钥已隐去")


class ParsedFeedTitle(Shape):
    """从条目标题解析出的集号等信息；解析到哪一步就有哪些值，读不出的旧记录是空对象。"""

    season: int | None = None
    raw_episode: int | None = Field(None, description="标题里的集号")
    mapped_episode: int | None = Field(None, description="加上集号偏移后的集号")
    target_key: str | None = Field(None, description="对应的目标集，例如 S01E03")
    revision: int | None = Field(None, description="v2 等修订版本号")
    group: str | None = Field(None, description="字幕组")
    is_fin: bool | None = Field(None, description="标题标着完结")
    source_kind: str | None = Field(None, description="按标题判断的片源类型")
    backup: bool | None = Field(None, description="来自备用字幕组的源")
    feed_key: str | None = Field(
        None, description="来自哪个订阅源；换了主字幕组后凭它认出哪些集要换成新主字幕组的"
    )


class FeedItem(Shape):
    subscription_id: str
    guid: str
    infohash: str
    title: str
    download_url: str
    detail_url: str
    size_bytes: int | None = None
    published_at: str | None = None
    parsed: ParsedFeedTitle
    verdict: str
    reason: str
    transfer_id: str | None = None
    seen_at: float


class Subscription(Shape):
    id: str
    collection_id: str
    enabled: bool
    status: str
    feeds: list[FeedEntry]
    feeds_masked: list[FeedEntry]
    has_secret: bool
    rules: TrackingRules = Field(description="过滤规则；很早以前建的订阅可能是空对象")
    episode_offset: int
    start_episode: int
    expected_total: int | None = None
    air_weekday: int | None = None
    subtitle_assumption: str
    allow_v2_replace: bool
    skip_specials: bool
    auto_complete_days: int
    last_polled_at: float
    next_poll_at: float
    last_item_at: float
    last_error: str
    created: str
    updated: str
    items: list[FeedItem] | None = Field(None, description="最近拉到的条目，仅订阅详情接口返回")


class UpgradeWatch(Shape):
    """一张片单的自动洗版状态。"""

    text: str = Field(description="页面上显示的一句话")
    enabled: bool = Field(description="设置里是否开启了自动洗版")
    disabled: bool = Field(description="这张片单是否单独关掉了")
    rule: Literal["web", "group"] | None = None
    rule_label: str | None = None
    accept: list[str] | None = Field(None, description="只接受的压制组；null 表示任意")
    busy: bool
    attention: bool
    reason: str
    state: str
    message: str
    release_title: str
    target_collection: str | None = None
    last_checked_at: float
    next_check_at: float


class SubtitleAutofill(Shape):
    """一张片单自动补全整季字幕包的状态。"""

    text: str = Field(description="作品页上显示的一句话；没有缺字幕的集时为空")
    enabled: bool = Field(description="设置里是否开启了自动补全整季字幕包")
    state: str = Field(description="idle、queued、found、none、choose、error、unsupported")
    last_checked_at: float
    next_check_at: float


class HistoryEntry(Shape):
    time: str
    action: str
    detail: str
    label: str
    message: str


class CollectionSibling(Shape):
    """同一部作品的一张片单：收的是哪几季。"""

    id: str
    kind: str = Field(description="archive 收藏，tracking 追番")
    order: str = Field(description='集序：aired、dvd 或 "group:<剧集组 ID>"（季号是这个剧集组的）')
    seasons: list[int] = Field(description="收的是哪几季，0 是特别篇；电影为空")
    first_episode: int | None = Field(None, description="只收一季时，这一季里最早的一集")
    last_episode: int | None = Field(None, description="只收一季时，这一季里最晚的一集")
    episodes: int = Field(description="收几集")
    merged_into: str | None = Field(
        None,
        description="追更片单已经并进的收藏片单：那张按同一种集序把这里的每一集都列为目标集，"
        "订阅也停了（暂停不算停）。界面把两张当成一页，不再单列这一张",
    )
    replaced: int | None = Field(
        None, description="并进去的追更片单里，已经换成 BD 的有几集；没并进去时为空"
    )
    web_episodes: list[ReportRow] | None = Field(
        None,
        description="并进去的追更片单里，在库里还是 WEB 版的几集（BD 还没换到），只带片源、字幕和"
        "入库位置；没并进去时为空",
    )


class StagingProgress(Shape):
    """正在复制到媒体库的文件。能硬链接的文件不经过这一步。"""

    state: str = Field(
        description="scheduled 已确认、等后台整理，waiting 排在其他片单之后，writing 正在写入，"
        "retrying 写入出错、稍后重试"
    )
    done: int = Field(description="这一批里已经入库的几项")
    total: int = Field(description="这一批共几项，确认后还没开始时为 0")
    episodes: bool = Field(True, description="这一批全是正片，可以按「集」说")
    item: str | None = Field(None, description="正在写入的集或特典")
    percent: int | None = Field(None, description="当前文件写到百分之几，含写完后的核对")


class AdoptionState(Shape):
    """区分「已建立片单」与「库存文件已识别」。"""

    phase: Literal["scanning", "ready"]
    collection_created: bool
    inventory_recognized: bool
    adopted_files: int
    recognized_files: int
    message: str
    next_step: str


class ActivePlanTaskSummary(Shape):
    task: str
    kind: Literal["preview", "apply"] = "preview"
    state: Literal["queued", "running"]
    created: float
    position: int = 0
    retry_after: int | None = None


class OrganizeProgress(Shape):
    """分开报告下载、等待整理、识别分集、可选字幕和可入库进度及整理资源占用。"""

    stage: Literal[
        "idle",
        "downloading",
        "waiting_organize",
        "identifying",
        "selectable_subtitles",
        "ready_to_archive",
        "archived",
    ]
    stage_label: str
    last_progress_at: str
    pending_files: int
    held_by_other: bool
    holder_title: str = ""
    holder_action: str = ""
    holder_since: str = Field("", description="占用整理资源的任务从什么时候开始")
    holder_pending: int = Field(0, description="占用整理资源的任务还有几项没处理")
    waiting_since: str = Field("", description="这张片单从什么时候开始等待整理，没在等时为空")
    retry_after: int | None = None
    can_preview: bool = False
    active_plan_task: ActivePlanTaskSummary | None = None


class CollectionDetail(_CollectionBase):
    mapping_progress: MappingProgress
    adoption_state: AdoptionState | None = Field(
        None, description="认领片单的扫描与库存识别状态；非认领片单为空"
    )
    decisions: dict[str, Any] = Field(description="用户对这张片单的手动决定；列表接口不带")
    staging: StagingProgress | None = Field(None, description="没有等待写入的文件时为空")
    organize_progress: OrganizeProgress | None = Field(
        None, description="下载后整理、分集识别、字幕选择和入库阶段的实时状态"
    )
    subscription: Subscription | None = None
    upgrade_watch: UpgradeWatch
    subtitle_autofill: SubtitleAutofill
    siblings: list[CollectionSibling] = Field(
        description="同一部作品的全部片单（含这一张），按季排好；只有这一张时为空"
    )
    history: list[HistoryEntry] = Field(description="最近 50 条片单关键记录，新的在前")


DuplicateKind = Literal["hardlink", "duplicate", "version"]


class DuplicateSubtitle(Shape):
    """视频旁的一份外挂字幕。"""

    path: str
    name: str
    language: str
    size: int
    unique: bool = Field(description="该组其他副本没有相同内容的字幕")


class DuplicateBlocker(Shape):
    """阻止自动清理的安全原因。"""

    code: Literal[
        "hardlink_only",
        "different_versions",
        "different_audio",
        "unique_subtitles",
        "active_seeding",
        "external_hardlink",
    ]
    message: str


class DuplicateFile(Shape):
    """同一集查重分组里的单个视频文件。"""

    path: str
    name: str
    size: int
    inode: str = Field(description="设备与 inode 标识（dev:ino），用于识别硬链接")
    inode_group: int = Field(description="组内 inode 序号，相同序号表示互为硬链接")
    nlink: int = Field(description="文件系统硬链接计数")
    external_links: int = Field(description="指向同一 inode 但位于本组之外的硬链接数")
    managed: bool = Field(description="是否由星轨入库台账或写入记录管理")
    collection_id: str | None = Field(None, description="登记该文件的片单 ID")
    via_plex: bool = Field(False, description="是否来自 Plex 媒体库路径报告")
    tier: str = Field(description="片源级别（bdrip / web / unknown 等）")
    release_group: str = Field(description="识别到的压制组或字幕组")
    video: str = Field(description="视频轨摘要，如 1080p HEVC")
    audio: list[str] = Field(description="音轨摘要列表")
    embedded_subtitles: list[str] = Field(description="内封字幕摘要")
    subtitles: list[DuplicateSubtitle] = Field(description="配套外挂字幕列表")
    seeding: bool = Field(description="是否与正在做种或未清理的下载任务共用文件/inode")
    seeding_transfers: list[str] = Field(description="关联的活动下载任务标题")
    sha256: str | None = Field(None, description="仅对同大小不同 inode 候选按需计算或复用的 SHA-256")
    hash_status: Literal["skipped_hardlink", "skipped_size", "cached", "computed"] = Field(
        description="哈希阶段：跳过硬链接、大小不同跳过、复用缓存或本次计算"
    )
    probe_error: str | None = Field(None, description="读取音视频轨失败时的说明")


class DuplicateGroup(Shape):
    """按作品、季与集归组的跨命名候选集合（只读预览）。"""

    key: str = Field(description="集号（如 S01E01）或 movie")
    season: int | None = None
    episode: int | None = None
    kind: DuplicateKind = Field(description="hardlink 硬链接、duplicate 重复副本、version 多版本")
    physical_bytes: int = Field(description="该组按唯一 inode 去重后的实际磁盘占用")
    reclaimable_bytes: int = Field(description="移除多余重复副本预计可释放的字节数，硬链接与外部共享不计")
    auto_clean_safe: bool = Field(description="是否无安全阻断项（本接口仅只读检查，不执行删除）")
    blockers: list[DuplicateBlocker] = Field(description="阻止自动清理的明确原因")
    files: list[DuplicateFile]


class DuplicateSummary(Shape):
    """整张片单的跨命名查重汇总。"""

    scanned_episodes: int = Field(description="检查到的目标集数")
    groups: int = Field(description="存在多个路径的集数")
    hardlink_groups: int
    duplicate_groups: int
    version_groups: int
    blocked_groups: int = Field(description="存在安全阻断项、不可自动清理的组数")
    reclaimable_bytes: int = Field(description="全部组预计可释放的字节数总计")
    hashed_files: int = Field(description="本次新计算 SHA-256 的文件数")
    cached_hashes: int = Field(description="复用已有缓存 SHA-256 的文件数")


class RenumberedCopy(Shape):
    """Plex 记在别的集号下、但很可能就是片单里这一集的文件。只作参考，不参与清理判断。"""

    key: str = Field(description="片单里的集号")
    plex_key: str = Field(description="Plex 里的集号")
    matched_by: Literal["id", "date", "title"] = Field(
        description="id 单集编号相同；date 播出日期相同；title 单集标题相同"
    )
    path: str
    size: int
    minutes: float | None = None
    own_path: str = Field("", description="片单里这一集现有的文件，还没入库时为空")
    own_minutes: float | None = None
    audio: list[str]
    embedded_subtitles: list[str]


class DuplicateAudit(Shape):
    """片单跨命名查重只读检查清单。"""

    collection_id: str
    read_only: bool = Field(True, description="只读检查清单，不提供删除操作")
    work: dict[str, Any] = Field(description="作品标识（provider、kind、source_id、title）")
    summary: DuplicateSummary
    groups: list[DuplicateGroup]
    renumbered: list[RenumberedCopy] = Field(
        default_factory=list, description="同一集在 Plex 里用了别的季号或集序时的参考清单"
    )


# ---- 追番 ----


class TrackingCard(Shape):
    collection_id: str
    title: str
    original_title: str
    poster: str | None = None
    lifecycle: str
    status: str
    enabled: bool
    subgroup: str = Field(description="主字幕组（主订阅源的字幕组名、关键词或类型）")
    backup_groups: list[str] = Field(
        default_factory=list, description="备用字幕组：主字幕组没更新时先下它们的"
    )
    season_title: str = Field("", description="所订那一季在 Bangumi 上的名称；找不到时为空")
    score: float | None = Field(None, description="所订那一季的 Bangumi 评分")
    poster_fallback: str | None = Field(None, description="poster 加载失败时退回的海报")
    published: int
    total: int
    latest_key: str
    last_polled_at: float
    last_item_at: float
    last_error: str


class ScheduleDay(Shape):
    weekday: int = Field(description="0（周一）至 6")
    label: str
    is_today: bool
    items: list[TrackingCard]


class TrackingArrival(Shape):
    collection_id: str
    title: str
    poster: str | None = None
    target_key: str
    revision: int
    group: str
    item_title: str
    verdict: str
    seen_at: float


class AiredItem(Shape):
    collection_id: str
    title: str
    poster: str | None = None
    lifecycle: str
    published: int
    total: int


class TrackingSummary(Shape):
    tracking_count: int
    aired_count: int
    archived_count: int
    aired_items: list[AiredItem]


class TrackingDashboard(Shape):
    mode: Literal["demo", "live"]
    today_weekday: int = Field(description="0（周一）至 6")
    schedule: list[ScheduleDay]
    unscheduled: list[TrackingCard]
    recent_arrivals: list[TrackingArrival]
    tracking_summary: TrackingSummary
    collections: list[CollectionSummary] = Field(
        description="上面各栏提到的片单，各自走到哪一步、Plex 里看到哪，和片库列表里的同一项一样"
    )
    collections_total: int = Field(description="片库里一共有多少张片单")


class SeasonEndItem(Shape):
    collection_id: str
    title: str
    poster: str | None = None
    state: Literal["due", "waiting", "unfinished"] = Field(
        description="due 到时间了（马上处理），waiting 已下完、等到 due 那天，unfinished 还没下完、不处理"
    )
    due: float | None = Field(description="处理的时刻（时间戳）；没下完时为空")
    last: float | None = Field(description="最后一集入库的时刻")
    total: int
    missing: int = Field(description="还差几集")
    moves: bool = Field(description="处理时会把文件从追番目录移到剧集库目录")


class SeasonEndOverview(Shape):
    enabled: bool
    moves: bool = Field(description="设了单独的追番目录：处理时会移动文件")
    next_quarter: str = Field(description="下一季开始的日期，YYYY-MM-DD")
    items: list[SeasonEndItem]


class CollectionSubscription(Shape):
    collection_id: str
    subscription: Subscription | None = None
    suggested_offset: int


# ---- 动态 ----


class ActivityEvent(Shape):
    id: int
    time: str
    label: str
    category: Literal["tracking", "download", "subtitle", "library", "system"]
    detail: str
    title: str | None = None
    collection_id: str | None = Field(None, description="片单已删除时为 null")
    attention: bool


class ActivityPage(Shape):
    attention_count: int = Field(description="仍待处理的问题总数，按动作和片单去重。指定片单时只统计该片单")
    items: list[ActivityEvent]
    next_before: int | None = Field(None, description="下一页的 before；没有更多时为 null")


# ---- 待处理 ----


class PendingItem(Shape):
    id: str
    kind: Literal["subscription", "collection", "upgrade", "subtitle", "service"]
    collection_id: str | None = Field(None, description="不属于某张片单的问题为 null")
    title: str
    poster: str | None = None
    message: str = Field(description="卡在哪里，或者在等什么决定")
    action: Literal["poll", "retry", "open", "settings"] = Field(
        description="直接能做的事：poll 重新拉取订阅，retry 重新检查片单，open 打开片单处理，settings 去设置"
    )
    settings_section: str | None = Field(None, description="action 为 settings 时要打开的设置分区")


class PendingList(Shape):
    items: list[PendingItem]
    total: int


# ---- 海报墙 ----


class PlexCounts(Shape):
    """上次同步读到的数量；还没同步成功过时是空对象。"""

    sections: int | None = None
    works: int | None = None
    episodes: int | None = None


class PlexSection(Shape):
    """Plex 里的一个媒体库。"""

    key: str
    title: str
    type: str = Field(description="movie 或 show")
    locations: list[str] | None = Field(None, description="媒体库的文件夹")


BangumiCollectionType = Literal["wish", "done", "watching", "on_hold", "dropped"]


class BangumiAccount(Shape):
    username: str | None = None
    nickname: str | None = None


class BangumiStatus(Shape):
    """Bangumi 账号的同步状态（GET /api/bangumi/status、POST /api/bangumi/sync）。

    没填个人令牌时 account 为 null，counts 为空。"""

    configured: bool = Field(description="是否已填写个人令牌")
    token_page: str = Field(description="申请个人令牌的页面")
    sync_watched: bool = Field(description="是否把 Plex 看过的集同步到 Bangumi")
    plex: bool = Field(description="是否已连接 Plex")
    syncing: bool
    account: BangumiAccount | None
    counts: dict[str, int] = Field(description="各收藏状态的作品数：wish、done、watching、on_hold、dropped")
    synced: float = Field(description="上次读取收藏的时间戳，0 表示还没有")
    pushed: float | None = Field(None, description="上次同步观看进度的时间戳")
    matched: int | None = Field(None, description="已同步过进度的作品数")
    error: str


class PlexStatus(SettingsLocation):
    """Plex 媒体库的同步状态（GET /api/plex/status，也嵌在海报墙响应里）。

    未连接 Plex（unconfigured）时给出连接设置入口。"""

    state: Literal["unconfigured", "syncing", "ready", "error"]
    message: str
    syncing: bool | None = None
    updated: float | None = Field(None, description="上次同步完成的时间戳，0 表示还没有")
    counts: PlexCounts | None = None
    sections: list[PlexSection] | None = None


class PlexImportUnit(Shape):
    """Plex 里可以认领的一个单位：剧集的一季（含 S00 特别篇），或一部电影。"""

    id: str
    section_key: str
    section_title: str = Field(description="所在的 Plex 媒体库")
    kind: Literal["tv", "movie"]
    provider: str = Field(description="tmdb 或 tvdb；Plex 条目没有编号时为空")
    source_id: str
    title: str = Field(description="Plex 里的标题")
    year: str
    season: int | None = Field(description="第几季（0 为 S00 特别篇）；电影为 null")
    order: str = Field(
        description='认领成哪种集序：aired，或 Plex 里这部剧选的 TMDB 剧集组 "group:<剧集组 ID>"'
    )
    count: int = Field(description="Plex 里这一季有几集；电影为 1")
    tier: SourceTier = Field(description="Plex 同步时判断的片源")
    status: Literal["ready", "exists", "blocked", "checking"] = Field(
        description="ready 可以认领，exists 片库里已经有，blocked 不能认领，checking 一次读取全部时"
        "还没核对到本机文件，核对进度见 refresh"
    )
    reason: str = Field(description="exists、blocked、checking 时的说明")
    root: str = Field(description="认领后片单所在的媒体库目录")
    sample_files: list[str] | None = Field(None, description="该季前几个代表文件名，便于认领前核对")
    default_order: str | None = Field(None, description="默认播出集序标识（aired）")
    plex_order: str | None = Field(None, description="Plex 当前为该剧选用的集序或剧集组")
    specials_group_note: str | None = Field(
        None, description="Plex 剧集组不含 S00 特别篇时的片名缺失提示"
    )


class PlexImportSkipped(Shape):
    id: str
    title: str
    season: int | None
    reason: str


class PlexImportCreated(Shape):
    id: str
    unit_id: str
    title: str
    season: int | None
    episodes: int
    phase: Literal["scanning", "ready"]


class PlexImportJob(Shape):
    """一批认领的进度。还没有认领过时只有 state=idle。"""

    state: Literal["idle", "running", "done"]
    total: int | None = Field(None, description="这一批选了多少个")
    done: int | None = Field(None, description="已经处理完多少个")
    imported: int | None = Field(None, description="认领成功、建了片单的个数")
    episodes: int | None = Field(None, description="登记了多少集")
    skipped: list[PlexImportSkipped] | None = Field(None, description="没有认领的条目和原因")
    collections: list[PlexImportCreated] | None = Field(None, description="这一批新建的片单及其识别阶段")
    started: float | None = None
    finished: float | None = None


class PlexImportPlex(Shape):
    state: str | None = Field(None, description="Plex 同步状态，ready 时才有清单")
    message: str | None = None
    settings: SettingsTarget | None = None
    syncing: bool | None = None
    updated: float | None = None


class PlexImportPagination(Shape):
    page: int
    page_size: int
    total_works: int
    total_units: int
    total_pages: int
    has_more: bool


class PlexImportTimings(Shape):
    queue_ms: float = 0.0
    plex_ms: float = 0.0
    path_check_ms: float = 0.0
    assemble_ms: float = 0.0
    total_ms: float = 0.0
    from_cache: bool | None = None


class PlexImportRefresh(Shape):
    state: Literal["idle", "running", "ready", "error"]
    stage: str
    checked: int
    total: int
    started: float
    finished: float
    timings: dict[str, Any]


class PlexImportOverview(Shape):
    """从 Plex 认领的清单（GET /api/plex/import），支持按作品分页、最近快照与分阶段耗时。"""

    plex: PlexImportPlex
    upgrade_enabled: bool = Field(description="自动洗版是否开启：开启时认领后会按规则开始找新版本")
    units: list[PlexImportUnit]
    job: PlexImportJob
    snapshot_id: str = Field("", description="当前快照编号，提交认领时用于拦截过期快照")
    snapshot_updated: float = Field(0.0, description="最近一次快照生成时间（Unix 秒）")
    from_cache: bool = Field(False, description="本次响应是否优先返回最近快照")
    pagination: PlexImportPagination
    timings: PlexImportTimings
    refresh: PlexImportRefresh


class ArchiveBadge(Shape):
    """海报上的片单角标：这部作品在片库里最靠前的那张片单。"""

    collection_id: str
    kind: str = Field(description="archive 收藏，tracking 追番")
    lifecycle: str = Field(description="tracking、aired、collecting、archived")
    published: int
    ready: int = Field(description="就绪的集数：连着 Plex 时 Plex 已扫到的，没连时文件和字幕都已入库的")
    total: int
    paused: bool = Field(description="还在追更，但订阅已暂停")
    source_tier: SourceTier | None = None


class SubjectFavoriteState(Shape):
    subject_id: int
    favorited_at: str | None


class WallCard(Shape):
    subject_id: int
    favorited_at: str | None = Field(None, description="本地收藏时间，独立于 Bangumi 收藏")
    title: str
    original_title: str | None = None
    date: str | None = None
    type: str | None = None
    score: float | None = None
    votes: int | None = None
    regions: list[str] | None = None
    poster: str | None = Field(
        None, description="按「海报语言」换过的海报；没有该语言的海报时是 Bangumi 封面"
    )
    poster_fallback: str | None = Field(
        None, description="换过海报时原来的 Bangumi 封面，新海报读不出来时用"
    )
    weekday: int | None = Field(None, description="当季在播：放送星期 1（周一）至 7")
    in_library: bool | None = None
    plex_downloaded: bool | None = None
    plex_count: int | None = None
    plex_watched: int | None = None
    plex_open: str | None = None
    plex_source_tier: SourceTier | None = None
    plex_source_reason: str | None = None
    library_source: SourceTier | None = None
    library_source_auto: SourceTier | None = None
    library_source_override: Literal["bd", "dvd", "web"] | None = None
    library_source_reason: str | None = None
    library_source_count: int | None = None
    archive_badge: ArchiveBadge | None = None
    bangumi: BangumiCollectionType | None = Field(None, description="已连接 Bangumi 账号时，这部作品的收藏状态")


class WallPage(Shape):
    items: list[WallCard]
    preview_items: list[WallCard] = Field(description="目录还在同步时先给出的部分结果")
    complete: bool
    page: int
    total_pages: int | None = Field(description="年度目录还没同步完整时为 null")
    total: int
    next_cursor: str | None = None
    snapshot: str | None = None
    status: str
    plex: PlexStatus
    bangumi_linked: bool = Field(description="是否已连接 Bangumi 账号")
    updated_at: str | None = None
    syncing: bool
    message: str
    progress: dict[str, int] | None = None
    posters_pending: bool = Field(
        False, description="还有海报在后台按「海报语言」查找；为 true 时过一会儿再取一次"
    )


class AiringPage(WallPage):
    total_pages: int
    today_weekday: int = Field(description="1（周一）至 7")


# ---- 首页 ----


class SpotWork(Shape):
    provider: str | None = None
    kind: str | None = None
    source_id: str


class SpotStatus(Shape):
    state: Literal["new", "progress", "ready"]
    collection_id: str | None = None
    airing: bool | None = None
    paused: bool | None = Field(None, description="还在追更，但订阅已暂停")
    picked: bool | None = Field(None, description="已经选过片源，有下载任务")
    total: int | None = None
    ready: int | None = None
    settled: int | None = None
    stages: dict[str, int] | None = None
    done: bool | None = None
    plex: Literal["off", "listed", "unseen"] | None = None
    watch: WatchState | None = None
    open_url: str | None = None


class SpotItem(Shape):
    key: str
    href: str
    subject_id: int | None = None
    work: SpotWork | None = None
    title: str
    original_title: str | None = None
    date: str | None = None
    type: str | None = None
    score: float | None = None
    votes: int | None = None
    weekday: int | None = None
    in_library: bool | None = None
    poster: str | None = None
    poster_fallback: str | None = None
    logo: str | None = None
    backdrop: str | None = None
    backdrop_full: str | None = None
    overview: str | None = None
    label: str | None = None
    status: SpotStatus | None = None


class Shelf(Shape):
    key: str
    title: str
    href: str
    style: Literal["poster", "lockup", "ranked"]
    items: list[SpotItem]


class Spotlight(Shape):
    hero: list[SpotItem]
    shelves: list[Shelf]
    today_weekday: int | None = None


# ---- 海报墙目录刷新 ----


class CatalogRefreshStatus(Shape):
    interval_days: int
    next_run: float
    last_success: float | None = None
    started: float | None = None
    status: str = Field(description="idle、running、error")
    total: int
    completed: int
    year: int | None = Field(None, description="正在读取的年份")
    page_read: int
    page_total: int
    error: str | None = None


# ---- 自动洗版 ----


class UpgradeItem(UpgradeWatch):
    collection_id: str
    title: str


class UpgradeOverview(Shape):
    enabled: bool
    groups: list[str]
    waiting: int
    downloading: int
    attention: int
    items: list[UpgradeItem]


# ---- 合并视频章节预排与特别篇待核 ----


class VolumeChapter(Shape):
    start: float
    end: float
    clock: str
    title: str


class VolumeCandidate(Shape):
    asset_id: str
    relative: str
    transfer_id: str
    volume_number: int | None = None
    season: int | None = None
    duration_seconds: float
    duration_clock: str
    chapters: list[VolumeChapter]
    episode_count: int | None = None
    starts: list[float]
    basis: str
    sure: bool
    status: Literal["ready", "position", "pending", "fixed"]
    keys: list[str]
    reason: str


class VolumeTransferGroup(Shape):
    transfer_id: str
    title: str
    ready_count: int
    items: list[VolumeCandidate]


class SpecialChecks(Shape):
    title: Literal["match", "none", "mismatch"]
    date: Literal["match", "none", "mismatch"]
    runtime: Literal["match", "none", "mismatch"]


class SpecialCandidate(Shape):
    asset_id: str
    relative: str
    transfer_id: str
    status: Literal["pending"]
    duration_seconds: float
    duration_clock: str
    detected_date: str
    suggested_key: str | None = None
    checks: SpecialChecks
    basis: str
    reason: str
    in_scope: bool


class SpecialTargetOption(Shape):
    key: str
    season: int
    episode: int
    title: str
    date: str
    runtime: int | None = None
    occupied: bool


class MediaReviewOverview(Shape):
    volumes: list[VolumeTransferGroup]
    specials: list[SpecialCandidate]
    s00_targets: list[SpecialTargetOption]
    occupied: list[str]
    token: str


class VolumeConfirmResult(Shape):
    confirmed: int
    episodes: int


# ---- 只补字幕入口 ----


class OpeningLine(Shape):
    start: float = Field(description="这句开始的时间（秒）")
    text: str


class OpeningChoice(Shape):
    id: str
    label: str


class OpeningSide(Shape):
    id: str | None = Field(None, description="读的是 choices 里的哪一份")
    label: str = Field(description="读的是哪份字幕")
    lines: list[OpeningLine]
    message: str = Field(description="读不出对白时的说明")


class SubtitleOpening(Shape):
    """同一集现在的字幕和候选字幕的开头几句。"""

    key: str
    current: OpeningSide
    choices: list[OpeningChoice] = Field(description="这一集现在能读的几份字幕，内封的写明轨号")
    candidate: OpeningSide


class SubtitlePackSearch(Shape):
    """一个来源的字幕包搜索结果。``issues`` 不为空是查询失败，没有条目也没有 ``issues`` 是没找到。"""

    items: list[dict[str, Any]]
    issues: list[dict[str, Any]]
    source: str
    cached: bool = Field(description="结果全部来自缓存，没有向来源发请求")
    elapsed: float = Field(description="这次搜索用的秒数")
    last_success: str | None = Field(None, description="最近一次成功取得结果的时间")


class TimingFile(Shape):
    name: str
    language: str
    managed: bool = Field(description="片库写入、之后没被改动过")


class TimingWindow(Shape):
    segment: Literal["head", "middle", "tail"]
    samples: int = Field(description="这一段能比较的句数")
    before: int = Field(description="现在对得上的句数")
    after: int = Field(description="按当前偏移平移后对得上的句数")
    offset: float | None = Field(None, description="单看这一段量出的偏移")


class TimingSample(Shape):
    segment: Literal["head", "middle", "tail"]
    text: str
    start: float
    end: float
    reference: float | None = None


class TimingCue(Shape):
    text: str
    start: float
    end: float


class EndingBranch(Shape):
    """一段独立片尾，和正片之后的对白换算到它上面的时间。"""

    path: str
    name: str
    language: str
    duration: float
    total: float = Field(description="正片接上这一段片尾的总时长")
    blocked: str = Field(description="不能写入的原因，空字符串为可以")
    cues: list[TimingCue]


class TimingCoverage(Shape):
    state: Literal["tail", "review", "body"]
    text: str


class TimingReference(Shape):
    label: str
    language: str


class SubtitleTiming(Shape):
    """成品旁边的字幕和画面差多少。只是建议，不写文件。"""

    key: str
    video: str
    duration: float
    files: list[TimingFile]
    file: str
    identity: str
    managed: bool
    writes_to: str
    blocked: str = Field(description="不能平移后写回的原因，空字符串为可以")
    cues: int
    first: float
    last: float
    end: float
    coverage: TimingCoverage | None = None
    reference: TimingReference | None = None
    state: Literal["offset", "aligned", "inconsistent", "insufficient", "no_reference"]
    suggested: float | None = None
    offset: float = Field(description="下面的对比所用的偏移，正数是字幕延后")
    message: str
    windows: list[TimingWindow]
    samples: list[TimingSample]
    endings: list[EndingBranch]


class SubtitleOnlyEpisode(Shape):
    key: str
    season: int | None = None
    episode: int | None = None
    title: str
    date: str
    runtime: int | None = None
    in_collection: bool
    in_plex_snapshot: bool
    video_path: str | None = None
    video_relative: str | None = None
    existing_subtitles: list[str]


class SubtitleOnlyVideo(Shape):
    path: str
    relative: str
    matched_key: str | None = None
    existing_subtitles: list[str]
    unplayable_subtitles: list[str] = Field(
        description="播放器打不开、可以照原文修好的外挂字幕：文件头损坏，或 UTF-16 编码"
    )


class SubtitleOnlyDraftItem(Shape):
    id: str
    label: str
    language: str
    preview: list[str]
    hint: str | None = None


class PartSubtitle(Shape):
    name: str
    language: str
    start: float | None = None
    end: float | None = None
    state: Literal["ok", "warn", "conflict"]
    text: str


class PartFit(Shape):
    state: Literal["ok", "warn", "conflict"]
    text: str


class MoviePart(Shape):
    """分段电影的一段。"""

    path: str
    name: str
    duration: float | None = None
    subtitles: list[PartSubtitle]
    satisfied: bool = Field(description="这一段已经有能用的中文字幕")
    suggested: str | None = Field(None, description="建议配的字幕；数量或编号对不上时为空")


class PartOption(Shape):
    id: str
    label: str
    language: str
    start: float | None = None
    end: float | None = None
    preview: list[str]
    fits: dict[str, PartFit] = Field(description="视频路径 → 放到这一段上合不合适")


class MovieParts(Shape):
    segments: list[MoviePart]
    options: list[PartOption]
    note: str = Field(description="候选和段数对不上时的说明")


class MoviePartsWritten(Shape):
    written: list[str]


class SubtitleOnlyOverview(Shape):
    root: str
    work_folder: str
    movie_parts: MovieParts | None = Field(None, description="分段电影的各段，不是分段电影时为空")
    episodes: list[SubtitleOnlyEpisode]
    videos: list[SubtitleOnlyVideo]
    has_draft: bool
    draft_items: list[SubtitleOnlyDraftItem]


class SubtitleOnlyResult(Shape):
    key: str
    video_path: str
    video_relative: str
    subtitle_path: str
    subtitle_relative: str
    language: str
    replaced: bool
    removed: list[str] = Field(description="一起换下的同语言旧字幕，都是片库以前写的")
    kept: list[str] = Field(description="旁边同语言、但不是片库写的字幕，没有改动")
    already_present: bool
    converted_from: str | None = Field(None, description="写入前按原文转成了 UTF-8，这里是原来的编码")
    repaired_head: bool = Field(description="原文件的文件头损坏，写入前只修了文件头")


class SubtitleExported(Shape):
    subtitle_relative: str


class SubtitleRepaired(Shape):
    subtitle_relative: str
    backup: str = Field(description="修复前的原件存在哪里")
    converted_from: str | None = None
    repaired_head: bool


# ---- 按集重新关联成品 & 移除下载前后保留预览 ----


class RelinkVideoInfo(Shape):
    path: str
    name: str
    container: str
    exists: bool
    size: int
    duration: float | None = None
    resolution: str
    video: str
    audio: list[str]
    subtitles: list[str]
    subtitle_languages: list[str]
    probe_error: str | None = None


class RelinkCurrentInfo(RelinkVideoInfo):
    version_id: str | None = None
    tier: str
    hardsub_confirmed: bool


class RelinkCandidate(RelinkVideoInfo):
    via_plex: bool
    tier: str
    release_group: str
    container_changed: bool
    needs_hardsub_confirm: bool


class EpisodeRelinkOverview(Shape):
    collection_id: str
    key: str
    title: str
    current: RelinkCurrentInfo
    candidates: list[RelinkCandidate]
    multiple_candidates: bool
    message: str


class EpisodeRelinkResult(Shape):
    collection_id: str
    key: str
    old_path: str
    new_path: str
    version_id: str
    hardsub_confirmed: bool
    kept_candidates: list[str]
    message: str


class TransferRemovalPreview(Shape):
    transfer_id: str
    title: str
    can_remove: bool
    blocked_reason: str
    cloud_kept: list[str]
    cloud_removed: list[str]
    local_kept: list[str]
    local_removed: list[str]
    summary: str


# ---- 错季改号预览与执行 ----


class SeasonRemapVideo(Shape):
    from_key: str
    to_key: str
    from_path: str
    to_path: str
    title: str
    date: str
    conflict: str


class SeasonRemapSubtitle(Shape):
    from_key: str
    to_key: str
    from_path: str
    to_path: str
    video_name: str
    language: str
    conflict: str


class SeasonRemapOther(Shape):
    path: str
    name: str
    reason: str


class SeasonRemapWatchHistory(Shape):
    policy: str
    watched_count: int
    summary: str
    note: str


class SeasonRemapPreview(Shape):
    unit_id: str
    title: str
    plex_season: int
    target_season: int
    source_season_date: str
    target_season_date: str
    target_season_title: str
    sample_filenames: list[str]
    videos: list[SeasonRemapVideo]
    subtitles: list[SeasonRemapSubtitle]
    kept_others: list[SeasonRemapOther]
    target_missing: list[str]
    source_missing: list[str]
    watch_history: SeasonRemapWatchHistory
    numbering_note: str = Field("", description="目标集号是怎么推算的；沿用原集号时为空")
    conflicts: list[str]
    can_apply: bool
    preview_token: str


class ReorgMove(Shape):
    from_path: str
    to_path: str


class SeasonRemapApplyResult(Shape):
    batch_id: str
    moved: int
    moves: list[ReorgMove]
    plex_season: int
    target_season: int
    kept_others_count: int
    target_missing: list[str]
    source_missing: list[str]
    watch_history: SeasonRemapWatchHistory
    message: str


# ---- 特别篇/剧集视频与字幕分开改名及重新配对 ----


class PairingDialogueSample(Shape):
    start: float
    end: float
    text: str


class PairingAvailableKey(Shape):
    key: str
    title: str
    date: str


class PairingVideoItem(Shape):
    path: str
    name: str
    current_key: str
    plex_path: str
    duration: float | None = None
    title: str


class PairingSubtitleItem(Shape):
    path: str
    name: str
    size: int
    language: str
    end_seconds: float | None = None
    sample_lines: list[PairingDialogueSample]
    current_key: str
    video_name: str


class InventoryPairingOverview(Shape):
    unit_id: str
    collection_id: str | None = Field(None, description="这些视频登记在哪张片单；还没认领时为空")
    title: str
    season: int
    default_order: str | None = None
    plex_order: str | None = None
    group_has_specials: bool | None = None
    ordering_note: str | None = None
    available_keys: list[PairingAvailableKey]
    videos: list[PairingVideoItem]
    subtitles: list[PairingSubtitleItem]


class PairingMove(Shape):
    from_key: str
    to_key: str
    from_path: str
    to_path: str
    changed: bool
    language: str | None = None


class PairingTimeline(Shape):
    key: str
    title: str
    video_from_key: str
    video_name: str
    video_target_name: str
    video_duration: float | None = None
    subtitle_from_key: str
    subtitle_name: str
    subtitle_end_seconds: float | None = None
    duration_diff: float | None = None
    fits_video: bool | None = None
    sample_lines: list[PairingDialogueSample]
    subtitles_count: int


class InventoryPairingPreview(Shape):
    unit_id: str
    collection_id: str | None = Field(None, description="改动会同步到这张片单；还没认领时为空")
    watch_note: str = Field("", description="Plex 播放记录会怎样；没有影响时为空")
    root: str = Field("", description="文件所在的媒体库目录")
    title: str
    season: int
    mode: Literal["rename_only", "re_pair"]
    video_moves: list[PairingMove]
    subtitle_moves: list[PairingMove]
    timelines: list[PairingTimeline]
    unpaired_subtitles: list[str] = Field(
        default_factory=list, description="改名后不再和任何视频同名的字幕，应用前要单独确认"
    )
    conflicts: list[str]
    can_apply: bool
    subtitle_content_untouched: bool
    preview_token: str


class InventoryPairingApplyResult(Shape):
    batch_id: str
    moved: int
    moves: list[ReorgMove]
    mode: Literal["rename_only", "re_pair"]
    timelines: list[PairingTimeline]
    subtitle_content_untouched: bool
    message: str


class InventoryReorgUndoResult(Shape):
    batch_id: str
    restored: int
    moves: list[ReorgMove]
    message: str


# ---- 片源版本特征与发行清单只读比对 ----


class EditionFilenameTags(Shape):
    source_tier: str
    audio_tags: list[str]
    subtitle_tags: list[str]
    release_group: str


class EditionExternalSubtitle(Shape):
    path: str
    name: str
    language: str
    size: int


class EditionContainerTracks(Shape):
    exists: bool
    size: int
    video: str
    audio: list[str]
    audio_codecs: list[str]
    embedded_subtitles: list[str]
    probe_error: str | None = None
    external_subtitles: list[EditionExternalSubtitle]


class EditionHistoryEntry(Shape):
    tier: str
    release_group: str
    transfer_id: str
    transfer_title: str
    source: str
    state: str


class EditionFileComparison(Shape):
    kind: Literal["video", "subtitle"]
    local_name: str
    local_path: str
    local_size: int | None = None
    manifest_name: str
    manifest_size: int | None = None
    matched: bool
    reason: str
    key: str | None = None
    manifest_episode: int | None = None


class EditionEpisodeRow(Shape):
    key: str
    episode: int | None = None
    manifest_episode: int | None = None
    path: str
    filename_tags: EditionFilenameTags
    container_tracks: EditionContainerTracks
    ledger_history: list[EditionHistoryEntry]
    tag_mismatch_reasons: list[str]
    manifest_files: list[EditionFileComparison]


class EditionAvailableTransfer(Shape):
    transfer_id: str
    title: str
    tier: str
    file_count: int


class EditionCompareSummary(Shape):
    total_episodes: int
    filename_vs_container_mismatches: int
    total_compared_files: int
    matched_files: int
    matched_videos: int
    matched_subtitles: int
    mismatched_count: int
    likely_same_edition: bool


class EditionCompareReport(Shape):
    collection_id: str
    read_only: bool
    advisory_only: bool
    auto_action: Literal["none"]
    release_title: str
    offset_applied: int
    available_transfers: list[EditionAvailableTransfer]
    summary: EditionCompareSummary
    mismatched_files: list[EditionFileComparison]
    episodes: list[EditionEpisodeRow]
    advisory: str


class Operation(Shape):
    name: str = Field(description="稳定的接口名称，等于 OpenAPI 的 operationId")
    method: str
    path: str
    group: str
    effect: Literal["read", "write", "destructive"] = Field(description="影响程度，含义见 effects")
    access: Literal["read", "operate", "full", "login"] = Field(
        description="需要的访问令牌档位；login 只能登录网页操作"
    )
    summary: str


class OperationIndex(Shape):
    guide: str = Field(description="调用说明：认证、常用流程、排队与重试、出错")
    scope: Literal["read", "operate", "full", "login"] = Field(
        description="当前凭据的档位，用密码登录时是 login"
    )
    groups: dict[str, str]
    effects: dict[str, str]
    items: list[Operation]


class OperationDetail(Shape):
    name: str
    method: str
    path: str
    operation: dict[str, Any] = Field(description="这个接口在 OpenAPI 里的定义")
    schemas: dict[str, Any] = Field(description="定义里引用到的模型")


class AccessToken(Shape):
    id: str
    name: str
    scope: Literal["read", "operate", "full"]
    hint: str = Field(description="令牌的最后四个字符，用来辨认")
    created: float
    expires: float | None = Field(None, description="到期时间，不过期时为空")
    last_used: float | None = Field(None, description="最近使用的大致时间，误差在一小时内")


class AccessTokenList(Shape):
    items: list[AccessToken]


class AccessTokenCreated(Shape):
    token: str = Field(description="令牌明文，只返回这一次")
    item: AccessToken
