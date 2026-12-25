# 开发与测试指南

## 环境与启动

后端使用 Python 3.14（与群晖套件一致），依赖用 [uv](https://docs.astral.sh/uv/) 管理；前端使用 Node 22.12+（镜像与 CI 使用 Node 26），克隆前请先安装 [Git LFS](https://git-lfs.com)。检查真实媒体与合并音轨需要 `ffprobe` 和 `ffmpeg`（置于 `PATH` 或通过 `FFPROBE_PATH`、`FFMPEG_PATH` 指定）。

```sh
uv sync                     # 按 uv.lock 建好 .venv（没有 Python 3.14 时自动下载），含测试和 lint 工具
npm --prefix frontend ci
npm --prefix frontend run build
uv run uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8787 --no-access-log
```

下文的 `python`、`pytest`、`ruff` 都指 `.venv` 里的那份：命令前加 `uv run`，或先 `source .venv/bin/activate`。

- 接口文档：<http://127.0.0.1:8787/api/docs>；前端开发热更新：`npm --prefix frontend run dev`。
- 运行状态默认保存在 `.state/showcase`（演示）、`.state/demo`（虚构条目库）或 `.state/live`，启动时自动执行迁移。本地备份：`python -m backend.backup <目录>`（`--state` 指定状态目录）。

## 项目约定

- **Python 依赖**：范围写在 [`pyproject.toml`](../pyproject.toml)（运行时依赖在 `dependencies`，测试工具在 `dev` 组，`ruff` 在 `lint` 组），精确版本锁在 `uv.lock`，镜像、CI 和群晖套件都按它安装。增删依赖用 `uv add <包>` / `uv add --group dev <包>` / `uv remove <包>`，升级用 `uv lock --upgrade-package <包>`（全部升级用 `uv lock --upgrade`），改完把 `pyproject.toml` 和 `uv.lock` 一起提交。Python 版本写在 `.python-version`，升级时同步改 `Dockerfile` 的基础镜像、`vendor` 阶段里的依赖路径、`packaging/vendor.sh` 和 `scripts/release_update.py` 的 `PYTHON`。
- **数据库与迁移**：各数据库的职责以及主库使用 Alembic、其余辅助库使用 `user_version` 的说明见 [`backend/db.py`](../backend/db.py) 文件头注释。
- **后端结构与日志**：`create_app` 只负责组装，接口按领域拆分在 `backend/routes/`；自成一包的领域（`catalog`、`transfers`、`plex`）把接口放在包内的 `routes.py`，包入口 `__init__.py` 只做转出。大模块按职责拆成包：`backend/library/`（片单的记录、计划、入库、后台刷新）、`backend/plex/`（客户端、片源分级、读库、同步、扫描）。函数只在自己所在的模块里找名字，测试要替换包内使用的名字时，换定义它的那个子模块（如 `plex.client._read`、`plex.scan._scan_debounce`），不要换包入口上转出的那一份。后台线程（下载、海报墙、RSS、洗版、字幕自动补全、Bangumi）共用 [`backend/background.py`](../backend/background.py)。新代码在 `DEBUG` 级别可记录完整异常（日志自动脱敏），`ERROR` 级别仅记异常类型，不写异常原文。
- **应用内更新**：在 [`backend/selfupdate/`](../backend/selfupdate)，与洗版（`backend/upgrade/`）无关。`backend/launcher.py` 是常驻父进程，负责选版本、试运行和回滚，它和 `selfupdate/layout.py` 只能用标准库：底座里的这两个文件要能带起以后的版本。`updates/state.json` 的格式、退出码 75 和 `slot.json` 的字段是新旧版本之间的约定，做不兼容的改动时把 `LAUNCHER_PROTOCOL` 加一，旧底座会提示更新镜像或套件。发布与签名见[部署与运维](deployment.md#发布者签名密钥)。
- **API 契约与前端类型**：请求体和主要响应模型定义在 [`backend/schemas/`](../backend/schemas)（仅作文档生成，不过滤返回值），`tests/test_api_contract.py` 会校验演示响应与文档一致。改动模型或路由 `responses=` 后运行 `npm --prefix frontend run gen:api` 并提交 `frontend/src/api/openapi.json` 与 `schema.ts`（CI 通过 `check:api` 校验）；页面代码从 `frontend/src/api/types.ts` 引入类型。导出文档：`python scripts/export_openapi.py [输出文件]`。
  - 直接调用 API 注意：校验失败（422）时 `detail` 为中文说明；字幕、字幕包和自定义图片上传使用 `multipart/form-data`（`file` 字段），旧 base64 JSON 方式已弃用。
- **接口目录**：新增接口时在 [`backend/operations.py`](../backend/operations.py) 的 `OPERATIONS` 里登记名称、分组、影响程度和说明，`GET /api/operations` 与 OpenAPI 都取自这里。名称是对外契约，改函数名或路径时保持不变；会动文件或丢弃数据的标 `destructive`。访问令牌的权限由影响程度推出，没登记的接口只有完全控制能调用；会把已保存的密钥发往调用方指定地址、或能改变后台行为的接口，另在 `_ACCESS` 里提高档位。调用方需要按原因处理的 409，用 `CodedError` 或 `inactive()` 带上 `code`。
- **前端目录**：`frontend/src` 按功能分目录：`home/`（首页海报墙、精选、搜索）、`work/`（条目页、作品页）、`releases/`（片源搜索、WEB 下载、订阅面板）、`collections/`（片库、片单页）、`tracking/`、`activity/`、`settings/`、`login/`；公用部分在 `api/`（请求、读取缓存、接口类型）、`components/`（界面零件）、`lib/`（不带界面的工具）、`styles/`（全局样式）。页面组件只负责取数据、拼区块：成组的状态和操作收进同目录的 `useXxx.ts`，纯计算和常量放进普通模块，区块各自一个组件文件。不建 `index.ts`——按需加载的分包以入口文件名命名（`collections/collections.ts`、`settings/Settings.tsx` 等），`e2e/code-split.spec.ts` 按这个名字认分包。同一级联层里样式规则的先后跟着 import 顺序走：样式的 import 留在页面入口文件里，调整 import 顺序或把带样式的模块挪进新文件后，要比对构建出的 CSS。
- **前端轮询**：定时刷新统一使用 [`frontend/src/lib/polling.ts`](../frontend/src/lib/polling.ts)（切后台自动暂停），新增轮询不要直接使用 `setInterval`。
- **CSS 级联层**：层序在 `frontend/src/styles/style.css` 开头统一声明为 `base, pages, quiet, starlight, reduced-motion`。新页面样式放进 `@layer pages { … }`，避免使用 `!important`（跨层时前层优先级反而更高）。
- **海报与主视觉**：竖版海报卡（片库、订阅、首页片架）用 [`frontend/src/components/poster.tsx`](../frontend/src/components/poster.tsx) 的 `PosterTileBody`，海报底部状态条用 `PosterFlag` / `PosterBar`，样式和片源胶囊、观看进度一起在 `poster.css`；外层链接或勾选框加 `poster-tile` 类，各页只写宽度、排布和自己独有的角标。首页精选和作品页的通栏主视觉共用 [`frontend/src/components/spotArt.tsx`](../frontend/src/components/spotArt.tsx)（`SpotPicture`、`useFadeIn`、`useBroken`）。首页海报墙的卡片样式只写在 `wall.css`，不要再在 quiet / starlight 层里覆盖。作品状态的文案（追更中、缺字幕、等 Plex 扫描等）用 [`frontend/src/components/readiness.tsx`](../frontend/src/components/readiness.tsx) 的共用词汇和函数，集数一律按就绪数算；片源胶囊只用 `poster.tsx` 的 `SourcePill`。
- **设置页模型**：分区、卡片、旧链接别名、字段位置（`FIELDS`）及执行按钮依赖（`ACTION_DEPENDS`）统一在 [`frontend/src/settings/settingsModel.ts`](../frontend/src/settings/settingsModel.ts) 维护。新增设置字段须登记到 `FIELDS`；`PUT /api/settings` 返回 422 时可在顶层或 `detail` 对象中附带 `field`、`fields`、`index` 与 `settings: {section, panel}`，前端 `ApiError` 据此自动切换分区并聚焦出错输入框。
- **按需加载页面**：订阅、片库、日志、设置按需加载并在首屏空闲后预加载。新增导航入口页面时，在 `frontend/src/main.tsx` 的 `lazyRoutes` 中登记并用 `lazyModule(...).page(...)` 包装。

## 测试与 CI

开发时先跑改动附近的用例，快速检查规则和边界时可排除集成与耗时场景。省略 `-m` 会运行全套，CI 保持全量回归。

```sh
uv run pytest -q -m "not slow and not integration"  # 快速检查
uv run pytest -q -m integration                     # 跨模块集成
uv run pytest -q -m slow                            # 耗时专项
uv run pytest -q                                    # 全部用例
uv run ruff check                                   # 后端 lint，规则见 ruff.toml，只检查不格式化
npm --prefix frontend run lint       # 前端 ESLint，警告不算失败
npm --prefix frontend run check:api  # 检查前端类型是否与 OpenAPI 文档一致
npm --prefix frontend run build
npm --prefix frontend run test:e2e   # 未装 Playwright 浏览器时用 CHROME_PATH 指定本机 Chrome
```

测试联动数据库、媒体发布或服务时用 `@pytest.mark.integration`，实测耗时较长的场景可同时标 `@pytest.mark.slow`。两组有交集，可用 `-m "integration or slow"` 一次补跑快速检查以外的用例。模块内全部适用时用 `pytestmark`，混合模块按用例标记。

- CI（[`.github/workflows/checks.yml`](../.github/workflows/checks.yml)）并行执行 lint、后端、前端、分片 E2E 和演示镜像健康检查。各作业用 `uv sync --locked` 安装，`uv.lock` 与 `pyproject.toml` 对不上时直接失败。
- E2E 为每个用例文件独立拉起临时演示后端（默认虚构库，主视觉和标题 Logo 用例使用 TRIGGER 演示库），每个 worker 从 `ANIMEBD_E2E_PORT`（默认 `18879`）起占两个端口，撞端口时可调整该变量。
- Windows 实机下载与清理验证：

```powershell
python scripts/verify_l3.py --qb "C:/Tools/qBittorrent/qbittorrent.exe" --second-volume "D:/"
```

产品需求、模块分工与历次验收记录见 [产品需求](01-product.md)、[开发任务书](02-agent-handoff.md) 及 [docs/](.) 目录。

### pytest 增长预算

本地在项目根目录执行 `python scripts/pytest_budget.py origin/main`，可将最后的参数换成目标提交。脚本比较两份代码各自的 pytest 收集数、`tests/` 下 Python 源码行数和收集耗时。若两版的 `uv.lock` 不同，脚本会在临时目录中按目标提交的锁文件安装依赖，再收集基线。安装时间不计入收集耗时。完整回归耗时见 backend 作业摘要。

PR 检查按事件的目标分支提交与合并候选比较，计入参数展开。精简合并后，下一份 PR 自动跟随更低的实际基线。总数超过初始预算 1,200 条时另行警告，是否通过仍按本次净增量判断。

- 净增不超过 0 条直接通过，净增 1–3 条提示。
- 净增 4 条起，在 PR 正文单独写一行，例如「pytest 新增理由：不同崩溃阶段需要分别验证恢复结果」。
- 净增超过 10 条还需维护者审核并添加 `pytest-budget-approved` 标签。首次使用时由维护者创建标签。修改正文、增删标签或推送提交会重新检查预算。

## 更新内置数据

- **更新内置 Bangumi 索引**：从 Bangumi 官方归档下载全量 ZIP 并核对 SHA-256，执行（`--updated` 填归档的 `created_at`）：

```sh
python -m scripts.build_bangumi_index archive.zip --updated 2026-11-17T21:04:20Z
```

- **重新刮削演示片库**：更新 [`backend/catalog/showcase.json`](../backend/catalog/showcase.json)（密钥也可写入 `.env`）：

```sh
TMDB_TOKEN=<密钥> python -m scripts.scrape_showcase
```
