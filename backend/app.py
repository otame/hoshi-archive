import base64
import binascii
import json
import os
import ssl
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .auth import install_auth
from .activity import description, router as activity_router
from .clock import AdjustableClock
from .directory_probe import probe_directory
from .library import Library
from .settings import known_media_roots, public_settings


def create_app(data_dir=None, mode=None, start_worker=True, clock=None):
    from . import catalog, media, tracking, transfers, upgrade
    from .catalog import scheduler
    from .media import library_roots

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
    from . import bangumi

    bangumi_worker = bangumi.BangumiWorker(library)

    @asynccontextmanager
    async def lifespan(_app):
        if start_worker:
            library.start()
            schedule.start()
            rss_poller.start()
            upgrade_scanner.start()
            bangumi_worker.start()
        try:
            yield
        finally:
            bangumi_worker.close()
            upgrade_scanner.close()
            rss_poller.close()
            schedule.close()
            library.close()

    app = FastAPI(
        title="星轨片库", version="0.1.0", lifespan=lifespan, docs_url="/api/docs"
    )
    app.state.data_dir = library.folder
    app.state.config = library.config
    app.state.collection = library.collection
    app.state.wake_collection = library.wake
    app.state.library = library
    app.state.catalog_schedule = schedule
    app.state.rss_poller = rss_poller
    app.state.upgrade_scanner = upgrade_scanner
    app.state.bangumi = bangumi_worker

    install_auth(
        app, library.store, os.environ.get("ANIMEBD_ADMIN_PASSWORD", ""), published_bind
    )

    app.include_router(catalog.router, prefix="/api")
    app.include_router(scheduler.router, prefix="/api")
    app.include_router(activity_router, prefix="/api")
    app.include_router(transfers.router, prefix="/api")
    app.include_router(tracking.router, prefix="/api")
    app.include_router(upgrade.router, prefix="/api")
    from .media.pack_routes import router as subtitle_pack_router

    app.include_router(subtitle_pack_router, prefix="/api")
    from . import plex, readiness

    app.include_router(plex.router, prefix="/api")
    app.include_router(bangumi.router, prefix="/api")

    @app.get("/api/auth/wallpapers")
    def login_wallpapers():
        from .catalog.wallpaper import classic_wall, wallpaper_choices

        return {
            "items": wallpaper_choices(library.folder, mode),
            "wall": classic_wall(),
        }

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

    @app.get("/api/health")
    def health():
        worker = library.health()
        sched = getattr(schedule, "health", lambda: "running")()
        poller_state = getattr(rss_poller, "health", lambda: "disabled")()
        upgrade_state = upgrade_scanner.health()
        ok = (
            worker in {"running", "disabled"}
            and sched in {"running", "disabled"}
            and poller_state in {"running", "disabled"}
            and upgrade_state in {"running", "disabled"}
        )
        return JSONResponse(
            {
                "status": "ok" if ok else "error",
                "mode": mode,
                "worker": worker,
                "scheduler": sched,
                "rss_poller": poller_state,
                "upgrade_scanner": upgrade_state,
            },
            200 if ok else 503,
        )

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        sched = getattr(schedule, "health", lambda: "running")()
        poller_state = getattr(rss_poller, "health", lambda: "disabled")()
        if (
            library.health() in {"running", "disabled"}
            and sched in {"running", "disabled"}
            and poller_state in {"running", "disabled"}
            and upgrade_scanner.health() in {"running", "disabled"}
        ):
            return {"status": "ok"}
        return JSONResponse({"status": "error"}, 503)

    @app.get("/api/settings")
    def settings():
        return public_settings(library.config())

    @app.put("/api/settings")
    def configure(body: dict = Body(...)):
        config = library.configure(body)
        if any(key.startswith("upgrade_") for key in body):
            # 洗版规则变了：所有片单尽快按新规则重新判断。
            upgrade_scanner.request()
        if any(key.startswith("bangumi_") for key in body):
            bangumi_worker.request()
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

    @app.post("/api/settings/naming-preview")
    def naming_preview(body: dict = Body(...)):
        from .settings import library_naming_examples, movie_naming_examples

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

    @app.post("/api/settings/test-sites")
    def test_sites(body: dict = Body(...)):
        from .settings import validated
        from .site_checks import check_sites

        patch = body.get("draft", {})
        if not isinstance(patch, dict):
            raise HTTPException(422, "连接草稿需要是设置字段")
        return check_sites(validated(library.config(), patch), mode)

    @app.post("/api/settings/test")
    def test_config(body: dict = Body(...)):
        from .settings import validated
        from .catalog import common, metadata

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
            from .tracking.feeds import test_mikan_connection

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

    @app.get("/api/collections")
    def collections():
        from .media.ledger import collection_source_tiers
        from .transfers import controls

        rows = library.store.all(
            "SELECT * FROM collections WHERE state<>'deleted' ORDER BY created DESC"
        )
        sub_rows = library.store.all(
            "SELECT collection_id, enabled, status, feeds, air_weekday, last_polled_at, last_error FROM subscriptions"
        )
        subs = {}
        for sr in sub_rows:
            feeds_list = json.loads(sr["feeds"] or "[]")
            subgroup = next(
                (
                    f.get("subgroup_name") or f.get("keyword") or f.get("type")
                    for f in feeds_list
                    if isinstance(f, dict)
                ),
                "",
            )
            subs[sr["collection_id"]] = {
                "enabled": bool(sr["enabled"]),
                "status": sr["status"],
                "subgroup": subgroup,
                "air_weekday": sr["air_weekday"],
                "last_polled_at": float(sr["last_polled_at"] or 0),
                "last_error": sr["last_error"] or "",
            }
        sizes = controls.summaries(library.folder, mode)
        empty = controls.summary([])
        cfg = library.config()
        known_roots = known_media_roots(cfg)
        cols = [library.from_row(row) for row in rows]
        tiers = collection_source_tiers(library.folder, cols, roots=known_roots)
        items = [
            {
                **col,
                "source_tier": tiers.get(col["id"]),
                "download_progress": sizes.get(col["id"], empty),
                "subscription": subs.get(col["id"]),
            }
            for col in cols
        ]
        readiness.annotate(library.folder, cfg, items, activity=library.record_activity)
        return {"items": items}

    @app.post("/api/collections/{cid}/pause")
    def pause_download(cid: str):
        return library.control_download(cid, "pause")

    @app.post("/api/collections/{cid}/resume")
    def resume_download(cid: str):
        return library.control_download(cid, "resume")

    @app.delete("/api/collections/{cid}")
    def delete_download(cid: str):
        return library.control_download(cid, "delete")

    @app.post("/api/source-cleanup/preview")
    def source_cleanup_preview(body: dict = Body(...)):
        from .media import manual_cleanup

        return manual_cleanup.preview(library, body.get("ids"))

    @app.post("/api/source-cleanup")
    def source_cleanup(body: dict = Body(...)):
        from .media import manual_cleanup

        return manual_cleanup.run(library, body.get("ids"), body.get("token"))

    @app.get("/api/collections/scopes")
    def collection_scopes(provider: str, kind: str, source_id: str, order: str):
        config = library.config()
        root = config["movie_root" if kind == "movie" else "tv_root"]
        rows = library.store.all(
            "SELECT id, work, targets FROM collections WHERE library_root=? AND ordering=? AND cancelled=0 AND state NOT IN ('deleting','deleted')",
            (root, order),
        )
        scopes = []
        for row in rows:
            work = json.loads(row["work"])
            if (work["provider"], work["kind"], str(work["source_id"])) == (
                provider,
                kind,
                source_id,
            ):
                scopes.append(
                    {
                        "id": row["id"],
                        "keys": [t["key"] for t in json.loads(row["targets"])],
                    }
                )
        return {"items": scopes}

    @app.post("/api/collections")
    def create_collection(body: dict = Body(...)):
        from .selection import resolve

        return library.create(**resolve(library, body))

    @app.get("/api/collections/{cid}")
    def detail(cid: str):
        from .media.ledger import collection_source_tiers
        from .tracking.service import get_subscription
        from .transfers import controls

        c = library.collection(cid)
        cfg = library.config()
        known_roots = known_media_roots(cfg)
        c["source_tier"] = collection_source_tiers(
            library.folder, [c], roots=known_roots
        ).get(cid)
        c["download_progress"] = controls.summaries(library.folder, mode, cid).get(
            cid, controls.summary([])
        )
        c["subscription"] = get_subscription(library, cid, include_items=False)
        c["upgrade_watch"] = upgrade_scanner.describe(c)
        readiness.annotate(library.folder, cfg, [c], activity=library.record_activity)
        c["history"] = [
            {**r, **description(r)}
            for r in library.store.all(
                "SELECT time,action,detail FROM audit WHERE collection_id=? ORDER BY seq DESC LIMIT 50",
                (cid,),
            )
        ]
        return c

    @app.get("/api/collections/{cid}/issues")
    def issues(cid: str):
        return {"items": library.collection(cid)["report"].get("issues", [])}

    @app.post("/api/collections/{cid}/compare-order")
    def compare_order(cid: str, body: dict = Body(...)):
        """Dry run against a new provider/order; prior collection snapshots stay addressable."""
        c = library.collection(cid)
        old = c["work"]
        provider = body.get("provider", old["provider"])
        sid = str(
            body.get(
                "source_id", old["source_id"] if provider == old["provider"] else ""
            )
        )
        order = body.get("order", "aired")
        if (
            provider not in ("tmdb", "tvdb")
            or not sid.isdecimal()
            or order not in ("aired", "dvd")
        ):
            raise HTTPException(422, "请先指定正确的目标库作品 ID 与集序")
        config = {**library.config(), "data_dir": library.folder}
        new_work = catalog.get_work(config, provider, old["kind"], sid)
        available = catalog.get_episodes(config, provider, old["kind"], sid, order)
        old_files = {
            r["key"]: r.get("destination")
            for r in c["report"].get("rows", [])
            if r.get("published")
        }
        same_work = (provider, sid) == (old["provider"], str(old["source_id"]))
        changes = []
        for t in c["targets"]:
            real_id = (
                t.get("provider_episode_id")
                if same_work
                else (t.get("external_ids") or {}).get(provider)
            )
            exact = [
                e
                for e in available
                if real_id and str(e.get("provider_episode_id")) == str(real_id)
            ]
            guesses = [
                e
                for e in available
                if t.get("date")
                and e.get("date") == t["date"]
                and e.get("title") == t["title"]
            ]
            confirmed = len(exact) == 1
            matched = (
                exact[0] if confirmed else guesses[0] if len(guesses) == 1 else None
            )
            changes.append(
                {
                    "from": t["key"],
                    "to": matched["key"] if matched else None,
                    "evidence": "相同剧集条目标识"
                    if confirmed
                    else "标题与日期相符，需确认"
                    if matched
                    else "尚无可靠对应",
                    "confirmed": confirmed,
                    "existing_path": old_files.get(t["key"]),
                }
            )
        return {
            "work": new_work,
            "order": order,
            "changes": changes,
            "verified_keys": [r["to"] for r in changes if r["confirmed"]],
        }

    @app.post("/api/issues/{issue_id}/resolve")
    def resolve(issue_id: str, body: dict = Body(...)):
        cid = issue_id.split(".", 1)[0]
        return library.decide(cid, body.get("action"), body)

    @app.post("/api/collections/{cid}/retry")
    def retry(cid: str):
        with library.guard:
            c = library.collection(cid)
            if c["cancelled"] or c["state"] != "active":
                raise HTTPException(409, "请先恢复片单，再重新检查")
            library.wake(cid, audit=("retry", "已安排重新检查下载、字幕和入库进度"))
        return {"accepted": True}

    @app.post("/api/collections/{cid}/cancel")
    def cancel(cid: str):
        library.stop_collection(cid)
        return library.collection(cid)

    @app.post("/api/collections/{cid}/plans")
    def preview(cid: str):
        return library.preview(cid)

    @app.post("/api/plans/{pid}/apply")
    def apply(pid: str, body: dict = Body(...)):
        return library.apply(pid, body.get("plan_version"))

    @app.post("/api/collections/{cid}/subtitle-inputs")
    def subtitles(cid: str, body: dict = Body(...)):
        c = library.collection(cid)
        if c["cancelled"] or c["state"] != "active":
            raise HTTPException(409, "请先恢复片单")
        if body.get("forum_season") or body.get("url") or body.get("attachment_url") or (
            isinstance(body.get("filename"), str) and Path(body["filename"]).suffix.lower() in {".zip", ".7z", ".rar"}
        ):
            raise HTTPException(409, "字幕包已改为整季预览，请刷新页面后选择字幕包并确认匹配")
        if body.get("renew_candidate_id"):
            result = media.renew_subtitle(library.folder, c, body["renew_candidate_id"])
        elif body.get("search_forum"):
            raw_page = body.get("page", 1)
            if isinstance(raw_page, bool):
                raise HTTPException(422, "页码格式无效")
            try:
                page = max(1, int(raw_page))
            except (TypeError, ValueError):
                raise HTTPException(422, "页码格式无效") from None
            with media.network.online_routes(library.config()):
                result = media.search_forum(library.folder, c, page)
        else:
            content = body.get("content_base64", "")
            filename = body.get("filename", "")
            if not isinstance(filename, str) or not filename:
                raise HTTPException(422, "字幕文件名无效")
            if not isinstance(content, str) or len(content) > 48 * 1024 * 1024:
                raise HTTPException(413, "单次上传上限为 36 MiB")
            try:
                raw = base64.b64decode(content, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(422, "字幕内容编码无效")
            result = media.import_subtitles(library.folder, c, filename, raw)
        library.wake(cid)
        return result

    @app.get("/tls/ca.crt", include_in_schema=False)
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
        except (OSError, ValueError):
            raise HTTPException(404, "局域网 CA 证书不可用")
        return Response(certificate, media_type="application/pkix-cert",
                        headers={"Content-Disposition": 'attachment; filename="Hoshi-Archive-LAN-CA.crt"'})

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
