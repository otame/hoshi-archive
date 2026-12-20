"""Search a selected season before committing an archive collection or download."""

import time
import uuid

from ..release_seasons import with_parts
from ..selection import resolve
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
    context = with_parts(library.folder, config, {**selected, "id": owner})
    existing = library.find_equivalent(**selected) if body.get("target") == "web" else None
    if existing:
        web.require_archive(existing, config)
    result = search.start(library.folder, config, context, body)
    if existing:
        result["occupied_keys"] = sorted(web.occupied(library, existing))
        result["subtitle_assumption"] = existing["decisions"].get("web_subtitle_assumption")
    with db(library.folder, config["mode"]) as conn:
        conn.execute(
            "INSERT INTO work_search_scopes VALUES(?,?,?)",
            (owner, dumps({k: v for k, v in context.items() if k != "id"}), time.time()),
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
    if body.get("downloader") == "115":
        payload.update(downloader="115", public_confirmed=body.get("public_confirmed") is True)
    payload["idempotency_key"] = "import:" + digest(dumps(payload))
    prepared = service.prepare(library.folder, config, context, payload)
    with service.submission_guard(library, config):
        collection = library.create(**selected)
        transfer = service.submit(
            library.folder, config, collection, payload, search_scope=context, prepared=prepared
        )
    library.wake(collection["id"])
    return {"collection_id": collection["id"], "transfer": transfer}


def with_policy(selected, body):
    if "policy" in body and body["policy"] is not None:
        options = body["policy"]
        if not isinstance(options, dict) or any(
            not isinstance(v, bool) for v in options.values()
        ):
            raise TransferError("INVALID_INPUT", "下载偏好需要布尔值", 422)
        selected = {
            **selected,
            "policy": {
                **selected["policy"],
                **options,
                "season_pack": selected["work"]["kind"] == "tv",
            },
        }
    return selected


def download(library, sid, body):
    config = library.config()
    root = library.folder
    release, origin = body.get("release_id"), body.get("origin_id")
    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (release, origin)):
        raise TransferError("INVALID_INPUT", "请选择发行包及下载来源")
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
    season_pack.require(item["title"], context)
    payload = {
        "release_id": release,
        "origin_id": origin,
        "idempotency_key": f"release:{release}:{origin}",
        "confirm_season_pack": confirmed is True,
    }
    if body.get("downloader") == "115":
        payload["downloader"] = "115"
        payload["idempotency_key"] += ":115"
    collection = library.find_equivalent(**selected)
    prepared = None
    if not collection:
        prepared = service.prepare(root, config, context, payload)
        with service.submission_guard(library, config):
            collection = library.create(**selected)
    transfer = service.submit(
        root, config, collection, payload, search_scope=context, prepared=prepared, library=library
    )
    library.wake(collection["id"])
    return {"collection_id": collection["id"], "transfer": transfer}
