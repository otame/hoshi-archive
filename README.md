# 星轨片库 · Hoshi Archive

自托管的单用户动画蓝光收藏应用。通过 Bangumi 历年海报墙或 TMDB / TVDB 搜索找到作品，选择整季或电影的蓝光发行包，交给 qBittorrent 下载。后台按下载单选定的数据库和集序识别蓝光文件，自动将正片、字幕和视频特典整理到 Plex。

## 快速启动

需要 Docker 和 Compose。首次启动默认为离线演示，自带虚构目录、小型可播放 MKV 与字幕样本。

```sh
docker compose up --build -d
```

**首次登录**：默认管理员账号是 `admin`，没有预设密码。首次按上述命令启动后，直接打开[本机应用](http://127.0.0.1:8787) 即可使用，免登录。如需启用登录，在项目根目录的 `.env` 中将 `ANIMEBD_ADMIN_PASSWORD` 设为自己的密码，运行 `docker compose up -d`，再用 `admin` 和刚设置的密码登录。

在首页搜索“星轨档案”，通过海报和年份选中 2023 年剧集，选择第一季和片源站点，再点击“搜索片源”。选中 BDRip 后点击“确认下载”。在“下载单”查看字节进度、字幕和入库结果，左侧“日志”可查看最近的处理记录。

剧集按整季搜索。发行标题未标集数时可直接确认下载，应用会核对实际文件清单。明确的单集、错季和缺集包会被拦截。下载单可暂停、继续或删除。手动删除尚未完成的下载单会保留其已有文件，共用同一种子的其他下载单可以继续工作。

下载完成后，每季使用 `S01`、`S02` 等目录，数据库收录的特别篇使用 `S00`。正片命名为 `S01E01 - 作品名 (年份).mkv`，对应的外挂字幕沿用正片文件名并加上语言标记。OP、ED、采访等视频及配套字幕放入所属季的 `Other`，例如 `S02/Other/NCOP.mkv`。跨季合集里无法判断归属的花絮保存在作品目录的 `Other`。缺字幕的正片同样会入库，之后可以补字幕。下载单会提示哪些集已经带有可识别的简体对白字幕。

剧集附有能匹配到本集的外挂音轨时，例如 `S01E01.mkv` 搭配 `S01E01.mka`，应用会将原视频、原音轨、内封字幕和外挂音轨无损封装为媒体库中的 MKV。声道数最多的音轨成为默认音轨。如果最高声道数并列，优先保留原视频的默认音轨（若在并列之中），其次按封装顺序选第一条。展开下载单里的剧集行，可查看合入了几条音轨以及默认轨的声道数。入库校验会同时核对音轨封装回执和对应源文件。

片库会停止已下完的自有种子。核对正片、字幕、花絮及音轨合并结果后，自动从 qBittorrent 移除任务，并按种子文件清单删除下载源。多个下载单共用同一个种子时，会等到全部完成入库。校验失败、任务属其他工具或文件归属不明时，下载单会显示暂缓清理的原因。下载目录须以读写方式挂载，容器账号需有删除下载文件的权限。**私种也会在入库后停止做种并移除，有做种要求的站点请自行留意。**

清理时，包内的扫图、OST（`CDs`、`OST` 等目录中的音频）和说明文件会一起删除，不进入媒体库。字体（含 ZIP、7z 里的）先收集到“设置 → 目录与入库 → 字体目录”，默认是数据目录下的 `Fonts`。内容相同的字体只存一份，同名但内容不同的会加上短后缀。遇到无法识别用途的文件时，整包保留不删，下载单会写明是哪个文件。

媒体库和字体目录首次写入时会放一个 `.hoshi-library` 标记文件。之后如果目录未挂载、变成空目录或被替换，入库和清理会暂停，不会把文件写进容器内部。确认目录正确后，在设置页点击“测试目录”即可重新登记。

“设置 → 片源偏好 → 优先发行组”可以选择已验证的 20 个常见 BD 压制组，也可以填写其他组名。这个设置影响搜索排序，自动整理会直接按下载文件匹配，无需预选压制组。[支持名单与文件名样本](docs/09-bd-auto-organize.md#常见压制组兼容性)

在下载单的“字幕”页，在线搜索会列出 VCB 论坛和喵萌奶茶屋的字幕包，也可上传自己的 ZIP、7z 或单份字幕。选择文件后会出现整季匹配预览，优先匹配简体中文对白。可逐行调整个别集数，再点击“确认匹配”保存。RAR 请先手动解压。演示库可用[第 12 集字幕](examples/S01E12.BD.chs.srt)试用这个流程。

海报墙默认显示日本 TV 动画，可在右侧调整筛选，并用底部页码跳转。作品详情与首页搜索结果共用选季和片源流程。Bangumi 缺少地区资料的作品收在“地区未标注”。在线版内置 Bangumi 官方归档的动画索引和部分首屏封面，首次查看历史年份即可浏览，较新的年度数据会后台刷新。登录页从海报墙随机选图。演示版使用虚构评分及原创海报。[Bangumi 官方归档](https://github.com/bangumi/Archive)

## 接入自己的媒体环境

1. 复制 [.env.example](.env.example) 为 `.env`。将 `ANIMEBD_MODE` 改为 `live`，`ANIMEBD_DATA_VOLUME` 指向包含下载目录和媒体库的共同数据目录，`ANIMEBD_STATE_VOLUME` 指向应用自己的持久目录。重新执行 `docker compose up -d`。两种模式使用独立的数据库。
2. 在“设置 → 连接”填写 TMDB v3 API Key 或 v4 Read Access Token，或填写 TVDB v4 API Key（订阅型 key 另需 PIN）。qBittorrent 使用 WebUI 地址与 API Key。在 qBittorrent 5.2 及以上版本的“选项 → WebUI”生成该 key。已有账号密码连接可继续使用，新 key 保存后会替换旧凭据。可以先测试输入的值，再保存设置。U2 搜索需要已能查询 U2 的 Prowlarr、其 API key 及 indexer ID，也可选择原始种子文件。OpenSubtitles 自动下载需要应用 key 与用户授权。
3. 在“目录与入库”指定下载目录、TV 库和电影库。例如容器可见的 `/data/downloads`、`/data/TV Shows`、`/data/Movies`。使用群晖目录时，将两个媒体库分别读写挂载给应用，确保容器账号有写权限。若 qB 报告 `/downloads`，添加一行远端到容器本地目录的路径映射。保存的媒体库目录对新下载单生效，已有下载单沿用建立时的目录。首次试用真实内容时，可在选季页打开“入库前预览”。
4. 在 Plex 中将 TV、电影分别设为媒体库根，并将剧集顺序与下载单对应。在“设置 → 媒体服务器”填写 Plex 地址和访问令牌，保存并同步。海报下沿的“已入库”腰封表示 Plex 中有这部电影或该季至少一集，可按“已下载”或“未下载”筛选。
5. “设置 → 海报墙更新”默认每 7 天同步当年、相邻年份及已浏览的年份。可设为 1 至 365 天，也可点击“立即更新”，在同一页查看进度和结果。

“设置 → 网络代理”可继承 `.env` 中的 `ANIMEBD_BANGUMI_PROXY`、填写自定义 HTTP(S) 地址或关闭代理。可分别勾选 Bangumi、TMDB、TheTVDB、Nyaa 和动漫花园，在此页直接测试两个公开片源。升级后会保留原来勾选的服务。Nyaa 自动查询英文标题或罗马字别名，动漫花园优先使用中文片名。搜索单个后续季时会加入季号，并用不带季号的片名补查。也可以手动填写搜索词。

容器启动后会放弃 root 权限，以数据目录所有者的身份运行，也可用 `PUID`、`PGID` 指定。从旧版升级时，如果媒体库文件属于 root，请设置 `PUID=0` 沿用旧行为，或先修改文件的所有者。在 compose 中用 `user:` 指定账号时不受影响。

默认只绑定 127.0.0.1。要供局域网访问，设置 `ANIMEBD_BIND=0.0.0.0` 与初始密码 `ANIMEBD_ADMIN_PASSWORD` 后重建容器，用账户 `admin` 登录。进入“设置 → 账户管理”，输入当前密码和两次新密码即可修改登录密码。当前浏览器保持登录，其他会话随即失效。新密码的校验值保存在持久状态卷，重建容器后继续生效。忘记网页中设置的密码时，停止应用后运行 `docker compose run --rm archive python -m backend.reset_password`，再次启动后改用 `ANIMEBD_ADMIN_PASSWORD` 登录。登录过的浏览器单独计算密码错误次数，不会被同一网络中的其他设备锁定。HTTP Basic 客户端也需要更新密码。镜像自带健康检查，使用 `GET /healthz`。后台任务线程停止或持续出错时，它会返回 503。左侧导航底部可退出登录。可将叶证书和私钥以只读卷挂载给应用，并配置 `ANIMEBD_TLS_CERTFILE`、`ANIMEBD_TLS_KEYFILE`。配置后，原来的端口可同时使用 HTTP 和 HTTPS。使用内网 CA 时，可设置 `ANIMEBD_TLS_CA_CERTFILE`，从 `/tls/ca.crt` 获取公开 CA 证书，并在需要的客户端建立信任。反向代理应保留原 Host，传递 `X-Forwarded-Proto`，并将实际代理地址列入 `FORWARDED_ALLOW_IPS`。设置页面只回显密钥是否已配置，服务端 SQLite 和配置卷内包含凭据及私有种子引用，应限制该卷的读取权限。停止服务后备份状态卷，恢复时使用同一数据挂载和路径映射。

使用内网 IP 自建 HTTPS 时，将示例地址 `192.0.2.23` 换成宿主机的局域网地址，再运行 `python backend/lan_certificate.py ./tls 192.0.2.23 --reader-uid 1000`（将 `1000` 替换为容器运行的 `PUID`）。将 `./tls/server` 只读挂载到容器，并把上面的三个证书变量分别指向其中的 `server.crt`、`server.key` 和 `ca.crt`。客户端首次导入公开 CA 时，核对其 SHA-256 指纹与宿主机签发命令的输出。再次运行该命令会复用现有 CA，并在服务证书临近到期时续签。续签后重启应用以加载新证书。

## 本地开发

Docker 镜像使用 Python 3.12，本机回归也支持 3.11。前端使用 Node 22 或以上版本。真实媒体检查与音轨合并使用 `ffprobe` 和 `ffmpeg`，可放入 PATH，或分别用 `FFPROBE_PATH` 和 `FFMPEG_PATH` 指定绝对路径（只能由部署环境指定，网页中不可更改）。依赖的确切版本记录在 `constraints.txt`，镜像和 CI 都按它安装。以下命令在仓库根目录执行。

```sh
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt -c constraints.txt
npm --prefix frontend ci
npm --prefix frontend run build
python -m uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8787 --no-access-log
```

后端提供 [/api/docs](http://127.0.0.1:8787/api/docs)，前端也可通过 `npm --prefix frontend run dev` 开启 Vite。默认状态位于 `.state/demo` 或 `.state/live`。Core 数据库启动时自动执行 Alembic 迁移。Plex 入库工作流部署为一个应用进程、一个后台 worker。

更新内置历史数据时，从 Bangumi 官方公开归档下载全量 ZIP，核对发布方提供的 SHA-256，再执行以下命令。将发布时间替换为所用归档的 `created_at`。生成的索引和精选缩略图随下次构建发布。

```sh
python -m scripts.build_bangumi_index archive.zip --updated 2026-11-17T21:04:20Z
python -m scripts.prepare_wall_thumbnails
```

## 验收

```sh
python -m pytest -q
npm --prefix frontend run build
# 已有 Chrome 可设 CHROME_PATH；否则在 frontend 目录执行 npx playwright install chromium
npm --prefix frontend run test:e2e
```

浏览器回归在临时目录和独立端口构造演示库。固定的虚构样本包括目标集缺失、强制字幕、同名电影、跨库拆季和不同集序。线上访问需要对应站点可达及用户自己的授权。历次结果见[验收规格](docs/03-acceptance.md)、[下载和入库验收](docs/04-acceptance-results.md)、[第一轮界面验收](docs/05-ui-update.md)、[新版首页和片源验收](docs/06-library-update.md)、[整季下载、字幕和媒体库验收](docs/07-download-update.md)、[第四轮逐项验收](docs/08-activity-plex-update.md)及[2026 年 11 月代码检查与修复](docs/10-review-fixes.md)。

若要重现实机下载与清理验收，可在 Windows 运行下列命令，将参数换成 qBittorrent 5.2 或以上版本的可执行文件，以及第二块磁盘上的目录。脚本以两份临时配置启动本地种子端和下载端，用临时 WebUI API Key 传输仓库自带的短视频，核对跨卷入库成品的内容，并确认下载任务、源文件已清理，其他文件仍然完好。

```powershell
python scripts/verify_l3.py --qb "C:/Tools/qBittorrent/qbittorrent.exe" --second-volume "D:/"
```

产品边界、接口和模块责任见[产品需求](docs/01-product.md)与[开发任务书](docs/02-agent-handoff.md)。离线目录的原创海报由内置 ImageGen 生成，在线封面及第三方元数据署名见应用的“数据来源”链接。
