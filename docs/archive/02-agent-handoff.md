# 开发任务书 · 从这里开工

本任务书记录首版开发契约及工单。需求与固定测试数据见[产品需求](01-product.md)和[验收规格](03-acceptance.md)。实际启动方式见[项目说明](../../README.md)，已验证的行为及外部联调范围见[独立验收记录](04-acceptance-results.md)。

## 1. 技术基线与模块

首版采用 Python 3.12、FastAPI、SQLAlchemy/Alembic、SQLite，前端采用 React、TypeScript、Vite。一个应用服务托管构建后的静态页面和 JSON API，一个持久化 worker 顺序执行可重试的后台步骤；二者可在同一容器内运行。首版交付 Docker Compose，主要运行环境为 Linux NAS；应用的路径映射和输出命名同时覆盖 Windows 源路径。在 README 写明本地开发、迁移、备份、测试及镜像启动方式。

| 位置（建议） | 责任 |
|---|---|
| `backend/domain/` | 身份、集序、收藏范围、文件映射、字幕证据、入库计划；核心判定为可独立测试的函数。 |
| `backend/providers/` | Bangumi、社区 ID 对照表、TMDB、TVDB、各片源、qB、OpenSubtitles、VCB 帖子。网络和身份验证只出现在适配器。 |
| `backend/services/` | 搜索聚合、下载对账、ffprobe、字幕解包、路径转换和文件写入。 |
| `backend/api/`、`backend/worker/` | API 接收用户意图并落库；worker 领取任务、记录副作用、恢复重试。 |
| `frontend/`、`tests/fixtures/` | 页面和组件、合成媒体与外部服务样本。所有测试数据使用虚构作品和去凭据响应。 |

部署区分应用配置/数据库、qB 下载目录、应用可访问和清理的下载路径、剧集库、电影库和非媒体库暂存区。NAS 推荐把下载与媒体库放在同一数据卷并按同一挂载根映入服务。片库账号需要下载文件所在目录的删除权限。若独立挂载点无法硬链接，自动复制并核对媒体库成品。库根与下载根不得互相包含，临时文件应对 Plex 扫描器不可见。

## 2. 最小数据契约

| 记录 | 必需身份及内容 |
|---|---|
| Work / WorkRef | 内部 work_id，来源、类型、source_id、年、原名/显示名/别名。外部 ID 带来源及证据；去重键为 (provider, kind, source_id)。 |
| BangumiSubject / CatalogSnapshot | 以 Bangumi subject_id 标识条目。快照存年度、版本、是否完整、抓取时间和该版卡片数据：原名/中文名/可得别名、类型、首播日期及精度、图片引用、score（可空）、votes。映射到同一外部剧的多个条目分别计分。 |
| SubjectLink | Bangumi subject_id → provider、kind、source_id、order 及范围（电影/仅系列/季/明确的目标集集合）；候选允许多行及一对多范围。存来源、源版本、验证时间、证据、状态、人工确认或排除记录。TVDB 与 TMDB 独立；反向索引按目标和范围列出条目。 |
| Collection / Target | 收藏单冻结所选 work_ref、order、期望集集合、策略及版本。Target 存 provider_episode_id、选定顺序中的 S/E 和标题；电影仅一行。外部季集 ID、序号可分别变化。 |
| Release / Origin | 发布标题、片源识别、估计覆盖、证据、来源记录、私有性、BT v1/v2 标识、下载引用的密钥句柄。公开镜像可合并展示，候选与目标是多对多。 |
| Transfer / Asset | 客户端实例、任务标记、hash/别名、状态及更新时间；资产用 transfer + 文件索引/相对路径定位；存完成度、字节数、探测结果、内容校验或同一文件身份。 |
| Mapping / Subtitle | 目标集 ↔ 一个或多个文件引用，证据及人工覆盖；合并集用一个文件关联多个目标。字幕候选带来源帖/文件 ID、语言/字形、用途、适配、时间线、采纳理由及校验和。 |
| Plan / Operation / Issue | 计划版本、源资产、目标根与相对路径、关联字幕、写入模式、预期身份；操作日志记录副作用阶段。Issue 带稳定原因码、对象、证据、可执行动作、解决结果。 |

自动映射及人工选择均绑定到源资产与收藏单版本；重试不得抹掉人工判断。预览附 `plan_version`，确认时检查配置、映射、目标占用及源文件身份；过期返回 409 和可读差异。每次变更策略仅影响显式选定的收藏单/目标。已完成内容默认锁定。持久化 Plex 逻辑库、目标根、规范剧目录、系列身份和排序的绑定；同一 Plex 库内以同剧目录或已核实的跨源作品身份识别排序冲突，未知跨源关系需人工复核。冲突不得写入原库，即使两个目标文件路径各自空闲。

### 外部能力契约

| 适配器 | 首版可调用能力和边界 |
|---|---|
| BangumiCatalog | 使用公开 `GET /v0/subjects`，传动画 `type=2`、year、`sort=date`，按 limit/offset 取整年。记录公开范围内的动画形式和 images，使用 rating.score 与 rating.total；零票或无有效分记 null。返回卡片链接指向 Bangumi 原条目，服务端使用可识别的 User-Agent。该接口的 rank 和产品按评分排序的含义不同。 [Bangumi OpenAPI](https://github.com/bangumi/api/blob/master/open-api/v0.yaml) · [User-Agent 要求](https://github.com/bangumi/api/blob/master/docs-raw/user%20agent.md) |
| Metadata | `search(text, kind, page)`、`work(ref)`、`orders(ref)`、`episodes(ref, order, cursor)`。TMDB 使用 TV/Movie 搜索、详情及按季取集。TVDB v4 登录、按类型搜索、电影详情、按指定 season type 分页（page 从 0 开始），用当前排序返回的季/集号；Aired 显式映射 `official`，DVD 用 `dvd`。TVDB 用户订阅型 key 另需 PIN。401 续期一次，仍失败回配置页。无凭据仍可用另一源创建新单。缓存结果带获取时间，保留手动刷新。关于页落实 TMDB logo 和指定声明、TVDB 来源链接与适用署名。 [TMDB 查询](https://developer.themoviedb.org/docs/finding-data) · [TMDB 署名](https://developer.themoviedb.org/docs/faq) · [TVDB v4](https://thetvdb.github.io/v4-api/) · [TVDB 授权](https://thetvdb.com/api-information) |
| ReleaseSource | `search(aliases, filters, cursor)` 返回候选和每源状态，含可选 `next_cursor`、`file_list_known`；`resolve(origin)` 给出磁力或原始种子；可选 `detail` 提供发布者的字幕帖。Nyaa 关键词 RSS 依据 guid/link/infoHash 区分详情与下载；动漫花园按 keyword RSS 解析实际 enclosure/magnet。对旧作，首版还须从 GUI 按需请求公开关键词结果的下一页，按站点实际分页链接返回 cursor 并在本地聚合。遇结果上限、页面不可用或无后续页时显示原因、已查范围、原站入口和种子导入。 [Nyaa 源码](https://github.com/nyaadevs/nyaa/blob/master/nyaa/templates/rss.xml) · [动漫花园关键词 RSS](https://www.dmhy.org/cms/page/name/faq.html) |
| U2 | 建立同一 ReleaseSource 契约。接入用户已配置的 Prowlarr URL、API key 与 U2 indexer ID，按该 indexer 能力搜索；下载引用只在服务端解析为原始 .torrent 交付 qB。探测连接、空结果、配置失败、上游需要重新登录分别呈现，随时可手动上传原种。先用固定响应样本验证输入输出，再通过实际账号验证。 [Prowlarr 搜索](https://wiki.servarr.com/en/prowlarr/search) · [维护中的 U2 索引定义](https://github.com/Prowlarr/Indexers/blob/master/definitions/v11/u2.yml) |
| DownloadClient | `connect`、`submit(intent, source)`、`find_existing`、`status`、`files`。面向 qBittorrent 5.x WebUI API，启动时识别版本，用 add、info、files 等已证实接口；提交返回后反查任务。磁力到达元数据后再解析清单。在完成入库核验后移除片库拥有的任务，并逐项清理本次下载清单内的源文件。 [qBittorrent 官方接口](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29) |
| SubtitleSource | `search(asset, target, prefs)`、`fetch(candidate)`。OpenSubtitles.com 使用应用 key 与用户授权，优先视频 moviehash、已核实的单集/电影 ID 或正确排序的父 ID+季集。TVDB DVD 集序不得直接作为 TMDB 季集条件发送；缺跨库映射时用指纹、原名与版本搜索并复核。获取临时下载地址可能消耗额度，持久化候选 ID、已取文件及失败原因；无确定结果时避免循环扣额度。 [OpenSubtitles API](https://ai.opensubtitles.com/api-docs) |
| ForumSubtitles | 按需缓存公开 ACG 字幕分享版面的帖子标题、URL 和更新时间，按作品别名查询；一次请求一页，重复页复用缓存，能继续载入下一页。也接受发行详情或用户提供的帖子 URL。提取适配说明、附件原名及候选，下载直接可读的字幕附件；处理用户上传和经确认的压缩包。页面改版、登录页、网盘或缺附件时退回到同一任务的“打开原帖 / 上传字幕”。保留字幕组和来源，不记录附件签名。 [VCB 公开字幕版面](https://bbs.acgrip.com/forum-37-1.html) · [分享帖示例](https://bbs.acgrip.com/forum.php?mod=viewthread&tid=2032) |

### GUI 使用的最小 API

所有路径以 `/api` 开头。连接配置和私种只由本地管理端处理；初始服务仅本机可达，局域网部署需配置管理员身份验证。凭据保存在服务端受限配置或密钥存储中，日志、错误、导出、前端 API 响应都要遮盖密钥、tracker passkey 和带签名 URL。

| 请求 | 输入 → 可观察结果 |
|---|---|
| `GET /discovery` | year、months、types、score_min/max、votes_min、sort、cursor → 条目卡、快照版本、同步状态、更新时间和下一页。缺快照时触发幂等准备任务。 |
| `GET /discovery/{subject_id}/matches`、`PUT /discovery/{subject_id}/matches` | 指定目标 provider 与 order 查候选、证据和可选范围；写入用户确认或排除的目标与范围。仅绑定关系，创建收藏沿用下列 collections API。 |
| `GET /works`、`GET /works/{provider}/{kind}/{id}/episodes` | 查询词/类型/来源，或来源 ID/集序 → 分页候选、可用顺序、目标集。 |
| `POST /collections`、`GET /collections/{id}` | work_ref、order、目标、字幕偏好 → 收藏单、三项进度、缺集与原因。 |
| `POST /collections/{id}/searches`、`GET /searches/{id}` | 别名/筛选/启用源 → 各源独立的进度、错误、去重候选。 |
| `POST /collections/{id}/transfers` | 候选来源、上传的 .torrent 或 magnet，附幂等键 → transfer_id，可复用已有下载。 |
| `GET /collections/{id}/issues`、`POST /issues/{id}/resolve` | 查询原因；提交映射、字幕选择、单集放行、保留现有等动作 → 展示更新后的行。 |
| `POST /collections/{id}/subtitle-inputs` | 帖子 URL 或字幕/压缩包 → 候选、归属待定或逐集处理结果。 |
| `POST /collections/{id}/plans`、`POST /plans/{id}/apply` | 生成只读预览；以 plan_version 确认 → 逐项状态、冲突与清单。自动执行也走相同写入服务。整理繁忙时生成预览返回 202 和任务号，用 `GET /collections/{id}/plans/{task}` 查询排队位置和结果。 |
| `POST /collections/{id}/retry`、`POST /collections/{id}/cancel`、`POST /settings/test` | 指定对象和阶段 → 重试/停止应用跟踪/检查单项连接与路径，各自返回可读原因。 |

HTTP 202 仅表示受理。幂等键相同而请求载荷不同返回 409；鉴权或配置错误可定位到具体连接。统一问题结构示例：`{"code":"PATH_UNMAPPED","asset_id":"a11","stage":"inspect","actions":["edit_path_mapping","retry"]}`。页面轮询后台状态即可完成首版。

### 海报墙查询与跨库匹配细则

1. **本地查询。** 首次打开某年时分页摄取公开动画目录，以 ID 去重，页中断可恢复。先写新版本，完整后原子切换；无旧版时显示准备中及进度，有旧版时继续提供该版。当前年过 24 小时、历史年过 7 天可按需后台刷新，也提供手动刷新。页面请求只查所选年份的完整快照；切换月份、季度、评分、人数或排序均不逐卡访问目标元数据库。图片用上游提供的地址按需加载，失图用占位。日期保存来源日历值与精度，月份未知只可进入已知年份的全年范围。
2. **先筛选、再排序、最后分页。** 分数校验 0–10 且下限不大于上限，人数须为非负整数。支持 date_desc、date_asc、score_desc、score_asc、votes_desc。评分两方向均以未评分置尾、同分按人数降序再按 subject_id 升序；日期相同或人数排序同票数时按 subject_id 升序。cursor 绑定快照版本、筛选条件与末项排序键；版本失效需清楚提示并从新快照第一页开始。详情返回后复原筛选、页位置和滚动位置。
3. **优先消费已发布的 ID 对照。** 读取 open-ani/bangumi-tmdb 的 release manifest、相同 sourceCommit 的 subjects/episodes 及校验和，按声明覆盖粒度导入。损坏或未知 schema 保留上一版本。TVDB 可用已确认 TMDB 条目的外部 ID 查询，或采用有来源的社区 TVDB ID。系列、季、集三个粒度分别验证；再读取用户所选 TVDB 集序。两份数据若共享初始来源，只记一次佐证。记录映射版本与署名，关于页区分映射数据、Bangumi 内容及封面来源。[映射数据与许可](https://github.com/open-ani/bangumi-tmdb) · [TMDB 系列外部 ID](https://developer.themoviedb.org/reference/tv-series-external-ids) · [TMDB 集外部 ID](https://developer.themoviedb.org/reference/tv-episode-external-ids)
4. **匹配决策。** 人工锁定优先；已排除的相同候选（含范围）不再自动提出。自动预选须同时满足唯一有效的类型化目标、明确的覆盖范围、目标在所选集序真实存在、无冲突，以及至少一项可核实的独立身份信息（如相应季/篇首播日期与正片集数吻合，或独立的同粒度外部 ID）。分割放送需验证所覆盖的集段，只有整季作品起止边界可核对时才预选整季。缺条件降为建议；上游目标删除或边界改变时标记待复核，保留历史决定。无映射时用原名和别名分别检索两类作品；规范化 Unicode、间隔、标点并保留原串、续季/Part/剧场版等区分信息。候选展示并排差异，允许手输目标源 ID 后再核对。
5. **连接现有收藏。** 详情中选择目标，用户确认范围后才提交 `POST /collections`。两个入口使用同一收藏身份（目标媒体库、work_ref、order、规范化目标集、策略）；完全相同则复用，部分重合展示差集。保存 Bangumi 条目和映射版本作为可选来源，不将其加入收藏唯一键，不变更已有单的集号或路径。浏览与匹配阶段均不查询种子或提交下载。

## 3. 恢复、并发与入库规则

1. **提交下载。** 先事务写入提交意图和唯一键，再调用 qB。一个下载器中的同一可验证 torrent 身份只允许一次提交。处理 v1、v2 和 hybrid 可用标识；拿不到可信 hash 时先凭本次唯一 tag 和客户端任务对账。已存在的同一公种可关联；已有私种、来源不明或公私身份冲突须复核，避免重复 add 合并 tracker。网络超时先标“提交结果待确认”，能确认未创建再重发，无法确认时保留人工绑定入口。
2. **读取文件。** 使用 qB 实际清单、完成状态与实际保存位置，不拼猜“根目录 + 发布标题”。比对 qB 路径到应用路径的最长目录边界前缀，规范化大小写、分隔符、.. 和实际解析的链接；限制在批准根内。下载器处于校验/移动时等待；整包按默认全选下载，完成后仅处理已完成、大小相符、可读的所选目标文件。单纯 100% 或单个扩展名不足以开始入库。
3. **逐集推进。** 下载任务阶段为“待提交 → 等元数据/下载中 → 可读取”。目标集分别为“缺片/已找到 → 已探测 → 已映射 → 待入库 → 已入库”，字幕状态独立记录，缺字幕不阻止入库；问题和重试点附着于具体阶段。保留字幕后补能力。每次成功动作存档后才投递下步；worker 用持久化租约和到期重新领取，重复投递可安全处理。临时网络问题有界退避并尊重 Retry-After；凭据、空间、映射冲突等待对应输入。
4. **构造计划。** 每个目标记录源、目标、字幕、硬链接/复制策略、所需空间和映射证据。以根内规范路径唯一约束锁住写入目标。硬链接按文件身份或字节级校验识别相同数据；复制流式计算校验值并验证目标暂存件。同名同大小不能单独作为同内容证据。根路径穿越、符号链接逃逸、重复目标、磁盘配额均在执行前和写入临界点验证。
5. **提交与恢复。** 暂存放在目标文件系统且位于 Plex 扫描范围之外。先准备并验证字幕与视频，逐项记录预期内容身份，按“字幕先、视频后”以同卷、无覆盖语义发布。跨文件操作不假定有目录级事务。进程崩溃后对账：自有且校验一致的操作补记成功，异内容留冲突，未完成件只在本任务暂存区恢复或回收。对已入库视频的后补字幕走独立写入项。重试、两任务同时入同一路径或手动双击均不得覆盖或伤及原件。
6. **隔离输入。** 字幕压缩包在应用暂存区处理，按白名单提取；拒绝绝对/越界路径、链接、嵌套包与重名覆盖。建议首版上限为每包 2,000 个条目、展开总计 512 MiB，超限转人工单独上传字幕。私种保留原始字节与私有 tracker，禁止把凭据放进页面或跨来源查询。HTTP 下载由对应适配器限制到配置源和经验证的附件目标，论坛返回 HTML 登录页时不得当作字幕。

## 4. 可独立分派的工单

每张工单提交运行方式、涉及的契约、通过的验收断言和未验证项。表中的 A 编号可由多张工单共同覆盖；单工单只验证自己负责的断言，其余模块用 T01 定义的假服务。T09 作为发布工单最后合并，负责 A01–A24 整例联跑。真实账号测试统一归入 L 项，缺少账号不得用模拟结果代替。完成一张即可用浏览器或指定测试观察结果。维护人先合并 T01 的共享类型与夹具，后续多 agent 按模块实现，避免同时重写表结构。

| 编号 / 负责人 | 依赖 | 要交付的功能 | 完成证据 |
|---|---|---|---|
| T01 基础与第一条链路 | 无 | 建立项目、迁移、worker、前端壳和假服务。用一集有字幕的合成视频跑通 GUI 搜索 → 选包 → 下载完成事件 → 解析 → 预览 → 测试库入库。提供可复现的 demo seed、临时卷和启动命令。 | A01 的单集切片、A15；浏览器操作后真实测试目录有文件，刷新能看到原单。 |
| T02 双元数据源 | T01 | 接 TMDB、TVDB 的搜索、详情、实际排序、分页、季集与电影。做选择页、目标快照、排序变更差异及署名。 | A02、A03、A12；两源各有成功响应与凭据失效样本。 |
| T03 公共片源与候选 | T01 | Nyaa/动漫花园关键词 RSS 与历史搜索翻页、标题解析、别名查找、合并与排序、空/错状态、手动导入入口。 | A04、A05、A16；两种不同 feed 格式和解析失败均有样本。 |
| T04 U2 桥接 | T01、T03 的接口 | 连接、测试、选择已配置 U2 indexer、搜索、解析授权私种、失败转上传。 | A05、A06、A16；记录私种字节一致、敏感字段无外泄。 |
| T05 qB 与文件发现 | T01 | 提交意图、任务对账、BT 标识、轮询、下载完成判定、路径映射和重连。 | A06、A07、A15；在本地 qB 客户端用自制种子复验。 |
| T06 文件识别与映射 | T01、T02 的接口 | 接 ffprobe 并分类，区分跨季、合并集、附属物和原盘，提供逐行与批量人工映射。 | A03、A08、A09；手工确认能跨重启保留。 |
| T07 字幕补全 | T01、T06 的资产契约 | 逐集判断、在线搜索/下载、VCB 版面标题匹配、帖子及附件、字幕包导入、证据分级、配额错误、后补放行。 | A01、A09、A10、A11、A17 中的字幕断言；有授权时一并记录 L4，否则保留 L4 待验证。 |
| T08 Plex 文件整理 | T01、T06 的映射契约 | 模板、预览、冲突、空间估算、硬链接/复制、写入日志、失败恢复、后补字幕。 | A11、A12、A13、A14；用硬链接身份和内容哈希验证源/目标。 |
| T10 历年新番海报墙 | T01 | 年度目录快照、卡片与详情、年份/月/季度、评分/人数筛选、稳定排序及翻页、失图与过期缓存。只用 Bangumi 连接也能演示。 | A18–A20；验证上游后续页的高分条目参与全年度排序，浏览列表时 TMDB/TVDB 请求数为零。 |
| T11 Bangumi 作品与季集关联 | T01、T02 和 T10 的接口 | 导入版本化社区映射、核验目标与范围、多语种候选、人工锁定/排除、两个入口创建同一收藏。 | A21–A24；有凭据时补齐 L6 跨库步骤。 |
| T09 完整 GUI 与发布验收 | T02–T08、T10、T11 | 串联主动搜索和海报墙两个入口、进度和异常恢复页面，提供 Compose、设置示例、CI 和实机验证记录。 | A01–A24、联调 L1–L6；区分自动回归和真实服务验证。 |

**建议合并顺序。** T01 → T02/T03/T05/T10 并行。T03 契约稳定后启动 T04，T02 契约稳定后启动 T06。T06 提供资产与映射样本后并行启动 T07/T08。T02 和 T10 接口可用后启动 T11。最终在 T09 汇合。

### 可直接复制的开工指令

**把整个项目交给一个 agent**

> 在当前仓库按 docs/01-product.md、docs/02-agent-handoff.md 和 docs/03-acceptance.md 实现首版。先做 T01，按依赖完成其余工单（含海报墙 T10 和跨库匹配 T11），最后用 T09 整体验收。保留主动搜索与 Bangumi 海报墙两个入口，默认 TMDB，同时实现 TVDB；用 BDRip 和 MKV Remux 验证逐集补字幕、Plex 入库和下载源文件清理。对没有账号的外部服务先用样本完成适配器回归，继续独立工作，在最终报告中列明待实机验证的 L 项。交付可启动的应用、配置示例、启动/测试命令、A01–A24 结果和 L1–L6 实际验证状态。

**只派发第一张工单，或给多 agent 团队分工**

> 在当前仓库实现动画 BD 收藏管理器。先读 docs/01-product.md、docs/02-agent-handoff.md 和 docs/03-acceptance.md。第一项领取 T01，只实现该工单负责的垂直切片并留出已定义的适配器接口。所有下载和文件写入在临时测试卷中使用虚构作品。用 GUI 走完一次操作，验证落盘目标、重启后状态和回归结果，留下其他开发者可执行的启动与测试命令。提交时列出完成的工单、执行过的验收、运行结果和仍需真实环境验证的项目。若分派的是后续工单，用对应的 T 编号与验收编号替换 T01。

**后续候选工单。** H01 为未发售 BD 的季/卷订阅与定时补缺；H02 为 VCB 论坛全站字幕帖索引，先取得可持续的访问方式及样本，再承诺覆盖范围；H03 为 Plex 连接后的主动扫描及 show/episode GUID 回读；H04 为更多下载器、TVDB Absolute 输出和进阶特典整理。首版以表内 11 张 T 工单为交付范围。
