<div align="center">

<img src="frontend/public/art/logo.svg" width="112" alt="星轨片库">

# 星轨片库 · Hoshi Archive

**自托管的动画收藏与追番应用**<br>
在海报墙上挑番，新番按 RSS 逐集追更，蓝光整季交给 qBittorrent 或 115 云下载，下完自动整理进 Plex。

[![Offline regressions](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml/badge.svg)](https://github.com/otame/hoshi-archive/actions/workflows/checks.yml)
![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Plex](https://img.shields.io/badge/Plex-ready-EBAF00?logo=plex&logoColor=black)

[功能](#功能) · [截图](#截图) · [快速开始](#快速开始) · [接入媒体环境](#接入自己的媒体环境) · [文档](#文档)

<img src="docs/screenshots/home-dark.jpg" width="880" alt="首页主视觉（深色）">

</div>

## 功能

- **挑番**：海报墙内置 Bangumi 动画索引和当季放送表，可按年份、类型、评分筛选，也能用 TMDB / TheTVDB 搜索；填上 Bangumi 令牌后同步你的收藏。
- **追更**：订阅 Mikan 蜜柑、AniBT、AnimeGarden 或自定义 RSS，新一集发布后自动下载、入库，完结后自动停订。
- **收藏** 支持从 Nyaa、动漫花园和 U2 搜索 BD 整季包，自动把 WEB 换成 BD 或指定压制组的版本。U2 可用账号或 Cookie 直连，私种只交给 qBittorrent。公开资源还可使用 115 云下载。
- **[百度网盘](docs/guide.md#百度网盘)**：通过 OpenList 导入已有文件或持续监控片单目录。可选接入 BaiduPCS-Go 转存分享、提交公开磁力和获取 VCB 首帖字幕。
- **整理** 按 Plex 的目录习惯改名归档，自动匹配字幕、封装外挂音轨。核对通过后按保种设置清理下载源，U2 默认持续保种。
- **Plex 联动**：入库后通知 Plex 扫描并读回观看进度，每部作品只看一个状态「Plex 就绪」；Plex 里已有的动画也可以认领进片库。
- **自托管**：Docker 或群晖套件部署，支持登录、HTTPS、网络代理和在线备份，界面有深浅两套配色。

## 截图

| 首页片架 | 片库 |
| :---: | :---: |
| <img src="docs/screenshots/shelves-light.jpg" alt="首页片架（浅色）"> | <img src="docs/screenshots/collections-dark.jpg" alt="片库（深色）"> |
| **片单详情** | **订阅** |
| <img src="docs/screenshots/detail-dark.jpg" alt="片单详情（深色）"> | <img src="docs/screenshots/tracking-light.jpg" alt="订阅（浅色）"> |

> 截图来自一台群晖 NAS 上实际在用的实例。

## 快速开始

需要 Docker、Docker Compose 和 [Git LFS](https://git-lfs.com)（内置的 Bangumi 索引存在 LFS 里）。

```sh
git lfs install
git clone https://github.com/otame/hoshi-archive.git
cd hoshi-archive
docker compose up --build -d
```

打开 <http://127.0.0.1:8787>。首次启动时片库是空的：海报墙读内置的 Bangumi 索引，不用账号就能浏览；搜索作品、下载和入库要先设好管理员密码、填完设置，见[接入自己的媒体环境](#接入自己的媒体环境)。

- **克隆前没装 Git LFS**：在仓库目录补跑 `git lfs pull` 再构建。
- **不想本地构建**：把 `compose.yaml` 里的 `build: .` 换成 `image: ghcr.io/otame/hoshi-archive:latest`（amd64 / arm64）。
- **群晖**：每个 Release 附带 DSM 7.2+（x86_64）的 `.spk`，见[群晖套件](packaging/synology/README.md)。
- **登录**：管理员账号是 `admin`，没设密码时免登录；在 `.env` 里设置 `ANIMEBD_ADMIN_PASSWORD` 后重启容器即开启登录。
- **更新**：带内置引导器的版本可以在「设置 → 系统更新」里直接更新，见[应用内更新](docs/deployment.md#应用内更新)；更早的版本先更新一次镜像或套件。

## 接入自己的媒体环境

1. **管理员密码和目录**：复制 [`.env.example`](.env.example) 为 `.env`，设置管理员密码 `ANIMEBD_ADMIN_PASSWORD`、数据目录 `ANIMEBD_DATA_VOLUME`（要同时包含下载目录和媒体库）、状态目录 `ANIMEBD_STATE_VOLUME` 和时区 `TZ`，然后重新 `docker compose up -d`，用 `admin` 和这个密码登录。
2. **元数据和下载器**：「设置 → 元数据」填 TMDB 或 TVDB 的密钥，「设置 → 下载与字幕」填 qBittorrent 5.2+ 的 WebUI 地址和 API Key。
3. **目录**：「设置 → 目录与入库」填下载目录、剧集库和电影库；下载器看到的路径和容器里不一样时，加一条「下载器路径映射」。
4. **Plex**（可选）：「设置 → 媒体服务器」填 Plex 地址和访问令牌，保存并同步。

在「设置 → 下载与字幕 → U2 分享园」里可以用账号或 Cookie [登录 U2](docs/guide.md#u2-分享园)。115 云下载和百度网盘的 OpenList 连接统一在「设置 → 下载与字幕 → 网盘连接」管理。OpenSubtitles、Bangumi 账号和 Plex Webhook 的配置方法见[使用指南](docs/guide.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [使用指南](docs/guide.md) | 新番追更、整季下载、多季合集、自动洗版、115 云下载、字幕、Plex 联动与认领、Bangumi 账号、入库规则、常见问题 |
| [部署与运维](docs/deployment.md) | 网络代理、局域网访问与 HTTPS、应用内更新、权限与安全、日志、备份与恢复、重置密码 |
| [群晖套件](packaging/synology/README.md) | 打包、安装和装完后的设置 |
| [开发与测试](docs/development.md) | 本地启动、项目约定、测试与 CI、更新内置数据 |
| [下载、入库与巡检的独立调度](docs/11-scheduling.md) | 任务流转、调度诊断和中断恢复 |

## 免责声明

本项目只是个人媒体整理工具，不提供、不托管也不分发任何影视资源。请只用它管理你有权获取的内容，并遵守当地法律和各站点的规则。

## 致谢

- [Bangumi 番组计划](https://bgm.tv) 与 [Bangumi Archive](https://github.com/bangumi/Archive)：海报墙的条目数据
- [TMDB](https://www.themoviedb.org) 与 [TheTVDB](https://thetvdb.com)：作品元数据
- [qBittorrent](https://www.qbittorrent.org)、[Plex](https://www.plex.tv)、[FFmpeg](https://ffmpeg.org)

在线封面和第三方元数据的署名见应用内的「数据来源」页面。

<div align="center"><sub>如果它帮你省下了整理片库的时间，欢迎点一个 ⭐</sub></div>
