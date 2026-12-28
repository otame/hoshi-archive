"""接口目录：每个接口的稳定名称、分组、影响程度和一句说明，供脚本和 AI agent 调用。

``install()`` 把这张表写进 OpenAPI（operationId、tags、summary、``x-hoshi-effect``），
并提供 GET /api/operations：完整的 OpenAPI 有几百 KB，agent 先读这份目录，再按名称取
单个接口的参数。

新增接口要在 ``OPERATIONS`` 里加一行，tests/test_api_contract.py 会检查有没有漏。名称当作
对外契约，改函数名或路径时不要跟着改。
"""

from typing import Literal

from fastapi import HTTPException, Query, Request
from fastapi.openapi.utils import get_openapi
from starlette.routing import compile_path

from .schemas.base import returns
from .schemas.responses import OperationDetail, OperationIndex

READ, WRITE, DESTRUCTIVE = "read", "write", "destructive"

EFFECTS = {
    READ: "不改动片库、下载和文件；可能访问外部网站，或保存搜索结果、预览草稿",
    WRITE: "改动设置、片单或下载任务，或安排后台任务；开了自动入库、洗版时，后台随后可能写入媒体库",
    DESTRUCTIVE: "会写入、移动、改名、替换或删除文件，或丢弃无法取回的记录、凭据，或重启服务；调用前先征得用户同意",
}

# 访问令牌的三档，以及只能由管理员登录后操作的一档。后一档包含前一档。
OPERATE, FULL, LOGIN = "operate", "full", "login"
_RANK = {READ: 0, OPERATE: 1, FULL: 2, LOGIN: 3}
ACCESS_LABELS = {READ: "只读", OPERATE: "可操作", FULL: "完全控制", LOGIN: "管理员登录"}
_BY_EFFECT = {READ: READ, WRITE: OPERATE, DESTRUCTIVE: FULL}
# 光看影响程度不够的几个。改设置能让后台自动删改文件；带草稿的连通性测试会把已保存的密钥
# 发给调用方指定的地址，所以和保存设置一样要完全控制。
_ACCESS = {
    **dict.fromkeys(("change_password", "list_tokens", "create_token", "revoke_token"), LOGIN),
    **dict.fromkeys(
        (
            "update_settings", "test_connection", "test_sites", "set_catalog_refresh_interval",
            "cancel_update", "get_plex_webhook",
            "save_openlist", "test_openlist", "save_baidu_connection", "test_baidu_connection",
            "connect_u2", "get_u2_captcha", "test_u2",
        ),
        FULL,
    ),
    "preview_subscription": OPERATE,  # 会去读调用方给的任意订阅地址。
}
# 不写进 OpenAPI 的只读接口。
_UNLISTED_READS = {"/api/docs", "/api/health/scheduling"}

GROUPS = {
    "system": "服务状态、活动日志与接口目录",
    "auth": "登录与会话",
    "settings": "设置与连通性测试",
    "update": "应用更新",
    "catalog": "找作品：搜索、海报墙、集数与图片",
    "collections": "片单：创建、查看、暂停与删除",
    "search": "找片源",
    "transfers": "下载任务",
    "library": "核对与入库",
    "subtitles": "字幕",
    "tracking": "追番订阅",
    "upgrade": "洗版",
    "plex": "Plex 同步与认领",
    "cloud": "网盘与站点账号",
}

GUIDE = """\
认证：在请求头带上访问令牌：Authorization: Bearer hoshi_…。令牌由用户在「设置 → 账户管理」创建，分只读（read）、\
可操作（operate）、完全控制（full）三档。scope 是当前凭据的档位，每个接口的 access 是它需要的档位，login 表示只能由用户\
登录网页操作。档位不够时返回 403 和 TOKEN_SCOPE，请告诉用户需要哪一档，不要换别的接口绕过。
常用流程：search_works 找作品 → list_work_episodes 取集号 → create_collection 建片单 → \
create_search 找片源 → create_transfer 下载 → get_collection 看进度 → create_plan 预览入库 → \
apply_plan 确认。对同一作品和范围重复 create_collection 会返回原来的片单。
影响程度：先看 effect。destructive 的操作先向用户说明会影响什么；有对应 preview、inspect 接口的先调用它，\
再把返回的版本号或 token 原样带回确认接口。
节省篇幅：list_collections、get_collection、create_plan 支持 fields，只取要用的字段，例如 \
fields=id,state,progress,report.issues。
排队与重试：create_plan 返回 202，或 apply_plan 的响应里有 queued 时，用其中的 task 调 get_plan_task，\
按 retry_after 秒数等待。create_transfer 和 download_from_work_search 带上 Idempotency-Key 请求头，\
超时后用同一个键重试不会重复下载。
出错：detail 是中文说明（少数下载接口是含 code、message 的对象）。能区分的原因在顶层 code，例如 \
INACTIVE（先 resume_collection）、PLAN_STALE（重新 create_plan）；没有 code 时按 HTTP 状态码处理。\
"""

# "方法 路径": (名称, 分组, 影响程度, 说明)
OPERATIONS = {
    # 服务状态
    "GET /api/operations": ("list_operations", "system", READ, "接口目录和调用说明"),
    "GET /api/operations/{name}": ("get_operation", "system", READ, "单个接口的参数和请求体"),
    "GET /api/health": ("get_health", "system", READ, "服务版本、模式和后台任务状态"),
    "GET /api/activity": ("list_activity", "system", READ, "活动日志，支持按关键动态、分类、待处理状态和片单筛选，新的在前"),
    "GET /api/pending": ("list_pending", "system", READ, "现在等人处理的事：订阅出错、片单卡住、洗版没换完、外部服务连不上"),
    # 登录
    "GET /api/auth/session": ("get_session", "auth", READ, "是否需要登录、当前是否已登录"),
    "POST /api/auth/login": ("login", "auth", WRITE, "用管理员密码登录，返回会话 Cookie"),
    "POST /api/auth/logout": ("logout", "auth", WRITE, "退出当前会话"),
    "POST /api/auth/password": (
        "change_password", "auth", DESTRUCTIVE, "修改管理员密码，其他会话全部失效",
    ),
    "GET /api/auth/tokens": ("list_tokens", "auth", READ, "访问令牌的名称、权限和最近使用时间"),
    "POST /api/auth/tokens": ("create_token", "auth", WRITE, "创建访问令牌，明文只返回一次"),
    "DELETE /api/auth/tokens/{ident}": (
        "revoke_token", "auth", DESTRUCTIVE, "撤销访问令牌，立即失效",
    ),
    "GET /api/auth/wallpapers": ("list_login_wallpapers", "auth", READ, "登录页的海报"),
    # 设置
    "GET /api/settings": ("get_settings", "settings", READ, "当前设置，密钥只显示是否已填"),
    "PUT /api/settings": ("update_settings", "settings", WRITE, "保存设置，只改请求里给出的字段"),
    "POST /api/settings/naming-preview": (
        "preview_naming", "settings", READ, "按命名模板给出示例文件名",
    ),
    "POST /api/settings/test": (
        "test_connection", "settings", READ, "测试一项服务能否连通，可带未保存的设置",
    ),
    "POST /api/settings/test-sites": ("test_sites", "settings", READ, "测试各站点能否连通"),
    # 应用更新
    "GET /api/updates": ("get_update_status", "update", READ, "更新状态和可用版本"),
    "POST /api/updates/check": ("check_updates", "update", READ, "立即检查新版本"),
    "POST /api/updates/install": (
        "install_update", "update", DESTRUCTIVE, "安装指定版本，完成时重启服务",
    ),
    "POST /api/updates/cancel": ("cancel_update", "update", WRITE, "取消等待中的更新"),
    # 找作品
    "GET /api/works": ("search_works", "catalog", READ, "按名称在 TMDB 或 TVDB 搜索作品"),
    "GET /api/works/{provider}/{kind}/{source_id}/episodes": (
        "list_work_episodes", "catalog", READ, "作品的分集和集号",
    ),
    "GET /api/works/{provider}/{kind}/{source_id}/episode-groups": (
        "list_episode_groups", "catalog", READ, "作品可选的剧集组集序",
    ),
    "GET /api/works/{provider}/{kind}/{source_id}/artwork": (
        "get_work_artwork", "catalog", READ, "作品的标题 Logo 和横幅图候选",
    ),
    "PUT /api/works/{provider}/{kind}/{source_id}/artwork": (
        "set_work_artwork", "catalog", WRITE, "选定作品的标题 Logo 或横幅图",
    ),
    "POST /api/artwork/custom": ("upload_artwork", "catalog", WRITE, "上传自定义图片"),
    "GET /api/artwork/custom/{name}": ("get_custom_artwork", "catalog", READ, "读取上传的图片"),
    "GET /api/spotlight": ("get_spotlight", "catalog", READ, "首页精选和片架"),
    "GET /api/discovery": ("list_discovery", "catalog", READ, "按年份、月份和评分筛选动画条目"),
    "GET /api/discovery/airing": ("list_airing", "catalog", READ, "当季在播的条目"),
    "GET /api/discovery/{subject_id}": (
        "get_subject", "catalog", READ, "一个 Bangumi 条目的详情",
    ),
    "PUT /api/discovery/{subject_id}/favorite": (
        "set_favorite", "catalog", WRITE, "收藏或取消收藏条目",
    ),
    "PUT /api/discovery/{subject_id}/source-tier": (
        "set_source_tier", "catalog", WRITE, "手动标注条目的片源",
    ),
    "GET /api/discovery/{subject_id}/matches": (
        "list_subject_matches", "catalog", READ, "条目对应的 TMDB 或 TVDB 作品候选",
    ),
    "PUT /api/discovery/{subject_id}/matches": (
        "decide_subject_match", "catalog", WRITE, "确认或排除条目与作品的对应关系",
    ),
    "GET /api/catalog-refresh": ("get_catalog_refresh", "catalog", READ, "海报墙的更新状态"),
    "PUT /api/catalog-refresh": (
        "set_catalog_refresh_interval", "catalog", WRITE, "设置海报墙的更新间隔",
    ),
    "POST /api/catalog-refresh": ("refresh_catalog", "catalog", WRITE, "立即更新海报墙"),
    "GET /api/bangumi/status": ("get_bangumi_status", "catalog", READ, "Bangumi 收藏同步状态"),
    "POST /api/bangumi/sync": ("sync_bangumi", "catalog", WRITE, "立即同步 Bangumi 收藏"),
    # 片单
    "GET /api/collections": ("list_collections", "collections", READ, "全部片单，不含逐集明细"),
    "POST /api/collections": ("create_collection", "collections", WRITE, "按作品和集号创建片单"),
    "GET /api/collections/scopes": (
        "find_collections_for_work", "collections", READ, "某部作品已有的片单和目标集",
    ),
    "GET /api/collections/{cid}": (
        "get_collection", "collections", READ, "片单详情：逐集状态、问题、下载和历史",
    ),
    "POST /api/collections/{cid}/refresh": (
        "refresh_collection", "collections", WRITE, "立即检查这张片单并返回详情",
    ),
    "POST /api/collections/{cid}/retry": (
        "retry_collection", "collections", WRITE, "安排重新检查下载、字幕和入库进度",
    ),
    "POST /api/collections/{cid}/pause": ("pause_collection", "collections", WRITE, "暂停片单和下载"),
    "POST /api/collections/{cid}/resume": (
        "resume_collection", "collections", WRITE, "继续已暂停或已停止跟踪的片单",
    ),
    "POST /api/collections/{cid}/cancel": (
        "cancel_collection", "collections", WRITE, "停止跟踪片单，记录和文件都保留",
    ),
    "DELETE /api/collections/{cid}": (
        "delete_collection", "collections", DESTRUCTIVE, "删除片单，保留磁盘上的文件",
    ),
    "GET /api/collections/{cid}/archive-scope": (
        "get_archive_scope", "collections", READ, "可以加进片单的其他季和待核对范围",
    ),
    "POST /api/collections/{cid}/archive-scope": (
        "expand_archive_scope", "collections", WRITE, "扩大片单的收藏范围",
    ),
    "POST /api/collections/{cid}/compare-order": (
        "compare_episode_order", "collections", READ, "对照换来源或集序后集号怎么变，不保存",
    ),
    "GET /api/collections/{cid}/films": (
        "list_other_films", "collections", READ, "下载里夹带的其他电影",
    ),
    "POST /api/collections/{cid}/films": (
        "share_film", "collections", WRITE, "把夹带的电影归到它自己的片单",
    ),
    # 找片源
    "POST /api/collections/{cid}/searches": (
        "create_search", "search", READ, "为片单搜索片源",
    ),
    "POST /api/work-searches": ("create_work_search", "search", READ, "建片单之前先搜索片源"),
    "GET /api/searches/{sid}": ("get_search", "search", READ, "搜索结果和各来源的状态"),
    "POST /api/searches/{sid}/more": ("load_more_results", "search", READ, "载入某个来源的更多结果"),
    # 下载
    "GET /api/collections/{cid}/transfers": ("list_transfers", "transfers", READ, "片单的下载任务"),
    "POST /api/collections/{cid}/transfers": (
        "create_transfer", "transfers", WRITE, "下载选定的发行包，或导入磁力、种子",
    ),
    "POST /api/collections/{cid}/transfers/inspect": (
        "inspect_transfer", "transfers", READ, "下载前核对种子里的文件对应哪些集",
    ),
    "POST /api/searches/{sid}/web-download": (
        "download_web_release", "transfers", WRITE, "下载搜索结果里的 WEB 发行",
    ),
    "POST /api/work-searches/{sid}/download": (
        "download_from_work_search", "transfers", WRITE, "从作品搜索结果下载，同时创建片单",
    ),
    "POST /api/work-transfers": (
        "import_work_transfer", "transfers", WRITE, "导入磁力或种子，同时创建片单",
    ),
    "POST /api/work-transfers/inspect": (
        "inspect_work_transfer", "transfers", READ, "建片单之前核对种子里的文件",
    ),
    "POST /api/collections/{cid}/transfers/{tid}/manifest": (
        "fetch_transfer_manifest", "transfers", WRITE, "磁力取不到文件清单时，从同一发行的种子补上",
    ),
    "POST /api/collections/{cid}/transfers/{tid}/confirm-season": (
        "confirm_season_pack", "transfers", WRITE, "核对文件后确认整季包",
    ),
    "POST /api/collections/{cid}/transfers/{tid}/reconcile": (
        "reconcile_transfer", "transfers", WRITE, "和下载器核对任务，可确认重新提交",
    ),
    "GET /api/collections/{cid}/transfers/{tid}/removal-preview": (
        "preview_transfer_removal", "transfers", READ, "移除下载会保留、删除哪些文件",
    ),
    "DELETE /api/collections/{cid}/transfers/{tid}": (
        "remove_transfer", "transfers", DESTRUCTIVE, "移除一个下载任务和它下载的文件",
    ),
    "POST /api/collections/{cid}/transfers/remove": (
        "remove_transfers", "transfers", DESTRUCTIVE, "批量移除下载任务和下载的文件",
    ),
    "POST /api/collections/{cid}/transfers/boost": (
        "boost_transfers", "transfers", WRITE, "用 115 加速这张片单里选定的下载",
    ),
    "POST /api/cloud-boost": ("boost_collections", "transfers", WRITE, "用 115 加速多张片单的下载"),
    "POST /api/collections/{cid}/transfers/{tid}/openlist": (
        "control_cloud_transfer", "transfers", WRITE, "开始、重试、取消 115 加速，或换回 qB 下载",
    ),
    "POST /api/source-cleanup/preview": (
        "preview_source_cleanup", "transfers", READ, "清理下载源文件会删除哪些文件",
    ),
    "POST /api/source-cleanup": (
        "run_source_cleanup", "transfers", DESTRUCTIVE, "停止做种并删除预览过的下载源文件",
    ),
    # 核对与入库
    "POST /api/collections/{cid}/plans": (
        "create_plan", "library", READ, "生成入库预览，不写媒体库；繁忙时返回 202 和任务号",
    ),
    "GET /api/collections/{cid}/plans/{task}": (
        "get_plan_task", "library", READ, "排队中的入库预览或确认进行到哪一步",
    ),
    "POST /api/plans/{pid}/apply": (
        "apply_plan", "library", DESTRUCTIVE, "按预览的版本确认入库，写入媒体库并替换列出的旧文件",
    ),
    "GET /api/collections/{cid}/issues": ("list_issues", "library", READ, "片单待处理的问题"),
    "POST /api/issues/{issue_id}/resolve": (
        "resolve_issue", "library", DESTRUCTIVE,
        "处理片单问题；replace_*、remove_extras 等动作会让旧文件被换掉或移除",
    ),
    "GET /api/collections/{cid}/conflicts": (
        "list_conflicts", "library", READ, "媒体库里占着位置的文件和新文件的对比",
    ),
    "GET /api/collections/{cid}/duplicates": ("list_duplicates", "library", READ, "重复的成品文件"),
    "GET /api/collections/{cid}/edition-compare": (
        "compare_edition", "library", READ, "核对库内文件与下载清单是否同一版本",
    ),
    "POST /api/collections/{cid}/edition-compare": (
        "compare_edition_manifest", "library", READ, "按提供的文件清单核对库内版本",
    ),
    "POST /api/collections/{cid}/media-check": (
        "check_media", "library", READ, "检查成品文件是否完好，可指定集",
    ),
    "GET /api/collections/{cid}/media-review": (
        "get_media_review", "library", READ, "合并视频和特别篇的待核对项",
    ),
    "POST /api/collections/{cid}/media-review/volumes": (
        "confirm_merged_volumes", "library", WRITE, "确认合并视频对应的集号范围",
    ),
    "GET /api/collections/{cid}/episodes/{key}/relink": (
        "list_relink_candidates", "library", READ, "某一集换了文件后，可以重新登记的候选",
    ),
    "POST /api/collections/{cid}/episodes/{key}/relink": (
        "relink_episode", "library", WRITE, "把某一集的登记改到新的文件，不动文件本身",
    ),
    "GET /api/collections/{cid}/audio-tracks": (
        "list_audio_tracks", "library", READ, "某一集各条音轨的语言",
    ),
    "GET /api/collections/{cid}/audio-tracks/clip": (
        "get_audio_clip", "library", READ, "音轨里的几秒声音（WAV）",
    ),
    "POST /api/collections/{cid}/audio-tracks/note": (
        "annotate_audio_track", "library", WRITE, "记下音轨语言，只存备注",
    ),
    # 字幕
    "POST /api/collections/{cid}/subtitle-inputs": (
        "add_subtitle", "subtitles", WRITE, "给片单上传单份字幕，或搜索字幕论坛",
    ),
    "GET /api/collections/{cid}/subtitles/{candidate_id}/preview": (
        "preview_subtitle", "subtitles", READ, "一份候选字幕的开头几句",
    ),
    "GET /api/collections/{cid}/subtitle-packs": (
        "search_subtitle_packs", "subtitles", READ, "搜索整季字幕包",
    ),
    "POST /api/collections/{cid}/subtitle-packs/auto": (
        "autofill_subtitles", "subtitles", WRITE, "后台自动找一次整季字幕包",
    ),
    "POST /api/collections/{cid}/subtitle-packs/preview": (
        "create_subtitle_pack_preview", "subtitles", READ, "解开字幕包并逐集匹配，存成预览草稿",
    ),
    "GET /api/collections/{cid}/subtitle-packs/preview": (
        "get_subtitle_pack_preview", "subtitles", READ, "当前的整季字幕预览草稿",
    ),
    "GET /api/collections/{cid}/subtitle-packs/opening": (
        "compare_subtitle_opening", "subtitles", READ, "对照某一集现有字幕和预览字幕的开头几句",
    ),
    "POST /api/collections/{cid}/subtitle-packs/confirm": (
        "confirm_subtitle_pack", "subtitles", DESTRUCTIVE, "确认整季字幕，入库时写入并可能换掉旧字幕",
    ),
    "GET /api/collections/{cid}/subtitle-timing": (
        "preview_subtitle_timing", "subtitles", READ, "字幕和画面差多少，以及建议的偏移",
    ),
    "GET /api/collections/{cid}/subtitle-timing/frame": (
        "get_video_frame", "subtitles", READ, "视频某个时间的画面（JPEG）",
    ),
    "POST /api/collections/{cid}/subtitle-timing": (
        "apply_subtitle_timing", "subtitles", DESTRUCTIVE, "按确认的偏移改写字幕，或另写一份片尾字幕",
    ),
    "GET /api/collections/{cid}/subtitle-only": (
        "list_subtitle_only_targets", "subtitles", READ, "媒体库里可以单独补字幕的视频",
    ),
    "POST /api/collections/{cid}/subtitle-only": (
        "write_subtitle", "subtitles", DESTRUCTIVE, "把一份字幕直接写到媒体库视频旁，可选择覆盖",
    ),
    "POST /api/collections/{cid}/subtitle-only/parts": (
        "write_movie_part_subtitles", "subtitles", DESTRUCTIVE, "给分段电影的各段写字幕，可选择覆盖",
    ),
    "POST /api/collections/{cid}/subtitle-only/export": (
        "export_embedded_subtitle", "subtitles", DESTRUCTIVE, "把内封字幕轨另存到媒体库视频旁",
    ),
    "POST /api/collections/{cid}/subtitle-only/repair": (
        "repair_subtitle", "subtitles", DESTRUCTIVE, "原位修复打不开的外挂字幕，原件先备份",
    ),
    # 追番
    "GET /api/tracking/dashboard": ("get_tracking_dashboard", "tracking", READ, "每周放送表和新到的集"),
    "GET /api/tracking/season-end": ("get_season_end", "tracking", READ, "各部追番的季度完结处理安排"),
    "GET /api/tracking/mikan/search": ("search_mikan", "tracking", READ, "在 Mikan 搜索番组"),
    "GET /api/tracking/mikan/{bangumi_id}/subgroups": (
        "list_mikan_subgroups", "tracking", READ, "Mikan 番组下的字幕组",
    ),
    "GET /api/tracking/mikan/{bangumi_id}/subgroups/{subgroup_id}": (
        "list_mikan_releases", "tracking", READ, "字幕组在 Mikan 发布的条目",
    ),
    "POST /api/subscriptions/preview": (
        "preview_subscription", "tracking", READ, "按订阅规则预览会下载哪些条目",
    ),
    "POST /api/subscriptions": (
        "create_subscription", "tracking", WRITE, "创建追番订阅和片单，之后自动下载新集",
    ),
    "GET /api/collections/{cid}/subscription": (
        "get_subscription", "tracking", READ, "片单的订阅规则和抓取记录",
    ),
    "PUT /api/collections/{cid}/subscription": (
        "update_subscription", "tracking", WRITE, "修改片单的订阅规则",
    ),
    "DELETE /api/collections/{cid}/subscription": (
        "delete_subscription", "tracking", DESTRUCTIVE, "取消订阅，删掉规则和抓取记录，片单保留",
    ),
    "POST /api/collections/{cid}/subscription/poll": (
        "poll_subscription", "tracking", WRITE, "立即检查订阅源，命中的新集会开始下载",
    ),
    "POST /api/tracking/poll-all": (
        "poll_all_subscriptions", "tracking", WRITE, "立即检查全部订阅源，命中的新集会开始下载",
    ),
    "POST /api/demo/tracking/advance": (
        "advance_demo_tracking", "tracking", WRITE, "仅离线测试环境：推进时钟或放出新集",
    ),
    # 洗版
    "GET /api/upgrade": ("get_upgrade_overview", "upgrade", READ, "洗版的等待、下载和待处理数量"),
    "POST /api/upgrade/scan": (
        "scan_upgrades", "upgrade", WRITE, "立即为全部片单找更好的版本，找到会开始下载",
    ),
    "PUT /api/collections/{cid}/upgrade": (
        "set_collection_upgrade", "upgrade", WRITE, "开关这张片单的自动洗版",
    ),
    "POST /api/collections/{cid}/upgrade/check": (
        "check_collection_upgrade", "upgrade", WRITE, "立即为这张片单找更好的版本，找到会开始下载",
    ),
    # Plex
    "GET /api/plex/status": ("get_plex_status", "plex", READ, "Plex 连接和同步状态"),
    "POST /api/plex/sync": ("sync_plex", "plex", WRITE, "立即重新读取 Plex 媒体库"),
    "GET /api/plex/webhook": ("get_plex_webhook", "plex", READ, "Plex 通知地址（含密钥）和最近一次通知"),
    "POST /api/plex/webhook/rotate": (
        "rotate_plex_webhook", "plex", DESTRUCTIVE, "更换 Plex 通知地址，旧地址立即失效",
    ),
    "POST /api/plex/webhook/{secret}": (
        "receive_plex_webhook", "plex", WRITE, "由 Plex 调用的通知地址",
    ),
    "GET /api/plex/import": ("list_plex_import", "plex", READ, "Plex 里可以认领的作品"),
    "POST /api/plex/import": ("start_plex_import", "plex", WRITE, "认领选定的作品，为它们建片单"),
    "POST /api/plex/import/refresh": (
        "refresh_plex_import", "plex", WRITE, "后台刷新可认领的作品清单",
    ),
    "GET /api/plex/import/job": ("get_plex_import_job", "plex", READ, "认领进度"),
    "POST /api/plex/import/season-remap/preview": (
        "preview_season_remap", "plex", READ, "预览把错季的文件改到另一季",
    ),
    "POST /api/plex/import/season-remap/apply": (
        "apply_season_remap", "plex", DESTRUCTIVE, "按预览移动并改名错季的文件",
    ),
    "GET /api/plex/import/pairing": ("get_pairing", "plex", READ, "库存视频和外挂字幕的集号对照"),
    "POST /api/plex/import/pairing/preview": (
        "preview_pairing", "plex", READ, "预览改名或重新配对后的结果",
    ),
    "POST /api/plex/import/pairing/apply": (
        "apply_pairing", "plex", DESTRUCTIVE, "按预览给视频和字幕改名，返回可撤销的批次号",
    ),
    "POST /api/plex/import/pairing/undo": (
        "undo_pairing", "plex", DESTRUCTIVE, "撤销一批改名，把文件移回原路径",
    ),
    "GET /api/plex/import/other-videos": (
        "scan_other_videos", "plex", READ, "扫描 Other 目录里没被 Plex 引用的视频",
    ),
    "DELETE /api/plex/import/other-videos": (
        "cancel_other_videos_scan", "plex", READ, "取消正在进行的 Other 目录扫描",
    ),
    "POST /api/plex/import/other-videos/preview": (
        "preview_other_videos", "plex", READ, "预览把 Other 目录里的视频移入目标库",
    ),
    "POST /api/plex/import/other-videos/apply": (
        "apply_other_videos", "plex", DESTRUCTIVE, "按预览把视频和字幕移入目标库",
    ),
    # 网盘与站点账号
    "GET /api/openlist": ("get_openlist", "cloud", READ, "115 · OpenList 的连接状态"),
    "PUT /api/openlist": ("save_openlist", "cloud", WRITE, "保存 115 · OpenList 连接"),
    "POST /api/openlist/test": ("test_openlist", "cloud", READ, "测试 115 · OpenList 连接，不保存"),
    "DELETE /api/openlist": (
        "disconnect_openlist", "cloud", DESTRUCTIVE, "断开 115 · OpenList，清除保存的凭据",
    ),
    "GET /api/baidu/connection": ("get_baidu_connection", "cloud", READ, "百度网盘的连接状态"),
    "PUT /api/baidu/connection": ("save_baidu_connection", "cloud", WRITE, "保存百度网盘连接"),
    "POST /api/baidu/connection/test": (
        "test_baidu_connection", "cloud", READ, "测试百度网盘连接，不保存",
    ),
    "DELETE /api/baidu/connection": (
        "disconnect_baidu", "cloud", DESTRUCTIVE, "断开百度网盘，清除保存的凭据",
    ),
    "GET /api/collections/{cid}/baidu": ("list_baidu_jobs", "cloud", READ, "片单的百度网盘任务"),
    "GET /api/collections/{cid}/baidu/files": ("list_baidu_files", "cloud", READ, "浏览百度网盘目录"),
    "POST /api/collections/{cid}/baidu": (
        "create_baidu_job", "cloud", WRITE, "从百度网盘导入文件到片单",
    ),
    "DELETE /api/collections/{cid}/baidu/{ident}": (
        "stop_baidu_job", "cloud", WRITE, "停止百度网盘任务，保留已导入的文件",
    ),
    "POST /api/collections/{cid}/baidu/{ident}/preview": (
        "preview_baidu_subtitles", "cloud", READ, "用导入的字幕包生成整季字幕预览",
    ),
    "GET /api/u2": ("get_u2", "cloud", READ, "U2 登录状态"),
    "PUT /api/u2": ("connect_u2", "cloud", WRITE, "登录 U2"),
    "POST /api/u2/captcha": ("get_u2_captcha", "cloud", READ, "取 U2 登录验证码"),
    "POST /api/u2/test": ("test_u2", "cloud", READ, "测试 U2 登录是否有效"),
    "DELETE /api/u2": ("disconnect_u2", "cloud", DESTRUCTIVE, "退出 U2，清除保存的登录信息"),
}

_IDEMPOTENT = {"create_transfer", "download_from_work_search"}
_IDEMPOTENCY_HEADER = {
    "name": "Idempotency-Key",
    "in": "header",
    "required": False,
    "schema": {"type": "string", "maxLength": 200},
    "description": "同一次下载重试时用同一个值，不会重复提交",
}
_BY_NAME = {entry[0]: address.split(" ", 1) for address, entry in OPERATIONS.items()}


def _access(name, effect):
    return _ACCESS.get(name, _BY_EFFECT[effect])


def _patterns():
    found = {}
    for address, (name, _, effect, _) in OPERATIONS.items():
        method, path = address.split(" ", 1)
        found.setdefault(method, []).append((compile_path(path)[0], _access(name, effect)))
    return found


_PATTERNS = _patterns()


def allows(scope, needed):
    return _RANK[scope] >= _RANK[needed]


def required_access(method, path):
    """调用这个地址需要哪一档。没登记的接口按完全控制处理，漏登记时不会放宽权限。"""
    method = "GET" if method == "HEAD" else method
    if method == "GET" and (not path.startswith("/api/") or path in _UNLISTED_READS):
        return READ
    # 同一个地址可能配上几条（例如 rotate 也配得上 {secret}），取最严的，不依赖路由的先后。
    matched = [access for pattern, access in _PATTERNS.get(method, ()) if pattern.match(path)]
    return max(matched, key=_RANK.get, default=FULL)


def _annotate(schema):
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            entry = OPERATIONS.get(f"{method.upper()} {path}")
            if entry is None:
                continue
            name, group, effect, summary = entry
            operation.update(operationId=name, tags=[group], summary=summary)
            operation["x-hoshi-effect"] = effect
            operation["x-hoshi-access"] = _access(name, effect)
            if name in _IDEMPOTENT:
                operation.setdefault("parameters", []).append(dict(_IDEMPOTENCY_HEADER))
    schema["tags"] = [{"name": name, "description": text} for name, text in GROUPS.items()]
    schema.setdefault("components", {})["securitySchemes"] = {
        "token": {"type": "http", "scheme": "bearer", "description": "设置 → 账户管理 里创建的访问令牌"},
        "session": {"type": "apiKey", "in": "cookie", "name": "hoshi_session"},
        "basic": {"type": "http", "scheme": "basic"},
    }
    # 没设管理员密码时不用登录，所以也允许不带凭据。
    schema["security"] = [{"token": []}, {"session": []}, {"basic": []}, {}]
    return schema


def _referenced(node, components, found):
    """``node`` 用到的全部模型，连同模型里再引用的。"""
    if isinstance(node, dict):
        name = str(node.get("$ref", "")).rpartition("/")[2]
        if name and name not in found and name in components:
            found[name] = components[name]
            _referenced(components[name], components, found)
        for value in node.values():
            _referenced(value, components, found)
    elif isinstance(node, list):
        for value in node:
            _referenced(value, components, found)
    return found


def install(app):
    def openapi():
        if not app.openapi_schema:
            app.openapi_schema = _annotate(
                get_openapi(
                    title=app.title, version=app.version, description=GUIDE, routes=app.routes
                )
            )
        return app.openapi_schema

    app.openapi = openapi

    @app.get("/api/operations", responses=returns(OperationIndex))
    def list_operations(
        request: Request,
        group: Literal[*GROUPS] | None = Query(None, description="只列出这个分组"),
        effect: Literal[*EFFECTS] | None = Query(None, description="只列出这种影响程度"),
    ):
        items = []
        # 离线测试环境专用的接口在正式环境里没有注册，也就不列出来。
        served = request.app.openapi()["paths"]
        for address, (name, belongs, impact, summary) in OPERATIONS.items():
            method, path = address.split(" ", 1)
            if path in served and group in (None, belongs) and effect in (None, impact):
                items.append(
                    {
                        "name": name, "method": method, "path": path,
                        "group": belongs, "effect": impact, "access": _access(name, impact),
                        "summary": summary,
                    }
                )
        token = getattr(request.state, "access_token", None)
        return {
            "guide": GUIDE, "scope": token["scope"] if token else LOGIN, "groups": GROUPS, "effects": EFFECTS,
            "items": items,
        }

    @app.get("/api/operations/{name}", responses=returns(OperationDetail))
    def get_operation(
        request: Request,
        name: str,
        response: bool = Query(False, description="是否带上响应的结构，有些很长"),
    ):
        schema = request.app.openapi()
        method, path = _BY_NAME.get(name, ("", ""))
        if path not in schema["paths"]:
            raise HTTPException(404, "没有这个接口，请从 /api/operations 里选名称")
        operation = dict(schema["paths"][path][method.lower()])
        if not response:
            operation.pop("responses", None)
        schemas = _referenced(operation, schema["components"]["schemas"], {})
        return {
            "name": name, "method": method, "path": path,
            "operation": operation, "schemas": schemas,
        }
