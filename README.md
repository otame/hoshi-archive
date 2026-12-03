<div align="center">

<img src="frontend/public/art/logo.svg" width="112" alt="星轨片库">

# 星轨片库 · Hoshi Archive

**自托管的动画蓝光收藏应用**<br>
在海报墙上挑番，整季交给 qBittorrent，下完自动整理进 Plex。

[![Offline regressions](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml/badge.svg)](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Plex](https://img.shields.io/badge/Plex-ready-EBAF00?logo=plex&logoColor=black)

[功能](#功能) · [截图](#截图) · [快速开始](#快速开始) · [接入媒体环境](#接入自己的媒体环境) · [入库规则](#入库规则) · [常见问题](#常见问题) · [本地开发](#本地开发)

<img src="docs/screenshots/wall-dark.jpg" width="880" alt="海报墙（深色）">

</div>

## 功能

- **海报墙**：内置 Bangumi 官方归档的动画索引，按年份、季度、月份、类型、地区和评分筛选。历史年份离线可看，新数据后台刷新。
- **搜索**：按作品名、别名或条目 ID 搜索，使用 TMDB 或 TVDB 作为元数据来源。
- **整季下载**：选季、选片源站点（Nyaa、动漫花园，以及通过 Prowlarr 接入的 U2），选中 BDRip 后一键交给 qBittorrent。单集、错季和缺集的发行包会被拦下来。
- **自动入库**：按 Plex 习惯的 `S01`、`S00`、`Other` 目录整理正片、字幕和视频特典。匹配到外挂音轨时，无损封装成 MKV。
- **字幕**：在线搜索 VCB 论坛和喵萌奶茶屋，或上传 ZIP、7z、单份字幕。确认前可预览整季匹配结果，优先匹配简体中文对白。
- **入库后清理**：核对成品后，自动停种、移除任务、删除下载源，字体单独归档。只要有一项核对不过，就整包保留。
- **Plex 同步**：海报下沿标出「已入库」，可以按已下载或未下载筛选。
- **为自托管而做**：登录与会话管理、内网 HTTPS 证书工具、健康检查、非 root 运行，界面支持浅色和深色。

## 截图

| 浅色 | 深色 · 筛选 |
| :---: | :---: |
| <img src="docs/screenshots/wall-light.jpg" alt="海报墙（浅色）"> | <img src="docs/screenshots/filters-dark.jpg" alt="筛选浮层（深色）"> |

> 截图来自内置的离线演示库，海报和评分都是虚构的。

## 快速开始

需要 Docker 和 Docker Compose。

```sh
git clone https://github.com/otame/hoshi-archive.git
cd hoshi-archive
docker compose up --build -d
```

打开 <http://127.0.0.1:8787>。首次启动是**离线演示模式**，自带虚构目录、可播放的小 MKV 和字幕样本，不需要任何账号。

试一遍完整流程：

1. 在首页搜索「星轨档案」，按海报和年份选中 2023 年的剧集。
2. 选第一季和片源站点，点「搜索片源」。
3. 选中 BDRip，点「确认下载」。
4. 在「下载单」查看进度、字幕和入库结果，在「日志」查看处理记录。

> [!NOTE]
> 默认管理员账号是 `admin`，没有预设密码，所以首次启动时不需要登录。要开启登录，在 `.env` 中设置 `ANIMEBD_ADMIN_PASSWORD` 后运行 `docker compose up -d`。

## 接入自己的媒体环境

1. **切换到真实模式**：复制 [`.env.example`](.env.example) 为 `.env`，把 `ANIMEBD_MODE` 改为 `live`。`ANIMEBD_DATA_VOLUME` 指向同时包含下载目录和媒体库的数据目录，`ANIMEBD_STATE_VOLUME` 指向应用自己的持久目录，然后重新 `docker compose up -d`。演示模式和真实模式使用各自独立的数据库。
2. **连接服务**：在「设置 → 连接」中填写：
   - TMDB v3 API Key 或 v4 Read Access Token，或者 TVDB v4 API Key（订阅型 key 另需 PIN）。
   - qBittorrent 的 WebUI 地址和 API Key。API Key 在 qBittorrent 5.2 及以上版本的「选项 → WebUI」中生成。
   - 可选：U2 搜索需要能查询 U2 的 Prowlarr、它的 API key 和 indexer ID；OpenSubtitles 自动下载需要应用 key 和用户授权。
3. **指定目录**：在「目录与入库」中设置下载目录、TV 库和电影库，例如 `/data/downloads`、`/data/TV Shows`、`/data/Movies`。如果 qB 报告的路径是 `/downloads`，添加一条路径映射。首次处理真实内容时，可以在选季页打开「入库前预览」先看一眼。
4. **接入 Plex**：在 Plex 中把 TV 和电影分别设为媒体库根目录。然后在「设置 → 媒体服务器」填写 Plex 地址和访问令牌，保存并同步。
5. **海报墙更新**：「设置 → 海报墙更新」默认每 7 天同步当年、相邻年份和浏览过的年份，间隔可设为 1 至 365 天，也可以手动立即更新。

<details>
<summary><b>网络代理</b></summary>

「设置 → 网络代理」可以继承 `.env` 中的 `ANIMEBD_BANGUMI_PROXY`，也可以填写自定义 HTTP(S) 地址或关闭代理。Bangumi、TMDB、TheTVDB、Nyaa 和动漫花园可以分别选择是否走代理，两个公开片源可以在这一页直接测试。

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
</details>

## 入库规则

```text
TV Shows/
└── 星轨档案/                             # 默认只用作品名，可改为带年份或 TMDB ID
    ├── S00/                              # 数据库收录的特别篇
    ├── S01/
    │   ├── S01E01 - 星轨档案 (2023).mkv
    │   ├── S01E01 - 星轨档案 (2023).chs.srt
    │   └── Other/
    │       └── NCOP.mkv                  # OP、ED、采访等视频特典
    └── Other/                            # 跨季合集里无法判断归属的花絮
```

- **命名**：在「设置 → 目录与入库 → 整理命名」中选择剧集文件夹格式（只有名称、名称 + 年份、名称 + 年份 + TMDB ID），并用 Jinja2 模板定义单集文件名，例如 `{{title}} - {{season_episode}}{% if episode_title %} - {{episode_title}}{% endif %}`。模板须包含季集编号；季文件夹固定为 `S01`，扩展名自动添加。修改只影响之后整理的剧集：已入库的集保留原名，同一部剧的新集继续放进原来的文件夹；与其他作品重名时会自动加上年份或 ID。电影命名不变。
- **外挂音轨**：例如 `S01E01.mkv` 搭配 `S01E01.mka` 时，会把原视频、原音轨、内封字幕和外挂音轨无损封装成一个 MKV。声道数最多的音轨设为默认。
- **没有字幕的正片**：照常入库，之后可以补字幕。
- **扫图、OST 和说明文件**：清理时一起删除，不进媒体库。字体会收集到「字体目录」并去重，压缩包里的也一样。
- **发行组**：「设置 → 片源偏好」中有 20 个已验证的常见 BD 压制组，也可以自己填写组名。这个设置只影响搜索排序。详见[支持名单与文件名样本](docs/09-bd-auto-organize.md#常见压制组兼容性)。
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

会。入库核对通过后，所有自有种子都会停止做种并被移除，私种也不例外。如果站点有做种要求，请自行留意。多个下载单共用同一个种子时，会等全部入库后再清理。
</details>

<details>
<summary><b>为什么下载单显示「暂缓清理」？</b></summary>

出现以下情况时，应用会保留源文件，并在下载单上写明原因：校验失败，任务属于其他工具，或者包里有无法识别用途的文件。
</details>

<details>
<summary><b>支持 RAR 字幕包吗？</b></summary>

不支持。请先手动解压，再上传其中的字幕文件，或重新打包成 ZIP 或 7z。
</details>

## 本地开发

后端使用 Python 3.12（3.11 也能跑回归），前端使用 Node 22 或以上版本。检查真实媒体和合并音轨需要 `ffprobe` 和 `ffmpeg`，放在 PATH 中即可，也可以用 `FFPROBE_PATH`、`FFMPEG_PATH` 指定路径。

```sh
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-dev.txt -c constraints.txt
npm --prefix frontend ci
npm --prefix frontend run build
python -m uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8787 --no-access-log
```

- 接口文档在 <http://127.0.0.1:8787/api/docs>，前端热更新用 `npm --prefix frontend run dev`。
- 运行状态默认保存在 `.state/demo` 或 `.state/live`，启动时自动执行 Alembic 迁移。
- 产品边界和模块分工见[产品需求](docs/01-product.md)和[开发任务书](docs/02-agent-handoff.md)。

<details>
<summary><b>测试</b></summary>

```sh
python -m pytest -q
npm --prefix frontend run build
npm --prefix frontend run test:e2e   # 已有 Chrome 时可设置 CHROME_PATH
```

浏览器回归会在临时目录和独立端口上构造演示库，覆盖目标集缺失、强制字幕、同名电影、跨库拆季和不同集序等情况。在 Windows 上重现实机下载与清理：

```powershell
python scripts/verify_l3.py --qb "C:/Tools/qBittorrent/qbittorrent.exe" --second-volume "D:/"
```

历次验收记录见 [docs/](docs)。
</details>

<details>
<summary><b>更新内置的 Bangumi 数据</b></summary>

从 Bangumi 官方公开归档下载全量 ZIP，核对 SHA-256 后执行下面两条命令，其中 `--updated` 填该归档的 `created_at`：

```sh
python -m scripts.build_bangumi_index archive.zip --updated 2026-11-17T21:04:20Z
python -m scripts.prepare_wall_thumbnails
```
</details>

## 免责声明

本项目只是一个整理工具，不提供、不托管也不分发任何影视资源。请只用它管理你有权获取的内容，并遵守所在地法律以及各站点的规则。

## 致谢

- [Bangumi 番组计划](https://bgm.tv) 与 [Bangumi Archive](https://github.com/bangumi/Archive)：提供海报墙的条目数据
- [TMDB](https://www.themoviedb.org) 与 [TheTVDB](https://thetvdb.com)：提供作品元数据
- [qBittorrent](https://www.qbittorrent.org)、[Plex](https://www.plex.tv)、[Prowlarr](https://prowlarr.com)、[FFmpeg](https://ffmpeg.org)

登录页背景是一面由随应用打包的老动画缩略图组成的海报墙（首播在 2012 年及以前的 Bangumi 公开条目）。在线封面和第三方元数据的署名见应用内的「数据来源」页面。

<div align="center"><sub>如果它帮你省下了整理片库的时间，欢迎点一个 ⭐</sub></div>
