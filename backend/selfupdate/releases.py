"""访问 GitHub Release。地址全部由版本号拼出，不接受外部传入的 URL。

api.github.com 有每小时 60 次的匿名限额：发行列表带 ETag 询问，没有变化时不计入限额。
下载会从 github.com 跳转到 GitHub 的对象存储，只跟随到下面列出的域名；设置了镜像前缀时由镜像
代为下载，跳转目标不限，但仍须是 HTTPS。内容是否可信只取决于清单签名和 SHA-256。
"""

import http.client
import json
from email.message import Message
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .. import USER_AGENT
from ..settings import proxy_address
from .layout import version_key

REPO = "otame/hoshi-archive"
API = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
PAGE = f"https://github.com/{REPO}/releases"
HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
TIMEOUT = 20
MAX_API = 8 * 1024**2


class ReleaseError(Exception):
    """读不到发行信息或更新包；消息直接给用户看。"""


class _Redirects(HTTPRedirectHandler):
    def __init__(self, mirrored):
        self.mirrored = mirrored

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or not (self.mirrored or target.hostname in HOSTS):
            raise ReleaseError("下载被重定向到了意料之外的地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, config, headers=None, *, mirrored=False):
    """打开一个 HTTPS 地址，按「使用代理的服务」里的 GitHub 开关决定是否走代理。"""
    address = proxy_address(config) if "github" in (config.get("proxy_services") or ()) else ""
    opener = build_opener(
        ProxyHandler({"https": address} if address else {}), _Redirects(mirrored)
    )
    request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return opener.open(request, timeout=TIMEOUT)


def _explain(exc):
    if isinstance(exc, HTTPError):
        exc.close()
        if exc.code in (403, 429):
            return "GitHub 暂时限制了访问频率，请稍后再试"
        if exc.code == 404:
            return "没有找到对应的发行文件"
        return f"GitHub 返回了错误（{exc.code}）"
    return "连接不上 GitHub，请检查网络、代理或下载镜像设置"


def fetch_releases(config, etag=None):
    """读发行列表，返回 (列表, ETag)；和上次相同时列表为 None。"""
    headers = {"Accept": "application/vnd.github+json"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        with open_url(API, config, headers) as response:
            raw = response.read(MAX_API + 1)
            fresh = (response.headers or Message()).get("ETag")
    except HTTPError as exc:
        if exc.code == 304:
            exc.close()
            return None, etag
        raise ReleaseError(_explain(exc)) from None
    except (OSError, http.client.HTTPException) as exc:
        raise ReleaseError(_explain(exc)) from None
    try:
        rows = json.loads(raw) if len(raw) <= MAX_API else None
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        raise ReleaseError("GitHub 返回的发行列表格式有误")
    return [row for row in map(_release, rows) if row], fresh


def _release(row):
    """只留用得到的字段；草稿和标签不是版本号的发行跳过。"""
    if not isinstance(row, dict) or row.get("draft"):
        return None
    version = str(row.get("tag_name") or "").removeprefix("v")
    try:
        version_key(version)
    except ValueError:
        return None
    return {
        "version": version,
        "prerelease": bool(row.get("prerelease")) or "-" in version,
        "published_at": str(row.get("published_at") or ""),
        "notes": str(row.get("body") or "")[:20000],
        "assets": [
            str(a.get("name")) for a in row.get("assets") or () if isinstance(a, dict)
        ],
    }


def release_page(version):
    return f"{PAGE}/tag/v{version}"


def asset_url(version, name, mirror=""):
    version_key(version)
    url = f"{PAGE}/download/v{version}/{name}"
    return f"{mirror.rstrip('/')}/{url}" if mirror else url


def read_asset(version, name, config, limit):
    """读一个小文件（清单和签名）。"""
    mirror = config.get("update_mirror") or ""
    try:
        with open_url(asset_url(version, name, mirror), config, mirrored=bool(mirror)) as response:
            raw = response.read(limit + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise ReleaseError(_explain(exc)) from None
    if len(raw) > limit:
        raise ReleaseError(f"{name} 超过大小限制")
    return raw


def stream_asset(version, name, config):
    """逐块读一个更新包；大小和哈希由调用方核对。"""
    mirror = config.get("update_mirror") or ""
    try:
        with open_url(asset_url(version, name, mirror), config, mirrored=bool(mirror)) as response:
            while chunk := response.read(1 << 18):
                yield chunk
    except (OSError, http.client.HTTPException) as exc:
        raise ReleaseError(_explain(exc)) from None
