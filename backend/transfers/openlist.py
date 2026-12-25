"""OpenList is the sole control plane for 115 cloud downloads."""

import json
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter

from .torrents import TransferError, magnet_payload
from .transport import base_url, origin

# OpenList's cookie-based 115 driver. The name is both the storage provider and the offline
# tool. Its file links are bound to the User-Agent that asked for them, so fs/get and the
# download must send the same UA.
TOOL = "115 Cloud"
TASK = "task/offline_download/"
UA = "HoshiArchive/1.0"
_LOCK = threading.Lock()
_CONFIG_LOCK = threading.Lock()
_CONFIG_CACHE: dict[str, tuple[tuple[int, int, int, int], dict]] = {}
_HTTP_LOCK = threading.Lock()
_HTTP_SESSION: requests.Session | None = None


def _api_session() -> requests.Session:
    global _HTTP_SESSION
    with _HTTP_LOCK:
        if _HTTP_SESSION is None:
            session = requests.Session()
            session.trust_env = False
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _HTTP_SESSION = session
        return _HTTP_SESSION


def fail(message, code="CLOUD115", status=409, *, field=None):
    raise TransferError(code, message, status, field=field)


def retry():
    fail("OpenList 或 115 暂时不可用，请检查连接及请求限制", "CLOUD_RETRY", 502, field="url")


def read(root):
    path = Path(root) / "openlist.json"
    key = str(path)
    try:
        st = path.stat()
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        with _CONFIG_LOCK:
            cached = _CONFIG_CACHE.get(key)
            if cached is not None and cached[0] == sig:
                return dict(cached[1])
        data = json.loads(path.read_text(encoding="utf-8"))
        if not all(
            isinstance(data.get(k), str) and data[k] for k in ("id", "url", "token", "folder")
        ):
            raise ValueError
        with _CONFIG_LOCK:
            _CONFIG_CACHE[key] = (sig, dict(data))
            if len(_CONFIG_CACHE) > 16:
                _CONFIG_CACHE.pop(next(iter(_CONFIG_CACHE)))
        return data
    except FileNotFoundError:
        with _CONFIG_LOCK:
            _CONFIG_CACHE.pop(key, None)
        return {}
    except (ValueError, AttributeError, OSError):
        fail("无法读取 OpenList 连接配置，请检查状态目录", field="url")


def _save(root, config):
    # A separate, private file keeps the token out of settings, backups and job records.
    with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False, encoding="utf-8") as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(json.dumps(config), encoding="utf-8")
        target = Path(root) / "openlist.json"
        os.replace(tmp, target)
        with _CONFIG_LOCK:
            _CONFIG_CACHE.pop(str(target), None)
    finally:
        tmp.unlink(missing_ok=True)


def public(config):
    if not config:
        return {"connected": False}
    return {"connected": True, "url": config["url"], "folder": config["folder"]}


def _configuration(body, saved):
    for key in ("url", "folder", "token"):
        if not isinstance(body.get(key, ""), str):
            fail("请填写 OpenList 地址、目录和令牌", status=422, field=key)
    url = body.get("url", "").strip()
    folder = body.get("folder", "").strip()
    if folder != "/":
        folder = folder.rstrip("/")
    token = body.get("token", "").strip()
    try:
        url = base_url(url, "url")
        parts = urlsplit(url)
        if (
            parts.port == 0
            or "@" in parts.netloc
            or re.search(r"[\\\s\x00-\x1f]", url)
            or ".." in unquote(parts.path).split("/")
        ):
            raise ValueError
    except (ValueError, TransferError):
        fail("请填写有效的 OpenList 服务地址，不含账号、密码或查询参数", field="url")
    if (
        not folder.startswith("/")
        or re.search(r"[\\\x00-\x1f]", folder)
        or (folder != "/" and any(p in ("", ".", "..") for p in folder[1:].split("/")))
    ):
        fail("请填写以 / 开头的 OpenList 目录路径", field="folder")
    if not token and saved.get("url") == url:
        token = saved["token"]
    if not re.fullmatch(r"[!-~]+", token):
        fail("请填写 OpenList 令牌，更换服务地址后需重新输入", field="token")
    config = {"url": url, "token": token, "folder": folder}
    if all(saved.get(k) == v for k, v in config.items()):
        return saved
    return {**config, "id": secrets.token_hex(16)}


def configure(root, body, *, save):
    previous = read(root)
    config = _configuration(body, previous)
    Client(config).test()
    if save:
        with _LOCK:
            if read(root) != previous:
                fail("OpenList 配置已更新，请刷新后重试", field="url")
            _save(root, config)
    return public(config)


def disconnect(root):
    target = Path(root) / "openlist.json"
    with _LOCK:
        target.unlink(missing_ok=True)
        with _CONFIG_LOCK:
            _CONFIG_CACHE.pop(str(target), None)
    return public({})


def _request(url, method, **kwargs):
    try:
        session = _api_session()
        with session.request(
            method, url, timeout=(6, 25), allow_redirects=False, **kwargs
        ) as response:
            if response.status_code == 200:
                return response.json()
            return {"code": response.status_code}
    except (requests.RequestException, ValueError):
        retry()


def _sha1(item):
    info = item.get("hash_info") or item.get("hashinfo") or {}
    if isinstance(info, str):
        info = json.loads(info)
    for key, value in info.items():
        if key.lower().replace("-", "") == "sha1" and re.fullmatch(r"[a-fA-F0-9]{40}", value):
            return value.lower()
    fail(f"OpenList 未返回 SHA-1，请确认目录使用 {TOOL} 驱动")


def _magnet(job):
    return "magnet:?xt=urn:btih:" + job["btih"]


def _matches(job, task):
    # OpenList shows the full storage path, including an optional user base directory.
    name = task.get("name") or ""
    return (
        name.startswith(f"download {_magnet(job)} to (")
        and name.endswith(job["folder"] + ")")
        and bool(task.get("id"))
    )


def _same_hash(job, name):
    # 其他下载可能在磁力里带了文件名、Tracker，或用了 Base32。
    url = name.removeprefix("download ").partition(" to (")[0]
    try:
        return job["btih"] in magnet_payload(url).hashes
    except TransferError:
        return False


def _active(task):
    if not isinstance(task, dict) or not isinstance(task.get("name"), str) or not task.get("id"):
        retry()
    if not isinstance(task.get("state"), int):
        retry()
    return task["state"] not in (2, 4, 7)  # 完成、已取消、失败


class Client:
    def __init__(self, config):
        self.url = config["url"]
        self.token = config["token"]
        self.folder = config["folder"]

    def _call(self, route, *, method="POST", **kwargs):
        reply = _request(
            self.url + "/api/" + route,
            method,
            headers={"Authorization": self.token, "User-Agent": UA},
            **kwargs,
        )
        if not isinstance(reply, dict):
            retry()
        code = reply.get("code")
        if code == 200:
            return reply.get("data")
        if code in (401, 403):
            fail("OpenList 拒绝访问，请核对令牌、目录写入和离线下载权限", field="token")
        if code == 404 and route == TASK + "info":
            return None
        if code in (429, 502, 503, 504):
            retry()
        # Never relay upstream errors: they can contain private paths, URLs or tokens.
        fail(f"OpenList 请求失败（{route}），请检查挂载、权限和服务版本", field="url")

    def test(self):
        data = self._call("fs/get", json={"path": self.folder})
        if not data["is_dir"] or data.get("provider") != TOOL:
            fail(f"请选择 OpenList 中已存在的 {TOOL} 目录", field="folder")
        next(self.entries(self.folder), None)
        tools = self._call(
            "public/offline_download_tools", method="GET", params={"path": self.folder}
        )
        if TOOL not in (tools or []):
            fail(f"请在 OpenList 离线下载设置中把 115 临时目录设为 {TOOL} 挂载下的目录", field="folder")
        self._call(TASK + "undone", method="GET")

    def prepare(self, job):
        folder = job["folder"]
        self._call("fs/mkdir", json={"path": folder})
        if next(self.entries(folder), None) is not None:
            fail("OpenList 任务目录已有文件，请先核对原任务，避免重复下载")

    def submit(self, job):
        data = self._call(
            "fs/add_offline_download",
            json={
                "urls": [_magnet(job)],
                "path": job["folder"],
                "tool": TOOL,
                "delete_policy": "delete_never",
            },
        )
        tasks = (data or {}).get("tasks") or []
        if not tasks:
            return None
        if len(tasks) != 1 or not _matches(job, tasks[0]):
            fail("OpenList 返回的任务与磁力或保存目录不一致")
        return tasks[0]

    def find(self, job):
        if job["remote_id"]:
            task = self._call(TASK + "info", params={"tid": job["remote_id"]})
            if task is not None:
                if task.get("id") != job["remote_id"] or not _matches(job, task):
                    fail("OpenList 任务标识、磁力或保存目录已变化")
                return task
        # A submitted request may have timed out before we received the task ID.
        for group in ("undone", "done"):
            tasks = self._call(TASK + group, method="GET") or []
            matches = [t for t in tasks if _matches(job, t) and int(t["state"]) not in (4, 7)]
            if len(matches) > 1:
                fail("OpenList 存在重复任务，请先核对云端目录")
            if matches:
                return matches[0]
        return None

    def cancellation_target(self, job):
        """返回可取消的唯一任务。115 按哈希取消，另有同一磁力时即使目录不同也不能动。"""
        active = self._call(TASK + "undone", method="GET") or []
        if not isinstance(active, list):
            retry()
        remote_id = job["remote_id"]
        matches = [
            task for task in active
            if _active(task) and (task["id"] == remote_id or _same_hash(job, task["name"]))
        ]
        if not matches and remote_id:
            task = self._call(TASK + "info", params={"tid": remote_id})
            if task is not None and _active(task):
                matches.append(task)
        if not matches:
            return None
        task = matches[0]
        if (
            len(matches) != 1 or not _matches(job, task)
            or (remote_id and task["id"] != remote_id)
        ):
            fail("无法确认 115 下载是否由本片单独占", "CLOUD_CONFLICT")
        return task

    def cancel_download(self, task):
        params = {"tid": task["id"]}
        if task["state"] != 3:  # 取消中
            self._call(TASK + "cancel", params=params)
        current = self._call(TASK + "info", params=params)
        if current is not None and _active(current):
            fail("OpenList 正在取消云下载，片库会自动复核", "DELETE_PENDING")

    def entries(self, folder):
        count = 0
        for page in range(1, 502):
            data = self._call(
                "fs/list",
                json={"path": folder, "page": page, "per_page": 200, "refresh": page == 1},
            )
            if data.get("provider") != TOOL:
                fail(f"OpenList 下载目录已不在 {TOOL} 挂载下")
            items = data.get("content") or []
            count += len(items)
            if count > int(data["total"]) or (not items and count != int(data["total"])):
                retry()
            yield from items
            if count == int(data["total"]):
                return
        fail("OpenList 目录文件过多")

    def manifest(self, folder, task):
        files, visited = [], set()

        def walk(prefix):
            for item in self.entries(folder + prefix):
                name = item["name"]
                if (
                    not name
                    or name in (".", "..")
                    or name.rstrip(" .") != name
                    or re.search(r"[/\\:\x00-\x1f]", name)
                ):
                    fail("OpenList 文件名包含不安全的路径")
                path = prefix + "/" + name
                if path.casefold() in visited or len(visited) >= 30000 or path.count("/") > 32:
                    fail("OpenList 目录存在重名文件或嵌套过深")
                visited.add(path.casefold())
                if item["is_dir"]:
                    walk(path)
                else:
                    size = int(item["size"])
                    if size < 0:
                        fail("OpenList 文件大小无效")
                    files.append({"name": path[1:], "size": size, "sha1": _sha1(item)})

        walk("")
        size = sum(f["size"] for f in files)
        expected = int(task.get("total_bytes") or 0)
        if not size or (expected > 0 and size < expected):
            retry()  # A recently completed cloud directory may not be visible yet.
        if expected > 0 and size != expected:
            fail("OpenList 文件清单与云任务大小不一致")
        return files

    def download_url(self, folder, item):
        data = self._call("fs/get", json={"path": folder + "/" + item["name"]})
        if (
            data.get("provider") != TOOL
            or data["is_dir"]
            or int(data["size"]) != item["size"]
            or _sha1(data) != item["sha1"]
        ):
            fail("OpenList 云端文件已经变化，已停止回传")
        if not data.get("raw_url"):
            retry()
        return urljoin(self.url + "/", data["raw_url"])


def stream(url, offset, size, *, base="", baidu=False):
    """No Authorization header, credentials or cookies forwarded to a download host."""
    headers = {"User-Agent": "pan.baidu.com" if baidu else UA, "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    with requests.Session() as session:
        session.trust_env = False
        for _ in range(5):
            parts = urlsplit(url)
            if parts.username is not None or parts.password is not None or "\\" in url:
                fail("下载地址无效")
            local = (
                base
                and origin(url) == origin(base)
                and parts.path.startswith(
                    tuple(urlsplit(base).path + prefix for prefix in ("/p/", "/d/"))
                )
                and ".." not in unquote(parts.path).split("/")
            )
            if not local and parts.scheme == "http" and parts.port in (None, 80):
                url = parts._replace(
                    scheme="https", netloc=parts.netloc.removesuffix(":80")
                ).geturl()
                parts = urlsplit(url)
            if not local and (
                parts.scheme != "https"
                or parts.port not in (None, 443)
                # Current direct links point at cdnfhnfile.115cdn.net.
                or not (parts.hostname or "").endswith(
                    (".baidupcs.com", ".baidu.com", ".bcebos.com") if baidu else (".115.com", ".115cdn.net", ".115cdn.com", ".anxia.com")
                )
            ):
                if baidu:
                    fail("百度下载地址不受信任，请启用 OpenList 本地代理")
                fail("请使用同一 OpenList 服务的代理下载地址或受信任的 115 HTTPS 下载地址")
            with session.get(
                url, stream=True, headers=headers, allow_redirects=False, timeout=(8, 30)
            ) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status_code == 206:
                    if response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}":
                        fail("115 断点续传范围不匹配")
                elif response.status_code == 200:
                    if offset:
                        yield None  # Server ignored Range. Restart instead of appending.
                else:
                    retry()
                yield from response.iter_content(1024 * 1024)
                return
    retry()
