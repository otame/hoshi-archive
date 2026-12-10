# 群晖套件

把星轨片库打成一个原生的群晖套件（`.spk`）：不用 Docker，服务直接跑在 DSM 上，
套件中心里能看到它，主菜单里有图标，点开就是网页。

- 适用：DSM 7.2 及以上，x86_64 机型。
- 依赖：SynoCommunity 的 **python314** 和 **ffmpeg8** 两个套件（安装时套件中心会检查）。
  其余 Python 依赖在打包时按 NAS 的平台下载好，随套件带上，安装时不需要联网。
- RAR 字幕包里压缩过的文件要用系统 PATH 中的 unrar、7z、bsdtar 或 unar 解开。找不到时片单上会提示，
  下载源整包保留，其他功能不受影响。
- 以「正式使用」模式运行，由套件自己的账号 `hoshi-archive` 执行，不是 root。

## 打包

需要 Node、[uv](https://docs.astral.sh/uv/) 和 tar，macOS / Linux 都可以：

```bash
packaging/synology/build.sh
```

产物在 `dist/hoshi-archive-<版本>-x86_64.spk`。端口和用到的共享文件夹在打包时确定：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `PORT` | `8787` | 网页端口 |
| `VOLUME` | `/volume1` | 共享文件夹所在的存储空间 |
| `DOWNLOAD_SHARE` | `Download` | 下载器保存文件的共享文件夹 |
| `TV_SHARE` | `Animes` | 剧集库 |
| `MOVIE_SHARE` | `Movies` | 电影库 |
| `TRACKING_SHARE` | `bangumi` | 追番目录；设为空则和剧集库放一起 |

例如：`PORT=8790 TV_SHARE=video TRACKING_SHARE= packaging/synology/build.sh`

## 安装

1. DSM → 套件中心 → 手动安装，选择 `.spk`。第三方套件会有一次确认提示。
2. 向导第一步设置管理员密码（账号固定为 `admin`），第二步列出套件账号将获得读写权限的共享文件夹。
3. 装完从主菜单打开「星轨片库」，或访问 `http://<NAS 地址>:<端口>`。

不要用 `synopkg install` 从命令行装：那样不会出现向导，没有密码，服务不会在局域网上启动。

## 装完之后在设置页里填

- **下载器**：qBittorrent 在同一台 NAS 上时填 `http://127.0.0.1:<WebUI 端口>`。
- **路径映射**：SynoCommunity 的 qBittorrent 报告的保存路径是
  `/var/packages/qBittorrent/shares/<共享名>`，需要加一条映射到 `/volume1/<共享名>`。
- **Plex**：同一台 NAS 上填 `http://127.0.0.1:32400` 和令牌；「Plex 网页地址」填浏览器能打开的
  `http://<NAS 地址>:32400`。
- **TMDB 密钥**。

下载目录和媒体库不在同一个共享文件夹时，入库用的是复制而不是硬链接（群晖的每个共享文件夹是独立的子卷）。

## 文件在哪

| 位置 | 内容 |
| --- | --- |
| `/var/packages/hoshi-archive/target` | 程序（升级时整体替换） |
| `/var/packages/hoshi-archive/var/state` | 数据库和设置（升级时保留） |
| `/var/packages/hoshi-archive/var/hoshi-archive.log` | 运行日志 |

卸载不会动共享文件夹里的任何媒体文件，也不会收回已经授予的共享文件夹权限（在 控制面板 → 共享文件夹 里可以手动去掉）。
