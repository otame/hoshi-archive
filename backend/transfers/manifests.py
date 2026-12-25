"""磁力等不到元数据时，从同一发行的其他入口取文件清单，交给下载器里原来的任务。

只认同一个种子标识：标识相同，文件路径和大小就相同，已下载的部分和选好的范围都不变。
找到的种子标识不同时报错，不替用户换成另一个种子。
"""

import base64
import binascii
import re
from urllib.parse import urljoin

from .client import QBittorrent, awaiting_metadata, lookup, torrent_identity
from .commands import command
from .search import merge_items
from .sources import query_source, source_http
from .store import PUBLIC_SOURCES, db, dumps, load
from .torrents import Payload, TransferError, torrent_payload

_NAMES = {"nyaa": "Nyaa", "dmhy": "动漫花园", "mikan": "蜜柑", "manual": "上传的种子"}
_TORRENT_LINK = re.compile(r"""["']((?:https?:)?//dl\.dmhy\.org/[^"'\s<>]+\.torrent)["']""")
_QUERIED = ("dmhy", "nyaa")
_WAITING = "原来的下载任务没有改动，会继续等待元数据。也可以在来源页下载种子文件，用「改用种子文件」交给这个任务"


def fetch(library, cid, tid, encoded=None):
    root, config = library.folder, library.config()
    if not library.runnable(cid):
        raise TransferError("INACTIVE", "请先恢复片单", 409)
    with command(library, tid):
        row = _waiting(root, config, cid, tid)
        hashes = set(load(row["hashes"]))
        if encoded:
            source, payload = "manual", _uploaded(encoded)
            _require_same(payload, hashes)
        else:
            source, payload = _same_release(root, config, row, hashes)
        qb = QBittorrent(config)
        remote = lookup(qb.torrents(), hashes, row["tag"])
        if not remote or not hashes & torrent_identity(remote):
            raise TransferError("REVIEW_REQUIRED", "下载器里没有找到这个任务，请先核对下载器", 409)
        try:
            # 标识相同，qB 不会新建任务，只给原来的任务补上元数据；重复提交时它照例答「Fails.」。
            qb.add(Payload(payload.hashes, False, row["title"], raw=payload.raw), row["tag"])
        except TransferError as exc:
            if exc.code != "CLIENT_REJECTED" and exc.http_status != 409:
                raise
        # 新版 qB 对已有的任务答 409，看原来的任务才知道清单到了没有。
        remote = lookup(qb.torrents(), hashes, row["tag"])
        if not remote or not hashes & torrent_identity(remote):
            raise TransferError(
                "REVIEW_REQUIRED", "下载器里原来的任务不见了，或者换成了别的种子，请先核对下载器", 409
            )
        received = not awaiting_metadata(remote)
        with db(root, config["mode"]) as conn:
            conn.execute(
                "UPDATE transfers SET raw=?,hashes=? WHERE id=? AND status NOT IN ('retiring','retired')",
                (payload.raw, dumps(sorted(hashes | set(payload.hashes))), tid),
            )
            conn.execute(
                "UPDATE transfer_observations SET review_due=0,attempts=0 WHERE transfer_id=?", (tid,)
            )
    return {
        "source": source,
        "videos": len(payload.video_paths),
        "size_bytes": payload.total_bytes,
        "state": "received" if received else "waiting",
        "message": f"已从{_NAMES.get(source, source)}取得文件清单，共 {len(payload.video_paths)} 个视频，"
                   + ("原来的下载任务已经收到" if received else
                      "已交给原来的下载任务，下载器还在处理，不用重复提交"),
    }


def _waiting(root, config, cid, tid):
    from . import service

    row = next(
        (
            r
            for r in service.list_transfers(root, config, cid, compact=False)
            if r["id"] == tid
        ),
        None,
    )
    if not row:
        raise TransferError("NOT_FOUND", "片单中未找到此种子", 404)
    if row["raw"] or row["status"] != "metadata":
        raise TransferError("NOT_WAITING", "这个下载没有在等文件清单", 409)
    if row["scope"] != "public" or row["source"] not in PUBLIC_SOURCES:
        raise TransferError("PRIVATE_SOURCE", "私有种子不能换用其他入口，请从原站重新下载种子", 409)
    if row["client"] != service.client_key(config):
        raise TransferError("CLIENT_CHANGED", "此下载任务属于另一下载器，请先恢复原连接", 409)
    return row


def _uploaded(encoded):
    if not isinstance(encoded, str) or len(encoded) > 23 * 1024 * 1024:
        raise TransferError("INVALID_TORRENT", "种子最大为 16 MiB")
    try:
        return torrent_payload(base64.b64decode(encoded, validate=True))
    except (ValueError, binascii.Error) as exc:
        if isinstance(exc, TransferError):
            raise
        raise TransferError("INVALID_TORRENT", "上传的种子编码无效") from None


def _require_same(payload, hashes):
    if payload.private:
        raise TransferError("PRIVATE_SOURCE", "这是私有种子，不能用在公开下载上", 409)
    if not hashes & set(payload.hashes):
        raise TransferError(
            "HASH_CONFLICT", "这个种子和正在等待的任务不是同一个，没有使用。要换种子请先移除原任务", 409
        )


def _same_release(root, config, row, hashes):
    """同一标识在各站的发布里，取第一份能校验的种子。"""
    failures, tried, queried = [], set(), []
    known = _saved(root, config, hashes)
    for stage in (lambda: known, lambda: _query(config, row, hashes, queried)):
        for origin in stage():
            if origin["id"] in tried:
                continue
            tried.add(origin["id"])
            try:
                payload = torrent_payload(_torrent(origin, config))
                _require_same(payload, hashes)
                return origin["source"], payload
            except TransferError as exc:
                if exc.code in ("HASH_CONFLICT", "PRIVATE_SOURCE"):
                    raise
                failures.append(_explained(origin["source"], exc))
    if not failures:
        failures = [("MANIFEST_SOURCE_UNAVAILABLE", exc.message, exc.status) for exc in queried]
    if not failures:
        failures = [("NO_MANIFEST", "其他来源没有找到同一个种子", 404)]
    code, _, status = failures[0]
    reasons = "；".join(dict.fromkeys(text for _, text, _ in failures))
    raise TransferError(code, f"没有取到文件清单：{reasons}。{_WAITING}", status)


def _explained(source, exc):
    """一个来源取不到种子的原因。这里没有用到订阅，不能照搬自定义 RSS 的提示；也不带出地址。"""
    from ..tracking.feeds import AddressBlocked, HostUnresolved

    name = _NAMES.get(source, source)
    if isinstance(exc, AddressBlocked):
        return (
            "MANIFEST_ADDRESS_BLOCKED",
            f"{name}的种子下载域名在本机解析到了内网或保留地址，被安全检查拦下，没有连接。"
            "多半是代理的虚拟 IP 或 DNS 造成的，请检查这台机器的域名解析",
            422,
        )
    if isinstance(exc, HostUnresolved):
        return "MANIFEST_SOURCE_UNAVAILABLE", f"{name}的种子下载域名现在解析不出地址", 503
    if exc.code == "UNSAFE_FEED_URL":
        return "MANIFEST_SOURCE_UNSUPPORTED", f"{name}给出的种子地址不在允许的官方域名内，没有使用", 422
    if exc.code in ("NO_MANIFEST", "INVALID_TORRENT"):
        return exc.code, exc.message if name in exc.message else f"{name}：{exc.message}", exc.status
    return (
        "MANIFEST_SOURCE_UNAVAILABLE",
        exc.message if name in exc.message else f"{name}的种子现在取不到：{exc.message}",
        exc.status,
    )


def _origins(items, hashes):
    for item in merge_items(items):
        for origin in item["origins"]:
            named = re.search(r"/([0-9a-f]{40})\.torrent$", origin["_download"], re.IGNORECASE)
            ident = origin.get("_hash") or (named[1].lower() if named else "")
            if origin["source"] in ("nyaa", "dmhy", "mikan") and ident in hashes:
                yield origin


def _saved(root, config, hashes):
    with db(root, config["mode"]) as conn:
        rows = [
            row for h in hashes
            for row in conn.execute("SELECT items FROM results WHERE items LIKE ?", (f"%{h}%",))
        ]
    return list(_origins([item for row in rows for item in load(row["items"])], hashes))


def _query(config, row, hashes, errors):
    for source in _QUERIED:
        try:
            yield from _origins(query_source(source, row["title"], config)[0], hashes)
        except TransferError as exc:
            errors.append(exc)


def _torrent(origin, config):
    from ..tracking.feeds import fetch_torrent_bytes

    source, link, detail = origin["source"], origin["_download"], origin.get("detail_url") or ""
    if link.startswith("magnet:"):
        if source == "nyaa" and (view := re.fullmatch(r"(https://nyaa\.si)/view/(\d+)", detail)):
            link = f"{view[1]}/download/{view[2]}.torrent"
        elif source == "dmhy" and detail:
            page = source_http("dmhy", config).get(detail).decode("utf-8", "replace")
            if not (found := _TORRENT_LINK.search(page)):
                raise TransferError("NO_MANIFEST", "动漫花园的来源页没有种子文件", 404)
            link = urljoin("https://dl.dmhy.org/", found[1]).replace("http://", "https://", 1)
        else:
            raise TransferError("NO_MANIFEST", "这个来源只有磁力链接，没有文件清单", 404)
    if source == "nyaa":
        return source_http(source, config).get(link)
    return fetch_torrent_bytes(link, {"type": source}, config)
