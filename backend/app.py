import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import install_auth
from .activity import router as activity_router
from .clock import AdjustableClock
from .library import Library
from .schemas.base import ERRORS
from .schemas.errors import validation_error


def create_app(data_dir=None, mode=None, start_worker=True, clock=None):
    from . import catalog, media, plex, tracking, transfers, upgrade
    from .catalog import scheduler
    from .media.pack_routes import router as subtitle_pack_router
    from .routes import collections, settings, system

    published_bind = os.environ.get("ANIMEBD_BIND")
    mode = mode or os.environ.get("ANIMEBD_MODE", "demo")
    if mode not in ("demo", "live"):
        raise ValueError("ANIMEBD_MODE must be demo or live")
    # The showcase and the fictional test records are different libraries: keep their state apart.
    showcase = mode == "demo" and catalog.fixtures.pack() == "showcase"
    state = Path(data_dir or os.environ.get("ANIMEBD_STATE", ".state")) / (
        "showcase" if showcase else mode
    )
    effective_clock = clock if clock is not None else (AdjustableClock() if mode == "demo" else None)
    library = Library(state, mode, clock=effective_clock)
    schedule = scheduler.RefreshSchedule(library, mode)
    rss_poller = tracking.RssPoller(library, mode)
    library.rss_poller = rss_poller
    upgrade_scanner = upgrade.UpgradeScanner(library)

    @asynccontextmanager
    async def lifespan(_app):
        if start_worker:
            library.start()
            schedule.start()
            rss_poller.start()
            upgrade_scanner.start()
        try:
            yield
        finally:
            upgrade_scanner.close()
            rss_poller.close()
            schedule.close()
            library.close()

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
    app.state.catalog_schedule = schedule
    app.state.rss_poller = rss_poller
    app.state.upgrade_scanner = upgrade_scanner

    install_auth(
        app, library.store, os.environ.get("ANIMEBD_ADMIN_PASSWORD", ""), published_bind
    )

    # 请求校验失败（422）：detail 是一句指明字段的中文，不是 FastAPI 默认的英文错误列表。
    app.add_exception_handler(RequestValidationError, validation_error)

    @app.exception_handler(catalog.CatalogError)
    async def catalog_error(_, exc):
        return JSONResponse({"detail": str(exc)}, exc.status)

    @app.exception_handler(transfers.TransferError)
    async def transfer_error(_, exc):
        return JSONResponse({"detail": exc.message, "code": exc.code}, exc.status)

    @app.exception_handler(media.MediaError)
    async def media_error(_, exc):
        return JSONResponse(
            {"detail": getattr(exc, "message", str(exc)), "code": exc.code}, 409
        )

    # 注册顺序就是匹配顺序：同一方法下路径能重叠的接口（例如 GET /api/collections/scopes
    # 和 GET /api/collections/{cid}）要保持先后不变。
    app.include_router(catalog.router, prefix="/api")
    app.include_router(scheduler.router, prefix="/api")
    app.include_router(activity_router, prefix="/api")
    app.include_router(transfers.router, prefix="/api")
    app.include_router(tracking.router, prefix="/api")
    app.include_router(upgrade.router, prefix="/api")
    app.include_router(subtitle_pack_router, prefix="/api")
    app.include_router(plex.router, prefix="/api")
    app.include_router(system.router)
    app.include_router(settings.router, prefix="/api")
    app.include_router(collections.router, prefix="/api")

    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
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
