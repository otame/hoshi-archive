import base64
import binascii
import hashlib
import json
import math
import uuid
from pathlib import Path

from ..bd_structure import episode_evidence
from ..release_groups import credited_groups
from . import controls, demo, search, season_pack
from .client import QBittorrent, actual_files, lookup, torrent_identity
from .sources import BASES, classify, digest, source_http
from .store import db, dumps, load, public_transfer
from .torrents import Payload, TransferError, magnet_payload, torrent_payload
from .transport import base_url, origin

_RETENTION_RANK = {"retire_on_publish": 0, "seed_until": 1, "keep_seeding": 2}
_VALID_ROLES = {"pack", "episode"}
_VALID_TIERS = {"tv", "web", "bdrip", "remux", "disc", "unknown"}


def _merge_retention(existing_row, mode, ratio, hours):
    cur_mode = existing_row["retention_mode"] or "retire_on_publish"
    cur_ratio = float(existing_row["seed_ratio"] or 0.0)
    cur_hours = int(existing_row["seed_hours"] or 0)
    if _RETENTION_RANK.get(mode, 0) > _RETENTION_RANK.get(cur_mode, 0):
        merged_mode = mode
    else:
        merged_mode = cur_mode
    if merged_mode == "seed_until":
        return merged_mode, max(cur_ratio, float(ratio)), max(cur_hours, int(hours))
    if merged_mode == "keep_seeding":
        return merged_mode, 0.0, 0
    return "retire_on_publish", 0.0, 0


def client_key(config):
    return digest(
        "demo" if config.get("mode") == "demo" else base_url(config.get("qb_url"))
    )


def prepare(root, config, collection, body):
    role = body.get("role") or "pack"
    if not isinstance(role, str) or role not in _VALID_ROLES:
        raise TransferError("INVALID_INPUT", "下载角色无效", 422)
    forms = [k for k in ("release_id", "magnet", "torrent_base64") if body.get(k)]
    if len(forms) != 1:
        raise TransferError("INVALID_INPUT", "选择一个发行包、磁力或种子文件")
    is_episode = role == "episode"
    raw_keys = body.get("target_keys")
    target_keys = (
        [str(k) for k in raw_keys if isinstance(k, str) and k.strip()]
        if isinstance(raw_keys, list)
        else []
    )
    if is_episode and len(target_keys) != 1:
        raise TransferError("INVALID_INPUT", "单集下载任务必须指定唯一目标集号", 422)
    raw_offset = body.get("episode_offset", 0)
    if raw_offset is None:
        raw_offset = 0
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int):
        raise TransferError("INVALID_INPUT", "集号偏移需要整数", 422)
    episode_offset = int(raw_offset)
    recipe = ""
    if forms[0] == "release_id":
        item, o = search.resolve_item(
            root, config, collection["id"], body["release_id"], body.get("origin_id")
        )
        source, link = o["source"], o["_download"]
        if not is_episode:
            season_pack.require(item["title"], collection)
        if link.startswith("magnet:"):
            p = magnet_payload(link)
        else:
            headers = {"X-Api-Key": config["prowlarr_key"]} if source == "u2" else {}
            if source == "u2" and origin(link) != origin(
                base_url(config.get("prowlarr_url"))
            ):
                raise TransferError("CONFIG_CHANGED", "索引器地址已变更，请重新搜索")
            p = torrent_payload(
                source_http(source, config).get(link, headers=headers),
                force_private=source == "u2",
            )
        if o["_hash"] and o["_hash"] not in p.hashes:
            raise TransferError(
                "HASH_CONFLICT", "返回种子与发行记录的标识不同，请复核", 409
            )
        if config.get("mode") == "demo":
            recipe = item.get("_recipe", "full") + ":" + str(item.get("_season", 1))
        title = item["title"]
    elif forms[0] == "magnet":
        p, source = magnet_payload(body["magnet"]), "manual"
        title = str(body.get("title") or "").strip() or p.name
    else:
        encoded = body["torrent_base64"]
        if not isinstance(encoded, str) or len(encoded) > 23 * 1024 * 1024:
            raise TransferError("INVALID_TORRENT", "种子最大为 16 MiB")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise TransferError("INVALID_TORRENT", "上传的种子编码无效") from None
        p, source = torrent_payload(raw), "manual"
        title = str(body.get("title") or "").strip() or p.name
    if config.get("mode") == "demo" and body.get("demo_recipe"):
        recipe = str(body["demo_recipe"])
    if is_episode:
        if p.raw and len(target_keys) == 1:
            season_pack.require_single_episode(
                p.video_paths,
                collection,
                target_keys[0],
                episode_offset=episode_offset,
                release=title,
            )
    else:
        if source == "manual":
            season_pack.require(title, collection)
        elif season_pack.status(p.name, collection) == "incompatible":
            raise TransferError(
                "NOT_SEASON_PACK", "种子名称标明的季或集数未覆盖所选整季", 422
            )
        if p.raw:
            season_pack.require_manifest(
                p.video_paths, collection, submitting=True, release=title
            )
    scope = source + ":" + hashlib.sha256(p.raw).hexdigest() if p.private else "public"
    return p, source, scope, title, recipe


def submit(root, config, c, body, search_scope=None, prepared=None):
    if c.get("cancelled") or c.get("state", "active") != "active":
        raise TransferError("INACTIVE", "请先恢复片单再添加任务", 409)
    role = body.get("role") or "pack"
    if not isinstance(role, str) or role not in _VALID_ROLES:
        raise TransferError("INVALID_INPUT", "下载角色无效", 422)
    mode, cid = config.get("mode", "demo"), c["id"]
    key = body.get("idempotency_key") or ""
    if not isinstance(key, str) or len(key) > 200:
        raise TransferError("INVALID_KEY", "请求标识无效")
    signature = digest(
        json.dumps(
            {
                k: body[k]
                for k in ("release_id", "origin_id", "magnet", "torrent_base64")
                if k in body
            },
            sort_keys=True,
        )
    )
    context = search_scope or c
    confirmed = body.get("confirm_season_pack") is True
    with db(root, mode) as conn:
        known = (
            conn.execute(
                "SELECT i.signature,t.* FROM intents i JOIN transfers t ON i.transfer_id=t.id WHERE collection=? AND key=?",
                (cid, key),
            ).fetchone()
            if key
            else None
        )
    replacing_retired = False
    if (
        known
        and known["signature"] == signature
        and known["status"] == "retired"
        and _published_files_missing(root, config, c, known["id"])
    ):
        # The earlier download was cleaned up and its library files are gone, so the same
        # release is wanted again. Replace the old intent atomically once prepared.
        replacing_retired = True
        known = None
    if known:
        if known["signature"] != signature:
            raise TransferError("IDEMPOTENCY_CONFLICT", "该请求标识已用于另一种子", 409)
        if (body.get("role") or "pack") != "episode" and context.get("policy", {}).get(
            "season_pack"
        ):
            with db(root, mode) as conn:
                saved = conn.execute(
                    "SELECT 1 FROM season_pack_links WHERE collection=? AND transfer_id=?",
                    (cid, known["id"]),
                ).fetchone()
                if not saved:
                    p = (
                        torrent_payload(bytes(known["raw"]))
                        if known["raw"]
                        else magnet_payload(known["magnet"])
                    )
                    season_pack.require(known["title"], context)
                    if season_pack.status(p.name, context) == "incompatible":
                        raise TransferError(
                            "NOT_SEASON_PACK", "种子名称未覆盖所选整季", 422
                        )
                    if p.raw:
                        season_pack.require_manifest(
                            p.video_paths,
                            context,
                            submitting=True,
                            release=known["title"],
                        )
                _save_pack_link(conn, cid, known["id"], context, confirmed)
        return public_transfer(known)
    client = client_key(config)
    p, source, scope, title, recipe = prepared or prepare(root, config, context, body)
    role = body.get("role") or "pack"
    if role not in _VALID_ROLES:
        raise TransferError("INVALID_INPUT", "下载角色无效", 422)
    raw_keys = body.get("target_keys")
    target_keys = (
        [str(k) for k in raw_keys if isinstance(k, str) and k.strip()]
        if isinstance(raw_keys, list)
        else []
    )
    if role == "episode" and len(target_keys) != 1:
        raise TransferError("INVALID_INPUT", "单集下载任务必须指定唯一目标集号", 422)
    raw_offset = body.get("episode_offset", 0)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int):
        raise TransferError("INVALID_INPUT", "集号偏移需要整数", 422)
    episode_offset = int(raw_offset)
    raw_rev = body.get("revision")
    if raw_rev is None:
        revision = max(1, int(episode_evidence(title).revision or 1))
    elif isinstance(raw_rev, bool) or not isinstance(raw_rev, int) or raw_rev < 1:
        raise TransferError("INVALID_INPUT", "修订版本号无效", 422)
    else:
        revision = int(raw_rev)
    release_group = str(body.get("release_group") or "").strip()[:128]
    if not release_group:
        groups = credited_groups(title)
        release_group = groups[0] if groups else ""
    tier = body.get("tier") or classify(title)
    if tier not in _VALID_TIERS:
        tier = "unknown"
    retention_mode = body.get("retention_mode") or "retire_on_publish"
    if retention_mode not in _RETENTION_RANK:
        raise TransferError("INVALID_INPUT", "保种模式无效", 422)
    raw_ratio = body.get("seed_ratio", 0.0)
    if raw_ratio is None:
        seed_ratio = 0.0
    elif (
        isinstance(raw_ratio, bool)
        or not isinstance(raw_ratio, (int, float))
        or not math.isfinite(raw_ratio)
        or raw_ratio < 0
        or raw_ratio > 100
    ):
        raise TransferError("INVALID_INPUT", "私种分享率上限须在 0 至 100 之间", 422)
    else:
        seed_ratio = float(raw_ratio)
    raw_hours = body.get("seed_hours", 0)
    if raw_hours is None:
        seed_hours = 0
    elif (
        isinstance(raw_hours, bool)
        or not isinstance(raw_hours, int)
        or raw_hours < 0
        or raw_hours > 8760
    ):
        raise TransferError("INVALID_INPUT", "私种保种时长须在 0 至 8760 小时之间", 422)
    else:
        seed_hours = int(raw_hours)
    if retention_mode == "seed_until" and seed_ratio <= 0 and seed_hours <= 0:
        retention_mode = "retire_on_publish"
    raw_category = body.get("qb_category", "")
    if raw_category is None:
        qb_category = ""
    elif not isinstance(raw_category, str) or len(raw_category.strip()) > 64:
        raise TransferError("INVALID_INPUT", "下载器分类名称无效", 422)
    else:
        qb_category = raw_category.strip()
    with db(root, mode) as conn:
        conn.execute("BEGIN IMMEDIATE")
        matches = {}
        for h in p.hashes:
            old = conn.execute(
                "SELECT t.* FROM identities i JOIN transfers t ON i.transfer_id=t.id WHERE i.client=? AND i.hash=?",
                (client, h),
            ).fetchone()
            if old:
                matches[old["id"]] = old
        if len(matches) > 1 or any(r["scope"] != scope for r in matches.values()):
            raise TransferError(
                "PRIVATE_SCOPE_CONFLICT",
                "发现同标识的不同权限域种子，请核实原始来源",
                409,
            )
        known = (
            conn.execute(
                "SELECT i.signature, t.* FROM intents i JOIN transfers t ON i.transfer_id=t.id WHERE i.collection=? AND i.key=?",
                (cid, key),
            ).fetchone()
            if key
            else None
        )
        if known:
            if known["signature"] != signature:
                raise TransferError("IDEMPOTENCY_CONFLICT", "该请求标识已用于另一种子", 409)
            if not (replacing_retired and known["status"] == "retired"):
                return public_transfer(known)
            conn.execute(
                "DELETE FROM intents WHERE collection=? AND key=?", (cid, key)
            )
        if matches:
            ident = next(iter(matches))
            if matches[ident]["status"] == "retiring":
                raise TransferError(
                    "CLEANUP_PENDING", "上一片单正在清理此种子，请稍后重试", 409
                )
            merged_mode, merged_ratio, merged_hours = _merge_retention(
                matches[ident], retention_mode, seed_ratio, seed_hours
            )
            effective_tier = (
                tier
                if tier != "unknown" and (matches[ident]["tier"] or "unknown") == "unknown"
                else (matches[ident]["tier"] or tier)
            )
            effective_category = (
                (matches[ident]["qb_category"] or "").strip() or qb_category
            )
            effective_revision = max(
                int(matches[ident]["revision"] or 1), revision
            )
            effective_group = (
                (matches[ident]["release_group"] or "").strip() or release_group
            )
            conn.execute(
                """UPDATE transfers
                   SET tier=?, retention_mode=?, seed_ratio=?, seed_hours=?,
                       qb_category=?, revision=?, release_group=?
                   WHERE id=?""",
                (
                    effective_tier,
                    merged_mode,
                    merged_ratio,
                    merged_hours,
                    effective_category,
                    effective_revision,
                    effective_group,
                    ident,
                ),
            )
        else:
            ident = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO transfers(
                       id, title, source, scope, client, hashes, tag,
                       status, message, progress, raw, magnet, recipe, remote_hash,
                       tier, retention_mode, seed_ratio, seed_hours, qb_category,
                       revision, release_group
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ident,
                    title,
                    source,
                    scope,
                    client,
                    dumps(p.hashes),
                    "animebd-" + ident,
                    "queued",
                    "已记录提交意图",
                    0,
                    p.raw,
                    p.magnet,
                    recipe,
                    "",
                    tier,
                    retention_mode,
                    seed_ratio,
                    seed_hours,
                    qb_category,
                    revision,
                    release_group,
                ),
            )
        for h in p.hashes:
            conn.execute(
                "INSERT OR IGNORE INTO identities VALUES(?,?,?)", (client, h, ident)
            )
        conn.execute(
            "INSERT OR IGNORE INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,?,?,?)",
            (cid, ident, role, dumps(target_keys), episode_offset),
        )
        if role != "episode" and context.get("policy", {}).get("season_pack"):
            _save_pack_link(conn, cid, ident, context, confirmed)
        if key:
            conn.execute(
                "INSERT OR IGNORE INTO intents VALUES(?,?,?,?)",
                (cid, key, signature, ident),
            )
        row = conn.execute("SELECT * FROM transfers WHERE id=?", (ident,)).fetchone()
    return public_transfer(row)


def _save_pack_link(conn, cid, tid, collection, confirmed):
    scope = {
        "policy": {"season_pack": True},
        "targets": [
            {"season": t["season"], "episode": t["episode"]}
            for t in collection["targets"]
        ],
        "link_source": collection.get("link_source"),
    }
    conn.execute(
        """INSERT INTO season_pack_links VALUES(?,?,?,?)
           ON CONFLICT(collection,transfer_id) DO UPDATE SET confirmed=MAX(confirmed,excluded.confirmed)""",
        (cid, tid, dumps(scope), int(confirmed)),
    )


def _state(root, mode, ident, status, message, progress=None, remote=None):
    with db(root, mode) as conn:
        conn.execute(
            "UPDATE transfers SET status=?,message=?,progress=COALESCE(?,progress),remote_hash=COALESCE(?,remote_hash) WHERE id=? AND status NOT IN ('retired','retiring')",
            (status, message, progress, remote, ident),
        )


def _published_files_missing(root, config, collection, transfer_id=None):
    """Whether any target covered by this transfer has lost its library file."""
    from ..media.cleanup import _receipt
    from ..media.core import MediaError
    from ..media.library_roots import ensure_root
    from ..media.publish import library_root
    from ..media.subtitles import database

    try:
        lib_root = library_root(config, collection)
        ensure_root(
            root,
            lib_root,
            demo=config.get("mode") == "demo",
            register=False,
        )
    except MediaError:
        return False

    keys = None
    if transfer_id:
        state, proof = _receipt(root, collection["id"], f"source-proof:{transfer_id}")
        if state == "done" and isinstance(proof, dict) and proof.get("keys"):
            keys = list(proof["keys"])
    if keys is None:
        keys = [t["key"] for t in collection["targets"] if "key" in t]

    with database(root) as media:
        dests = {
            r["target"]: r["dest"]
            for r in media.execute(
                "SELECT target,dest FROM published WHERE collection=?",
                (collection["id"],),
            )
        }
    return any(
        key not in dests or not Path(dests[key]).is_file()
        for key in keys
    )


def list_transfers(root, config, cid):
    with db(root, config.get("mode")) as conn:
        rows = conn.execute(
            """SELECT t.*,
                      l.role AS link_role,
                      l.target_keys AS link_target_keys,
                      l.episode_offset AS link_episode_offset,
                      p.selection AS pack_selection,
                      p.confirmed AS pack_confirmed
               FROM links l JOIN transfers t ON t.id=l.transfer_id
               LEFT JOIN season_pack_links p ON p.collection=l.collection AND p.transfer_id=t.id
               WHERE l.collection=? AND l.role IN ('pack', 'episode')
               ORDER BY t.rowid""",
            (cid,),
        ).fetchall()
    return [dict(r) for r in rows]


def confirm_manifest(root, config, collection, ident):
    if collection.get("state", "active") != "active" or collection.get("cancelled"):
        raise TransferError("INACTIVE", "请先恢复片单", 409)
    row = next(
        (r for r in list_transfers(root, config, collection["id"]) if r["id"] == ident),
        None,
    )
    if not row:
        raise TransferError("NOT_FOUND", "片单中未找到此种子", 404)
    scope = load(row["pack_selection"]) if row["pack_selection"] else collection
    if not (scope.get("policy") or {}).get("season_pack"):
        raise TransferError("NO_SEASON_SELECTION", "此任务没有整季核对项", 422)
    with db(root, config["mode"]) as conn:
        _save_pack_link(conn, collection["id"], ident, scope, True)


def _issue(code, msg, ident=None):
    return {"code": code, "message": msg, "transfer_id": ident}


def _is_public(remote):
    """qBittorrent 5 reports `private`; it is null until the metadata has arrived."""
    return remote.get("private", remote.get("isPrivate")) is False


def _exclusive(conn, ident):
    return (
        conn.execute(
            "SELECT COUNT(*) FROM links WHERE transfer_id=?", (ident,)
        ).fetchone()[0]
        == 1
    )


def _link_meta(row):
    try:
        keys = load(row.get("link_target_keys") or "[]")
        if not isinstance(keys, list):
            keys = []
    except (ValueError, TypeError):
        keys = []
    return {
        "link_role": row.get("link_role") or "pack",
        "link_target_keys": keys,
        "episode_offset": int(row.get("link_episode_offset") or 0),
        "revision": int(row.get("revision") or 1),
        "release_group": row.get("release_group") or "",
        "tier": row.get("tier") or "unknown",
    }


def _poll_one(root, config, row, qb, torrents, collection=None):
    mode, ident, tag = config["mode"], row["id"], row["tag"]
    meta = _link_meta(row)
    is_episode = meta["link_role"] == "episode"
    # Old transfer rows store the target range only; use the collection's current
    # aliases alongside that saved scope to interpret numbered sequel folders.
    pack = dict(collection or {})
    if row.get("pack_selection"):
        pack.update(load(row["pack_selection"]))
    check_pack = (not is_episode) and bool((pack.get("policy") or {}).get("season_pack"))
    if row["client"] != client_key(config):
        return [], _issue(
            "CLIENT_CHANGED", "此下载任务属于另一下载器，请恢复原连接", ident
        )
    hashes = load(row["hashes"])
    found = lookup(torrents, hashes, tag)
    if found is None and row["status"] == "queued":
        with db(root, mode) as conn:
            acquired = conn.execute(
                "UPDATE transfers SET status='submitting',message='等待下载器确认' WHERE id=? AND status='queued'",
                (ident,),
            ).rowcount
            verify_before_start = (
                acquired and (check_pack or is_episode) and _exclusive(conn, ident)
            )
            stop_at_metadata = verify_before_start and not row["raw"]
            start_stopped = bool(
                acquired
                and check_pack
                and _exclusive(conn, ident)
                and row["raw"]
                and not row.get("pack_confirmed")
                and season_pack.manifest_status(
                    torrent_payload(bytes(row["raw"])).video_paths,
                    pack,
                    release=row["title"],
                    transfer_id=ident,
                )
                == "review"
            )
            if stop_at_metadata or start_stopped:
                conn.execute(
                    "INSERT OR IGNORE INTO season_metadata_holds VALUES(?)", (ident,)
                )
        if acquired:
            p = Payload(
                tuple(hashes),
                row["scope"] != "public",
                row["title"],
                bytes(row["raw"]),
                row["magnet"],
                stop_at_metadata=bool(stop_at_metadata),
                start_stopped=start_stopped,
                category=row.get("qb_category") or "",
            )
            try:
                qb.add(p, tag)
            except TransferError as exc:
                if exc.code == "CLIENT_REJECTED":
                    _state(root, mode, ident, "rejected", exc.message)
                    return [], _issue(exc.code, exc.message, ident)
                # A response can disappear after qB has already created the torrent.
            found = lookup(qb.torrents(), hashes, tag)
    if found is None:
        if row["status"] == "rejected":
            return [], _issue("CLIENT_REJECTED", row["message"], ident)
        msg = "尚未查到下载器记录；核对任务后可重新提交"
        _state(root, mode, ident, "uncertain", msg)
        return [], _issue("SUBMISSION_UNCERTAIN", msg, ident)
    owned = tag in [x.strip() for x in (found.get("tags") or "").split(",")]
    same_remote = bool(row["remote_hash"]) and row["remote_hash"] == found.get("hash")
    # Reuse public torrents if qB declares them public. Do not append trackers to existing private jobs.
    if (
        not owned
        and not same_remote
        and (row["scope"] != "public" or not _is_public(found))
    ):
        msg = "下载器已有同标识任务，原始来源或私有性质需要核实"
        _state(root, mode, ident, "conflict", msg)
        return [], _issue("PRIVATE_SCOPE_CONFLICT", msg, ident)
    state, progress = (
        str(found.get("state", "unknown")),
        float(found.get("progress", 0)),
    )
    h = found.get("hash")
    if not isinstance(h, str) or not h:
        raise TransferError("INVALID_RESPONSE", "下载器缺少任务标识", 502)
    status, msg = "downloading", "正在下载"
    total = found.get("size")
    completed = found.get("completed")
    if isinstance(total, int) and isinstance(found.get("amount_left"), int):
        completed = total - found["amount_left"]
    controls.record_size(root, mode, ident, completed, total)
    if "meta" in state.lower():
        status, msg = "metadata", "等待种子元数据"
    elif state.startswith("checking") or state == "moving":
        status, msg = "checking", "下载器正在校验或搬移文件"
    elif state in ("error", "missingFiles", "unknown"):
        status, msg = "blocked", "请检查下载器中的任务状态"
    elif progress >= 1:
        status, msg = "ready", "文件已可读取"
    elif state.startswith(("stopped", "paused")):
        status, msg = "paused_remote", "已在下载器暂停"
    retention_mode = row.get("retention_mode") or "retire_on_publish"
    if (
        status == "ready"
        and config.get("stop_completed")
        and retention_mode == "retire_on_publish"
        and owned
        and controls.owned_remote(row, [found])
        and not state.startswith(("stopped", "paused"))
    ):
        qb.control("stop", h)
    _state(root, mode, ident, status, msg, progress, h)
    files, specials = None, False
    if is_episode and status not in ("blocked", "metadata") and len(meta["link_target_keys"]) == 1:
        files = qb.files(h)
        if files:
            selected = [
                str(file.get("name", "")).replace("\\", "/")
                for file in files
                if file.get("priority", 1)
            ]
            try:
                season_pack.require_single_episode(
                    selected,
                    collection or {},
                    meta["link_target_keys"][0],
                    episode_offset=meta["episode_offset"],
                    release=row["title"],
                )
            except TransferError as exc:
                if (
                    progress < 1
                    and not state.startswith(("stopped", "paused"))
                    and controls.owned_remote(row, [found])
                ):
                    with db(root, mode) as conn:
                        if _exclusive(conn, ident):
                            qb.control("stop", h)
                return [], {
                    **_issue(exc.code, exc.message, ident),
                    "assets": [
                        {"relative": name}
                        for name in selected
                        if season_pack.is_video(name)
                    ][:50],
                }
    if check_pack and status not in ("blocked", "metadata"):
        files = qb.files(h)
        if files:
            selected = [
                str(file.get("name", "")).replace("\\", "/")
                for file in files
                if file.get("priority", 1)
            ]
            try:
                season_pack.require_manifest(
                    selected,
                    pack,
                    bool(row.get("pack_confirmed")),
                    release=row["title"],
                    transfer_id=ident,
                )
            except TransferError as exc:
                if (
                    progress < 1
                    and not state.startswith(("stopped", "paused"))
                    and controls.owned_remote(row, [found])
                ):
                    should_stop = False
                    with db(root, mode) as conn:
                        if _exclusive(conn, ident):
                            conn.execute(
                                "INSERT OR IGNORE INTO season_metadata_holds VALUES(?)",
                                (ident,),
                            )
                            should_stop = True
                    if should_stop:
                        qb.control("stop", h)
                # Offer the file names, so they can be assigned to episodes by hand.
                return [], {
                    **_issue(exc.code, exc.message, ident),
                    "assets": [
                        {"relative": name}
                        for name in selected
                        if season_pack.is_video(name)
                    ][:200],
                }
            specials = bool(
                row.get("pack_confirmed")
            ) and season_pack.needs_specials(
                selected, pack, release=row["title"], transfer_id=ident
            )
    if status not in ("blocked", "metadata") and (
        (not check_pack and not is_episode) or files
    ):
        if controls.owned_remote(row, [found]):
            with db(root, mode) as conn:
                pending = conn.execute(
                    "SELECT 1 FROM season_metadata_holds WHERE transfer_id=?", (ident,)
                ).fetchone()
            if pending and status in ("paused_remote", "downloading", "ready"):
                if status == "paused_remote":
                    qb.control("start", h)
                with db(root, mode) as conn:
                    conn.execute(
                        "DELETE FROM season_metadata_holds WHERE transfer_id=?",
                        (ident,),
                    )
        if progress < 1:
            controls.resume_managed(root, mode, row, qb, found)
    if status != "ready":
        return [], _issue("CLIENT_STATE", msg, ident) if status == "blocked" else None
    try:
        if files is None:
            files = qb.files(h)
        if not files:
            raise TransferError("WAIT_FILES", "等待下载器文件清单")
        assets = actual_files(found, files, config, row)
        assets = [{**a, **meta, "tier": a.get("tier") or meta["tier"]} for a in assets]
        if specials:
            assets = [{**a, "specials_as_episodes": True} for a in assets]
        return assets, None
    except TransferError as exc:
        _state(root, mode, ident, "waiting_files", exc.message, progress)
        return [], _issue(exc.code, exc.message, ident)


def poll_assets(data_dir, config, collection):
    root, cid, mode = data_dir, collection["id"], config["mode"]
    rows = list_transfers(root, config, cid)
    rows = [
        row
        for row in rows
        if row["status"] not in {"retiring", "retired"}
        and (row.get("link_role") or "pack") in _VALID_ROLES
    ]
    assets, issues = [], []
    if (
        rows
        and not collection.get("cancelled")
        and collection.get("state", "active") == "active"
    ):
        if mode == "demo":
            for row in rows:
                if not row["recipe"]:
                    _state(
                        root,
                        mode,
                        row["id"],
                        "demo_manual",
                        "演示环境不向真实下载器提交手动种子",
                    )
                    continue
                try:
                    files = demo.materialize(root, row, collection)
                    meta = _link_meta(row)
                    assets.extend(
                        {**f, **meta, "tier": f.get("tier") or meta["tier"]}
                        for f in files
                    )
                    total = sum(f["size"] for f in files)
                    controls.record_size(root, mode, row["id"], total, total)
                    _state(root, mode, row["id"], "ready", "演示文件已准备", 1)
                except (TransferError, OSError) as exc:
                    msg = (
                        str(exc)
                        if isinstance(exc, TransferError)
                        else "演示目录不可写或文件暂不可读"
                    )
                    issues.append(_issue("DEMO_FILES", msg, row["id"]))
        else:
            try:
                qb = QBittorrent(config)
                torrents = qb.torrents()
                for row in rows:
                    try:
                        files, issue = _poll_one(
                            root, config, row, qb, torrents, collection
                        )
                        assets.extend(files)
                        if issue:
                            issues.append(issue)
                    except TransferError as exc:
                        issues.append(_issue(exc.code, exc.message, row["id"]))
            except TransferError as exc:
                issues.append(_issue(exc.code, exc.message))
    transfers = [public_transfer(r) for r in list_transfers(root, config, cid)]
    # A shared remote torrent can cover one collection and be incomplete for another.
    notices = {
        i.get("transfer_id"): i
        for i in issues
        if i.get("code") in ("CHECK_SEASON_PACK", "NOT_SEASON_PACK")
    }
    for transfer in transfers:
        issue = notices.get(transfer["id"])
        if issue:
            transfer["status"] = (
                "pack_review"
                if issue["code"] == "CHECK_SEASON_PACK"
                else "pack_incomplete"
            )
            transfer["message"] = issue["message"]
    return {
        "assets": assets,
        "transfers": transfers,
        "issues": issues,
    }


def reconcile(root, config, collection, ident, remote_hash, allow_resubmit):
    row = next(
        (r for r in list_transfers(root, config, collection["id"]) if r["id"] == ident),
        None,
    )
    if not row or collection.get("cancelled"):
        raise TransferError("NOT_FOUND", "此片单无可操作的任务", 404)
    if row["status"] in {"retiring", "retired"}:
        raise TransferError("RETIRED", "该种子已经进入入库后清理流程", 409)
    if row["client"] != client_key(config) or config["mode"] != "live":
        raise TransferError("CLIENT_CHANGED", "请先恢复原下载器配置", 409)
    qb = QBittorrent(config)
    found = lookup(qb.torrents(), load(row["hashes"]), row["tag"])
    if (
        found
        and remote_hash
        and remote_hash == found.get("hash")
        and set(load(row["hashes"])) & torrent_identity(found)
    ):
        _state(
            root, "live", ident, "bound", "已手动绑定下载器现有任务", remote=remote_hash
        )
        return "已绑定下载器中的现有任务"
    elif not found and allow_resubmit and row["status"] in ("uncertain", "rejected"):
        _state(root, "live", ident, "queued", "用户确认重新提交")
        return "已确认下载器中没有对应任务，已安排重新提交"
    else:
        raise TransferError("REVIEW_REQUIRED", "请核对下载器中的标识与当前状态", 409)


def test_connection(config, service):
    if config.get("mode") == "demo":
        return {"ok": True, "message": "演示模式使用本地夹具"}
    if service in ("qb", "qbittorrent", "downloader"):
        version = QBittorrent(config).version()
        return {"ok": True, "message": "qBittorrent " + version}
    if service in ("u2", "prowlarr"):
        from .sources import query_source

        query_source("u2", "BDRip", config)
        return {"ok": True, "message": "U2 索引器可用"}
    if service in BASES:
        from .sources import query_source

        query_source(service, "BDRip", config)
        return {"ok": True, "message": "关键词搜索可用"}
    raise TransferError("UNKNOWN_SERVICE", "未知连接")
