# 群晖套件

把星轨片库打成一个原生的群晖套件（`.spk`）：不用 Docker，服务直接跑在 DSM 上，
套件中心里能看到它，主菜单里有图标，点开就是网页。

- 适用：DSM 7.2 及以上，x86_64 机型。
- 依赖：SynoCommunity 的 **python314** 和 **ffmpeg8** 两个套件（安装时套件中心会检查）。
  其余 Python 依赖在打包时按 NAS 的平台下载好，随套件带上，安装时不需要联网。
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

版本号是 `frontend/package.json` 的版本加上提交数（如 `0.1.0-115`），DSM 靠后面的构建号判断新旧，
所以要在完整克隆里打包；浅克隆会直接报错。预发布版的后缀（`-rc.1`）会去掉，DSM 不认。

### 用 GitHub Actions 打包

[`.github/workflows/synology.yml`](../../.github/workflows/synology.yml) 做三件事：

- **推送 `v*` 标签**：用上表的默认值打包，冒烟测试通过后把 `.spk` 挂到同名的 GitHub Release（没有就新建，带 `-` 的标签建成预发布版）。
- **手动运行**：Actions → Synology package → Run workflow，可以填端口和各个共享文件夹（追番目录清空表示和剧集库放一起）。`.spk` 在这次运行的 Artifacts 里，保留 30 天。
- **PR 改了套件、`pyproject.toml`、`uv.lock` 或版本号**：只打包和冒烟测试。依赖升级后没有 Python 3.14 的 Linux 轮子之类的问题在这里就会失败。

冒烟测试是 [`smoke-test.sh`](smoke-test.sh)：在 Linux 上把套件解到 `/var/packages`，用套件自己的
`postinst` 和 `start-stop-status` 启动到健康检查通过，再停掉，并确认引导器和服务都已退出。它查得出随包依赖导入失败、启动脚本出错、
前端没打进去；查不出 DSM 自己那部分（套件账号、共享文件夹授权、安装向导），这些仍要在 NAS 上装一次确认。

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

下载目录和媒体库不在同一个共享文件夹时不能硬链接（群晖的每个共享文件夹是独立的子卷）。同一存储空间是 btrfs 时会先尝试
共用数据块的克隆，系统不允许时改用复制。想让入库稳定地瞬间完成，请把下载目录和媒体库放在同一个共享文件夹下。

## 更新

「设置 → 系统更新」可以直接在网页里更新，不用重新安装套件，套件中心显示的仍是安装时的版本。
页面提示要更新套件时（例如启动脚本有变化），从 GitHub Release 下载新的 `.spk` 手动安装，数据会保留。
细节见[应用内更新](../../docs/deployment.md#应用内更新)。

## 文件在哪

| 位置 | 内容 |
| --- | --- |
| `/var/packages/hoshi-archive/target` | 程序（升级时整体替换） |
| `/var/packages/hoshi-archive/var/state` | 数据库和设置（升级时保留） |
| `/var/packages/hoshi-archive/var/state/updates` | 在网页里更新的版本；套件升级到更高版本后自动清理 |
| `/var/packages/hoshi-archive/var/hoshi-archive.log` | 运行日志 |

卸载不会动共享文件夹里的任何媒体文件，也不会收回已经授予的共享文件夹权限（在 控制面板 → 共享文件夹 里可以手动去掉）。
