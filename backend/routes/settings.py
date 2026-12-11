"""设置读写、命名预览和连接测试。"""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from .. import bangumi, plex, transfers
from ..directory_probe import probe_directory
from ..media import library_roots
from ..schemas import requests as rq
from ..schemas import responses as rs
from ..schemas.base import returns
from ..settings import public_settings

router = APIRouter()


@router.get("/settings", responses=returns(rs.SettingsView))
def settings(request: Request):
    library = request.app.state.library
    return public_settings(library.config())


@router.put("/settings", responses=returns(rs.SettingsView, "保存后的设置"))
def configure(request: Request, payload: rq.SettingsPatch):
    body = payload.raw()
    library = request.app.state.library
    upgrade_scanner = request.app.state.upgrade_scanner
    config = library.configure(body)
    if any(key.startswith("upgrade_") for key in body):
        # 洗版规则变了：所有片单尽快按新规则重新判断。
        upgrade_scanner.request()
    if any(key.startswith("bangumi_") for key in body):
        # 令牌或同步开关变了：尽快按新设置同步一次 Bangumi 收藏。
        request.app.state.bangumi.request()
    plex_resync_keys = {
        "plex_url",
        "plex_token",
        "download_root",
        "tv_root",
        "movie_root",
        "tracking_root",
        "plex_tracking_root",
    }
    if config.get("plex_url") and any(k in body for k in plex_resync_keys):
        plex.snapshot(
            library.folder,
            config,
            force=True,
            activity=getattr(library, "record_activity", None),
        )
    return public_settings(config)


@router.post("/settings/naming-preview")
def naming_preview(payload: rq.NamingPreviewRequest):
    from ..settings import library_naming_examples, movie_naming_examples

    body = payload.raw()
    is_movie = body.get("kind") == "movie" or (
        ("movie_folder_format" in body or "movie_file_template" in body)
        and "tv_folder_format" not in body
        and "tv_episode_template" not in body
    )
    if is_movie:
        folder_format = body.get("movie_folder_format")
        template = body.get("movie_file_template")
        if not isinstance(folder_format, str) or not isinstance(template, str):
            raise HTTPException(422, "需要电影文件夹格式和文件名模板")
        try:
            examples = movie_naming_examples(
                {
                    "movie_folder_format": folder_format,
                    "movie_file_template": template.strip(),
                }
            )
        except HTTPException as exc:
            return {"ok": False, "message": exc.detail, "examples": []}
        return {"ok": True, "message": "", "examples": examples}

    folder_format = body.get("tv_folder_format")
    template = body.get("tv_episode_template")
    if not isinstance(folder_format, str) or not isinstance(template, str):
        raise HTTPException(422, "需要剧集文件夹格式和文件名模板")
    try:
        examples = library_naming_examples(
            {
                "tv_folder_format": folder_format,
                "tv_episode_template": template.strip(),
            }
        )
    except HTTPException as exc:
        return {"ok": False, "message": exc.detail, "examples": []}
    return {"ok": True, "message": "", "examples": examples}


@router.post("/settings/test-sites")
def test_sites(request: Request, payload: rq.SiteTest):
    from ..settings import validated
    from ..site_checks import check_sites

    body = payload.raw()
    library = request.app.state.library
    mode = request.app.state.mode
    patch = body.get("draft", {})
    if not isinstance(patch, dict):
        raise HTTPException(422, "连接草稿需要是设置字段")
    return check_sites(validated(library.config(), patch), mode)


@router.post("/settings/test")
def test_config(request: Request, payload: rq.ConnectionTest):
    from ..catalog import common, metadata
    from ..settings import validated

    body = payload.raw()
    library = request.app.state.library
    mode = request.app.state.mode
    service = body.get("service")
    patch = body.get("draft", {})
    if not isinstance(patch, dict):
        raise HTTPException(422, "连接草稿需要是设置字段")
    config = validated(library.config(), patch)
    config["probe_timeout"] = 8
    if service == "plex":
        return plex.test_connection(config)
    if service == "bangumi":
        return bangumi.test_connection(config)
    if service == "proxy":
        try:
            # Exercise the chosen proxy even when the user selected TMDB alone.
            row = common.http_json(
                "https://api.bgm.tv/v0/subjects/10404",
                config={**config, "proxy_services": ["bangumi"]},
                timeout=8,
            )
            ok = row.get("id") == 10404
            return {
                "ok": ok,
                "message": "Bangumi 连通" if ok else "上游返回了未知结果",
            }
        except common.CatalogError as exc:
            return {"ok": False, "message": str(exc)}
    if service in ("qb", "qbittorrent", "u2", "prowlarr", "nyaa", "dmhy"):
        return transfers.test_connection(config, service)
    if service == "mikan":
        from ..tracking.feeds import test_mikan_connection

        try:
            return test_mikan_connection(config)
        except transfers.TransferError as exc:
            return {"ok": False, "message": exc.message}
    if service in ("tmdb", "tvdb"):
        if mode == "demo":
            return {
                "ok": True,
                "message": "本地演示连接正常；真实凭据在在线部署中验证",
            }
        try:
            if service == "tmdb":
                ok = metadata.tmdb(config, "/authentication").get("success") is True
            else:
                ok = bool(metadata.tvdb(config, "/series/424536").get("data"))
            return {"ok": ok, "message": "授权有效" if ok else "上游未确认授权"}
        except common.CatalogError as exc:
            return {"ok": False, "message": str(exc)}
    if service == "tracking_root" and not config["tracking_root"]:
        return {"ok": True, "message": "未单独设置，追番将入库到 Plex 剧集库目录"}
    if service in ("download_root", "tv_root", "movie_root", "tracking_root", "font_root"):
        saved_path = library.config().get(service) or ""
        same_saved = bool(saved_path) and (
            Path(config[service]).resolve() == Path(saved_path).resolve()
        )
        result = probe_directory(
            config[service],
            writable=service != "download_root",
            create=same_saved,
            demo=mode == "demo",
        )
        if result["ok"] and service != "download_root" and same_saved:
            # Only the folder in use can be accepted again after its marker was lost.
            accepted = library_roots.reregister(
                library.folder,
                config[service],
                confirmed=body.get("confirm") is True,
            )
            if accepted:
                if accepted.get("ok"):
                    with library.store.tx() as run:
                        run("UPDATE collections SET next_run=0 WHERE cancelled=0")
                    library.changed.set()
                return accepted
        return result
    raise HTTPException(422, "未知连接")
