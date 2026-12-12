<div align="center">

<img src="frontend/public/art/logo.svg" width="112" alt="星轨片库">

# 星轨片库 · Hoshi Archive

**自托管的动画收藏与追番应用**<br>
在海报墙上挑番，新番按 RSS 逐集追更，蓝光整季交给 qBittorrent，下完自动整理进 Plex。

[![Offline regressions](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml/badge.svg)](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Plex](https://img.shields.io/badge/Plex-ready-EBAF00?logo=plex&logoColor=black)

[功能](#功能) · [截图](#截图) · [快速开始](#快速开始) · [接入媒体环境](#接入自己的媒体环境) · [新番追更](#新番追更) · [Bangumi 账号](#bangumi-账号) · [入库规则](#入库规则) · [常见问题](#常见问题) · [本地开发](#本地开发)

<img src="docs/screenshots/wall-dark.jpg" width="880" alt="首页（深色）">

</div>

## 功能

- **首页主视觉**：首页用来挑片和收片。开场是一幅通栏主视觉，轮播当季在播的作品——横幅背景、标题 Logo、评分与简介，优先展示还没收的；主按钮跟着状态走：没收的是「订阅追更」，在路上的是「查看进度」，整理好的是「在 Plex 中打开」。下面是「今日更新」「已就绪，去 Plex 看」「本季口碑榜」几排横向片架（电脑上按住鼠标左右拖，手机上左右滑，左右留白和海报墙一致），再往下才是完整的海报墙。
- **Plex 就绪**：这里只管下载和整理，播放交给 Plex。每部作品只有一个状态「Plex 就绪 x/N」：文件已入库、字幕到位、Plex 也扫到了才算一集就绪；没就绪的集会说明卡在哪一步。开启追更或下载后，就能在「片库」的作品卡片上看到进度。详见 [Plex 就绪与观看进度](#plex-就绪与观看进度)。
- **Plex 观看进度**：读取 Plex 里的已看、看到一半和最后观看时间，显示在海报、片单和详情页的每一集上，「片库」可以按没看过、在看、已看完筛选。有 Plex Pass 的话填一个 Webhook 地址，看完一集几秒内就会更新。
- **入库后通知 Plex 扫描**：整理好一集后，请 Plex 只扫描这部作品的文件夹，不用等它自己发现新文件，几十秒内就变成「Plex 就绪」。
- **Bangumi 账号**：填一个 Bangumi 个人令牌，海报墙标出你「在看」「想看」「看过」的动画并能按收藏筛选，首页多一排「Bangumi 在看」；可选把 Plex 里看完的集在 Bangumi 上标为看过。详见 [Bangumi 账号](#bangumi-账号)。
- **海报墙**：内置 Bangumi 官方归档的动画索引，按年份、季度、月份、类型、地区和评分筛选，改动筛选条件立即生效。另有「当季在播」视图，按放送星期列出本季新番。历史年份离线可看，新数据后台刷新。
- **标题 Logo 与横幅**：从 TMDB / TheTVDB 刮削作品的标题艺术字（clear logo）和横幅背景，代替纯文字标题显示在首页、作品页和片单页。「设置 → 连接」可选中文、日文原版或英文优先，也可以关闭；单部作品可在详情页的「标题样式」里从候选中另选、粘贴图片地址、上传自己的图片，或改回文字。
- **搜索**：按作品名、别名或条目 ID 搜索，使用 TMDB 或 TVDB 作为元数据来源。
- **新番追更**：订阅 Mikan 蜜柑、AniBT、AnimeGarden 或自定义 RSS，每出一集就自动下载、校验并入库。「订阅」页按放送日排出本周追更，并列出最近 7 天到货的集数和需要你确认的订阅。详见[新番追更](#新番追更)。
- **整季下载**：选季、选片源站点（Nyaa、动漫花园，以及通过 Prowlarr 接入的 U2），选中 BDRip 后一键交给 qBittorrent。单集、错季和缺集的发行包会被拦下来。下载的 BD 入库时会先清掉库里同一集的旧版本，详见常见问题「追番下载的 WEB 版怎样换成 BD？」；打开[自动洗版](#自动洗版)后还能自动把 WEB 换成 BD、把 BD 换成指定压制组。
- **自动入库**：按 Plex 习惯的 `S01`、`S00`、`Other` 目录整理正片、字幕和视频特典。下载包里自带的 ZIP、7z、RAR 字幕包（含 RAR 分卷）会自动解开，按集改名。匹配到外挂音轨时，无损封装成 MKV。
- **字幕**：在线搜索 VCB 论坛和喵萌奶茶屋，或上传 ZIP、7z、RAR 字幕包和单份字幕。确认前可预览整季匹配结果，优先匹配简体中文对白。
- **入库后清理**：核对成品后，自动停种、移除任务、删除下载源，字体单独归档。只要有一项核对不过，就整包保留。
- **片源标签**：已入库的作品在海报左下角标出 `BD`、`WEB` 或 `BD/WEB`，依据本应用的入库记录和 Plex 中的文件。海报墙可以按「入库片源」和 Plex 下载状态筛选，「片库」页也能按片源筛选。
- **为自托管而做**：顶部五个标签（首页、订阅、片库、日志、设置），登录与会话管理、内网 HTTPS 证书工具、健康检查、非 root 运行，界面支持浅色和深色。

## 截图

|                              浅色                               |                             深色 · 筛选                             |
| :-----------------------------------------------------------: | :-------------------------------------------------------------: |
|   <img src="docs/screenshots/wall-light.jpg" alt="片架与海报墙（浅色）">   |  <img src="docs/screenshots/filters-dark.jpg" alt="筛选浮层（深色）">   |
|                            **订阅**                             |                          **片库 · Plex 观看进度**                          |
| <img src="docs/screenshots/tracking-light.jpg" alt="订阅页（浅色）"> | <img src="docs/screenshots/collections-dark.jpg" alt="片库页（深色）"> |

> 截图来自测试用的虚构条目库（`ANIMEBD_DEMO_PACK=fixtures`），海报、评分和发布记录都是虚构的。图中的 Plex 是一台本地模拟的服务器。

## 快速开始

需要 Docker、Docker Compose 和 [Git LFS](https://git-lfs.com)（内置的 Bangumi 索引用 Git LFS 存储）。

```sh
git lfs install
git clone https://github.com/otame/hoshi-archive.git
cd hoshi-archive
docker compose up --build -d
```

> [!TIP]
> 克隆前没装 git-lfs 的话，仓库里只有指针文件，镜像构建会直接报错。装好后在仓库目录运行 `git lfs pull` 再构建即可。
>
> 仓库每推送一个 `v*` 标签，都会自动往 GHCR 发布 amd64 和 arm64 双架构镜像。想跳过本地构建，可以把 `compose.yaml` 里的 `build: .` 换成 `image: ghcr.io/otame/hoshi-archive:latest`（或固定版本，如 `:0.2.0`），然后 `docker compose pull && docker compose up -d`。
>
> 不想用 Docker 的话，同一个标签的 GitHub Release 里还附带群晖原生套件（`.spk`，DSM 7.2 及以上、x86_64），说明见 [`packaging/synology`](packaging/synology/README.md)。

打开 <http://127.0.0.1:8787>。首次启动是**演示模式**，不需要任何账号：片库是从 TMDB 刮削的 TRIGGER 全部作品（《斩服少女》《小魔女学园》《普罗米亚》《赛博朋克：边缘行者》《迷宫饭》等），标题、简介、分集、海报、标题 Logo 和横幅都是真实刮削结果；下载、字幕和入库仍是模拟的，自带可播放的小 MKV 和字幕样本。

- 仓库里只保存刮削到的资料和图片地址（[`backend/catalog/showcase.json`](backend/catalog/showcase.json)），图片在浏览时从 TMDB 图片 CDN 加载，所以看图需要联网。
- 为了让「当季在播」有内容，演示把最知名的几部剧集按首播星期排进当季放送表（相当于重播）；它们在原本的年份里仍有一张真实日期的海报。
- 重新刮削：`TMDB_TOKEN=<密钥> python -m scripts.scrape_showcase`（密钥也可以写进被 git 忽略的 `.env`）。
- 想要完全离线的虚构条目库（测试用的那一套），设置 `ANIMEBD_DEMO_PACK=fixtures`。

试一遍完整流程：

1. 在首页搜索「星轨档案」，按海报和年份选中 2023 年的剧集。
2. 选第一季和片源站点，点「搜索片源」。
3. 选中 BDRip，点「确认下载」。
4. 在「片库」找到这部作品，查看下载、字幕和入库进度。在「日志」查看处理记录。

> [!NOTE]
> 默认管理员账号是 `admin`，没有预设密码，所以首次启动时不需要登录。要开启登录，在 `.env` 中设置 `ANIMEBD_ADMIN_PASSWORD` 后运行 `docker compose up -d`。

## 接入自己的媒体环境

1. **切换到真实模式**：复制 [`.env.example`](.env.example) 为 `.env`，把 `ANIMEBD_MODE` 改为 `live`。`ANIMEBD_DATA_VOLUME` 指向同时包含下载目录和媒体库的数据目录，`ANIMEBD_STATE_VOLUME` 指向应用自己的持久目录，然后重新 `docker compose up -d`。演示模式和真实模式使用各自独立的数据库。顺便把 `TZ` 设成你所在的时区，例如 `TZ=Asia/Shanghai`：海报墙和追番里的「今天」、放送星期和追更轮询都按这个时区算；不设时容器按 UTC 算，东八区凌晨 0 点到 8 点会当成前一天。
2. **连接服务**：在「设置 → 连接」中填写：
   - TMDB v3 API Key 或 v4 Read Access Token，或者 TVDB v4 API Key（订阅型 key 另需 PIN）。
   - qBittorrent 的 WebUI 地址和 API Key。API Key 在 qBittorrent 5.2 及以上版本的「选项 → WebUI」中生成。
   - 可选：U2 搜索需要能查询 U2 的 Prowlarr、它的 API key 和 indexer ID；OpenSubtitles 自动下载需要应用 key 和用户授权。
3. **指定目录**：在「目录与入库」中设置下载目录、TV 库和电影库，例如 `/data/downloads`、`/data/TV Shows`、`/data/Movies`。追番的单集可以单独放进「追番目录」，留空则和 TV 库相同。如果 qB 报告的路径是 `/downloads`，添加一条路径映射。首次处理真实内容时，可以在选季页打开「入库前预览」先看一眼。
4. **接入 Plex**：在 Plex 中把 TV 和电影分别设为媒体库根目录。然后在「设置 → 媒体服务器」填写 Plex 地址和访问令牌，保存并同步。如果 Plex 在另一台机器上，看到的追番目录路径不同，就再填写「Plex 侧追番目录」。有 Plex Pass 的话，再把同一页给出的 Webhook 地址填进 Plex，见 [Plex 就绪与观看进度](#plex-就绪与观看进度)。
5. **海报墙更新**：「设置 → 海报墙更新」默认每 7 天同步当年、相邻年份和浏览过的年份，间隔可设为 1 至 365 天，也可以手动立即更新。

<details>
<summary><b>网络代理</b></summary>

「设置 → 网络代理」可以继承 `.env` 中的 `ANIMEBD_BANGUMI_PROXY`，也可以填写自定义 HTTP(S) 地址或关闭代理。Bangumi、TMDB、TheTVDB、Nyaa、动漫花园、Mikan、AniBT、AnimeGarden、自定义 RSS 和在线字幕可以分别选择是否走代理。TMDB 的开关同时管 GitHub 上 Bangumi 与 TMDB 条目对照表的下载，对照表下不来时海报墙对不上 TMDB 作品，也拿不到标题 Logo 和横幅图。点「一键测试全部站点」可以用还没保存的代理设置检测这些站点的连通性。

Nyaa 会自动用英文标题或罗马字别名查询，动漫花园优先用中文片名。搜索单个后续季时会加上季号，再用不带季号的片名补查一次。也可以手动填写搜索词。
</details>

<details>
<summary><b>局域网访问与 HTTPS</b></summary>

应用默认只绑定 `127.0.0.1`。要在局域网访问，设置 `ANIMEBD_BIND=0.0.0.0` 和 `ANIMEBD_ADMIN_PASSWORD`，重建容器后用 `admin` 登录。之后可以在「设置 → 账户管理」修改密码。修改后当前浏览器保持登录，其他会话立即失效。

启用 HTTPS 时，把证书和私钥以只读卷挂载进容器，并配置 `ANIMEBD_TLS_CERTFILE` 和 `ANIMEBD_TLS_KEYFILE`。配置后，同一个端口同时支持 HTTP 和 HTTPS。使用内网 CA 时再设置 `ANIMEBD_TLS_CA_CERTFILE`，客户端可以从 `/tls/ca.crt` 下载公开 CA 证书。

用内网 IP 自建证书：

```sh
python backend/lan_certificate.py ./tls 192.0.2.23 --reader-uid 1000
```

把 `192.0.2.23` 换成宿主机的局域网地址，`1000` 换成容器运行用的 `PUID`。然后把 `./tls/server` 只读挂载到容器，三个证书变量分别指向其中的 `server.crt`、`server.key` 和 `ca.crt`。客户端首次导入 CA 时，请核对 SHA-256 指纹与签发命令的输出是否一致。再次运行这条命令会复用现有 CA，并在服务证书临近到期时续签，续签后重启应用即可加载新证书。

使用反向代理时，要保留原始 Host、传递 `X-Forwarded-Proto`，并把代理地址加入 `FORWARDED_ALLOW_IPS`。
</details>

<details>
<summary><b>权限与安全</b></summary>

- 容器启动后会放弃 root 权限，以数据目录所有者的身份运行，也可以用 `PUID` 和 `PGID` 指定账号。从旧版升级时，如果媒体库文件属于 root，请设置 `PUID=0`，或者先修改文件所有者。
- 下载目录必须以读写方式挂载，因为入库后要删除下载源。
- 设置页只显示密钥是否已配置，不回显内容。但 SQLite 和配置卷中保存着凭据和私有种子引用，请限制这个卷的读取权限。
- 镜像自带健康检查 `GET /healthz`，后台任务线程停止或持续出错时返回 503。
- 备份里同样有凭据，备份目录以 `0700` 权限创建，拷走后也请妥善保管。
</details>

<details>
<summary><b>日志与排错</b></summary>

日志写到 stderr，用 `docker compose logs archive` 查看（群晖套件写进套件日志文件）。每行带时间、级别和来源，例如 `2026-12-10 23:40:50,578 INFO uvicorn.error: Application startup complete.`

- `ANIMEBD_LOG_LEVEL` 设置日志级别，可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL`，不区分大小写，默认 `INFO`。写错时按 `INFO` 处理，并在日志开头提示一次。
- 这个级别只作用于星轨片库自身和 Uvicorn。httpx 等第三方库始终只输出 `WARNING` 及以上，不会把每个外部请求的地址都记下来。HTTP 访问日志保持关闭。
- 每一行日志写出前（包括异常堆栈）都会把这些内容遮盖成 `***`：地址里的 `api_key`、`token`、`X-Plex-Token`、`passkey`、`password` 等参数；`Authorization`、`X-Api-Key` 请求头和 Cookie；地址里的账号密码；私有 Tracker 路径里的 passkey；以及设置页保存的各项密钥原文、`ANIMEBD_ADMIN_PASSWORD` 和代理地址里的密码。修改密钥后约 30 秒内开始按新值遮盖。脱敏按模式匹配进行，只是额外防护，贴日志求助前请自己再检查一遍。
</details>

<details>
<summary><b>备份与恢复</b></summary>

需要备份的是状态卷：容器里的 `/state`，默认对应宿主机的 `./.state/container`（`ANIMEBD_STATE_VOLUME`）。设置、管理员密码、会话、订阅、片单和入库记录都在这里。媒体库本身在数据卷里，按你平时备份媒体的方式处理。

应用运行中就可以备份，命令会用 SQLite 的在线备份接口拷贝每种模式（showcase、demo、live）的全部数据库，逐个做完整性检查，并写一份带 SHA-256 的 `manifest.json`：

```sh
docker compose exec archive python -m backend.backup /state/backups/2026-12-10
```

- 目标目录必须不存在或为空。`/state/backups` 和原数据在同一块盘上，备份完请把它拷到别处。
- `docker compose exec` 默认以 root 执行。应用以普通账户运行（设置了 `PUID`）时，命令会先切换到这个账户再读写，备份文件也归它所有；备份到状态卷以外的目录时，要让这个账户能写入。应用本身以 root 运行时照常以 root 备份。
- 不包含 TLS 证书和内网 CA 私钥，请另行保管；也不包含可以重新生成的缓存。
- 退出码：`0` 完成；`1` 被拒绝或失败（不留下半成品）；`2` 参数错误（什么都没做）；`3` 已写出，但有数据库没通过完整性检查，请检查原数据库。

恢复步骤：

1. `docker compose stop archive`。
2. 把状态卷里要恢复的模式文件夹（如 `live`）挪开，再把备份里同名的文件夹复制进去。如果目标文件夹里还留有 `*-wal`、`*-shm` 文件，先删掉。
3. `docker compose up -d`。启动时会自动修正文件所有者，旧版本的备份也会自动迁移到当前结构。不要恢复比当前应用版本更新的备份（看 `manifest.json` 里的 `app_version`）。
</details>

## BD 多季合集与特别篇

在作品页点「下载季」旁的「多季合集」，勾选正片季和「特别篇」，再搜索 BD 发行包或展开「手动导入磁力或种子」。同一个合集下载一次，保存在一张片单里，按季显示下载、字幕和入库进度。请按当前元数据库的季划分选择。RSS 追番和自动洗版仍使用单季片单。

- 拿到文件清单后，如果还有其他季度或疑似特别篇，片单会提示核对。完整识别的季度默认勾选，可以追加并重新整理，也可以只保留原范围。确认之前会保留下载源文件，已经匹配的正片可以先入库。
- 已有 BD 片单可点「追加入库范围」，复用原任务重新整理。追加的整季如果没有对应视频会显示缺片。已经清理的任务无法复用。
- 正片和特别篇分别进入 `S01`、`S00` 等目录，片头、片尾和宣传片仍按花絮处理。没有集号的特别篇尝试按标题匹配。若种子写作 `Twi-Yaba` 而元数据用了不同译名，可以在片单里核对后指定对应的 `S00E…`。

## 新番追更

在首页切到「当季在播」，或者搜索作品后选好季，点「订阅新番追更（RSS）」，然后选择订阅源：

- **Mikan 蜜柑**：搜索番剧、选字幕组，会列出该字幕组最近的发布。在「设置 → 新番追更」可以把镜像换成 `mikanime.tv`。
- **AniBT、AnimeGarden**：按关键词检索新番发布。
- **自定义 RSS**：只接受公网 HTTPS（443 端口）地址，内网地址、回环地址和带凭据的地址会被拒绝。订阅地址里的密钥保存后不再回显。

订阅规则可以设置包含和排除正则、分辨率、限定字幕组、起始集数和集号偏移。检测到分割放送时会建议偏移量。默认跳过合集、多集包、小数集和总集篇。保存前点「试匹配预览」，可以用订阅源里现有的条目回放一遍规则，看哪些集会下载、哪些被跳过以及原因，不会真的下载。

- **轮询**：放送日前后 12 小时内每 15 分钟检查一次，其他时间每 2 小时一次。放送日按 `TZ` 设定的时区计算。「订阅」页可以「立即拉取全部」。
- **集号**：能识别 `[09(57)]`、`[10v2(22)]`、`【11（23）】` 这类括号里附带总集数的写法，按季内集号入库。顺序颠倒或混着范围的标题会标记为「未识别集号」，不会下载。
- **只追 WEB**：标明是 BD 或原盘的发布不会进入追更，已经有 BD 的集也不会被 WEB 覆盖。
- **v2 修订**：默认关闭。在「设置 → 新番追更」打开全局开关，并在订阅里勾选允许后，同字幕组、同为 WEB、扩展名也相同的 v2、v3 修订版会原子替换旧集。
- **自动停订**：目标集全部到齐后 7 天、出现 `[FIN]`、`[END]` 或 `[完]` 终集后 7 天，或者已经有集入库但连续 21 天没有新集，订阅会自动停止。取消订阅只停止轮询，已入库的文件保持不变。
- **下载与入库**：「设置 → 新番追更」可以指定 qBittorrent 分类和全局排除正则。单集下载完成后整理到「追番目录」，已有片单的季沿用原来的目录。入库后会停种并删除下载源，规则和整季下载相同。

## Bangumi 账号

在「设置 → Bangumi 账号」填写 Bangumi 个人令牌（登录 Bangumi 后在[个人令牌页面](https://next.bgm.tv/demo/access-token)创建），点「测试 Bangumi 连接」确认账号后保存。

- **收藏同步**：保存后读取一次你的动画收藏，之后每 6 小时一次，也可以点「立即同步收藏」。只读动画，不读书籍、音乐和游戏。
- **海报墙和首页**：海报左上角的类型标签旁标出「在看」「想看」「看过」等，筛选里多一项「Bangumi 收藏」。首页多一排「Bangumi 在看」，每张卡片照常写着没收、在路上还是已就绪。
- **看完回写（默认关闭）**：勾选「Plex 看完一集，在 Bangumi 标为看过」后，Plex 账户看完的集会在 Bangumi 上点格子。规则：
  - 只处理你在 Bangumi 上「在看」「想看」「搁置」的条目，「看过」「抛弃」的不碰；只会标看过，不会取消。
  - 「想看」「搁置」的条目先改成「在看」再标集数；这一部的正片全部看过时，整部标为「看过」。
  - 用和海报墙相同的对照找到 Plex 里的集。条目从哪一集开始就从哪一集算第 1 集，所以分割放送的后半（Plex 里是 S01E13–E24）也能对上。一个条目横跨 Plex 里几季时不猜，直接跳过。
  - 标过的集记在本地，Plex 没有新进度时不会再请求 Bangumi。标记会出现在你的 Bangumi 时间线上。
- **令牌失效**：日志里出现「Bangumi 同步失败」，设置页写明原因，10 分钟后再试；换一个令牌保存后立即重新同步。

## 自动洗版

默认关闭。在「设置 → 片源偏好 → 自动洗版」打开后，后台会给已经入库的片单找更好的 BD 整季包，找到就自动下载、入库、换掉旧版本：

- **WEB 换成 BD**：可以选「扫到 BD 就换（任意压制组）」或「只换成指定压制组的 BD」。还在追更的番不洗，等完结停订（或手动取消订阅）之后才开始找。
- **BD 换成指定压制组**：已入库的 BD 不是指定压制组时，扫到指定压制组的版本就换过去。
- **指定压制组**：逗号分隔，越靠前越优先，例如 `VCB-Studio, Moozzi2`。已经是 Moozzi2 的只会再换成 VCB-Studio；已经是排第一的组就不再动。任意压制组的模式下，有多个候选时也先选名单里靠前的。一季里已有几集是名单里的 BD、还剩几集 WEB 时，整季包会把这几集一起换掉，所以只换成同组或更靠前的组。
- **多久扫一次**：每张片单每天搜一次 Nyaa 和动漫花园，后台每分钟最多搜一张，同时进行的洗版下载不超过 2 个（停下来等你处理的不算），名额满了片单页会写明在排队。在设置页点「立即扫描全部片单」或在片单页点「立即检查」可以提前。U2 等私有站不参与自动洗版。
- **旧文件什么时候删**：新版本下载完成、放进媒体库的那一刻才删旧版本，规则和手动下载 BD 完全一样，见[常见问题](#常见问题)里的「WEB 版怎样换成 BD」。下载没完成或没通过核对时，旧文件一直都在。
- **宁可漏掉也不下错**：没有人把关，所以只接受标题里明确就是这部作品的 BDRip / BD Remux 整季包。标题多出一截名字的（续作、外传）、第二季以后没写季号的、年份对不上的、写的集数比这一季多的、只有 OVA 或 SP 的、原盘、720p 及以下、没有做种的都跳过。TMDB 或 TheTVDB 里有同名的另一部作品（比如重制版）时，标题必须写明年份才会下载，查不到有没有同名作品时这次先不下。下载下来的文件清单没有覆盖整季时任务会停下，集号需要核对时和手动下载一样在片单上等你确认。跳过的包可以照旧手动搜索下载。
- **卡住时等你处理**：洗版的下载在下载器里报错、或者文件清单要你核对时，洗版会停下来等你，不会再去下另一个包。新版本只换上了一部分集时也一样：剩下的集在片单里处理好后，点「立即检查」继续。
- **单独关掉某一部**：片单页的「自动洗版」一行里点「这部不洗」，之后可以「恢复洗版」。同一行会写明现在在等什么、正在下什么，或者为什么不洗。命中的发行包记在「日志」里。

## Plex 就绪与观看进度

播放在 Plex 里进行，这里负责把文件准备到「打开 Plex 就能看」。

- **一集怎样算就绪**：文件已经整理进媒体库，字幕到位（或者你标记了不需要）；连接了 Plex 时，还要 Plex 已经扫到这个文件。没有连接 Plex 时，前两条满足就算，状态显示为「已就绪」。
- **卡在哪一步**：没就绪的集会写明原因——追更中、待选片源、下载中、整理中、缺字幕、等 Plex 扫描。
- **三个页面**：「首页」用来挑片和收片。「订阅」展示本周追更、最近收到的集数和需要处理的订阅。「片库」在同一份列表中展示所有片单。订阅中的番剧还没到的集显示「追更中」，下载、整理和就绪进度直接在原卡片上更新。可以按观看进度和片源筛选，也可以批量清理源文件。连接 Plex 后，已入库的集数先显示「等 Plex 扫描」，扫到后变成「Plex 就绪」。
- **进度条怎么读**：一集一格，颜色只有三种意思——绿色是文件已经到位（实心是 Plex 也看到了，浅色是还在等 Plex 扫描），琥珀色是等你处理（缺字幕），灰色是还在路上（下载、整理）。进度条下面带圆点的一行既是图例，也是还差什么。
- **怎么和 Plex 对上**：按作品的 TMDB / TVDB 编号去找 Plex 里编号相同的条目，再按「第几季第几集」逐集对应，不看标题和文件名。Plex 条目要用自带的新版刮削器（Plex TV Series / Plex Movie）或 TMDB、TVDB 旧版刮削器匹配过才有这些编号。同一部作品在几个 Plex 库里都有时，用装着这一季文件的那一个。
- **在 Plex 中打开**：作品详情页和首页主视觉上的这个按钮打开的是这部作品在 Plex 里的页面，从哪一集接着看由 Plex 决定。链接默认走 `app.plex.tv`，需要浏览器登录了能访问这台服务器的 Plex 账号；服务器没有绑定 Plex 账号、只在局域网里用的话，在「设置 → 媒体服务器 → Plex 网页地址」填浏览器能打开的服务器地址（如 `http://nas:32400`），链接就改走服务器自带的网页。
- **观看进度**：同步 Plex 时一并读取每一集的已看、播放进度和最后观看时间，片单上会显示「已看 9 集 · 下一集 S01E10 已就绪」。进度只读，不会写回 Plex；读到的是访问令牌所属那个 Plex 账户的进度，家庭成员或受管用户的进度不在其中。
- **入库后通知 Plex 扫描**：默认开启（「设置 → 媒体服务器」可关）。每次入库、补字幕或换掉旧版本后，应用请 Plex 扫描这部作品的文件夹，30 秒后和 3 分钟后各读一次媒体库，让这一集尽快变成「Plex 就绪」。Plex 看到的路径和这里一样，或者落在「Plex 侧追番目录」下时，只扫这一个文件夹；对不上时改为扫描同类的整个媒体库。扫描需要服务器管理员的访问令牌，权限不够时「日志」里会写明。
- **实时更新（需要 Plex Pass）**：「设置 → 媒体服务器」里有一个 Webhook 地址，复制到 Plex 的「设置 → Webhooks」。之后 Plex 扫到新文件或者你看完一集，这里几秒内更新；不填则每 15 分钟同步一次。Plex 服务器必须能访问到这个地址。地址里带一段随机密钥，它本身就是凭证，不要公开；泄露了点「换一个地址」，旧地址立刻失效。收到通知后，应用只把它当作提示，再用你的令牌向 Plex 重新读取对应条目，不采信通知里写的内容。

## 入库规则

```text
TV Shows/
└── 星轨档案/                             # 默认只用作品名，可改为带年份或 TMDB ID
    ├── S00/                              # 数据库收录的特别篇
    ├── S01/
    │   ├── S01E01 - 星轨档案 (2023).mkv
    │   ├── S01E01 - 星轨档案 (2023).zh.srt   # 选中的中文字幕
    │   ├── S01E01 - 星轨档案 (2023).chi.srt  # 其余语言各一份：繁体 .chi、日文 .ja、英文 .en
    │   └── Other/
    │       └── NCOP.mkv                  # OP、ED、采访等视频特典
    └── Other/                            # 跨季合集里无法判断归属的花絮
```

- **命名**：在「设置 → 目录与入库 → 整理命名」中分别配置剧集和电影的文件夹格式（只有名称、名称 + 年份、名称 + 年份 + TMDB ID，默认均只有名称）与文件名 Jinja2 模板。剧集单集模板须包含季集编号（如 `{{title}} - {{season_episode}}{% if episode_title %} - {{episode_title}}{% endif %}`），季文件夹固定为 `S01`；电影文件名默认仅使用作品标题（`{{title}}`），可按需加入年份、原名或 TMDB ID；扩展名自动添加。修改只影响之后整理的作品：已入库的文件保留原名，同一部作品的新文件继续放进原来的文件夹；与其他作品重名时会自动加上年份或 ID。
- **外挂音轨**随视频自动入库。同一下载包里的剧集、电影和视频特典都支持 MKA、AC3、DTS、FLAC 等格式。例如 `电影名.mp4` 和 `电影名.jpn.mka` 会无损合并为一个 MKV，保留原视频、原音轨和内封字幕。仅标为 `Audio/Japanese 5.1.mka` 的音轨也能与该目录旁的唯一视频配对。成品将内外音轨中声道数最多的一条设为默认，原默认音轨并列最多时优先保留。遇到无法区分的剪辑版本时会跳过有歧义的音轨。
- **没有字幕的正片**：照常入库，之后可以补字幕。
- **下载包里的字幕包**：ZIP、7z 和 RAR 在入库时自动解开，RAR 分卷（`.part1.rar`、`.part2.rar`… 或 `.rar`、`.r00`…）从第一卷读起，等所有分卷下载完再读。包里可以分文件夹放（如 `SC/`、`TC/`、`JP/`）。只取出字幕文件，放进应用自己的数据目录，不会在下载目录里写任何文件，正在做种的下载不受影响。字幕按文件名配对到集，改成正片成品的文件名，再按文件名和所在文件夹判断语言、加上 Plex 认的后缀：选中的中文字幕是 `.zh`，另有繁体时为 `.chi`，日文 `.ja`，英文 `.en`；对不上集的放进 `Other/Subtitles`。加密的、带嵌套压缩包或不安全路径的包不处理。
- **扫图、OST 和说明文件**：清理时一起删除，不进媒体库。字体会收集到「字体目录」并去重，压缩包里的也一样，RAR 分卷也会从第一卷读出。字幕包要等里面的字幕全部入库后，才随下载源一起删除，分卷一起删；读不了或缺分卷的包会让整个下载保留。
- **发行组**：「设置 → 片源偏好」中有 20 个已验证的常见 BD 压制组，也可以自己填写组名。「优先发行组」只影响搜索排序；自动洗版要换成哪些组在同一页的「指定压制组」里另填。详见[支持名单与文件名样本](docs/09-bd-auto-organize.md#常见压制组兼容性)。
- **片源标签**：先看本应用记录的每一集来源，再看 Plex 里的文件。判断 Plex 文件时，依次参考媒体库的默认片源、文件是否在追番目录里、文件名中的 `BDRip`、`BluRay`、`WEB-DL` 等标记，最后才看音视频特征：无损或 BD 常见的音轨、高码率、PGS 等图形字幕和 MKV 外挂字幕算作 BD，MP4 和只带内封字幕的 MKV 算作 WEB。识别不准时，可以在「设置 → 媒体服务器」把某个 Plex 媒体库设为默认 BD 或默认 WEB，也可以在作品页切换为 BD 或 WEB。
- **目录保护**：媒体库和字体目录首次写入时会放一个 `.hoshi-library` 标记文件。之后目录如果没挂载、变成空目录或被替换，入库和清理会暂停，不会把文件写进容器内部。

## 常见问题

<details>
<summary><b>忘记了网页里设置的密码</b></summary>

停止应用，运行下面的命令，再启动后用 `ANIMEBD_ADMIN_PASSWORD` 登录：

```sh
docker compose run --rm archive python -m backend.reset_password
```
</details>

<details>
<summary><b>私种入库后会停止做种吗？</b></summary>

会。入库核对通过后，所有自有种子都会停止做种并被移除，私种也不例外，追番下载的单集也一样。如果站点有做种要求，请自行留意。多个片单共用同一个种子时，会等全部入库后再清理。
</details>

<details>
<summary><b>为什么片单显示「已归档（保留源文件）」？</b></summary>

出现以下情况时，应用会保留源文件，并在片单上写明原因：校验失败，任务属于其他工具，或者包里有无法识别用途的文件。
</details>

<details>
<summary><b>怎样手动清理下载源文件？</b></summary>

在「片库」的作品卡片或片单详情页点「清理源文件」。要一次清理几张片单，先点「片库」页筛选条右侧的「多选清理」，勾选片单（「全选」只选当前筛选结果里可清理的片单），再点底部的「清理源文件」。只有至少一个任务已经下载完成的片单才有这个选项。

确认前会先显示预览：要移除几个下载任务、删除多少文件和多大体积，还会列出没有入库记录的视频，例如菜单、CM 或还没整理的正片。确认后，应用会先把字体收集到字体目录，再从 qBittorrent 移除任务、停止做种，并删除种子清单里的全部文件。媒体库里的文件不受影响，下载目录里不属于这个种子的文件也会保留。删除后不会留下空文件夹：群晖的 `@eaDir` 索引数据和系统生成的 `Thumbs.db`、`.DS_Store` 会一起删掉，文件夹里还有你自己的文件时才会保留。自动清理也一样。

以下情况不会清理，预览里会写明原因：

- 下载还没完成，或者下载器正在校验、移动文件。
- 任务不是片库添加的，或者在下载器里已经找不到。
- 另一张片单也在使用同一个下载。把这几张片单一起选上就能清理。
</details>

<details>
<summary><b>追番下载的 WEB 版怎样换成 BD？</b></summary>

默认不会自动换：追更只收 WEB 发布。想收藏 BD 时，在作品页选「搜索 BD 发行包」整季下载；想让它自己换，打开[自动洗版](#自动洗版)。两种方式入库时的处理相同。

BD 下载完成、入库时，会先删除媒体库里同一部作品同一集的旧版本，再放入 BD：

- 旧版本可以是追更的 WEB，也可以是之前下载的其他组 BD，包括放在追番目录里的。旧正片的外挂字幕一起删除。
- 旧 BD 发行包在该季 `Other` 目录里的 OP/ED、花絮等特典，在这一季的正片全部被替换后一起删除，换成新发行包的特典。
- 手动或其他工具放进同一季目录的旧正片，只要文件名标明是同一集（如 `S01E01-…[BDRIP].mkv`），也一起删除，连同同名字幕。这一季目录里的这类旧正片全部删除后，该季 `Other` 目录和剧集根目录 `Other` 里标明这一季的特典（如 `S01-NCOP.mkv`）也一起删除。
- 只处理这次下载的季。同一部作品的其他季、剧集根目录 `Other` 里没有标明季的特典不动。
- 本应用入库过、之后又被改动的文件保持原样。
- 已经入库的 BD 也会按这些规则补清理：之后放进同一季目录的旧版本，会在下一次检查（最多半小时）时删除。
- 旧片单里被替换的集显示「已换成 BD 版」，不再重新入库，追更订阅也不会再下载这些集的 WEB 版。日志里记录替换了几集、删除了几个文件。
</details>

<details>
<summary><b>支持 RAR 和加密的字幕包吗？</b></summary>

都支持。在线字幕包和手动上传都可以直接用 RAR（含 RAR5），和 ZIP、7z 一样自动解压并预览整季匹配。下载包里自带的 RAR 入库时自动解开，分卷也可以。解 RAR 用的是随 Python 依赖安装的 RARLAB 官方解压库，不需要另装 unrar 等系统组件。

加密的 ZIP（传统加密和 AES 加密）、7z、RAR 会提示输入解压密码，加密了文件名的 7z 和 RAR 也可以，输错可以重输。密码只用于这次解压，不会保存。ZIP 的中文密码先按 UTF-8 尝试，不对再按 GBK 尝试，兼容中文 Windows 上的旧压缩工具。7z 和 RAR4 没有密码校验值，输错时提示“解压密码不正确，或压缩包已损坏”。

上传和在线字幕包一次只读一个文件，分卷包请先手动解压，再上传其中的字幕文件。下载包里自带的加密字幕包没法询问密码，不会解开，下载源也会保留。
</details>

## 本地开发

后端使用 Python 3.12（3.11 也能跑回归），前端使用 Node 22.12 或以上版本（镜像和 CI 用 Node 26），克隆前先装好 [Git LFS](https://git-lfs.com)。检查真实媒体和合并音轨需要 `ffprobe` 和 `ffmpeg`，放在 PATH 中即可，也可以用 `FFPROBE_PATH`、`FFMPEG_PATH` 指定路径。

```sh
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-dev.txt -c constraints.txt
npm --prefix frontend ci
npm --prefix frontend run build
python -m uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8787 --no-access-log
```

- 接口文档在 <http://127.0.0.1:8787/api/docs>，前端热更新用 `npm --prefix frontend run dev`。
- 运行状态默认保存在 `.state/showcase`（演示）、`.state/demo`（虚构条目库）或 `.state/live`，启动时自动执行迁移。每个文件夹里有哪些数据库、各自存什么、为什么主库用 Alembic 而其余用 `user_version`，见 [`backend/db.py`](backend/db.py) 开头的说明；备份用 `python -m backend.backup <目录>`（`--state` 指定状态目录）。
- 后台任务（下载处理、海报墙更新、RSS 追番、自动洗版）共用 [`backend/background.py`](backend/background.py) 的线程生命周期；`create_app` 只负责组装，接口按领域放在 `backend/routes/` 等路由模块里。
- 前端的定时刷新统一用 [`frontend/src/polling.ts`](frontend/src/polling.ts)，标签页切到后台时会自动暂停，新增轮询请不要直接用 `setInterval`。
- 接口的请求体和主要响应写在 [`backend/schemas/`](backend/schemas) 里（只作文档，不过滤返回值），`/api/docs` 据此生成；`tests/test_api_contract.py` 会用演示数据核对真实响应，文档里没写的字段会让测试失败。改了模型或路由的 `responses=` 后，运行 `npm --prefix frontend run gen:api` 重新生成前端类型，并提交 `frontend/src/api/openapi.json` 和 `schema.ts`；CI 用 `check:api` 检查它们是否最新。页面代码从 `frontend/src/api/types.ts` 引用类型。
- 直接调用 API 的脚本请注意：请求校验失败（422）时 `detail` 是一句中文说明，不再是 FastAPI 默认的错误列表；字幕、字幕包和自定义图片上传改为 `multipart/form-data`（文件放在 `file` 字段），旧的 base64 JSON 写法暂时还能用，但已弃用。导出接口文档：`python scripts/export_openapi.py [输出文件]`。
- 样式用 CSS 级联层，层序在 `frontend/src/style.css` 开头一次声明：`base, pages, quiet, starlight, reduced-motion`。新页面的样式放进 `@layer pages { … }`。规则谁生效由所在的层决定，与样式表加载顺序无关，所以页面可以按需加载。尽量不用 `!important`：在层里它只对行内样式有用，而且跨层时优先级是反过来的（前面层的 `!important` 反而更高）。
- 订阅、片库、日志、设置四个页面按需加载，首屏渲染后在空闲时预加载。新增只从导航进入的页面时，在 `frontend/src/main.tsx` 的 `lazyRoutes` 里加一项，并用 `lazyModule(...).page(...)` 包装。
- 新代码在 `DEBUG` 级别可以记录完整异常（日志会脱敏），`ERROR` 级别只写异常类型，不写异常原文。
- 产品边界和模块分工见[产品需求](docs/01-product.md)和[开发任务书](docs/02-agent-handoff.md)。

<details>
<summary><b>测试</b></summary>

```sh
python -m pytest -q
ruff check                           # 后端 lint，配置在 ruff.toml，只检查不格式化
npm --prefix frontend run lint       # 前端 ESLint，警告不算失败
npm --prefix frontend run check:api  # 前端接口类型是否与后端文档一致
npm --prefix frontend run build
npm --prefix frontend run test:e2e   # 没装 Playwright 自带的浏览器时，用 CHROME_PATH 指向已安装的 Chrome
```

CI（`.github/workflows/checks.yml`）把 lint、后端、前端、端到端测试和镜像构建分成并行作业，端到端测试再按用例文件分成三份同时跑；镜像作业还会启动演示模式做一次健康检查。ruff 的版本钉在 `constraints.txt`，升级时同时改 `requirements-dev.txt` 里的范围。

浏览器回归给每个用例文件在临时目录里新起一台演示后端，构造虚构条目库（主视觉和标题 Logo 的用例改用 TRIGGER 演示片库），文件之间互不影响，可以多个 worker 并行；每个 worker 从 `ANIMEBD_E2E_PORT`（默认 18879）起占两个端口，和别的测试撞端口时换一个起点。覆盖目标集缺失、强制字幕、同名电影、跨库拆季和不同集序等情况。在 Windows 上重现实机下载与清理：

```powershell
python scripts/verify_l3.py --qb "C:/Tools/qBittorrent/qbittorrent.exe" --second-volume "D:/"
```

历次验收记录见 [docs/](docs)。
</details>

<details>
<summary><b>更新内置的 Bangumi 数据</b></summary>

从 Bangumi 官方公开归档下载全量 ZIP，核对 SHA-256 后执行下面的命令，其中 `--updated` 填该归档的 `created_at`：

```sh
python -m scripts.build_bangumi_index archive.zip --updated 2026-11-17T21:04:20Z
```
</details>

## 免责声明

本项目只是一个整理工具，不提供、不托管也不分发任何影视资源。请只用它管理你有权获取的内容，并遵守所在地法律以及各站点的规则。

## 致谢

- [Bangumi 番组计划](https://bgm.tv) 与 [Bangumi Archive](https://github.com/bangumi/Archive)：提供海报墙的条目数据
- [TMDB](https://www.themoviedb.org) 与 [TheTVDB](https://thetvdb.com)：提供作品元数据
- [qBittorrent](https://www.qbittorrent.org)、[Plex](https://www.plex.tv)、[Prowlarr](https://prowlarr.com)、[FFmpeg](https://ffmpeg.org)

登录页背景是一面由当季新番封面组成的海报墙，封面在浏览时从 Bangumi 加载。在线封面和第三方元数据的署名见应用内的「数据来源」页面。

<div align="center"><sub>如果它帮你省下了整理片库的时间，欢迎点一个 ⭐</sub></div>
