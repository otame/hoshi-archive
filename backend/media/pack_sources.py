"""Read public subtitle package listings without fetching their contents."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from . import network, rar
from .core import MediaError
from .season_subtitles import pack_script, title_matches, title_terms

REPO = "https://github.com/Nekomoekissaten-SUB/Nekomoekissaten-Storage"
GROUP_PAGE = REPO + "/releases/tag/subtitle_pkg"
GROUP_ASSETS = REPO + "/releases/expanded_assets/subtitle_pkg"
GROUP_PREFIX = REPO + "/releases/download/subtitle_pkg/"
GROUP_HOSTS = {
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
}
EXTENSIONS = {".zip", ".7z", ".rar"}


def forum_packages(folder, collection, post=None):
    if post:
        post = network._public(post, {"bbs.acgrip.com"})
        listing = {"items": [{"url": post}], "issues": []}
    else:
        listing = network.search_forum(folder, collection)
    packs = []
    issues = list(listing["issues"])
    addresses = list(dict.fromkeys(ref["url"] for ref in listing["items"]))[:12]

    def attachments(address):
        try:
            detail = network._once(
                folder,
                {"id": "__forum__"},
                "post:" + network.token(address),
                lambda: network._forum_post(address),
                ttl=600,
            )
        except (MediaError, ValueError) as exc:
            return [], [network._issue(exc, post=address)]
        return [
            {**item, "post": address, "title": detail["title"], "source": "vcb"}
            for item in detail["items"]
            if PurePosixPath(item["label"]).suffix.lower() in EXTENSIONS
        ], []

    with ThreadPoolExecutor(max_workers=3) as executor:
        calls = [
            executor.submit(copy_context().run, attachments, url) for url in addresses
        ]
        for call in calls:
            choices, errors = call.result()
            packs.extend(choices)
            issues.extend(errors)
    packs.sort(key=lambda item: (not item["supported"], item["priority"]))
    return {"items": packs, "issues": issues}


def group_index(folder):
    def scan():
        html = network._read(GROUP_ASSETS, {"github.com"}, 8 * 1024**2)
        doc = BeautifulSoup(html, "html.parser")
        links = {}
        for anchor in doc.select("a[href]"):
            address = urljoin(REPO, anchor["href"])
            if not address.startswith(GROUP_PREFIX):
                continue
            name = unquote(PurePosixPath(urlsplit(address).path).name)
            if PurePosixPath(name).suffix.lower() in EXTENSIONS:
                links[address] = name
        if not links:
            raise MediaError(
                "SUBTITLE_INDEX",
                "喵萌奶茶屋的公开压缩包目录暂未返回文件，可查看发布页或稍后重试",
            )
        return links

    return network._once(
        folder, {"id": "__public_subtitle_index__"}, "nekomoe-release", scan, ttl=21600
    )


def group_packages(folder, collection):
    terms = title_terms(collection["work"])
    items = [
        {
            "source": "nekomoe",
            "url": address,
            "post": GROUP_PAGE,
            "title": "喵萌奶茶屋 · 官方字幕包",
            "label": name,
            "supported": not name.lower().endswith(".rar") or rar.available(),
            "script": pack_script(name),
        }
        for address, name in group_index(folder).items()
        if title_matches(terms, name)
    ]
    items.sort(
        key=lambda item: (
            not item["supported"],
            "bd" not in item["label"].lower(),
            item["label"],
        )
    )
    return {"items": items, "issues": []}


def get_package(folder, staged, source, post, address):
    if source == "vcb":
        # Read the post again to refresh the signed Discuz attachment URL.
        detail = network._forum_post(network._public(post, {"bbs.acgrip.com"}))
        wanted = network._attachment_identity(address)
        item = next(
            (
                i
                for i in detail["items"]
                if network._attachment_identity(i["url"]) == wanted
            ),
            None,
        )
        if not item:
            raise MediaError("FORUM_ATTACHMENT", "原帖的附件已变更，请刷新搜索结果")
        return item["label"], network._fetch_listed(
            folder, staged, post, detail["title"], item
        )
    packages = group_index(folder) if source == "nekomoe" else {}
    if address not in packages:
        raise MediaError("SUBTITLE_SOURCE", "请从公开字幕包列表选择有效来源")
    name = packages[address]
    if name.lower().endswith(".rar") and not rar.available():
        raise MediaError(
            "SUBTITLE_ARCHIVE_UNSUPPORTED",
            "未安装 RAR 解压组件，请手动解压后上传为 ZIP",
        )

    def fetch():
        raw = network._read(address, GROUP_HOSTS, 96 * 1024**2, "attachment")
        return network.import_subtitles(
            folder,
            staged,
            name,
            raw,
            "nekomoe",
            {
                "post": GROUP_PAGE,
                "attribution": "喵萌奶茶屋",
                "package_script": pack_script(name),
            },
        )

    result = network._once(
        folder, staged, "group-package:" + network.token(address), fetch
    )
    return name, result
