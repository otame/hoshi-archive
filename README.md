<div align="center">

<img src="frontend/public/art/logo.svg" width="112" alt="星轨片库">

# 星轨片库 · Hoshi Archive

**自托管的动画收藏与追番应用**<br>
在海报墙上挑番，新番按 RSS 逐集追更，蓝光整季交给 qBittorrent 或 115 云下载，下完自动整理进 Plex。

[![Offline regressions](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml/badge.svg)](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Plex](https://img.shields.io/badge/Plex-ready-EBAF00?logo=plex&logoColor=black)

[功能](#功能) · [截图](#截图) · [快速开始](#快速开始) · [接入媒体环境](#接入自己的媒体环境) · [入库规则](#入库规则) · [常见问题](#常见问题) · [本地开发](#本地开发)

<img src="docs/screenshots/wall-dark.jpg" width="880" alt="首页（深色）">

</div>

## 功能

- **挑番与海报墙**：内置 Bangumi 官方动画索引与当季放送表，支持多维筛选和 TMDB / TheTVDB 搜索；自动刮削多语言海报、标题 Logo 与横幅，可选绑定 Bangumi 账号同步收藏并回写进度。
- **新番追更**：订阅 Mikan 蜜柑、AniBT、AnimeGarden 或自定义 RSS，支持正则、字幕组与集号偏移过滤，按放送日轮询自动下载、入库与完结停订。
- **蓝光整季与自动洗版**：从 Nyaa、动漫花园和 Prowlarr（U2）搜索 BDRip / Remux 整季及多季合集，一键交给 qBittorrent；支持自动将完结的 WEB 洗版为 BD 或指定压制组。
- **115 云下载加速**：可通过 OpenList 将公开整包交给 115 云下载后回传校验入库，也可为 qBittorrent 中的公开单集或整包批量加速。
- **自动整理与字幕**：按 Plex 规范整理 `S01` / `S00` / `Other` 目录，自动解压包内 ZIP / 7z / RAR（含分卷）字幕并无损封装外挂音轨；后台自动为缺中文字幕的片单（含 Plex 认领作品）从 VCB 论坛和喵萌奶茶屋补全整季字幕包，也支持在线搜索、OpenSubtitles 或手动上传。
- **Plex 深度联动**：播放交给 Plex，这里负责准备到「Plex 就绪」——入库后自动触发局部扫描、同步观看进度（支持 Plex Pass Webhook 实时更新），也可无损认领 Plex 中已有的动画。
- **为自托管设计**：成品核对通过后自动停种删源并归档字体；支持登录鉴权、内网 HTTPS、网络代理、在线备份、非 root 运行及深浅双色主题。

## 截图

|                        首页片架 · 浅色                         |                          海报墙筛选 · 深色                          |
| :-----------------------------------------------------------: | :-------------------------------------------------------------: |
|   <img src="docs/screenshots/wall-light.jpg" alt="首页片架与海报墙（浅色）">   |  <img src="docs/screenshots/filters-dark.jpg" alt="海报墙筛选浮层（深色）">   |
|                         **订阅 · 浅色**                          |                        **片库 · 深色**                        |
| <img src="docs/screenshots/tracking-light.jpg" alt="订阅页（浅色）"> | <img src="docs/screenshots/collections-dark.jpg" alt="片库页（深色）"> |

> 截图来自离线测试库（`ANIMEBD_DEMO_PACK=fixtures`）与本地模拟 Plex，条目和发布记录均为虚构。

## 快速开始

需要 Docker、Docker Compose 和 [Git LFS](https://git-lfs.com)（内置 Bangumi 索引使用 Git LFS 存储）。

```sh
git lfs install
git clone https://github.com/otame/hoshi-archive.git
cd hoshi-archive
docker compose up --build -d
```

> [!TIP]
> - 克隆前未装 `git-lfs` 时，在仓库目录补跑一次 `git lfs pull` 再构建。
> - **直接使用预构建镜像**：将 `compose.yaml` 中的 `build: .` 改为 `image: ghcr.io/otame/hoshi-archive:latest`（支持 amd64 / arm64），执行 `docker compose pull && docker compose up -d`。
> - **群晖原生套件**：每个 `v*` Release 均附带 DSM 7.2+（x86_64）的 `.spk` 安装包，详见 [`packaging/synology`](packaging/synology/README.md)。

启动后访问 <http://127.0.0.1:8787>。首次运行为**演示模式**（内置 TMDB 刮削的 TRIGGER 作品数据，下载与入库为模拟流程；设 `ANIMEBD_DEMO_PACK=fixtures` 可切换为完全离线的虚构库）。

默认管理员账号为 `admin`，未设密码时免登录；在 `.env` 中设置 `ANIMEBD_ADMIN_PASSWORD` 后重启容器即可开启登录验证。

## 接入自己的媒体环境

1. **切换到真实模式**：复制 [`.env.example`](.env.example) 为 `.env`，修改 `ANIMEBD_MODE=live`，配置同时包含下载与媒体库的 `ANIMEBD_DATA_VOLUME`、持久化目录 `ANIMEBD_STATE_VOLUME` 以及时区（如 `TZ=Asia/Shanghai`），然后重新 `docker compose up -d`（演示模式与真实模式数据库相互独立）。
2. **连接元数据源与下载器**：
   - 「设置 → 元数据」：填写 TMDB（v3 API Key 或 v4 Read Access Token）或 TVDB v4 API Key。
   - 「设置 → 下载与字幕」：填写 qBittorrent 5.2+ 的 WebUI 地址和 API Key；按需配置 Prowlarr（U2）、OpenSubtitles 或 OpenList（115 云下载）。
3. **配置目录**：在「设置 → 目录与入库」填写下载目录、剧集库、电影库和可选的「追番目录」（留空则与剧集库相同）；若下载器看到的路径与容器内不同，一并添加「下载器路径映射」。
4. **接入 Plex 与 Bangumi（可选）**：
   - 「设置 → 媒体服务器」：填写 Plex 地址和访问令牌，保存并同步；有 Plex Pass 可复制页面中的 Webhook 地址到 Plex 实现秒级进度与就绪同步；已有的媒体库作品可直接在此认领进片库。
   - 「设置 → 海报墙与收藏」：海报墙默认每 7 天自动同步公共目录；填入 Bangumi 个人令牌可同步动画收藏并可选回写观看进度。

> [!NOTE]
> - 进阶功能详情（RSS 追更、多季合集、自动洗版、字幕自动补全、115 云下载、Plex 认领与 Bangumi 回写）见 **[使用指南](docs/guide.md)**。
> - 生产部署与运维（网络代理、局域网与 HTTPS 证书、权限安全、日志脱敏、在线备份与恢复）见 **[部署与运维](docs/deployment.md)**。

## 入库规则

```text
TV Shows/
└── 星轨档案/                             # 默认仅作品名，可改为带年份或 TMDB ID
    ├── S00/                              # 元数据库收录的特别篇
    ├── S01/
    │   ├── S01E01 - 星轨档案 (2023).mkv
    │   ├── S01E01 - 星轨档案 (2023).zh.srt   # 选中的中文字幕
    │   ├── S01E01 - 星轨档案 (2023).chi.srt  # 其余语言：繁体 .chi、日文 .ja、英文 .en
    │   └── Other/
    │       └── NCOP.mkv                  # OP、ED、采访等视频特典
    └── Other/                            # 无法确定季归属的作品级花絮
```

- **命名与音轨**：剧集/电影目录格式和 Jinja2 文件名模板可在「设置 → 目录与入库 → 整理命名」自定义；同包外挂音轨（MKA / FLAC / DTS 等）自动无损封装进 MKV。
- **字幕与压缩包**：下载包内 ZIP / 7z / RAR（含分卷）字幕自动解压、按集改名并标语言后缀；缺字幕的正片照常入库，后台默认自动补全整季字幕包，也可手动在线搜索或上传。
- **清理与保护**：成品核对通过后收集字体去重，再自动停种、移任务并删源（异常时整包保留）。媒体库和字体目录首次写入会创建 `.hoshi-library` 标记，防止未挂载时误写入容器内部。
- **压制组兼容**：内置 20 个已验证的常见 BD 压制组，详见 [常见压制组兼容性](docs/09-bd-auto-organize.md#常见压制组兼容性)；更多入库与片源判定细则见 [使用指南](docs/guide.md#入库与字幕细节)。

## 常见问题

<details>
<summary><b>忘记了网页里设置的管理员密码？</b></summary>

停止容器后执行重置，再重启即可用 `.env` 中的 `ANIMEBD_ADMIN_PASSWORD` 登录：

```sh
docker compose run --rm archive python -m backend.reset_password
```
</details>

<details>
<summary><b>私种入库后会停止做种吗？</b></summary>

会。核对通过后所有由本应用创建的下载任务（含私种与追番单集）都会停种、移除并删除源文件。有做种要求的站点请自行留意。
</details>

<details>
<summary><b>为什么片单显示「已归档（保留源文件）」，如何手动清理？</b></summary>

校验失败、任务不属于本应用或包内存在未识别用途的文件时，会整包保留并标明原因。可在片单页或「片库」列表视图（支持多选）预览待删文件后手动清理，媒体库文件不受影响。
</details>

<details>
<summary><b>已经播完但还没有 BD，怎样一次下载整季？</b></summary>

在作品页选「整季下载 → WEB 完结」，从蜜柑或动漫花园选整季包，也可以按集配齐后批量下载。成品直接进入剧集库，不添加订阅。缺集可回到片单补齐，详见[整季下载](docs/guide.md#整季下载)。
</details>

<details>
<summary><b>WEB 版怎样换成 BD？</b></summary>

追更只收 WEB。可在作品页手动下载 BD 整季，或开启[自动洗版](docs/guide.md#自动洗版)。新 BD 核对入库时会自动替换同集旧正片、外挂字幕及对应季的旧特典，旧追更订阅不再重复拉取这些集。追更片单放在单独的追番目录时，BD 会另建一张收藏片单；订阅停了（暂停不算）、BD 片单的目标集包含追更的每一集时，两张在界面上算一页：片库只列 BD 那张，点追更片单也打开 BD 那一页，追更时的记录在它的「记录」里。
</details>

<details>
<summary><b>支持 RAR 和加密字幕包吗？</b></summary>

支持 ZIP、7z 和 RAR（含 RAR5，内置官方解压库无需额外安装 `unrar`）。下载包内自带的 RAR 分卷入库时自动解压；手动上传或在线字幕包支持输入密码解压加密包（密码用后不保存；下载包内加密包会跳过并保留下载源）。
</details>

## 本地开发

需要 Python 3.12、Node 22.12+、[Git LFS](https://git-lfs.com) 以及 `ffmpeg` / `ffprobe`：

```sh
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-dev.txt -c constraints.txt
npm --prefix frontend ci
npm --prefix frontend run build
python -m uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8787 --no-access-log
```

- 接口文档：<http://127.0.0.1:8787/api/docs>；前端热更新：`npm --prefix frontend run dev`。
- 状态默认保存在 `.state/<showcase|demo|live>`，启动自动执行数据库迁移；容器在线备份运行 `docker compose exec archive python -m backend.backup /state/backups/<日期>`（详见 [部署与运维](docs/deployment.md#备份与恢复)）。
- 常用检查与测试：

```sh
python -m pytest -q
ruff check
npm --prefix frontend run lint
npm --prefix frontend run check:api
npm --prefix frontend run test:e2e
```

架构约定、OpenAPI 类型生成、CSS 级联层、设置页模型及内置数据更新见 **[开发与测试指南](docs/development.md)**；产品规格见 [产品需求](docs/01-product.md) 与 [开发任务书](docs/02-agent-handoff.md)。

## 免责声明

本项目仅作为个人媒体整理工具，不提供、不托管也不分发任何影视资源。请只用于管理你有权获取的内容，并遵守当地法律与各站点规则。

## 致谢

- [Bangumi 番组计划](https://bgm.tv) 与 [Bangumi Archive](https://github.com/bangumi/Archive)：提供海报墙条目数据
- [TMDB](https://www.themoviedb.org) 与 [TheTVDB](https://thetvdb.com)：提供作品元数据
- [qBittorrent](https://www.qbittorrent.org)、[Plex](https://www.plex.tv)、[Prowlarr](https://prowlarr.com)、[FFmpeg](https://ffmpeg.org)

在线封面与第三方元数据署名详见应用内「数据来源」页面。

<div align="center"><sub>如果它帮你省下了整理片库的时间，欢迎点一个 ⭐</sub></div>
