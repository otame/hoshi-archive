import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, operations, pending
from .activity import router as activity_router
from .auth import install_auth
from .clock import AdjustableClock
from .db import release_connections
from .library import Library
from .schemas.base import ERRORS
from .schemas.errors import SettingsError, http_error, settings_error, validation_error
from .settings_ui import settings_metadata

log = logging.getLogger(__name__)

# 产品只有真实运行这一种模式：正常启动的服务（python -m backend.server、引导器、Docker、
# 群晖套件）都用这个默认值，环境变量改不了它。离线回归用的虚构环境（mode="demo"：虚构条目、
# 模拟下载和入库）只能由代码打开：scripts/e2e_server.py 显式传 mode="demo"，
# tests/conftest.py 把这个默认值改成 "demo"。
DEFAULT_MODE = "live"

#: 关闭时等后台线程收尾的总秒数。容器、引导器和应用内更新都只给 40 秒（见 compose.yaml、
#: launcher.STOP_GRACE、selfupdate.restart.GRACE），留出余量给还没结束的请求。
SHUTDOWN_TIMEOUT = 30.0


class Received:
    """记下请求到达的时刻。工作线程都忙时请求要排队，处理函数自己看不到这段等待。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["received"] = time.perf_counter()
        await self.app(scope, receive, send)


class FrontendFiles(StaticFiles):
    """前端构建产物，按文件类型加缓存头。

    assets/ 下的文件名带内容哈希，内容变了文件名就变，可以长期缓存；
    HTML 每次都要向服务器确认（仍可用 ETag 得到 304），否则升级后浏览器可能拿着旧的
    index.html 去请求已经删掉的代码块。
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            if path.replace("\\", "/").startswith("assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif path in ("", ".") or path.endswith(".html") or response.media_type == "text/html":
                response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(data_dir=None, mode=None, start_worker=True, clock=None):
    from . import (
        bangumi,
        catalog,
        media,
        plex,
        plex_import,
        subtitle_autofill,
        tracking,
        transfers,
        upgrade,
    )
    from .catalog import scheduler
    from .media.pack_routes import router as subtitle_pack_router
    from .routes import collections, settings, system
    from .selfupdate import routes as update_routes
    from .selfupdate.service import UpdateError, Updater, trial_version
    from .transfers import baidu_routes
    from .transfers.baidu_jobs import BaiduWorker
    from .transfers.cloud_worker import CloudWorker

    published_bind = os.environ.get("ANIMEBD_BIND")
    # 旧版本用 ANIMEBD_MODE 选演示或真实模式，老的 compose.yaml 还会把它默认成 demo。
    leftover = os.environ.get("ANIMEBD_MODE", "").strip()
    if mode is None and leftover.lower() not in ("", "live"):
        log.warning(
            "演示模式已移除，按正常模式运行：ANIMEBD_MODE=%s 不再起作用，可以从环境变量里删掉",
            leftover,
        )
    mode = mode or DEFAULT_MODE
    if mode not in ("demo", "live"):
        raise ValueError("mode must be demo or live")
    # 真实数据一直在 <状态目录>/live。旧版本留下的 demo、showcase 文件夹不读也不删。
    state = Path(data_dir or os.environ.get("ANIMEBD_STATE", ".state")) / mode
    effective_clock = clock if clock is not None else (AdjustableClock() if mode == "demo" else None)
    trial = trial_version(state.parent) if mode == "live" else None
    library = Library(state, mode, clock=effective_clock, defer_recovery=bool(trial))
    schedule = scheduler.RefreshSchedule(library, mode)
    rss_poller = tracking.RssPoller(library, mode)
    library.rss_poller = rss_poller
    upgrade_scanner = upgrade.UpgradeScanner(library)
    library.upgrade_scanner = upgrade_scanner
    subtitle_filler = subtitle_autofill.SubtitleAutofill(library)
    library.subtitle_autofill = subtitle_filler
    bangumi_worker = bangumi.BangumiWorker(library)
    baidu_worker = BaiduWorker(library)
    cloud_worker = CloudWorker(library)
    library.downloads.cloud_worker = cloud_worker

    def start_services():
        if trial:
            library.recover_startup()
        if gone := library.forget_retired_settings():
            log.info("已从设置库里清掉不再使用的设置项：%s", "、".join(gone))
        if start_worker:
            library.start()
            schedule.start()
            rss_poller.start()
            upgrade_scanner.start()
            subtitle_filler.start()
            bangumi_worker.start()
            if mode == "live":
                cloud_worker.start()
                baidu_worker.start()

    @asynccontextmanager
    async def lifespan(_app):
        try:
            if not app.state.updater.hold_until_confirmed(before_resume=start_services):
                start_services()
            yield
        finally:
            app.state.updater.close()
            services = (
                baidu_worker, cloud_worker, bangumi_worker, subtitle_filler,
                upgrade_scanner, rss_poller, schedule,
            )
            # 先全部通知再逐个等：等前面的服务收尾时，片库不能还在开始新的整理。
            for service in (*services, library):
                service.signal_stop()
            deadline = time.monotonic() + SHUTDOWN_TIMEOUT
            # 前面几个合计最多用一半时间，剩下的留给可能正在搬文件的片库。
            for service in services:
                service.close(max(0.0, deadline - SHUTDOWN_TIMEOUT / 2 - time.monotonic()))
            library.close(max(0.0, deadline - time.monotonic()))
            # 工作线程结束时各自的辅助库连接随之释放；这里关掉事件循环线程留着的。
            release_connections()

    app = FastAPI(
        title="星轨片库",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        # 文档里的 422 照下面注册的 validation_error 写成一句中文，不是默认的错误列表。
        responses=ERRORS,
    )
    app.state.mode = mode
    app.state.data_dir = library.folder
    app.state.config = library.config
    app.state.collection = library.collection
    app.state.wake_collection = library.wake
    app.state.library = library
    app.state.downloads = library.downloads
    app.state.download_events = library.download_events
    app.state.catalog_schedule = schedule
    app.state.rss_poller = rss_poller
    app.state.upgrade_scanner = upgrade_scanner
    app.state.subtitle_autofill = subtitle_filler
    app.state.bangumi = bangumi_worker
    app.state.baidu_worker = baidu_worker
    app.state.cloud_worker = cloud_worker
    app.state.plex_importer = plex_import.PlexImporter(library, upgrade_scanner)
    app.state.updater = Updater(
        library, mode, lambda: system.background_services(app.state), trial=trial,
    )

    install_auth(
        app, library.store, os.environ.get("ANIMEBD_ADMIN_PASSWORD", ""), published_bind
    )
    if mode == "live":
        app.add_middleware(update_routes.UpdateWindow, updater=app.state.updater)
    # JSON 和前端代码压缩后再发：片库、作品页这类大响应能小十倍左右，经 Wi-Fi 或外网访问
    # NAS 时差别很明显。图片、压缩包、音视频在 Starlette 的默认排除列表里，不会再压一遍。
    # 压缩级别取中间值：再高也小不了多少，却更吃 NAS 的 CPU。
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.add_middleware(Received)  # 最后加的在最外层，记下的是请求刚到的时刻。

    # 请求校验失败（422）：detail 是一句指明字段的中文，不是 FastAPI 默认的英文错误列表。
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(SettingsError, settings_error)
    app.add_exception_handler(StarletteHTTPException, http_error)

    @app.exception_handler(catalog.CatalogError)
    async def catalog_error(_, exc):
        return JSONResponse({"detail": str(exc), **settings_metadata(exc.field)}, exc.status)

    @app.exception_handler(transfers.TransferError)
    async def transfer_error(_, exc):
        return JSONResponse(
            {"detail": exc.message, "code": exc.code, **settings_metadata(exc.field)}, exc.status
        )

    @app.exception_handler(media.MediaError)
    async def media_error(_, exc):
        return JSONResponse({"detail": exc.message, "code": exc.code, **exc.metadata}, 409)

    @app.exception_handler(UpdateError)
    async def update_error(_, exc):
        return JSONResponse({"detail": exc.message, "code": exc.code, **exc.extra}, exc.status)

    # 注册顺序就是匹配顺序：同一方法下路径能重叠的接口（例如 GET /api/collections/scopes
    # 和 GET /api/collections/{cid}）要保持先后不变。
    operations.install(app)
    app.include_router(catalog.router, prefix="/api")
    app.include_router(scheduler.router, prefix="/api")
    app.include_router(activity_router, prefix="/api")
    app.include_router(pending.router, prefix="/api")
    app.include_router(baidu_routes.router, prefix="/api")
    app.include_router(transfers.router, prefix="/api")
    app.include_router(tracking.router, prefix="/api")
    if mode == "demo":
        app.include_router(tracking.demo.router, prefix="/api")
    app.include_router(upgrade.router, prefix="/api")
    app.include_router(subtitle_pack_router, prefix="/api")
    app.include_router(plex.router, prefix="/api")
    app.include_router(plex_import.router, prefix="/api")
    app.include_router(bangumi.router, prefix="/api")
    app.include_router(system.router)
    app.include_router(update_routes.router, prefix="/api")
    app.include_router(settings.router, prefix="/api")
    app.include_router(collections.router, prefix="/api")

    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if dist.is_dir():
        app.mount("/", FrontendFiles(directory=dist, html=True), name="ui")
    else:

        @app.get("/")
        def build_required():
            return JSONResponse(
                {
                    "detail": "请先在 frontend 目录运行 npm ci 和 npm run build",
                    "api": "/api/docs",
                },
                503,
            )

    return app
