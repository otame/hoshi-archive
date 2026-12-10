"""健康检查、局域网 CA 证书和登录页壁纸。"""

import os
import ssl
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ..background import HEALTHY

router = APIRouter()


def component_states(state):
    """四个后台服务各自的状态，/api/health 和 /healthz 共用。"""
    return {
        "worker": state.library.health(),
        "scheduler": state.catalog_schedule.health(),
        "rss_poller": state.rss_poller.health(),
        "upgrade_scanner": state.upgrade_scanner.health(),
    }


def healthy(components):
    return all(value in HEALTHY for value in components.values())


@router.get("/api/auth/wallpapers")
def login_wallpapers(request: Request):
    from ..catalog.wallpaper import classic_wall, wallpaper_choices

    return {
        "items": wallpaper_choices(
            request.app.state.library.folder, request.app.state.mode
        ),
        "wall": classic_wall(),
    }


@router.get("/api/health")
def health(request: Request):
    components = component_states(request.app.state)
    ok = healthy(components)
    return JSONResponse(
        {
            "status": "ok" if ok else "error",
            "mode": request.app.state.mode,
            **components,
        },
        200 if ok else 503,
    )


@router.get("/healthz", include_in_schema=False)
def healthz(request: Request):
    if healthy(component_states(request.app.state)):
        return {"status": "ok"}
    return JSONResponse({"status": "error"}, 503)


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
