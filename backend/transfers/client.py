import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlencode

from requests.cookies import RequestsCookieJar

from ..settings_ui import settings_path
from .torrents import TransferError
from .transport import Http, base_url, json_data

_HASH_RE = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")


class _Session:
    """一组地址和账号的登录状态，只存在内存里。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.jar = RequestsCookieJar()
        self.serial = 0  # 第几次登录成功；0 表示还没登录。
        self.refused_at = 0.0


# 同步、核对、指令和清理各自创建客户端，共用会话就不必每次都重新登录。
_sessions = OrderedDict()
_sessions_lock = threading.Lock()
_MAX_SESSIONS = 4


def _login_key(config):
    return (
        base_url(config.get("qb_url"), "qb_url") + "/api/v2/",
        config.get("qb_username") or "",
        config.get("qb_password") or "",
    )


def forget_login(config):
    """下次连接时重新登录。连接测试要核实现在的密码，不能沿用以前的会话。"""
    with _sessions_lock:
        _sessions.pop(_login_key(config), None)


class _LoginHttp(Http):
    """用账号密码访问 qB。会话失效时重新登录一次，再重发被拒绝的请求。"""

    def __init__(self, key, headers):
        with _sessions_lock:
            self.session = _sessions.setdefault(key, _Session())
            _sessions.move_to_end(key)
            while len(_sessions) > _MAX_SESSIONS:
                _sessions.popitem(last=False)
        super().__init__(
            direct=True, rate_limit=False, field="qb_url", cookie_jar=self.session.jar
        )
        self.base, self.username, self.password = key
        self.login_headers = headers
        self._login()

    def _login(self, stale=0):
        """``stale``：被拒绝的请求用的是第几次登录。别的线程已经重新登录过就直接用新会话。"""
        session, asked = self.session, time.monotonic()
        with session.lock:
            if session.serial not in (0, stale):
                return
            # 等锁期间别的线程已被拒绝。同一组账号不再重复尝试，免得触发 qB 的封禁。
            if session.refused_at > asked:
                raise self._refused()
            session.jar.clear()
            serial, session.serial = session.serial, 0
            try:
                raw = super()._request(
                    self.base + "auth/login",
                    data=urlencode(
                        {"username": self.username, "password": self.password}
                    ).encode(),
                    headers={**self.login_headers, "Content-Type": "application/x-www-form-urlencoded"},
                ).strip()
                if raw.lower() == b"fails.":
                    raise self._refused()
                if raw != b"Ok.":
                    # Recent 5.x releases report login via HTTP status. Verify that the
                    # resulting session can read the version before accepting it.
                    super()._request(self.base + "app/version", headers=self.login_headers)
            except TransferError as exc:
                if exc.code == "AUTH_REQUIRED":
                    session.refused_at = time.monotonic()
                raise
            session.serial = max(serial, stale) + 1

    @staticmethod
    def _refused():
        return TransferError(
            "AUTH_REQUIRED", f"qBittorrent 账号或密码无效，请检查{settings_path('qb_username')}",
            502, field="qb_username",
        )

    def _request(self, url, **kwargs):
        serial = self.session.serial
        try:
            return super()._request(url, **kwargs)
        except TransferError as exc:
            if exc.code != "AUTH_REQUIRED":
                raise
        self._login(serial)
        return super()._request(url, **kwargs)


class QBittorrent:
    def __init__(self, config):
        self.base = base_url(config.get("qb_url"), "qb_url") + "/api/v2/"
        self.http = Http(direct=True, rate_limit=False, field="qb_url")
        self.headers = {"Referer": self.base.removesuffix("api/v2/")}
        username, password = config.get("qb_username"), config.get("qb_password")
        key = (config.get("qb_api_key") or "").strip()
        if key:
            if not re.fullmatch(r"qbt_[A-Za-z0-9]{28}", key):
                raise TransferError(
                    "INVALID_KEY",
                    f"请在{settings_path('qb_api_key')}输入 WebUI 生成的 qbt_ 开头的 32 位 API Key",
                    422, field="qb_api_key",
                )
            self.headers["Authorization"] = "Bearer " + key
        elif username or password:
            self.http = _LoginHttp(_login_key(config), self.headers)
        elif "qb_api_key" in config:
            raise TransferError(
                "CONFIG_REQUIRED", f"请在{settings_path('qb_api_key')}填写 qBittorrent WebUI 的 API Key",
                409, field="qb_api_key",
            )

    def version(self):
        version = (
            self.http.get(self.base + "app/version", headers=self.headers)
            .decode()
            .strip()
        )
        match = re.match(r"v?(\d+)\.(\d+)", version)
        if (
            match
            and "Authorization" in self.headers
            and tuple(map(int, match.groups())) < (5, 2)
        ):
            raise TransferError(
                "CLIENT_VERSION", "API Key 需要 qBittorrent 5.2 或以上版本", 502
            )
        if not match or int(match[1]) < 5:
            raise TransferError("CLIENT_VERSION", "需要 qBittorrent 5.x 客户端", 502)
        return version

    def torrents(self):
        return self._info("")

    def torrents_by_hash(self, hashes):
        valid = sorted(
            {h for h in hashes if isinstance(h, str) and _HASH_RE.fullmatch(h)}
        )
        if not valid:
            return []
        return self._info("?" + urlencode({"hashes": "|".join(valid)}))

    def sync_maindata(self, rid=0):
        data = json_data(
            self.http.get(
                self.base + "sync/maindata",
                params={"rid": int(rid)},
                headers=self.headers,
            )
        )
        if not isinstance(data, dict):
            raise TransferError("INVALID_RESPONSE", "qBittorrent 增量同步响应异常", 502)
        return data

    def _info(self, query):
        rows = json_data(
            self.http.get(self.base + "torrents/info" + query, headers=self.headers)
        )
        if not isinstance(rows, list):
            raise TransferError(
                "INVALID_RESPONSE", "qBittorrent 返回了异常任务清单", 502
            )
        return rows

    def delete_many(self, hashes):
        """按哈希批量删除，复核只查刚提交的任务，不反复读取整个下载器。"""
        pending = set(hashes)
        if not pending or not all(
            isinstance(h, str) and re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", h)
            for h in pending
        ):
            raise TransferError("INVALID_ACTION", "下载器任务标识无效")
        self.http.send(
            self.base + "torrents/delete",
            urlencode({"hashes": "|".join(sorted(pending)), "deleteFiles": "true"}).encode(),
            {**self.headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        for delay in (0, 0.1, 0.2, 0.4, 0.6):
            if delay:
                time.sleep(delay)
            rows = self._info("?" + urlencode({"hashes": "|".join(sorted(pending))}))
            if any(not isinstance(row, dict) or not row.get("hash") for row in rows):
                raise TransferError("INVALID_RESPONSE", "qB 未返回有效的任务标识，请稍后再试", 502)
            pending.intersection_update(row["hash"] for row in rows)
            if not pending:
                break
        return pending

    def control(self, command, ident, *, delete_files=False):
        """delete 默认只删任务、留下文件；delete_files 只给移除下错的下载用。"""
        if isinstance(ident, str):
            hashes = [ident]
        else:
            hashes = list(ident or ())
        if (
            command not in {"stop", "start", "delete", "recheck"}
            or not hashes
            or not all(isinstance(h, str) and _HASH_RE.fullmatch(h) for h in hashes)
        ):
            raise TransferError("INVALID_ACTION", "下载器操作或任务标识无效")
        fields = {"hashes": "|".join(hashes)}
        if command == "delete":
            fields["deleteFiles"] = "true" if delete_files else "false"
        self.http.send(
            self.base + "torrents/" + command,
            urlencode(fields).encode(),
            {**self.headers, "Content-Type": "application/x-www-form-urlencoded"},
        )

    def set_share_limits(self, ident, *, ratio_limit=-1.0, seeding_time_limit=-1):
        if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", ident):
            raise TransferError("INVALID_ACTION", "下载器任务标识无效")
        fields = {
            "hashes": ident,
            "ratioLimit": f"{float(ratio_limit):.4f}" if ratio_limit >= 0 else "-1",
            "seedingTimeLimit": str(int(seeding_time_limit)) if seeding_time_limit >= 0 else "-1",
            "inactiveSeedingTimeLimit": "-1",
        }
        self.http.send(
            self.base + "torrents/setShareLimits",
            urlencode(fields).encode(),
            {**self.headers, "Content-Type": "application/x-www-form-urlencoded"},
        )

    def release_download_path(self, ident, *, automatic):
        """Store an incomplete torrent in its save path; qB moves the files already written.

        qB ignores a per-torrent download path while Automatic Torrent Management is on,
        so that is switched off first. The save path itself does not change."""
        if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", ident):
            raise TransferError("INVALID_ACTION", "下载器任务标识无效")
        form = {**self.headers, "Content-Type": "application/x-www-form-urlencoded"}
        if automatic:
            self.http.send(
                self.base + "torrents/setAutoManagement",
                urlencode({"hashes": ident, "enable": "false"}).encode(),
                form,
            )
        self.http.send(
            self.base + "torrents/setDownloadPath",
            urlencode({"id": ident, "path": ""}).encode(),
            form,
        )

    def files(self, ident):
        rows = json_data(
            self.http.get(
                self.base + "torrents/files",
                params={"hash": ident},
                headers=self.headers,
            )
        )
        if not isinstance(rows, list):
            raise TransferError("INVALID_RESPONSE", "qBittorrent 文件清单暂不可用", 502)
        return rows

    def set_file_priority(self, ident, indexes, priority):
        """0 是不下载，1 是正常下载。"""
        if priority not in (0, 1) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", ident):
            raise TransferError("INVALID_ACTION", "下载器操作或任务标识无效")
        if not indexes:
            return
        self.http.send(
            self.base + "torrents/filePrio",
            urlencode({
                "hash": ident, "id": "|".join(str(int(i)) for i in indexes), "priority": priority,
            }).encode(),
            {**self.headers, "Content-Type": "application/x-www-form-urlencoded"},
        )

    def add(self, payload, tag, *, category=""):
        boundary = "bd-" + uuid.uuid4().hex
        # Download straight into the save path, even when qB keeps incomplete torrents
        # elsewhere: a 115 boost hands files over where qB will keep them.
        fields = [
            ('form-data; name="tags"', tag.encode()),
            ('form-data; name="useDownloadPath"', b"false"),
            # qB 可默认暂停新任务。磁力必须先取得元数据，再由 stopCondition 暂扣。
            ('form-data; name="stopped"', b"true" if payload.start_stopped else b"false"),
        ]
        effective_category = (category or getattr(payload, "category", "") or "").strip()
        if effective_category:
            fields.append(('form-data; name="category"', effective_category.encode()))
        if getattr(payload, "managed_seeding", False):
            # 只覆盖本任务的分享限制。由星轨在核验成品和做种条件后处理下载源。
            fields.extend(
                (f'form-data; name="{name}"', b"-1")
                for name in ("ratioLimit", "seedingTimeLimit", "inactiveSeedingTimeLimit")
            )
        if payload.raw:
            fields.append(
                ('form-data; name="torrents"; filename="original.torrent"', payload.raw)
            )
        else:
            fields.append(('form-data; name="urls"', payload.magnet.encode()))
            if payload.stop_at_metadata:
                fields.append(('form-data; name="stopCondition"', b"MetadataReceived"))
        data = bytearray()
        for name, value in fields:
            data.extend(
                (f"--{boundary}\r\nContent-Disposition: {name}\r\n\r\n").encode()
                + value
                + b"\r\n"
            )
        data.extend(f"--{boundary}--\r\n".encode())
        reply = self.http.send(
            self.base + "torrents/add",
            bytes(data),
            {
                **self.headers,
                "Content-Type": "multipart/form-data; boundary=" + boundary,
            },
        )
        if reply.strip() == b"Fails.":
            raise TransferError(
                "CLIENT_REJECTED", "qBittorrent 拒绝了种子，请检查原始输入", 422
            )


def fetch_torrents(qb, hashes=None):
    """按哈希点查任务；不支持点查的测试替身平滑回退全量列表。"""
    if hashes and hasattr(qb, "torrents_by_hash"):
        return qb.torrents_by_hash(hashes)
    return qb.torrents()


def torrent_identity(torrent):
    return {
        str(torrent[k]).lower()
        for k in ("hash", "infohash_v1", "infohash_v2")
        if torrent.get(k) and str(torrent[k]).strip("0")
    }


def lookup(torrents, hashes, tag):
    return next(
        (
            t
            for t in torrents
            if set(hashes) & torrent_identity(t)
            or tag in [s.strip() for s in str(t.get("tags", "")).split(",")]
        ),
        None,
    )


def pure_path(text):
    return (
        PureWindowsPath(text)
        if re.match(r"^[A-Za-z]:|^\\\\", text)
        else PurePosixPath(text)
    )


def awaiting_metadata(remote):
    """磁力取得元数据前没有内容名和文件，qB 只给出共用的保存目录。

    此时 content_path 为空，部分版本填保存目录。缺少该字段不能说明没有文件。"""
    content, save = remote.get("content_path"), remote.get("save_path")
    if not save:
        return False
    if content == "":
        return True
    return (
        remote.get("state") in ("metaDL", "forcedMetaDL")
        and content is not None
        and pure_path(str(content)) == pure_path(str(save))
    )


def map_path(remote, config, *, lexical=False):
    path = pure_path(str(remote))
    if not path.is_absolute() or ".." in path.parts:
        raise TransferError("PATH_UNMAPPED", "下载器返回了无效的绝对路径")
    mappings = list(config.get("path_mappings") or [])
    root = config.get("download_root")
    if root and Path(root).is_absolute():
        mappings.append({"remote": str(root), "local": str(root)})
    matches = []
    for row in mappings:
        if not isinstance(row, dict) or not row.get("remote") or not row.get("local"):
            continue
        prefix, dest = pure_path(str(row["remote"])), Path(row["local"])
        if (
            not prefix.is_absolute()
            or not dest.is_absolute()
            or not path.is_relative_to(prefix)
        ):
            continue
        matches.append((len(prefix.parts), prefix, dest))
    if not matches:
        raise TransferError(
            "PATH_UNMAPPED", f"请在{settings_path('path_mappings')}配置下载器路径 {remote} 的本地映射",
            field="path_mappings",
        )
    _, prefix, dest = max(matches, key=lambda m: m[0])
    dest = dest.resolve()
    local = dest.joinpath(*path.relative_to(prefix).parts)
    resolved = local.resolve()
    if not resolved.is_relative_to(dest):
        raise TransferError("PATH_UNMAPPED", "解析后的文件路径越过下载根目录")
    return local if lexical else resolved


def actual_files(info, files, config, transfer):
    """Use actual save_path / file names; qB may omit the root for single-file mode."""
    assets = []
    save = pure_path(str(info.get("save_path", "")))
    content = pure_path(str(info.get("content_path", "")))
    for file in files:
        if file.get("priority", 1) == 0:
            continue
        name = str(file["name"]).replace("\\", "/")
        rel = PurePosixPath(name)
        disallow_colon = os.name == "nt" or isinstance(save, PureWindowsPath)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or not rel.parts
            or (disallow_colon and any(":" in p for p in rel.parts))
        ):
            raise TransferError("INVALID_PATH", "下载器返回了不安全的文件名")
        if file.get("progress", 0) < 1:
            raise TransferError("WAIT_FILES", "等待下载器完成所有已选择的文件")
        remote = save.joinpath(*rel.parts)
        if len(files) == 1 and content.is_absolute() and content.name == rel.name:
            remote = content
        path = map_path(str(remote), config)
        try:
            if not path.is_file() or path.stat().st_size != file["size"]:
                raise OSError
            with path.open("rb") as fp:
                fp.read(1)
        except OSError:
            raise TransferError(
                "WAIT_FILES", f"等待读取完整文件：{remote} → {path}"
            ) from None
        assets.append(
            {
                "path": str(path),
                "relative": name,
                "size": file["size"],
                "release": transfer["title"],
                "transfer_id": transfer["id"],
                "index": file.get("index"),
                "tier": transfer.get("tier") or "unknown",
            }
        )
    return assets
