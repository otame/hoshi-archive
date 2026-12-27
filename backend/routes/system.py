"""健康检查、局域网 CA 证书和登录页壁纸。"""

import os
import ssl
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import __version__
from ..background import HEALTHY
from ..library.diagnostics import queues

router = APIRouter()


def background_services(state):
    return {
        "worker": state.library,
        "scheduler": state.catalog_schedule,
        "rss_poller": state.rss_poller,
        "upgrade_scanner": state.upgrade_scanner,
        "subtitle_autofill": state.subtitle_autofill,
        "bangumi": state.bangumi,
        "cloud_worker": state.cloud_worker,
        "baidu_worker": state.baidu_worker,
        **{s.thread_name.replace("-", "_"): s for s in state.library.services},
    }


def component_states(state):
    """两个探针只检查进程内线程状态，保留原四个字段。"""
    states = {name: service.health() for name, service in background_services(state).items()}
    if state.updater.recovery_failed:
        states["startup"] = "failing"
    components = {k: states.pop(k) for k in ("worker", "scheduler", "rss_poller", "upgrade_scanner")}
    for status in ("stopped", "failing"):
        if status in states.values() or components["worker"] == status:
            components["worker"] = status
            break
    return components


def healthy(components):
    return all(value in HEALTHY for value in components.values())


@router.get("/api/auth/wallpapers")
def login_wallpapers(request: Request):
    from ..catalog.wallpaper import wallpaper_choices

    return {
        "items": wallpaper_choices(
            request.app.state.library.folder, request.app.state.mode
        ),
    }


@router.get("/api/health")
def health(request: Request):
    components = component_states(request.app.state)
    ok = healthy(components)
    return JSONResponse(
        {
            "status": "ok" if ok else "error",
            "mode": request.app.state.mode,
            "version": __version__,
            "base_version": request.app.state.updater.base_version,
            **components,
        },
        200 if ok else 503,
    )


@router.get("/healthz", include_in_schema=False)
def healthz(request: Request):
    if healthy(component_states(request.app.state)):
        return {"status": "ok"}
    return JSONResponse({"status": "error"}, 503)


@router.get("/api/health/scheduling", include_in_schema=False)
def scheduling(request: Request):
    """运维诊断沿用 /api 的认证，积压和上游故障不触发容器重启。"""
    state = request.app.state
    return {
        "services": {
            name: service.diagnostics() for name, service in background_services(state).items()
        },
        "queues": queues(state.library),
    }


@router.get("/tls/ca.crt", include_in_schema=False)
def tls_authority():
    # Return only the public X.509 certificate, even for a misconfigured PEM bundle.
    name = os.environ.get("ANIMEBD_TLS_CA_CERTFILE")
    if not name:
        raise HTTPException(404, "未配置局域网 CA 证书")
    try:
        raw = Path(name).read_text(encoding="ascii")
        begin = raw.index(ssl.PEM_HEADER)
        end = raw.index(ssl.PEM_FOOTER, begin) + len(ssl.PEM_FOOTER)
        certificate = ssl.PEM_cert_to_DER_cert(raw[begin:end])
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "局域网 CA 证书不可用") from exc
    return Response(certificate, media_type="application/pkix-cert",
                    headers={"Content-Disposition": 'attachment; filename="Hoshi-Archive-LAN-CA.crt"'})
