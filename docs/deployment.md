# 部署与运维

本文档整理生产环境常见的代理、HTTPS、权限、日志和备份配置。

## 网络代理

在「设置 → 网络代理」可继承 `.env` 中的 `ANIMEBD_BANGUMI_PROXY`，也可填写自定义 HTTP(S) 代理或关闭代理：

- 按 **元数据**、**片源与订阅**、**字幕**、**应用更新** 四组独立控制是否走代理（「应用更新」里的 GitHub 见[应用内更新](#应用内更新)；TMDB 开关同时管 GitHub 上 Bangumi–TMDB 条目对照表的下载，下不来时会影响海报墙匹配及标题 Logo / 横幅获取）。
- 可点击「检测外部站点」使用当前草稿配置测试 10 个站点的连通性。
- U2 默认直连，勾选「U2 分享园」后，直连模式下的登录、搜索和种子文件下载走代理。Prowlarr 连接不受影响，做种和正片下载流量由 qBittorrent 自己的代理设置决定。

## 局域网访问与 HTTPS

应用默认仅绑定 `127.0.0.1`。

### 局域网访问

在 `.env` 设置 `ANIMEBD_BIND=0.0.0.0` 和 `ANIMEBD_ADMIN_PASSWORD` 后重建容器，使用 `admin` 登录。后续可在「设置 → 账户管理」修改密码（修改后其他登录会话立即失效）。

### 同端口 HTTPS

将证书和私钥以只读卷挂载进容器，并配置 `ANIMEBD_TLS_CERTFILE` 和 `ANIMEBD_TLS_KEYFILE` 后，同一端口同时支持 HTTP 和 HTTPS。使用自建内网 CA 时可额外配置 `ANIMEBD_TLS_CA_CERTFILE`，客户端可从 `/tls/ca.crt` 下载 CA 证书。

使用内置脚本为内网 IP 自签证书：

```sh
python backend/lan_certificate.py ./tls 192.0.2.23 --reader-uid 1000
```

把 `192.0.2.23` 替换为宿主机局域网 IP，`1000` 替换为容器运行的 `PUID`，再将 `./tls/server` 只读挂载到容器并把三个证书变量分别指向 `server.crt`、`server.key`、`ca.crt`。客户端导入 CA 时请核对 SHA-256 指纹；重复执行该命令会复用 CA 并在服务证书临近到期时自动续签，续签后重启容器生效。

### 反向代理

在反代层保留原始 `Host`、透传 `X-Forwarded-Proto`，并在 `.env` 的 `FORWARDED_ALLOW_IPS` 中加入反代源 IP。

## 应用内更新

「设置 → 系统更新」可以检查新版本并在网页里直接更新，Docker 和群晖套件都能用。**这个功能从带内置引导器的版本开始提供，更早的安装要先按原来的方式更新一次镜像或套件。**

### 更新过程

点「立即更新」后依次校验清单、下载、验签解压、备份数据库、重启切换。重启之前的步骤都不影响正在运行的版本，可以随时取消。页面会等服务恢复后自动刷新。

- **忙碌时**：有入库整理、云下载等任务在处理时会先问。「等手头的做完再更新」暂停后台任务，等正在处理的那一项做完；「最多等 15 秒就重启」到时间就重启，没做完的重启后重新处理。排队的任务两种方式都会保留。
- **自动回滚**：新版本要在 60 秒内连续通过健康检查才算成功。崩溃、超时或试运行期间反复重启都会换回原来的版本，并用更新前的备份还原数据，网页上会弹出失败原因。机器较慢时可在 `.env` 里用 `HOSHI_UPDATE_HEALTH_TIMEOUT` 延长这个时限（秒），重建容器后生效。
- **没有勾选「更新前备份数据库」时**，回滚只换回程序。新版本如果已经升级了数据库结构，旧版本可能打不开，不建议关闭。
- **要更新镜像或套件的情况**：Python 版本、系统依赖或引导器有变化时，页面会说明原因并给出办法。更新镜像或套件后，自带的版本不低于应用内更新的版本时自动改用自带的，数据沿用。反过来，把镜像退回旧版本不会退回应用内更新的版本。

应用只从本项目的 GitHub Release 下载，接口只接受版本号，不接受下载地址。更新清单必须有内置公钥对应的 Ed25519 签名，每个文件都核对 SHA-256。直连 GitHub 困难时，在「设置 → 网络代理」勾选 GitHub，或在「系统更新」填写下载镜像（加在下载地址前面的 HTTPS 前缀，例如 `https://镜像域名`）；镜像只用于下载，检查新版本仍访问 `api.github.com`。镜像提供的内容同样要通过签名和校验。

### 磁盘上的文件

都在状态卷里（群晖套件是 `var/state`）：

| 位置 | 内容 |
| --- | --- |
| `updates/slots/<版本>` | 应用内更新的程序；只保留正在用的和上一个 |
| `updates/blobs` | 各版本共用的 Bangumi 索引和依赖包 |
| `updates/state.json` | 最近一次更新的结果和失败原因 |
| `backups/pre-upgrade-<旧版本>` | 更新前的备份，保留最近两份；格式与[在线备份](#在线备份)相同 |
| `live.failed-<新版本>` | 回滚时移开的数据，用来排查。**不会自动删除**，确认不需要后请手动删除 |

引导器的日志以 `[launcher]` 开头。要完全放弃应用内更新的版本，停止服务后删除 `updates` 文件夹，再启动就会使用镜像或套件自带的版本；数据库已被新版本升级过时，还要按[恢复步骤](#恢复步骤)还原更新前的备份。

### 发布者：签名密钥

更新包由 [`release.yml`](../.github/workflows/release.yml) 在推送 `v*` 标签时生成并挂到 GitHub Release。没有配置私钥时这一步会跳过，镜像和 `.spk` 照常发布。首次启用：

1. 在自己的电脑上生成密钥，私钥文件放在仓库之外：

   ```sh
   uv run python -m scripts.release_update keygen ~/hoshi-update.key
   ```

   公钥会写进 `backend/selfupdate/trusted_keys.json`。这个文件为空时，应用内更新保持关闭。
2. 提交 `trusted_keys.json`，把私钥文件的内容存成仓库的 Actions Secret `HOSHI_UPDATE_SIGNING_KEY`：

   ```sh
   gh secret set HOSHI_UPDATE_SIGNING_KEY < ~/hoshi-update.key
   ```

3. 离线保存好私钥文件，然后发布一个新版本。用户装上带有这个公钥的镜像或套件后，再往后的版本才能在应用内更新。

更换密钥分两次发布：先生成新密钥（新公钥会加在旧公钥后面），仍用旧私钥签名发布一版；等用户都更新到这一版，再把 Secret 换成新私钥，并从 `trusted_keys.json` 删去旧公钥。私钥泄露时应立即删去旧公钥、换上新密钥，并请用户手动更新镜像或套件，因为已安装的版本仍然信任旧公钥。

改了 Dockerfile 的系统依赖或套件的启动脚本，新代码又离不开这些改动时，把 [`scripts/release_update.py`](../scripts/release_update.py) 的 `MIN_BASE_VERSION` 改成首个带上它们的版本，更旧的安装会提示更新镜像或套件。

## 权限与安全

- 容器启动后会放弃 root 权限，默认以数据目录所有者的身份运行，也可通过 `PUID` 和 `PGID` 指定。若旧有媒体库归属 root，请设 `PUID=0` 或先调整文件属主。
- 下载目录须读写挂载，以便入库核对后清理下载源。
- 状态卷（SQLite 与配置）和备份目录均保存凭据及私种引用，请限制访问权限（备份目录自动以 `0700` 创建）。
- 镜像内置健康检查 `GET /healthz`，后台任务线程停止或持续出错时返回 `503`。

## 日志与排错

日志输出到 stderr，可通过 `docker compose logs archive` 查看（群晖套件写入套件日志）。

- 通过 `ANIMEBD_LOG_LEVEL` 设置级别：`DEBUG`、`INFO`（默认）、`WARNING`、`ERROR`、`CRITICAL`（仅作用于星轨片库与 Uvicorn，第三方库固定 `WARNING` 及以上，HTTP 访问日志保持关闭）。
- 输出前（含异常堆栈）会自动遮盖 URL 敏感参数（`api_key`、`token`、`X-Plex-Token`、`passkey`、`password` 等）、`Authorization` / `X-Api-Key` 请求头、Cookie、代理及 URL 凭据、私有 Tracker passkey 以及设置页保存的密钥原文（改密后约 30 秒生效）。公开分享日志前仍建议人工复查。

## 备份与恢复

需要备份的是容器内 `/state` 状态卷（默认对应宿主机 `./.state/container`），包含设置、密码、会话、订阅、片单和入库记录。媒体文件随数据卷按常规方式备份。

### 在线备份

应用运行中即可执行，命令会使用 SQLite 在线备份接口导出所有模式（`showcase`、`demo`、`live`）的数据库、执行完整性检查并生成含 SHA-256 的 `manifest.json`：

```sh
docker compose exec archive python -m backend.backup /state/backups/2026-12-10
```

- 目标目录须不存在或为空；`/state/backups` 与原数据同盘，备份完成后请拷贝到异地存储。
- 设置了 `PUID` 时命令会自动降权到对应账户读写；备份到状态卷外时需确保该账户有写权限。
- 备份不包含 TLS 证书/CA 私钥、可重建缓存、`openlist.json` 和 U2 直连会话 `u2-session.json`。恢复后需重新登录 U2。备份数据库仍可能包含私种原始数据，请限制访问权限。
- 退出码：`0` 成功，`1` 失败（无半成品），`2` 参数错误，`3` 已写出但存在完整性校验未通过的数据库。

### 恢复步骤

1. 停止服务：`docker compose stop archive`。
2. 移走状态卷中待恢复的模式目录（如 `live`），拷入备份中同名目录，并删除目录内残留的 `*-wal`、`*-shm` 文件。
3. 启动服务：`docker compose up -d`。启动时会自动修正文件属主并向上迁移旧版结构（请勿恢复比当前应用版本更新的备份，可核对 `manifest.json` 的 `app_version`）。

### 重置管理员密码

```sh
docker compose stop archive
docker compose run --rm archive python -m backend.reset_password
docker compose up -d
```

应用内更新过的安装会自动换用当前版本的程序执行。重置后即可使用 `.env` 中的 `ANIMEBD_ADMIN_PASSWORD` 登录。所有浏览器需要重新登录，已有的访问令牌也会全部撤销。
