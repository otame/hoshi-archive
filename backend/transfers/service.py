import base64
import binascii
import hashlib
import json
import math
import time
import uuid
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import NamedTuple

from .. import uncounted
from ..bd_structure import episode_evidence
from ..release_groups import credited_groups
from ..settings import u2_retention
from ..settings_ui import settings_metadata, settings_path
from . import cloud_jobs, controls, search, season_pack, u2, web
from .client import QBittorrent, actual_files, forget_login, lookup, torrent_identity
from .sources import BASES, classify, digest, is_audio_release, source_http
from .store import db, dumps, load, public_transfer
from .torrents import Payload, TransferError, magnet_payload, torrent_payload
from .transport import base_url

_RETENTION_RANK = {"retire_on_publish": 0, "seed_until": 1, "keep_seeding": 2}
_VALID_ROLES = {"pack", "episode"}
_VALID_TIERS = {"tv", "dvd", "web", "bdrip", "remux", "disc", "unknown"}
# Seconds a just-submitted torrent may stay missing from qBittorrent's list before it
# counts as lost: the add call returns before qBittorrent has finished taking it in.
SUBMIT_GRACE = 60
# 自动清理移除 qB 任务后中止时的任务提示。成品已入库，剩余源文件由用户确认后清理。
CLEANUP_STOPPED = "自动清理已停止，已保留剩余源文件，请人工核对后点「清理源文件」"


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


def prepare(root, config, collection, body, *, resolved=None, listing=False):
    """取得种子并核对。``listing`` 只为列出文件对应结果，对不上也不拦（见 inspect）。"""
    role = _role(body)
    forms = [k for k in ("release_id", "magnet", "torrent_base64") if body.get(k)]
    if len(forms) > 1:
        raise TransferError(
            "INVALID_INPUT",
            f"不能同时指定 {'、'.join(forms)}，请只保留其中一种下载来源",
            400,
            meta={
                "fields": forms,
                "allowed_combinations": [["release_id", "origin_id"], ["magnet"], ["torrent_base64"]],
            },
        )
    if len(forms) == 0:
        raise TransferError(
            "INVALID_INPUT",
            "选择一个发行包、磁力或种子文件",
            400,
            meta={
                "fields": ["release_id", "magnet", "torrent_base64"],
                "allowed_combinations": [["release_id", "origin_id"], ["magnet"], ["torrent_base64"]],
            },
        )
    is_episode = role == "episode"
    if is_episode and body.get("confirm_season_pack") is True:
        raise TransferError(
            "INVALID_INPUT",
            "单集下载（role=episode）不能同时设置 confirm_season_pack；请移除 confirm_season_pack 或改用整包下载",
            400,
            meta={
                "fields": ["role", "confirm_season_pack"],
                "allowed_combinations": [
                    ["role=episode", "target_keys"],
                    ["role=pack", "confirm_season_pack"],
                ],
            },
        )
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
    collection = season_pack.requested(collection, body)
    selected = not is_episode and "selected" in collection

    def check_title(name):
        if selected:
            season_pack.require_release(name, collection)
        elif not listing:
            season_pack.require(name, collection)

    recipe = ""
    if forms[0] == "release_id":
        item, o = resolved or search.resolve_item(
            root, config, collection["id"], body["release_id"], body.get("origin_id")
        )
        source, link = o["source"], o["_download"]
        if source == "u2" and body.get("downloader") == "115":
            raise TransferError("CLOUD115", "U2 不支持 115 下载，请使用 qBittorrent", 409)
        if not is_episode:
            if body.get("tier") == "web" and not selected:
                collection = season_pack.web_scope(collection, item["title"], episode_offset)
            check_title(item["title"])
        if source == "u2":
            p = torrent_payload(u2.download(root, config, link), force_private=True)
        elif link.startswith("magnet:"):
            p = magnet_payload(link)
        elif source in ("mikan", "dmhy"):
            from ..tracking.feeds import fetch_torrent_bytes

            p = torrent_payload(fetch_torrent_bytes(link, {"type": source}, config))
        else:
            p = torrent_payload(source_http(source, config).get(link))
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
    if listing:
        return p, source, None, title, recipe
    if source != "manual" and is_audio_release(title) and not p.video_paths:
        raise TransferError(
            "NO_VIDEO_IN_PACK",
            "标题写明是主题曲或原声音乐，不含正片，没有提交下载。确实需要时，请用「手动导入磁力或种子」",
            422,
        )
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
        if (collection.get("work") or {}).get("kind") == "movie" and p.raw:
            if not p.video_paths and p.audio_paths and not p.archive_paths:
                raise TransferError(
                    "NO_VIDEO_IN_PACK",
                    f"该种子仅含 {len(p.audio_paths)} 个音频文件（原声或主题曲），不含电影正片",
                    422,
                )
            if not p.video_paths and p.archive_paths:
                raise TransferError(
                    "UNVERIFIED_ARCHIVE",
                    "该种子为未解压压缩包，无法核实是否包含正片，请先检查文件清单",
                    422,
                )
        if source == "manual":
            if body.get("tier") == "web" and not selected:
                collection = season_pack.web_scope(collection, title, episode_offset)
            if not (
                p.raw
                and not selected
                and season_pack.title_evidence(title, collection) == ("incompatible", "episodes")
                and season_pack.manifest_status(p.video_paths, collection, release=title) == "season"
            ):
                check_title(title)
        elif not selected and season_pack.status(p.name, collection) == "incompatible":
            # 种子根名称只标错集号写法、但实际清单已完整覆盖本季时，以清单为准；明确写错季号的仍拦截。
            if not (
                p.raw
                and season_pack.title_evidence(p.name, collection) != ("incompatible", "season")
                and season_pack.manifest_status(p.video_paths, collection, release=title) == "season"
            ):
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


def inspect(root, config, collection, body, *, resolved=None):
    """提交之前列出种子里的文件各对应哪一集。磁力没有清单，要等下载器取得以后再核对。"""
    movie = (collection.get("work") or {}).get("kind") == "movie"
    if body.get("role") == "episode" and body.get("target_keys") and not movie:
        # 只核对选定的那一集：带上集号偏移，也不报整季里别的集缺失。
        body = {**body, "role": "pack"}
    if movie:
        scope = season_pack.select(collection, ["movie"], 0, body.get("files"))
    elif "selected" not in (scope := season_pack.requested(collection, body)):
        scope = season_pack.select(collection)
    payload, _, _, title, _ = prepare(root, config, scope, body, resolved=resolved, listing=True)
    title_status, title_note = season_pack.title_summary(title, collection)
    result = {
        "title": title, "listed": bool(payload.raw), "subtitles": len(payload.subtitle_paths),
        "ok": False,
        **({"title_status": title_status, "title_note": title_note} if title_note else {}),
    }
    if not payload.raw:
        return {
            **result, "keys": scope["selected"]["keys"], "offset": scope["selected"]["offset"],
            "files": [], "missing": [], "already_published": [], "bonus_files": [],
            "message": "磁力链接没有文件清单。下载器取得清单后会先停住，核对通过再开始下载",
        }
    if movie:
        found = season_pack.movie_coverage(payload, scope, release=title)
        if payload.video_paths:
            result["subtitle_files"] = season_pack.subtitle_files(
                payload.video_paths, payload.subtitle_paths, title, scope.get("work")
            )
        return {
            **result, **found,
            "sizes": _pack_sizes(payload, found["files"], body.get("downloader") != "115"),
        }
    found = season_pack.coverage(payload.video_paths, scope, release=title)
    listed = dict(payload.file_sizes)
    for row in found["files"]:
        row["size_bytes"] = listed.get(row["relative"])
    ok = season_pack.settled(found)
    result["subtitle_files"] = season_pack.subtitle_files(
        payload.video_paths, payload.subtitle_paths, title, scope.get("work")
    )
    return {
        **result, **found, "ok": ok, "message": "" if ok else season_pack.describe(found),
        "sizes": _pack_sizes(payload, found["files"], body.get("downloader") != "115"),
    }


def _pack_sizes(payload, files, partial):
    """整包多大、要下多少、其中多少会入库。

    ``partial`` 是下载器能按文件下载：不入库的视频在 qB 里设为不下载（见 scheduler 的 files
    指令）。115 离线总是取回整包。
    """
    sizes = dict(payload.file_sizes)
    wanted = [f["relative"] for f in files if f["state"] == "match"]
    if not payload.total_bytes:
        return None
    rest = [f["relative"] for f in files if f["state"] != "match"]
    unused = sum(sizes.get(path) or 0 for path in rest)
    return {
        "total": payload.total_bytes,
        "download": payload.total_bytes - (unused if partial else 0),
        "partial": partial,
        "library": sum(sizes.get(path) or 0 for path in wanted),
        "unused_videos": len(rest),
        "unused_bytes": unused,
    }


class _Request(NamedTuple):
    """一次提交在幂等记录里的身份：哪张片单、什么角色、哪个请求标识与种子签名。"""

    cid: str
    role: str
    key: str
    signature: str
    context: dict
    confirmed: bool
    movie_files: dict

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


@contextmanager
def submission_guard(library, config, collection=None):
    """只在提交关联时短暂阻止控制操作，外部片源查询可能很慢。"""
    if library is None:
        yield
        return
    with library.guard:
        if config != library.config():
            raise TransferError("CONFIG_CHANGED", "下载配置已变化，请重新提交", 409)
        if collection is not None:
            current = library.collection(collection["id"])
            if current["cancelled"] or current["state"] != "active":
                raise TransferError("INACTIVE", "请先恢复片单再添加任务", 409)
            if any(current.get(k) != collection.get(k) for k in (
                "targets", "work", "order", "policy", "link_source", "library_root"
            )):
                raise TransferError("SELECTION_CHANGED", "片单范围已变化，请重新搜索", 409)
        yield


def submit(root, config, c, body, search_scope=None, prepared=None, *, episode_batch=None, library=None, hold=None):
    """登记一个下载。``hold(任务编号)`` 在关联提交之前调用，用来先记下一次性预览。"""
    if c.get("cancelled") or c.get("state", "active") != "active":
        raise TransferError("INACTIVE", "请先恢复片单再添加任务", 409)
    role = _role(body)
    mode = config.get("mode", "demo")
    context = season_pack.requested(search_scope or c, body)
    if role == "episode" and body.get("season_fixed") is True:
        context = {**context, "season_fixed": True}
    request = _Request(
        cid=c["id"],
        role=role,
        key=_idempotency_key(body),
        signature=_request_signature(body),
        context=context,
        confirmed=body.get("confirm_season_pack") is True,
        movie_files=_movie_files(c, body),
    )
    with (nullcontext(episode_batch) if episode_batch else db(root, mode)) as conn:
        known = _find_intent(conn, request.cid, request.key)
    replacing_retired = _replaces_retired(root, config, c, known, request.signature)
    if replacing_retired:
        # The earlier download was cleaned up and its library files are gone, so the same
        # release is wanted again. Replace the old intent atomically once prepared.
        known = None
    if known:
        with submission_guard(library, config, c):
            if hold and known["status"] != "retired":
                hold(known["id"])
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
    transaction = nullcontext(episode_batch) if episode_batch else db(root, mode)
    with submission_guard(library, config, c), transaction as conn:
        if role == "pack" and "selected" in context and library is not None:
            hold = _require_unclaimed(library, c["id"], context, p.hashes, body, hold)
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
                if hold and known["status"] != "retired":
                    hold(known["id"])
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
            ident = _reuse_transfer(conn, matches, options, p)
        else:
            # 按实际来源套用保种策略。旧任务重试、复用时保留任务创建时的设置。
            if source == "u2":
                retention, ratio, hours = u2_retention(config)
                options = options._replace(retention_mode=retention, seed_ratio=ratio, seed_hours=hours)
            ident = _create_transfer(
                conn, client, p, source, scope, title, recipe, options
            )
            if direct:
                cloud_jobs.create(conn, ident, "direct", checked)
        _link_transfer(conn, request, ident, client, p.hashes, options)
        if hold:
            hold(ident)
        row = conn.execute("SELECT * FROM transfers WHERE id=?", (ident,)).fetchone()
    return public_transfer(row)


def _require_unclaimed(library, cid, context, hashes, body, hold):
    """只收几集的下载不能悄悄换掉别的下载或已入库的文件；确认要换时，入库前先预览。"""
    current = library.collection(cid)
    keys = context["selected"]["keys"]
    published = {r["key"] for r in current["report"].get("rows", []) if r.get("published")}
    taken = web.occupied(library, current)
    for transfer in current["report"].get("transfers") or ():
        # 还在下载的整季包，清单里已经核对出这几集。
        if transfer["status"] in ("retired", "rejected") or "target_keys" in transfer:
            continue
        for key in set(transfer.get("verified_keys") or ()) & set(keys):
            with db(library.folder, library.config()["mode"]) as conn:
                row = conn.execute(
                    "SELECT * FROM transfers WHERE id=?", (transfer["id"],)
                ).fetchone()
            if row and row["status"] not in ("retired", "rejected"):
                taken.setdefault(key, []).append({**dict(row), "link_target_keys": "[]"})
    held = []
    for key in keys:
        holders = taken.get(key)
        if holders is None:
            continue
        if key not in published and any(row["status"] != "retired" for row in holders):
            web.require_free(key, holders, hashes)
        else:
            held.append(key)
    if not held:
        return hold
    if body.get("replace_published") is not True:
        raise TransferError(
            "TARGET_PUBLISHED",
            f"{'、'.join(held)} 已经在媒体库里。要换成这个版本，请勾选「替换已入库的集」，入库前会先预览",
            409,
        )
    return hold or partial(library.hold_for_preview, cid)


def _movie_files(collection, body):
    """电影下载提交时逐个定过的文件：``{路径: "movie" 或 ""}``。"""
    files = body.get("files")
    if not files or (collection.get("work") or {}).get("kind") != "movie":
        return {}
    if not isinstance(files, dict) or len(files) > 2000:
        raise TransferError("INVALID_INPUT", "文件与集号的对应无效", 422)
    return season_pack.select(collection, ["movie"], 0, files)["selected"]["files"]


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
    if "selected" in context:
        season_pack.require_release(known["title"], context)
    else:
        season_pack.require(known["title"], context)
    if "selected" not in context and season_pack.status(p.name, context) == "incompatible":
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


def _reuse_transfer(conn, matches, options, payload=None):
    """复用其他片单已登记的同一种子，并合并本次请求的设置。"""
    from .commands import require_linkable

    ident = next(iter(matches))
    require_linkable(conn, ident)
    existing = matches[ident]
    if existing["status"] == "retiring":
        raise TransferError(
            "CLEANUP_PENDING", "上一片单正在清理此种子，请稍后重试", 409
        )
    hashes = list(dict.fromkeys([*load(existing["hashes"] or "[]"), *(payload.hashes if payload else ())]))
    raw = existing["raw"]
    if not raw and payload and payload.raw and existing["status"] == "queued":
        raw = payload.raw
    magnet = existing["magnet"] or (payload.magnet if payload else "")
    conn.execute(
        """UPDATE transfers
           SET tier=?, retention_mode=?, seed_ratio=?, seed_hours=?,
               qb_category=?, revision=?, release_group=?, hashes=?, raw=?, magnet=?
           WHERE id=?""",
        (*_merged_settings(existing, options), dumps(hashes), raw, magnet, ident),
    )
    return ident


def _merged_settings(existing, options):
    """U2 复用原任务的保种策略，其余任务保种取更长者。修订号取更新者，
    片源、分类与发行组沿用已有值，已有值缺失时才用本次请求的。"""
    if existing["source"] == "u2":
        merged_mode, merged_ratio, merged_hours = (
            existing["retention_mode"], existing["seed_ratio"], existing["seed_hours"]
        )
    else:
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
    if request.wants_pack_link() or (
        request.role == "episode"
        and any(request.context.get(k) for k in ("parts", "selected", "season_fixed"))
    ):
        _save_pack_link(conn, request.cid, ident, request.context, request.confirmed)
    if request.movie_files:
        # 电影没有整季核对范围，只记下预检时定过的文件，下载完成后照用（见 source_entries）。
        conn.execute(
            """INSERT INTO season_pack_links VALUES(?,?,?,1)
               ON CONFLICT(collection,transfer_id) DO UPDATE SET selection=excluded.selection""",
            (request.cid, ident, dumps(
                {"selected": {"keys": ["movie"], "offset": 0, "files": request.movie_files}}
            )),
        )
    if request.key:
        conn.execute(
            "INSERT OR IGNORE INTO intents VALUES(?,?,?,?)",
            (request.cid, request.key, request.signature, ident),
        )


def _save_pack_link(conn, cid, tid, collection, confirmed, *, replace=False):
    """记下核对范围。同一个种子重复提交时保留原来的范围，``replace`` 才改成新的。"""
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
    if collection.get("season_fixed"):
        scope["season_fixed"] = True
    if collection.get("pack_part"):
        scope["pack_part"] = collection["pack_part"]
        saved = conn.execute(
            "SELECT selection FROM season_pack_links WHERE collection=? AND transfer_id=?", (cid, tid)
        ).fetchone()
        if saved and load(saved["selection"]).get("pack_part") != scope["pack_part"]:
            raise TransferError("DUPLICATE", "这个种子已关联其他分段，请先核对原任务", 409)
    if collection.get("selected"):
        scope["selected"] = collection["selected"]
        saved = conn.execute(
            "SELECT selection FROM season_pack_links WHERE collection=? AND transfer_id=?", (cid, tid)
        ).fetchone()
        if saved and not replace and load(saved["selection"]).get("selected") != scope["selected"]:
            raise TransferError(
                "DUPLICATE", "这个种子已经在这张片单里，请在「下载器任务」里核对它的文件", 409
            )
    if replace:
        conn.execute(
            """INSERT INTO season_pack_links VALUES(?,?,?,?)
               ON CONFLICT(collection,transfer_id) DO UPDATE SET
               selection=excluded.selection,confirmed=excluded.confirmed""",
            (cid, tid, dumps(scope), int(confirmed)),
        )
        return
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


def linked_rows(conn, *, cid=None, tid=None, snapshot=False, compact=False):
    """按关联读取同一份下载状态。只在本地核验时载入清单。"""
    extra = ",o.info,o.manifest,o.version,r.fingerprint,r.specials" if snapshot else ""
    columns = (
        "t.id,t.title,t.source,t.scope,t.client,t.hashes,t.tag,t.status,t.message,t.progress,"
        "t.magnet,t.recipe,t.remote_hash,t.tier,t.retention_mode,t.seed_ratio,t.seed_hours,"
        "t.qb_category,t.revision,t.release_group,t.submitted"
        if compact else "t.*"
    )
    rows = conn.execute(
            f"""SELECT {columns},l.collection,
                      l.role AS link_role,
                      l.target_keys AS link_target_keys,
                      l.episode_offset AS link_episode_offset,
                      p.selection AS pack_selection,
                      p.confirmed AS pack_confirmed,
                      j.kind AS cloud_kind, j.phase AS cloud_phase, j.message AS cloud_message,
                      j.cloud_progress AS cloud_progress, j.done AS cloud_done, j.total AS cloud_total,
                      j.failure AS cloud_failure,
                      o.observed, o.sync_error, o.requested, o.review_due, o.attempts AS review_attempts,
                      r.issue AS review_issue, h.transfer_id IS NOT NULL AS held {extra}
               FROM links l JOIN transfers t ON t.id=l.transfer_id
               LEFT JOIN transfer_observations o ON o.transfer_id=t.id
               LEFT JOIN transfer_reviews r ON r.collection=l.collection AND r.transfer_id=t.id
               LEFT JOIN cloud_jobs j ON j.transfer_id=t.id
               LEFT JOIN season_metadata_holds h ON h.transfer_id=t.id
               LEFT JOIN season_pack_links p ON p.collection=l.collection AND p.transfer_id=t.id
               WHERE {'l.collection' if cid is not None else 'l.transfer_id'}=?
                 AND l.role IN ('pack', 'episode')
               ORDER BY t.rowid""",
            (cid if cid is not None else tid,),
    )
    return [dict(r) for r in rows]


def list_transfers(root, config, cid, *, compact=True):
    with db(root, config.get("mode")) as conn:
        return linked_rows(conn, cid=cid, compact=compact)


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
    from .commands import require_linkable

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
        require_linkable(conn, ident)
        conn.execute(
            "INSERT OR IGNORE INTO links(collection, transfer_id, role, target_keys, episode_offset) VALUES(?,?,'pack','[]',0)",
            (target, ident),
        )


def _known_names(row, snapshot):
    """已经取得的正片文件名：先看下载器给的清单，还没有时看提交的种子。"""
    files = load(snapshot["manifest"] or "[]") if snapshot else []
    if files:
        return _selected_names(files)
    return list(torrent_payload(bytes(row["raw"])).video_paths) if row["raw"] else None


def confirm_manifest(root, config, collection, ident, body=None):
    """确认清单。只确认整季覆盖，或者同时定下只收哪几集、哪个文件是哪一集。"""
    body = body or {}
    if collection.get("state", "active") != "active" or collection.get("cancelled"):
        raise TransferError("INACTIVE", "请先恢复片单", 409)
    row = next(
        (
            r
            for r in list_transfers(root, config, collection["id"], compact=False)
            if r["id"] == ident
        ),
        None,
    )
    if not row:
        raise TransferError("NOT_FOUND", "片单中未找到此种子", 404)
    if row["status"] in ("retiring", "retired"):
        raise TransferError("RETIRED", "该种子已经进入入库后清理流程", 409)
    scope = load(row["pack_selection"]) if row["pack_selection"] else collection
    if row["link_role"] == "pack" and not (scope.get("policy") or {}).get("season_pack"):
        raise TransferError("NO_SEASON_SELECTION", "此任务没有整季核对项", 422)
    with db(root, config["mode"]) as conn:
        snapshot = conn.execute(
            "SELECT manifest FROM transfer_observations WHERE transfer_id=?", (ident,)
        ).fetchone()
    names = _known_names(row, snapshot)
    # 逐个文件定过的以这次为准；没给集号时沿用原来的范围，也可以改收片单里的其他集。
    pack = {k: v for k, v in _pack_scope(row, collection).items() if k != "selected"}
    before = load(row["pack_selection"] or "{}").get("selected") or {}
    pack["targets"] = pack.pop("library_targets", None) or pack["targets"]
    keys, files = body.get("target_keys"), body.get("files")
    if row["link_role"] == "episode":
        keys = load(row["link_target_keys"])
    if not keys and not files and names and not before:
        if only := season_pack.sole_feature(names, pack, transfer_id=ident):
            files = {only: season_pack.target_key(pack["targets"][0])}
        elif len(pack["targets"]) == 1:
            files = {}
    if not keys and files is None and not before:
        with db(root, config["mode"]) as conn:
            _save_pack_link(conn, collection["id"], ident, scope, True)
        return
    if names is None:
        raise TransferError("WAIT_FILES", "还没有取得文件清单，取得以后再核对", 409)
    offset = body.get("episode_offset")
    chosen = season_pack.requested(pack, {
        "target_keys": keys or before.get("keys") or [season_pack.target_key(t) for t in pack["targets"]],
        "episode_offset": before.get("offset") or 0 if offset is None else offset,
        "files": before.get("files") or {} if files is None else files,
    })
    season_pack.require_selected(names, chosen, release=row["title"], transfer_id=ident)
    if row["pack_selection"]:
        chosen["link_source"] = scope.get("link_source")
    with db(root, config["mode"]) as conn:
        _save_pack_link(conn, collection["id"], ident, chosen, True, replace=True)
        if row["link_role"] == "pack":
            conn.execute(
                "UPDATE links SET target_keys=?,episode_offset=? WHERE collection=? AND transfer_id=?",
                (dumps(chosen["selected"]["keys"]), chosen["selected"]["offset"], collection["id"], ident),
            )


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
        selected = scope.get("selected")
        season_fixed = scope.get("season_fixed")
    except (ValueError, TypeError, AttributeError):
        parts = selected = season_fixed = None
    if season_fixed:
        meta["season_fixed"] = True
    if selected:
        meta["selected"] = selected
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


def _pack_scope(row, collection):
    """整季核对范围。

    Old transfer rows store the target range only; use the collection's current
    aliases alongside that saved scope to interpret numbered sequel folders.
    """
    pack = dict(collection or {})
    if row.get("pack_selection"):
        saved = load(row["pack_selection"])
        pack.update(saved)
        if "targets" not in saved:  # 电影只记了文件对应，没有整季核对范围。
            return pack
        # Keep the original validation scope when a user expands the library
        # afterwards, but recover names and keys for title-only specials.
        targets = {
            (t["season"], t["episode"]): t for t in (collection or {}).get("targets", [])
            if "season" in t and "episode" in t
        }
        # 提交以后才标为不计入的集，不再要求这个包里有。
        left_out = {
            (e["target"].get("season"), e["target"].get("episode"))
            for e in uncounted.entries(collection or {}).values()
        }
        pack["targets"] = [
            targets.get((t["season"], t["episode"]), t) for t in pack["targets"]
            if (t["season"], t["episode"]) not in left_out
        ]
        pack["library_targets"] = (collection or {}).get("targets") or pack["targets"]
    return pack


def _claim_queued(root, mode, row, pack, check_pack, is_episode, *, now=None):
    """把排队任务原子地改为提交中，并决定下载器是否先暂扣它（停在元数据或以暂停状态添加），
    等文件清单核对后再开始。返回 (是否抢到, stop_at_metadata, start_stopped)。"""
    ident = row["id"]
    hold_raw = (
        check_pack and row["raw"] and not row.get("pack_confirmed")
        and season_pack.manifest_status(
            torrent_payload(bytes(row["raw"])).video_paths, pack,
            release=row["title"], transfer_id=ident,
        ) == "review"
    )
    with db(root, mode) as conn:
        acquired = conn.execute(
            "UPDATE transfers SET status='submitting',message='等待下载器确认',submitted=? WHERE id=? AND status='queued'",
            (time.time() if now is None else now, ident),
        ).rowcount
        verify_before_start = (
            acquired and (check_pack or is_episode) and _exclusive(conn, ident)
        )
        stop_at_metadata = verify_before_start and not row["raw"]
        start_stopped = bool(verify_before_start and hold_raw)
        if stop_at_metadata or start_stopped:
            conn.execute(
                "INSERT OR IGNORE INTO season_metadata_holds VALUES(?)", (ident,)
            )
    return acquired, bool(stop_at_metadata), start_stopped


def submit_claimed(root, mode, row, qb, hashes, stop_at_metadata, start_stopped):
    """只发送一次。响应丢失时仍由进度同步确认结果。"""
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
        managed_seeding=row["source"] == "u2",
    )
    try:
        qb.add(p, tag)
    except TransferError as exc:
        if exc.code == "CLIENT_REJECTED":
            _state(root, mode, ident, "rejected", exc.message)
        # A response can disappear after qB has already created the torrent.
        return exc.code
    return None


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
    """下载器会下载的文件名（优先级 0 表示不下载）。星轨自己略过的仍列出来，改选时还能收回。"""
    return [
        str(file.get("name", "")).replace("\\", "/")
        for file in files
        if file.get("priority", 1) or file.get("skipped")
    ]


def _file_issue(exc, ident, names, limit):
    """文件清单未通过核对时的问题，附上视频文件名供手动对应集号。"""
    issue = {
        **_issue(exc.code, exc.message, ident, field=exc.field),
        "assets": [{"relative": name} for name in names if season_pack.is_video(name)][
            :limit
        ],
    }
    if exc.coverage:
        issue["coverage"] = {**exc.coverage, "files": exc.coverage["files"][:limit]}
    return issue


def require_episode_manifest(names, meta, release, *, collection=None, transfer_id=None):
    """直下和 qB 都按同一目标集核对。加速时从下载关联读取保存的分段信息。"""
    keys = meta["link_target_keys"]
    if len(keys) != 1:
        raise TransferError("NOT_SINGLE_EPISODE", "请先核对单集目标", 422)
    season_pack.require_single_episode(
        names,
        collection or meta,
        keys[0],
        episode_offset=meta["episode_offset"],
        release=release,
        transfer_id=transfer_id,
    )


def check_manifest(row, pack, files):
    """三种执行路径共用相同的按关联核对规则，不调用下载器。"""
    meta = _link_meta(row)
    episode = meta["link_role"] == "episode"
    selected = _selected_names(files)
    ident = row["id"]
    try:
        if episode:
            require_episode_manifest(
                selected, meta, row["title"], collection=pack, transfer_id=ident
            )
        elif (pack.get("policy") or {}).get("season_pack"):
            row["manifest_names"] = selected
            confirmed = bool(row.get("pack_confirmed"))
            season_pack.require_manifest(
                selected, pack, confirmed, release=row["title"], transfer_id=ident
            )
            return None, confirmed and season_pack.needs_specials(
                selected, pack, release=row["title"], transfer_id=ident
            )
    except TransferError as exc:
        return _file_issue(exc, ident, selected, 50 if episode else 200), False
    return None, False


def local_assets(info, files, config, row, meta, specials):
    assets = actual_files(info, files, config, row)
    for asset in assets:
        asset.update(meta, tier=asset.get("tier") or meta["tier"])
        if specials:
            asset["specials_as_episodes"] = True
    return assets


def review_fingerprint(config, row, collection):
    """只对影响核对和可用性的输入取指纹，进度、报告、片单更新时间不参与。"""
    return digest(json.dumps([
        row["client"], row["remote_hash"], row["version"], row["status"] == "ready",
        row["title"], row["pack_selection"], row["pack_confirmed"], _link_meta(row),
        config.get("download_root"), config.get("path_mappings"),
        collection.get("work"), collection.get("targets"), collection.get("link_source"),
        (collection.get("policy") or {}).get("season_pack"),
        (collection.get("decisions") or {}).get("mappings"),
    ], sort_keys=True))


def _reported(row):
    # 逐个文件的对应随下载任务给出（见 store.public_transfer），报告里不重复一份。
    return {k: v for k, v in load(row["review_issue"]).items() if k != "coverage"}


def _snapshot_assets(root, config, row, collection):
    ident = row["id"]
    direct = row["client"] == cloud_jobs.DIRECT
    if not direct and row["client"] != client_key(config):
        raise TransferError(
            "CLIENT_CHANGED", f"此下载任务属于另一下载器，请在{settings_path('qb_url')}恢复原连接",
            field="qb_url",
        )
    if row["cloud_phase"] in cloud_jobs.LOCKED:
        return [], None
    status = row["status"]
    if status == "blocked" and row["message"] == CLEANUP_STOPPED:
        return [], None  # 和保留源文件的片单一样，不影响已入库的成品。
    if direct and status == "blocked" and row["review_issue"] and row["fingerprint"] == review_fingerprint(config, row, collection):
        return [], _reported(row)
    if status in ("uncertain", "rejected", "conflict", "blocked"):
        code = {
            "uncertain": "SUBMISSION_UNCERTAIN", "rejected": "CLIENT_REJECTED",
            "conflict": "PRIVATE_SCOPE_CONFLICT", "blocked": "CLOUD115" if direct else "CLIENT_STATE",
        }[status]
        return [], _issue(code, row["message"], ident)
    if not row["fingerprint"] or row["fingerprint"] != review_fingerprint(config, row, collection):
        row["review_issue"] = None
        if status == "ready":
            row["rechecking"] = bool(row["fingerprint"] and row["version"])
            raise TransferError("WAIT_FILES", "等待核对下载器文件清单")
        return [], None
    files = load(row["manifest"])
    if row["link_role"] == "pack" and (
        row["pack_selection"] and "targets" in load(row["pack_selection"])
        or (collection.get("policy") or {}).get("season_pack") or status == "demo_manual"
    ):
        row["manifest_names"] = _selected_names(files)
    if row["review_issue"]:
        return [], _reported(row)
    if status != "ready":
        return [], None
    if direct:
        job = cloud_jobs.job_for(root, ident)
        if not job or job["phase"] != "ready":
            raise TransferError("WAIT_FILES", "等待 115 完成回传")
        directory, current = cloud_jobs.direct_files(job, config)
        if [(f["name"], f["size"]) for f in files] != [(f["name"], f["size"]) for f in current]:
            raise TransferError("WAIT_FILES", "等待重新核对 115 文件清单")
        return cloud_jobs.direct_assets(row, directory, current, bool(row["specials"])), None
    return local_assets(
        load(row["info"]), files, config, row, _link_meta(row), row["specials"]
    ), None


def load_assets(root, config, collection):
    """入库和预览只读同一事务看到的快照。退出事务后再检查当前映射和磁盘。"""
    with db(root, config["mode"]) as conn:
        rows = linked_rows(conn, cid=collection["id"], snapshot=True, compact=True)
    assets, issues, verify_local = [], [], []
    if not collection.get("cancelled") and collection.get("state", "active") == "active":
        if config["mode"] == "live":
            from . import baidu_jobs

            try:
                assets.extend(baidu_jobs.assets(root, config, collection["id"]))
            except (TransferError, OSError):
                issues.append({"code": "BAIDU", "message": "请检查百度网盘本地文件和下载目录"})
        for row in rows:
            if row["status"] in ("retiring", "retired"):
                continue
            try:
                files, issue = _snapshot_assets(root, config, row, collection)
                if config["mode"] == "live" and (
                    row["retention_mode"] or "retire_on_publish"
                ) == "retire_on_publish":
                    for file in files:
                        file["moves"] = True  # 不做种，入库后删源（见 workflow._assign_modes）。
                assets.extend(files)
                if issue:
                    issues.append(issue)
            except TransferError as exc:
                if row["status"] == "ready":
                    if row["client"] == cloud_jobs.DIRECT and exc.code == "CLOUD115" and not exc.field:
                        verify_local.append(row["id"])
                    row.update(status="waiting_files", message=exc.message)
                issues.append(_issue(exc.code, exc.message, row["id"], field=exc.field))
    transfers = [public_transfer(r) for r in rows]
    batch = {
        "assets": assets,
        "transfers": transfers,
        "issues": issues,
    }
    if verify_local:
        batch["verify_local"] = verify_local
    if any(r.get("rechecking") for r in rows):
        batch["rechecking"] = True  # 清单核对过，选集或映射变了要再核一遍。
    manifests = {
        (r["id"], r["title"]): r["manifest_names"]
        for r in rows if r.get("manifest_names")
    }
    if limited := {
        r["id"] for r in rows if _link_meta(r).get("selected", {}).get("keys", ["movie"]) != ["movie"]
    }:
        batch["limited_packs"] = limited  # 只收指定几集，其余文件已经由用户定过。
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
        (
            r
            for r in list_transfers(root, config, collection["id"], compact=False)
            if r["id"] == ident
        ),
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
        forget_login(config)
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
