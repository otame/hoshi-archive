import base64
import binascii
import hashlib
import json
import math
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import NamedTuple

from ..bd_structure import episode_evidence
from ..release_groups import credited_groups
from ..settings_ui import settings_metadata, settings_path
from . import cloud_jobs, controls, demo, search, season_pack, web
from .client import QBittorrent, actual_files, lookup, torrent_identity
from .sources import BASES, classify, digest, source_http
from .store import db, dumps, load, public_transfer
from .torrents import Payload, TransferError, magnet_payload, torrent_payload
from .transport import base_url, origin

_RETENTION_RANK = {"retire_on_publish": 0, "seed_until": 1, "keep_seeding": 2}
_VALID_ROLES = {"pack", "episode"}
_VALID_TIERS = {"tv", "web", "bdrip", "remux", "disc", "unknown"}
# Seconds a just-submitted torrent may stay missing from qBittorrent's list before it
# counts as lost: the add call returns before qBittorrent has finished taking it in.
SUBMIT_GRACE = 60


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
        "demo" if config.get("mode") == "demo" else base_url(config.get("qb_url"), "qb_url")
    )


def prepare(root, config, collection, body, *, resolved=None):
    role = _role(body)
    forms = [k for k in ("release_id", "magnet", "torrent_base64") if body.get(k)]
    if len(forms) != 1:
        raise TransferError("INVALID_INPUT", "选择一个发行包、磁力或种子文件")
    is_episode = role == "episode"
    target_keys = _target_keys(body)
    if is_episode and len(target_keys) != 1:
        raise TransferError("INVALID_INPUT", "单集下载任务必须指定唯一目标集号", 422)
    if is_episode and body.get("downloader") == "115":
        # 通用下载接口也可以传 role 和 tier，不能绕过 WEB 完结的片单和目标集检查。
        web.require_archive(collection, config)
        web.require_episode(collection, target_keys[0])
    raw_offset = body.get("episode_offset", 0)
    if raw_offset is None:
        raw_offset = 0
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int):
        raise TransferError("INVALID_INPUT", "集号偏移需要整数", 422)
    episode_offset = int(raw_offset)
    recipe = ""
    if forms[0] == "release_id":
        item, o = resolved or search.resolve_item(
            root, config, collection["id"], body["release_id"], body.get("origin_id")
        )
        source, link = o["source"], o["_download"]
        if not is_episode:
            if body.get("tier") == "web":
                collection = season_pack.web_scope(collection, item["title"], episode_offset)
            season_pack.require(item["title"], collection)
        if link.startswith("magnet:"):
            p = magnet_payload(link)
        elif source in ("mikan", "dmhy"):
            from ..tracking.feeds import fetch_torrent_bytes

            p = torrent_payload(fetch_torrent_bytes(link, {"type": source}, config))
        else:
            headers = {"X-Api-Key": config["prowlarr_key"]} if source == "u2" else {}
            if source == "u2" and origin(link) != origin(
                base_url(config.get("prowlarr_url"), "prowlarr_url")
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
            if body.get("tier") == "web":
                collection = season_pack.web_scope(collection, title, episode_offset)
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
    if body.get("downloader") == "115":
        cloud_jobs.check(
            root, config, source, scope, p.hashes, role, body.get("public_confirmed") is True,
            tier=body.get("tier"),
        )
    return p, source, scope, title, recipe


class _Request(NamedTuple):
    """一次提交在幂等记录里的身份：哪张片单、什么角色、哪个请求标识与种子签名。"""

    cid: str
    role: str
    key: str
    signature: str
    context: dict
    confirmed: bool

    def wants_pack_link(self):
        return self.role != "episode" and self.context.get("policy", {}).get(
            "season_pack"
        )


class _TransferOptions(NamedTuple):
    """请求体中已校验的单个任务设置。"""

    target_keys: list
    episode_offset: int
    revision: int
    release_group: str
    tier: str
    retention_mode: str
    seed_ratio: float
    seed_hours: int
    qb_category: str


def submit(root, config, c, body, search_scope=None, prepared=None, *, episode_batch=None):
    if c.get("cancelled") or c.get("state", "active") != "active":
        raise TransferError("INACTIVE", "请先恢复片单再添加任务", 409)
    role = _role(body)
    mode = config.get("mode", "demo")
    request = _Request(
        cid=c["id"],
        role=role,
        key=_idempotency_key(body),
        signature=_request_signature(body),
        context=search_scope or c,
        confirmed=body.get("confirm_season_pack") is True,
    )
    with (nullcontext(episode_batch) if episode_batch else db(root, mode)) as conn:
        known = _find_intent(conn, request.cid, request.key)
    replacing_retired = _replaces_retired(root, config, c, known, request.signature)
    if replacing_retired:
        # The earlier download was cleaned up and its library files are gone, so the same
        # release is wanted again. Replace the old intent atomically once prepared.
        known = None
    if known:
        return _replay(root, mode, request, known)
    if body.get("downloader", "qb") not in ("qb", "115"):
        raise TransferError("INVALID_INPUT", "不支持的下载器")
    direct = body.get("downloader") == "115"
    client = cloud_jobs.DIRECT if direct else client_key(config)
    p, source, scope, title, recipe = prepared or prepare(
        root, config, request.context, body
    )
    options = _transfer_options(body, role, title)
    if direct:
        checked = cloud_jobs.check(
            root, config, source, scope, p.hashes, role, body.get("public_confirmed") is True,
            tier=options.tier,
        )
        if options.retention_mode != "retire_on_publish":
            raise TransferError("INVALID_INPUT", "保种任务请使用 qB")
    with (nullcontext(episode_batch) if episode_batch else db(root, mode)) as conn:
        if not episode_batch:
            conn.execute("BEGIN IMMEDIATE")
        matches = _identity_matches(conn, client, p.hashes)
        if mode == "live":
            for h in p.hashes:
                conflict = conn.execute(
                    "SELECT 1 FROM identities WHERE hash=? AND client<>? AND (client=? OR ?=?)",
                    (h, client, cloud_jobs.DIRECT, client, cloud_jobs.DIRECT),
                ).fetchone()
                if conflict:
                    raise TransferError("DUPLICATE", "已存在同种子任务，请到原片单操作或选择 115 加速", 409)
        _require_one_scope(matches, scope)
        known = _find_intent(conn, request.cid, request.key)
        if known:
            _require_same_signature(known, request.signature)
            if not (replacing_retired and known["status"] == "retired"):
                return public_transfer(known)
            conn.execute(
                "DELETE FROM intents WHERE collection=? AND key=?",
                (request.cid, request.key),
            )
        if matches:
            if episode_batch:
                existing = conn.execute(
                    "SELECT role,target_keys FROM links WHERE collection=? AND transfer_id=?",
                    (request.cid, next(iter(matches))),
                ).fetchone()
                if existing and (existing["role"] != role or load(existing["target_keys"]) != options.target_keys):
                    raise TransferError("DUPLICATE", "该种子已关联其他集，请核对集号", 409)
            ident = _reuse_transfer(conn, matches, options)
        else:
            ident = _create_transfer(
                conn, client, p, source, scope, title, recipe, options
            )
            if direct:
                cloud_jobs.create(conn, ident, "direct", checked)
        _link_transfer(conn, request, ident, client, p.hashes, options)
        row = conn.execute("SELECT * FROM transfers WHERE id=?", (ident,)).fetchone()
    return public_transfer(row)


def _role(body):
    role = body.get("role") or "pack"
    if not isinstance(role, str) or role not in _VALID_ROLES:
        raise TransferError("INVALID_INPUT", "下载角色无效", 422)
    return role


def _target_keys(body):
    raw_keys = body.get("target_keys")
    return (
        [str(k) for k in raw_keys if isinstance(k, str) and k.strip()]
        if isinstance(raw_keys, list)
        else []
    )


def _idempotency_key(body):
    key = body.get("idempotency_key") or ""
    if not isinstance(key, str) or len(key) > 200:
        raise TransferError("INVALID_KEY", "请求标识无效")
    return key


def _request_signature(body):
    """同一请求标识只能对应同一种子来源（发行包、磁力或种子文件）。"""
    return digest(
        json.dumps(
            {
                k: body[k]
                for k in ("release_id", "origin_id", "magnet", "torrent_base64", "downloader")
                if k in body and (k != "downloader" or body[k] != "qb")
            },
            sort_keys=True,
        )
    )


def _find_intent(conn, cid, key):
    if not key:
        return None
    return conn.execute(
        "SELECT i.signature, t.* FROM intents i JOIN transfers t ON i.transfer_id=t.id WHERE i.collection=? AND i.key=?",
        (cid, key),
    ).fetchone()


def _replaces_retired(root, config, collection, known, signature):
    """同一请求的旧任务已入库清理、片库文件又丢失时，允许重新下载。"""
    return bool(
        known
        and known["signature"] == signature
        and known["status"] == "retired"
        and _published_files_missing(root, config, collection, known["id"])
    )


def _require_same_signature(known, signature):
    if known["signature"] != signature:
        raise TransferError("IDEMPOTENCY_CONFLICT", "该请求标识已用于另一种子", 409)


def _replay(root, mode, request, known):
    """重复请求返回原任务；整季片单若还没核对过这个种子，先补核对再记下。"""
    _require_same_signature(known, request.signature)
    if request.wants_pack_link():
        with db(root, mode) as conn:
            saved = conn.execute(
                "SELECT 1 FROM season_pack_links WHERE collection=? AND transfer_id=?",
                (request.cid, known["id"]),
            ).fetchone()
            if not saved:
                _recheck_season_pack(known, request.context)
            _save_pack_link(
                conn, request.cid, known["id"], request.context, request.confirmed
            )
    return public_transfer(known)


def _recheck_season_pack(known, context):
    """按整季规则复核已保存的任务：发行标题、种子名称与文件清单。"""
    p = (
        torrent_payload(bytes(known["raw"]))
        if known["raw"]
        else magnet_payload(known["magnet"])
    )
    season_pack.require(known["title"], context)
    if season_pack.status(p.name, context) == "incompatible":
        raise TransferError("NOT_SEASON_PACK", "种子名称未覆盖所选整季", 422)
    if p.raw:
        season_pack.require_manifest(
            p.video_paths,
            context,
            submitting=True,
            release=known["title"],
        )


def _transfer_options(body, role, title):
    """校验单个任务的设置；多处出错时按固定字段顺序报告第一处。"""
    target_keys = _target_keys(body)
    if role == "episode" and len(target_keys) != 1:
        raise TransferError("INVALID_INPUT", "单集下载任务必须指定唯一目标集号", 422)
    raw_offset = body.get("episode_offset", 0)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int):
        raise TransferError("INVALID_INPUT", "集号偏移需要整数", 422)
    revision = _revision(body, title)
    release_group = str(body.get("release_group") or "").strip()[:128]
    if not release_group:
        groups = credited_groups(title)
        release_group = groups[0] if groups else ""
    tier = body.get("tier") or classify(title)
    if tier not in _VALID_TIERS:
        tier = "unknown"
    retention_mode, seed_ratio, seed_hours = _retention(body)
    return _TransferOptions(
        target_keys=target_keys,
        episode_offset=int(raw_offset),
        revision=revision,
        release_group=release_group,
        tier=tier,
        retention_mode=retention_mode,
        seed_ratio=seed_ratio,
        seed_hours=seed_hours,
        qb_category=_qb_category(body),
    )


def _revision(body, title):
    raw_rev = body.get("revision")
    if raw_rev is None:
        return max(1, int(episode_evidence(title).revision or 1))
    if isinstance(raw_rev, bool) or not isinstance(raw_rev, int) or raw_rev < 1:
        raise TransferError("INVALID_INPUT", "修订版本号无效", 422)
    return int(raw_rev)


def _retention(body):
    """入库后的保种方式 (mode, ratio, hours)；没有任何上限的 seed_until 等同入库即停。"""
    retention_mode = body.get("retention_mode") or "retire_on_publish"
    if retention_mode not in _RETENTION_RANK:
        raise TransferError("INVALID_INPUT", "保种模式无效", 422)
    seed_ratio = _seed_ratio(body)
    seed_hours = _seed_hours(body)
    if retention_mode == "seed_until" and seed_ratio <= 0 and seed_hours <= 0:
        retention_mode = "retire_on_publish"
    return retention_mode, seed_ratio, seed_hours


def _seed_ratio(body):
    raw_ratio = body.get("seed_ratio", 0.0)
    if raw_ratio is None:
        return 0.0
    if (
        isinstance(raw_ratio, bool)
        or not isinstance(raw_ratio, (int, float))
        or not math.isfinite(raw_ratio)
        or raw_ratio < 0
        or raw_ratio > 100
    ):
        raise TransferError("INVALID_INPUT", "私种分享率上限须在 0 至 100 之间", 422)
    return float(raw_ratio)


def _seed_hours(body):
    raw_hours = body.get("seed_hours", 0)
    if raw_hours is None:
        return 0
    if (
        isinstance(raw_hours, bool)
        or not isinstance(raw_hours, int)
        or raw_hours < 0
        or raw_hours > 8760
    ):
        raise TransferError("INVALID_INPUT", "私种保种时长须在 0 至 8760 小时之间", 422)
    return int(raw_hours)


def _qb_category(body):
    raw_category = body.get("qb_category", "")
    if raw_category is None:
        return ""
    if not isinstance(raw_category, str) or len(raw_category.strip()) > 64:
        raise TransferError("INVALID_INPUT", "下载器分类名称无效", 422)
    return raw_category.strip()


def _identity_matches(conn, client, hashes):
    """同一下载器中已登记任一标识的任务，按任务 id 去重。"""
    matches = {}
    for h in hashes:
        old = conn.execute(
            "SELECT t.* FROM identities i JOIN transfers t ON i.transfer_id=t.id WHERE i.client=? AND i.hash=?",
            (client, h),
        ).fetchone()
        if old:
            matches[old["id"]] = old
    return matches


def _require_one_scope(matches, scope):
    if len(matches) > 1 or any(r["scope"] != scope for r in matches.values()):
        raise TransferError(
            "PRIVATE_SCOPE_CONFLICT",
            "发现同标识的不同权限域种子，请核实原始来源",
            409,
        )


def _reuse_transfer(conn, matches, options):
    """复用其他片单已登记的同一种子，并合并本次请求的设置。"""
    ident = next(iter(matches))
    existing = matches[ident]
    if existing["status"] == "retiring":
        raise TransferError(
            "CLEANUP_PENDING", "上一片单正在清理此种子，请稍后重试", 409
        )
    conn.execute(
        """UPDATE transfers
           SET tier=?, retention_mode=?, seed_ratio=?, seed_hours=?,
               qb_category=?, revision=?, release_group=?
           WHERE id=?""",
        (*_merged_settings(existing, options), ident),
    )
    return ident


def _merged_settings(existing, options):
    """共享任务的设置：保种取更长者，修订号取更新者；片源、分类与发行组沿用已有值，
    已有值缺失时才用本次请求的。"""
    merged_mode, merged_ratio, merged_hours = _merge_retention(
        existing, options.retention_mode, options.seed_ratio, options.seed_hours
    )
    tier = (
        options.tier
        if options.tier != "unknown" and (existing["tier"] or "unknown") == "unknown"
        else (existing["tier"] or options.tier)
    )
    category = (existing["qb_category"] or "").strip() or options.qb_category
    revision = max(int(existing["revision"] or 1), options.revision)
    group = (existing["release_group"] or "").strip() or options.release_group
    return tier, merged_mode, merged_ratio, merged_hours, category, revision, group


def _create_transfer(conn, client, p, source, scope, title, recipe, options):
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
            options.tier,
            options.retention_mode,
            options.seed_ratio,
            options.seed_hours,
            options.qb_category,
            options.revision,
            options.release_group,
        ),
    )
    return ident


def _link_transfer(conn, request, ident, client, hashes, options):
    """登记任务标识，把任务挂到片单上，并记下整季核对与请求标识。"""
    for h in hashes:
        conn.execute(
            "INSERT OR IGNORE INTO identities VALUES(?,?,?)", (client, h, ident)
        )
    conn.execute(
        "INSERT OR IGNORE INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,?,?,?)",
        (
            request.cid,
            ident,
            request.role,
            dumps(options.target_keys),
            options.episode_offset,
        ),
    )
    if request.wants_pack_link() or (request.role == "episode" and request.context.get("parts")):
        _save_pack_link(conn, request.cid, ident, request.context, request.confirmed)
    if request.key:
        conn.execute(
            "INSERT OR IGNORE INTO intents VALUES(?,?,?,?)",
            (request.cid, request.key, request.signature, ident),
        )


def _save_pack_link(conn, cid, tid, collection, confirmed):
    scope = {
        "policy": {"season_pack": True},
        "targets": [
            {"season": t["season"], "episode": t["episode"]}
            for t in collection["targets"]
        ],
        "link_source": collection.get("link_source"),
    }
    # 这一季能由发行包单独覆盖的几段（release_seasons.parts）。和核对范围一起存下，
    # 下载完对集时用的就是提交时认定的那几段，不随元数据站之后的改动变化。
    if collection.get("parts"):
        scope["parts"] = collection["parts"]
    if collection.get("pack_part"):
        scope["pack_part"] = collection["pack_part"]
        saved = conn.execute(
            "SELECT selection FROM season_pack_links WHERE collection=? AND transfer_id=?", (cid, tid)
        ).fetchone()
        if saved and load(saved["selection"]).get("pack_part") != scope["pack_part"]:
            raise TransferError("DUPLICATE", "这个种子已关联其他分段，请先核对原任务", 409)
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
                      p.confirmed AS pack_confirmed,
                      j.kind AS cloud_kind, j.phase AS cloud_phase, j.message AS cloud_message,
                      j.cloud_progress AS cloud_progress, j.done AS cloud_done, j.total AS cloud_total
               FROM links l JOIN transfers t ON t.id=l.transfer_id
               LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
               LEFT JOIN season_pack_links p ON p.collection=l.collection AND p.transfer_id=t.id
               WHERE l.collection=? AND l.role IN ('pack', 'episode')
               ORDER BY t.rowid""",
            (cid,),
        ).fetchall()
    return [dict(r) for r in rows]


def sharing(root, mode, cid):
    """这张片单的每个下载还挂在哪些片单上：{任务编号: [片单编号]}。"""
    with db(root, mode) as conn:
        rows = conn.execute(
            """SELECT other.transfer_id, other.collection FROM links own
               JOIN links other ON other.transfer_id=own.transfer_id
               WHERE own.collection=? AND other.collection<>own.collection""",
            (cid,),
        ).fetchall()
    found = {}
    for row in rows:
        found.setdefault(row["transfer_id"], []).append(row["collection"])
    return found


def share(root, mode, cid, ident, target):
    """把这张片单的下载也挂到另一张片单上，两边各取自己的文件；不重新下载。"""
    with db(root, mode) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT t.status FROM links l JOIN transfers t ON t.id=l.transfer_id
               WHERE l.collection=? AND t.id=?""",
            (cid, ident),
        ).fetchone()
        if not row:
            raise TransferError("NOT_FOUND", "此片单无可操作的任务", 404)
        if row["status"] in {"retiring", "retired"}:
            raise TransferError("RETIRED", "下载源文件已清理，请在另一部电影的片单里重新下载", 409)
        conn.execute(
            "INSERT OR IGNORE INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,'pack','[]',0)",
            (target, ident),
        )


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


def _issue(code, msg, ident=None, *, field=None):
    return {"code": code, "message": msg, "transfer_id": ident, **settings_metadata(field)}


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
    meta = {
        "link_role": row.get("link_role") or "pack",
        "link_target_keys": keys,
        "episode_offset": int(row.get("link_episode_offset") or 0),
        "revision": int(row.get("revision") or 1),
        "release_group": row.get("release_group") or "",
        "tier": row.get("tier") or "unknown",
    }
    try:
        scope = load(row.get("pack_selection") or "{}")
        parts = scope.get("parts")
    except (ValueError, TypeError, AttributeError):
        parts = None
    if parts:
        meta["parts"] = parts
        if scope.get("pack_part"):
            meta["pack_part"] = scope["pack_part"]
    return meta


class _Remote(NamedTuple):
    """本轮轮询中与任务对应的 qBittorrent 记录。"""

    task: dict
    hash: str
    state: str
    progress: float


def _poll_one(root, config, row, qb, torrents, collection=None):
    mode, ident, tag = config["mode"], row["id"], row["tag"]
    meta = _link_meta(row)
    is_episode = meta["link_role"] == "episode"
    pack = _pack_scope(row, collection)
    check_pack = (not is_episode) and bool(
        (pack.get("policy") or {}).get("season_pack")
    )
    if row["client"] != client_key(config):
        return [], _issue(
            "CLIENT_CHANGED", f"此下载任务属于另一下载器，请在{settings_path('qb_url')}恢复原连接",
            ident, field="qb_url",
        )
    hashes = load(row["hashes"])
    found = lookup(torrents, hashes, tag)
    if found is None and row["status"] == "queued":
        acquired, stop_at_metadata, start_stopped = _claim_queued(
            root, mode, row, pack, check_pack, is_episode
        )
        if acquired:
            found, issue = _add_to_client(
                root, mode, row, qb, hashes, stop_at_metadata, start_stopped
            )
            if issue:
                return [], issue
    if found is None:
        return [], _missing_remote_issue(root, mode, row)
    owned = tag in [x.strip() for x in (found.get("tags") or "").split(",")]
    if _foreign_task(row, found, owned):
        msg = "下载器已有同标识任务，原始来源或私有性质需要核实"
        _state(root, mode, ident, "conflict", msg)
        return [], _issue("PRIVATE_SCOPE_CONFLICT", msg, ident)
    remote = _read_remote(found)
    controls.record_size(root, mode, ident, *_byte_counts(found))
    status, msg = _classify_state(remote.state, remote.progress)
    if _stops_when_complete(config, row, remote, owned, status):
        qb.control("stop", remote.hash)
    _state(root, mode, ident, status, msg, remote.progress, remote.hash)
    files, specials = None, False
    checkable = status not in ("blocked", "metadata")
    if is_episode and checkable and len(meta["link_target_keys"]) == 1:
        files = qb.files(remote.hash)
        if files:
            issue = _episode_issue(root, mode, row, qb, remote, files, pack, meta)
            if issue:
                return [], issue
    if check_pack and checkable:
        files = qb.files(remote.hash)
        if files:
            row["manifest_names"] = _selected_names(files)
            issue, specials = _pack_issue(root, mode, row, qb, remote, files, pack)
            if issue:
                return [], issue
    if checkable and ((not check_pack and not is_episode) or files):
        _release_after_checks(root, mode, row, qb, remote, status)
    if status != "ready":
        return [], _issue("CLIENT_STATE", msg, ident) if status == "blocked" else None
    return _ready_assets(root, config, row, qb, remote, files, meta, specials)


def _pack_scope(row, collection):
    """整季核对范围。

    Old transfer rows store the target range only; use the collection's current
    aliases alongside that saved scope to interpret numbered sequel folders.
    """
    pack = dict(collection or {})
    if row.get("pack_selection"):
        pack.update(load(row["pack_selection"]))
        # Keep the original validation scope when a user expands the library
        # afterwards, but recover names and keys for title-only specials.
        targets = {
            (t["season"], t["episode"]): t for t in (collection or {}).get("targets", [])
            if "season" in t and "episode" in t
        }
        pack["targets"] = [
            targets.get((t["season"], t["episode"]), t) for t in pack["targets"]
        ]
    return pack


def _claim_queued(root, mode, row, pack, check_pack, is_episode):
    """把排队任务原子地改为提交中，并决定下载器是否先暂扣它（停在元数据或以暂停状态添加），
    等文件清单核对后再开始。返回 (是否抢到, stop_at_metadata, start_stopped)。"""
    ident = row["id"]
    with db(root, mode) as conn:
        acquired = conn.execute(
            "UPDATE transfers SET status='submitting',message='等待下载器确认',submitted=? WHERE id=? AND status='queued'",
            (time.time(), ident),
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
    return acquired, bool(stop_at_metadata), start_stopped


def _add_to_client(root, mode, row, qb, hashes, stop_at_metadata, start_stopped):
    """把保存的种子交给下载器，返回 (下载器中的任务或 None, 问题)。"""
    ident, tag = row["id"], row["tag"]
    p = Payload(
        tuple(hashes),
        row["scope"] != "public",
        row["title"],
        bytes(row["raw"]),
        row["magnet"],
        stop_at_metadata=stop_at_metadata,
        start_stopped=start_stopped,
        category=row.get("qb_category") or "",
    )
    try:
        qb.add(p, tag)
    except TransferError as exc:
        if exc.code == "CLIENT_REJECTED":
            _state(root, mode, ident, "rejected", exc.message)
            return None, _issue(exc.code, exc.message, ident, field=exc.field)
        # A response can disappear after qB has already created the torrent.
    return lookup(qb.torrents(), hashes, tag), None


def _missing_remote_issue(root, mode, row):
    ident = row["id"]
    if row["status"] == "rejected":
        return _issue("CLIENT_REJECTED", row["message"], ident)
    msg = "尚未查到下载器记录；核对任务后可重新提交"
    with db(root, mode) as conn:
        # qBittorrent answers an add before it lists the torrent, so a task submitted a
        # moment ago (here or by another poller) is given time to show up first.
        changed = conn.execute(
            """UPDATE transfers SET status='uncertain',message=? WHERE id=?
               AND status NOT IN ('retired','retiring')
               AND NOT (status IN ('queued','submitting') AND submitted>?)""",
            (msg, ident, time.time() - SUBMIT_GRACE),
        ).rowcount
    return _issue("SUBMISSION_UNCERTAIN", msg, ident) if changed else None


def _foreign_task(row, found, owned):
    """下载器中同标识的任务不归本库管理，且不能确认可以安全共用。"""
    same_remote = bool(row["remote_hash"]) and row["remote_hash"] == found.get("hash")
    # Reuse public torrents if qB declares them public. Do not append trackers to existing private jobs.
    return (
        not owned
        and not same_remote
        and (row["scope"] != "public" or not _is_public(found))
    )


def _read_remote(found):
    state, progress = (
        str(found.get("state", "unknown")),
        float(found.get("progress", 0)),
    )
    h = found.get("hash")
    if not isinstance(h, str) or not h:
        raise TransferError("INVALID_RESPONSE", "下载器缺少任务标识", 502)
    return _Remote(found, h, state, progress)


def remote_progress(found):
    """下载器里一个任务现在的状态和进度：``(状态, 已完成字节, 总字节)``。

    和轮询时记下的状态、进度是同一套读法；字节数下载器没报时是 ``None``。
    """
    remote = _read_remote(found)
    status, _ = _classify_state(remote.state, remote.progress)
    return (status, *_byte_counts(found))


def _byte_counts(found):
    """下载器报告的 (已完成, 总计) 字节数；有剩余量时以它为准。"""
    total = found.get("size")
    completed = found.get("completed")
    if isinstance(total, int) and isinstance(found.get("amount_left"), int):
        completed = total - found["amount_left"]
    return completed, total


def _classify_state(state, progress):
    """把下载器任务状态映射为任务状态与提示。"""
    if "meta" in state.lower():
        return "metadata", "等待种子元数据"
    if state.startswith("checking") or state == "moving":
        return "checking", "下载器正在校验或搬移文件"
    if state in ("error", "missingFiles", "unknown"):
        return "blocked", "请检查下载器中的任务状态"
    if progress >= 1:
        return "ready", "文件已可读取"
    if state.startswith(("stopped", "paused")):
        return "paused_remote", "已在下载器暂停"
    return "downloading", "正在下载"


def _stops_when_complete(config, row, remote, owned, status):
    """入库即停的自有任务下载完成后，按设置在下载器中停止做种。"""
    return (
        status == "ready"
        and config.get("stop_completed")
        and (row.get("retention_mode") or "retire_on_publish") == "retire_on_publish"
        and owned
        and controls.owned_remote(row, [remote.task])
        and not remote.state.startswith(("stopped", "paused"))
    )


def _selected_names(files):
    """下载器会下载的文件名（优先级 0 表示不下载）。"""
    return [
        str(file.get("name", "")).replace("\\", "/")
        for file in files
        if file.get("priority", 1)
    ]


def _running_and_owned(row, remote):
    return (
        remote.progress < 1
        and not remote.state.startswith(("stopped", "paused"))
        and controls.owned_remote(row, [remote.task])
    )


def _file_issue(exc, ident, names, limit):
    """文件清单未通过核对时的问题，附上视频文件名供手动对应集号。"""
    return {
        **_issue(exc.code, exc.message, ident, field=exc.field),
        "assets": [{"relative": name} for name in names if season_pack.is_video(name)][
            :limit
        ],
    }


def require_episode_manifest(names, meta, release, *, collection=None):
    """直下和 qB 都按同一目标集核对。加速时从下载关联读取保存的分段信息。"""
    keys = meta["link_target_keys"]
    if len(keys) != 1:
        raise TransferError("NOT_SINGLE_EPISODE", "请先核对单集目标", 422)
    season_pack.require_single_episode(
        names, collection or meta, keys[0], episode_offset=meta["episode_offset"], release=release,
    )


def _episode_issue(root, mode, row, qb, remote, files, collection, meta):
    """单集任务的已选文件不是唯一的目标集时返回问题；无人共用的进行中下载先停下。"""
    selected = _selected_names(files)
    try:
        require_episode_manifest(selected, meta, row["title"], collection=collection)
    except TransferError as exc:
        if _running_and_owned(row, remote):
            with db(root, mode) as conn:
                if _exclusive(conn, row["id"]):
                    qb.control("stop", remote.hash)
        return _file_issue(exc, row["id"], selected, 50)
    return None


def _pack_issue(root, mode, row, qb, remote, files, pack):
    """整季任务的已选文件核对，返回 (问题, 是否把特典计为正片)。

    未覆盖整季时，无人共用的进行中下载先记入元数据暂扣再停下；已确认的整季只有把
    OVA/SP 计为正片才完整时，入库时按正片处理。"""
    ident = row["id"]
    selected = _selected_names(files)
    try:
        season_pack.require_manifest(
            selected,
            pack,
            bool(row.get("pack_confirmed")),
            release=row["title"],
            transfer_id=ident,
        )
    except TransferError as exc:
        if _running_and_owned(row, remote):
            should_stop = False
            with db(root, mode) as conn:
                if _exclusive(conn, ident):
                    conn.execute(
                        "INSERT OR IGNORE INTO season_metadata_holds VALUES(?)",
                        (ident,),
                    )
                    should_stop = True
            if should_stop:
                qb.control("stop", remote.hash)
        # Offer the file names, so they can be assigned to episodes by hand.
        return _file_issue(exc, ident, selected, 200), False
    specials = bool(row.get("pack_confirmed")) and season_pack.needs_specials(
        selected, pack, release=row["title"], transfer_id=ident
    )
    return None, specials


def _release_after_checks(root, mode, row, qb, remote, status):
    """文件清单核对通过后：解除元数据暂扣（为此停下的任务重新开始），
    并重新开始片库自己停下、尚未恢复的下载。"""
    ident = row["id"]
    if controls.owned_remote(row, [remote.task]):
        with db(root, mode) as conn:
            pending = conn.execute(
                "SELECT 1 FROM season_metadata_holds WHERE transfer_id=?", (ident,)
            ).fetchone()
        if pending and status in ("paused_remote", "downloading", "ready"):
            if status == "paused_remote":
                qb.control("start", remote.hash)
            with db(root, mode) as conn:
                conn.execute(
                    "DELETE FROM season_metadata_holds WHERE transfer_id=?",
                    (ident,),
                )
                # 已自动恢复的单集不再显示为手动暂停，否则到下次轮询前会丢失加速入口。
                if status == "paused_remote" and row.get("link_role") == "episode":
                    conn.execute(
                        """UPDATE transfers SET status='downloading', message='清单已核对，已请求 qB 继续下载'
                           WHERE id=? AND status='paused_remote'""",
                        (ident,),
                    )
    if remote.progress < 1:
        controls.resume_managed(root, mode, row, qb, remote.task)


def _ready_assets(root, config, row, qb, remote, files, meta, specials):
    """下载完成的任务：返回可读取的文件并附上片单关联信息；文件清单或文件本身
    还没就绪时记为等待文件。"""
    ident = row["id"]
    try:
        if files is None:
            files = qb.files(remote.hash)
        if not files:
            raise TransferError("WAIT_FILES", "等待下载器文件清单")
        assets = actual_files(remote.task, files, config, row)
        assets = [{**a, **meta, "tier": a.get("tier") or meta["tier"]} for a in assets]
        if specials:
            assets = [{**a, "specials_as_episodes": True} for a in assets]
        return assets, None
    except TransferError as exc:
        _state(
            root, config["mode"], ident, "waiting_files", exc.message, remote.progress
        )
        return [], _issue(exc.code, exc.message, ident, field=exc.field)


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
                    if row.get("raw") and row.get("link_role") == "pack":
                        row["manifest_names"] = torrent_payload(bytes(row["raw"])).video_paths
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
            qb_rows = []
            for row in rows:
                if row["client"] == cloud_jobs.DIRECT:
                    try:
                        files, issue = cloud_jobs.direct_poll(root, config, row, collection)
                        assets.extend(files)
                        if issue:
                            issues.append(issue)
                    except TransferError as exc:
                        issues.append(_issue(exc.code, exc.message, row["id"], field=exc.field))
                elif row["cloud_phase"] in cloud_jobs.LOCKED:
                    _state(root, mode, row["id"], "checking", row["cloud_message"])
                else:
                    qb_rows.append(row)
            if qb_rows:
                try:
                    qb = QBittorrent(config)
                    torrents = qb.torrents()
                    for row in qb_rows:
                        try:
                            files, issue = _poll_one(
                                root, config, row, qb, torrents, collection
                            )
                            assets.extend(files)
                            if issue:
                                issues.append(issue)
                        except TransferError as exc:
                            issues.append(_issue(exc.code, exc.message, row["id"], field=exc.field))
                except TransferError as exc:
                    issues.append(_issue(exc.code, exc.message, field=exc.field))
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
    batch = {
        "assets": assets,
        "transfers": transfers,
        "issues": issues,
    }
    manifests = {
        (r["id"], r["title"]): r["manifest_names"]
        for r in rows if r.get("manifest_names")
    }
    if manifests:
        batch["pack_manifests"] = manifests
        # Before the files arrive there are no assets to carry the saved scope.
        parts = {}
        for row in rows:
            if row.get("manifest_names") and row.get("pack_selection"):
                meta = _link_meta(row)
                if meta.get("parts"):
                    parts[row["id"]] = (meta["parts"], meta.get("pack_part"))
        if parts:
            batch["pack_parts"] = parts
    return batch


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
        raise TransferError(
            "CLIENT_CHANGED", f"请先在{settings_path('qb_url')}恢复原下载器配置", 409, field="qb_url"
        )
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
