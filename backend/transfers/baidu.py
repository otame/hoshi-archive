"""百度网盘。只向受限挂载读取文件，远程写入只在用户明确提交时执行一次。"""

import hashlib
import os
import re
import subprocess
import threading
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from . import openlist
from .torrents import TransferError, magnet_payload
from .transport import base_url

PCS_LOCK = threading.RLock()
SHARE = re.compile(r"https://pan\.baidu\.com/s/[a-zA-Z0-9_-]+(?:\?pwd=([a-zA-Z0-9]{4}))?")
SUBS = {".ass", ".ssa", ".srt", ".zip", ".7z", ".rar"}
MEDIA = SUBS | {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".webm", ".mov",
                ".mka", ".flac", ".aac", ".ac3", ".dts", ".m4a", ".sup", ".ttf", ".otf", ".ttc"}


def fail(message):
    raise TransferError("BAIDU", message, 409)


def path_parts(value):
    if not value:
        return []
    parts = value.split("/")
    if len(parts) > 32 or any(
        not name or name.rstrip(" .") != name or re.search(r"[\\:\x00-\x1f]", name)
        for name in parts
    ):
        fail("无效的网盘路径")
    return parts


def mount(value):
    if not value.startswith("/") or not path_parts(value[1:]):
        fail("请配置百度网盘专用目录")
    return value


CONFIG_LOCK = threading.Lock()


def connection(root):
    if os.getenv("ANIMEBD_BAIDU_MOUNT"):
        url = os.getenv("ANIMEBD_BAIDU_URL")
        token = os.getenv("ANIMEBD_BAIDU_TOKEN")
        if not url and not token:
            saved = openlist.read(root)
            return {**saved, "folder": os.environ["ANIMEBD_BAIDU_MOUNT"], "uses_115": True}
        return {"url": url, "token": token, "folder": os.environ["ANIMEBD_BAIDU_MOUNT"]}
    return openlist.read(Path(root) / "baidu-connection")


def public_connection(root):
    config = connection(root)
    managed = bool(os.getenv("ANIMEBD_BAIDU_MOUNT"))
    status = {"managed": managed}
    if config.get("uses_115"):
        status["uses_115"] = True
    if managed:
        try:
            Disk(root, config)
        except TransferError:
            return {**status, "connected": False, "folder": config["folder"]}
    return {**status, **openlist.public(config)}


def configure(root, body, *, save=True):
    if os.getenv("ANIMEBD_BAIDU_MOUNT"):
        fail("连接由服务端环境变量管理")
    directory = Path(root) / "baidu-connection"
    if body is None:
        with CONFIG_LOCK:
            return {"managed": False, **openlist.disconnect(directory)}
    previous = openlist.read(directory)
    try:
        config = openlist._configuration(body, previous)
        disk = Disk(root, config)
    except TransferError as exc:
        field = "baidu_" + (exc.field or "folder")
        raise TransferError("BAIDU", exc.message, exc.status, field=field) from None
    disk.query("list", "", page=1, per_page=1, refresh=True)
    if save:
        with CONFIG_LOCK:
            if openlist.read(directory) != previous:
                fail("百度连接已更新，请刷新后重试")
            directory.mkdir(mode=0o700, exist_ok=True)
            openlist._save(directory, config)
    return {"managed": False, **openlist.public(config)}


class Disk(openlist.Client):
    def __init__(self, root, config=None):
        config = config or connection(root)
        folder = mount(config.get("folder", ""))
        url, token = config.get("url"), config.get("token")
        if not url or not token or not re.fullmatch(r"[!-~]+", token):
            fail("请配置百度网盘的 OpenList 地址和令牌")
        super().__init__({"url": base_url(url, "url"), "token": token, "folder": folder})
        self.identity = hashlib.sha256(f"{self.url}\n{folder}\n{token}".encode()).hexdigest()

    def query(self, route, path, **params):
        path_parts(path)
        try:
            data = self._call("fs/" + route, json={
                "path": self.folder + ("/" + path if path else ""), **params,
            })
        except TransferError as exc:
            raise TransferError(
                "BAIDU", "OpenList 请求失败，请检查百度网盘挂载、令牌和目录权限",
                field="baidu_" + (exc.field or "folder"),
            ) from None
        if not isinstance(data, dict) or data.get("provider") != "BaiduNetdisk":
            raise TransferError("BAIDU", "请选择 OpenList 的 BaiduNetdisk 挂载", field="baidu_folder")
        return data

    def entries(self, path):
        items = []
        seen = set()
        for page in range(1, 151):
            data = self.query("list", path, page=page, per_page=200, refresh=page == 1)
            chunk = data.get("content") or []
            for row in chunk:
                name = row["name"]
                if len(path_parts(name)) != 1 or name.casefold() in seen:
                    fail("网盘目录包含不安全或重复的文件名")
                seen.add(name.casefold())
                items.append({"name": name, "is_dir": row["is_dir"], "size": int(row["size"]),
                              "modified": row.get("modified")})
            if len(items) == int(data["total"]):
                return items
            if not chunk:
                break
        fail("目录过大或读取期间发生变化，请缩小范围后重试")

    def files(self, path, single, subtitles):
        pending = [] if single else [path]
        if single:
            data = self.query("get", path)
            if data["is_dir"]:
                fail("请选择文件")
            yield path, int(data["size"]), data.get("modified")
        count = 0
        while pending:
            parent = pending.pop()
            for row in self.entries(parent):
                count += 1
                if count > 30000:
                    fail("请缩小导入目录范围")
                item = parent + "/" + row["name"]
                if row["is_dir"]:
                    pending.append(item)
                elif PurePosixPath(item).suffix.lower() in (SUBS if subtitles else MEDIA):
                    yield item, row["size"], row["modified"]

    def fetch(self, path, size, modified, output, active, *, offset=0):
        def check():
            data = self.query("get", path)
            if data["is_dir"] or int(data["size"]) != size or data.get("modified") != modified:
                fail("云端文件发生变化，请稍后重试")
            return data

        url = check().get("raw_url")
        if not url or size <= 0:
            fail("无法获取百度网盘下载地址或文件为空")
        total = max(0, int(offset))
        for chunk in openlist.stream(
            urljoin(self.url + "/", url), total, size, base=self.url, baidu=True
        ):
            if chunk is None:
                output.seek(0)
                output.truncate(0)
                total = 0
                continue
            total += len(chunk)
            if total > size or not active():
                fail("下载中止或文件大小异常")
            output.write(chunk)
        if total != size:
            fail("文件未下载完整")
        check()


def forum_share(address, config):
    from ..media import network

    if not re.fullmatch(r"https://bbs\.acgrip\.com/(?:thread-\d+(?:-\d+)*\.html|forum\.php\?mod=viewthread&tid=\d+(?:&page=\d+)?)", address):
        fail("请输入 VCB 字幕论坛公开主题帖地址")
    with network.online_routes(config):
        doc = BeautifulSoup(network._read(address, {"bbs.acgrip.com"}, 3 * 1024**2), "html.parser")
    post = doc.select_one(".t_f")
    if not post:
        fail("无法读取公开首帖")
    body = post.get_text(" ", strip=True)
    links = [a["href"] for a in post.select("a[href]")] + [m[0] for m in SHARE.finditer(body)]
    found = {s.split("?")[0]: s for s in reversed(links) if SHARE.fullmatch(s)}
    if len(found) != 1:
        fail("未找到唯一的百度分享，请直接粘贴字幕分享链接")
    codes = set(re.findall(r"(?:提取码|访问码)\s*[:：]?\s*([a-zA-Z0-9]{4})\b", body))
    return next(iter(found.values())), next(iter(codes)) if len(codes) == 1 else ""


def command(*args):
    try:
        result = subprocess.run(
            [os.environ["ANIMEBD_BAIDU_PCS"], *args], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=60, text=True, errors="replace",
            env={k: v for k, v in os.environ.items() if not k.startswith("ANIMEBD_")},
        )
    except (OSError, subprocess.TimeoutExpired):
        fail("无法运行 BaiduPCS-Go 或命令超时，请先核对网盘任务")
    if result.returncode:
        fail("BaiduPCS-Go 执行失败，请检查登录状态和网盘任务")
    return result.stdout


def public_magnet(source, public):
    if not public:
        fail("请确认这是公开磁力链接")
    hashes = [h for h in magnet_payload(source).hashes if len(h) == 40]
    if len(hashes) != 1:
        fail("仅支持包含唯一 BT v1 标识的公开磁力")
    return "magnet:?xt=urn:btih:" + hashes[0]


def submit(source, code, public, ident):
    if not os.getenv("ANIMEBD_BAIDU_PCS"):
        fail("请先配置独立登录的 BaiduPCS-Go")
    folder = mount(os.getenv("ANIMEBD_BAIDU_PCS_ROOT", "")) + "/" + ident
    if source.startswith("magnet:"):
        args = ["offlinedl", "add", "-path=" + folder, public_magnet(source, public)]
        success = "添加离线任务成功"
    else:
        match = SHARE.fullmatch(source)
        if not match or (code and not re.fullmatch("[a-zA-Z0-9]{4}", code)):
            fail("请输入百度分享链接和正确的提取码")
        code = code or match[1]
        args = ["transfer", source.split("?")[0]] + ([code] if code else [])
        success = "成功, 保存了"
    with PCS_LOCK:
        if "创建目录成功:" not in command("mkdir", folder):
            fail("创建百度任务目录失败，请检查登录和保存路径")
        if args[0] == "transfer" and "改变工作目录: " + folder not in command("cd", folder):
            fail("无法切换百度任务目录")
        if success not in command(*args):
            fail("百度未确认提交成功，请检查网盘记录、提取码和账号权限")
