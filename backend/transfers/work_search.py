"""Search a selected season before committing an archive collection or download."""

import time
import uuid
from functools import partial

from ..release_seasons import with_parts
from ..selection import resolve
from ..storage import entry_mode
from . import search, season_pack, service, web
from .sources import digest
from .store import db, dumps, load
from .torrents import TransferError


def owner_id(root, config, sid):
    with db(root, config["mode"]) as conn:
        row = conn.execute(
            "SELECT collection FROM searches WHERE id=?", (sid,)
        ).fetchone()
    if not row:
        raise TransferError("NOT_FOUND", "搜索记录不存在", 404)
    return row["collection"]


def search_owner(library, config, owner):
    with db(library.folder, config["mode"]) as conn:
        row = conn.execute(
            "SELECT selection FROM work_search_scopes WHERE id=?", (owner,)
        ).fetchone()
    if not row:
        raise TransferError("NOT_FOUND", "请重新搜索所选季的片源", 404)
    return with_parts(library.folder, config, {**load(row["selection"]), "id": owner})


def start(library, body):
    selected = resolve(library, body, archive=True)
    config = {**library.config(), "data_dir": library.folder}
    owner = "draft-" + uuid.uuid4().hex
    target_seasons = {t.get("season") for t in selected.get("targets") or []}
    list_partial = selected.get("work", {}).get("kind") == "tv" and target_seasons == {0}
    context = with_parts(
        library.folder,
        config,
        {**selected, "id": owner, **({"list_partial": True} if list_partial else {})},
    )
    existing = existing_order(library, selected) if body.get("target") == "web" else None
    if existing:
        web.require_archive(existing, config)
    result = search.start(library.folder, config, context, body)
    if existing:
        result["occupied_keys"] = sorted(web.occupied(library, existing))
        result["subtitle_assumption"] = existing["decisions"].get("web_subtitle_assumption")
    with db(library.folder, config["mode"]) as conn:
        conn.execute(
            "INSERT INTO work_search_scopes VALUES(?,?,?)",
            (
                owner,
                dumps({k: v for k, v in context.items() if k not in {"id", "list_partial"}}),
                time.time(),
            ),
        )
    return result


def import_pack(library, body):
    """Validate a local torrent or magnet before creating the archive."""
    selected = resolve(library, body, archive=True)
    config = library.config()
    context = with_parts(library.folder, config, selected)
    if "subtitle_assumption" in body:
        return web.import_manual(library, context, body)
    payload = {k: body[k] for k in ("magnet", "torrent_base64") if body.get(k)}
    payload.update(_scope(body))
    if body.get("downloader") == "115":
        payload.update(downloader="115", public_confirmed=body.get("public_confirmed") is True)
    payload["idempotency_key"] = "import:" + digest(dumps(payload))
    prepared = service.prepare(library.folder, config, context, payload)
    with service.submission_guard(library, config):
        collection = existing_order(library, selected) or library.create(**selected)
        transfer = service.submit(
            library.folder, config, collection, payload, search_scope=context, prepared=prepared,
            hold=preview_hold(library, collection, {"policy": selected["policy"]}),
        )
    library.wake_transfer(collection["id"], transfer.get("status"))
    return {
        "collection_id": collection["id"],
        "transfer": transfer,
        "entry": entry(library, collection["id"]),
    }


def _scope(body):
    """这次只收哪几集、集号偏移和逐个文件的对应（见 season_pack.requested）。"""
    return {
        k: body[k] for k in ("target_keys", "episode_offset", "files", "replace_published") if body.get(k)
    }


def inspect(library, body):
    """建片单之前核对种子里的文件：搜索结果给搜索编号，手动导入给磁力或种子。"""
    config = library.config()
    if sid := body.get("search_id"):
        _require_search_source(body)
        owner = owner_id(library.folder, config, sid)
        if not owner.startswith("draft-"):
            raise TransferError("NOT_FOUND", "作品片源搜索已失效，请重新搜索", 404)
        context = search_owner(library, config, owner)
    else:
        context = with_parts(library.folder, config, resolve(library, body, archive=True))
    return service.inspect(library.folder, config, context, body)


def requested_policy(body):
    options = body.get("policy")
    if options is None:
        return {}
    if not isinstance(options, dict) or any(not isinstance(v, bool) for v in options.values()):
        raise TransferError("INVALID_INPUT", "下载偏好需要布尔值", 422)
    return options


def preview_hold(library, collection, body):
    """请求先预览、片单自己却会自动入库时，返回登记一次性预览的函数（见 service.submit）。"""
    if not requested_policy(body).get("preview") or collection["policy"].get("preview"):
        return None
    return partial(library.hold_for_preview, collection["id"])


def entry(library, cid):
    """提交以后这张片单实际怎样入库，随下载结果返回。"""
    return entry_mode(library.collection(cid))


def existing_order(library, selected):
    """同一选集已有的片单。请求先预览而那张片单自动入库时，也加到它上面，不另建一张。"""
    clean = {k: v for k, v in selected.items() if k != "list_partial"}
    found = library.find_equivalent(**clean)
    if not found and clean["policy"].get("preview"):
        found = library.find_equivalent(
            **{**clean, "policy": {**clean["policy"], "preview": False}}
        )
    return found


def with_policy(selected, body):
    options = requested_policy(body)
    if body.get("policy") is not None:
        selected = {
            **selected,
            "policy": {
                **selected["policy"],
                **options,
                "season_pack": selected["work"]["kind"] == "tv",
            },
        }
    return selected


def _require_search_source(body):
    disallowed = [k for k in ("subtitle_assumption", "magnet", "torrent_base64") if body.get(k)]
    if disallowed:
        raise TransferError(
            "INVALID_INPUT",
            f"作品片源下载接口不支持同时传入 {'、'.join(disallowed)}；请仅传 release_id、origin_id 与可选的分集范围",
            400,
            meta={
                "fields": disallowed,
                "allowed_combinations": [
                    ["release_id", "origin_id"],
                    ["release_id", "origin_id", "target_keys", "episode_offset", "files"],
                ],
            },
        )


def download(library, sid, body):
    config = library.config()
    root = library.folder
    _require_search_source(body)
    release, origin = body.get("release_id"), body.get("origin_id")
    missing = [
        name
        for name, val in (("release_id", release), ("origin_id", origin))
        if not (isinstance(val, str) and 0 < len(val) <= 128)
    ]
    if missing:
        raise TransferError(
            "INVALID_INPUT",
            f"缺少必填字段 {'、'.join(missing)}，请选择发行包及下载来源",
            400,
            meta={
                "fields": missing,
                "allowed_combinations": [
                    ["release_id", "origin_id"],
                    ["release_id", "origin_id", "target_keys", "episode_offset", "files"],
                ],
            },
        )
    owner = owner_id(root, config, sid)
    if not owner.startswith("draft-"):
        raise TransferError("NOT_FOUND", "作品片源搜索已失效，请重新搜索", 404)
    selected = with_policy(search_owner(library, config, owner), body)
    scope_id = selected.pop("id")
    if selected["work"]["kind"] == "tv" and not selected["policy"].get("season_pack"):
        # Earlier drafts, unlike existing orders, have not yet been confirmed for download.
        selected = resolve(
            library,
            {
                "work_ref": selected["work"],
                "order": selected["order"],
                "keys": [t["key"] for t in selected["targets"]],
                "subject_id": selected.get("link_source"),
                "policy": selected["policy"],
            },
            archive=True,
        )
    # Confirm that the browser selected a real origin from this search before creating a collection.
    item, _ = search.resolve_item(root, config, scope_id, release, origin)
    confirmed = body.get("confirm_season_pack")
    context = with_parts(root, config, {**selected, "id": scope_id})
    selected.pop("parts", None)
    scope = _scope(body)
    if "selected" not in season_pack.requested(context, scope):
        season_pack.require(item["title"], context)
    explicit_key = body.get("idempotency_key")
    if isinstance(explicit_key, str) and 0 < len(explicit_key.strip()) <= 128:
        idem = explicit_key.strip()
    else:
        idem = (
            "scoped:" + digest(dumps([release, origin, scope]))
            if scope
            else f"release:{release}:{origin}"
        )
        if body.get("downloader") == "115":
            idem += ":115"
    payload = {
        "release_id": release,
        "origin_id": origin,
        "idempotency_key": idem,
        "confirm_season_pack": confirmed is True,
        **scope,
    }
    if body.get("downloader") == "115":
        payload["downloader"] = "115"
    collection = existing_order(library, selected)
    prepared = None
    if not collection:
        prepared = service.prepare(root, config, context, payload)
        with service.submission_guard(library, config):
            collection = library.create(**selected)
    transfer = service.submit(
        root, config, collection, payload, search_scope=context, prepared=prepared, library=library,
        hold=preview_hold(library, collection, {"policy": selected["policy"]}),
    )
    library.wake_transfer(collection["id"], transfer.get("status"))
    return {
        "collection_id": collection["id"],
        "transfer": transfer,
        "entry": entry(library, collection["id"]),
    }
