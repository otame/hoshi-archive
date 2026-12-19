"""Read public subtitle package listings without fetching their contents."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..transfers.release_match import ORDER
from . import network
from .core import MediaError
from .pack_match import PackMatcher
from .season_subtitles import pack_script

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


def forum_packages(folder, collection, post=None, *, keyword=""):
    matcher = PackMatcher(collection, keyword)
    if post:
        post = network._public(post, {"bbs.acgrip.com"})
        listing = {"items": [{"url": post}], "issues": []}
    else:
        listing = network.search_forum(folder, collection, matcher=matcher)
    packs = []
    issues = list(listing["issues"])
    titles = {ref["url"]: ref.get("label", "") for ref in listing["items"]}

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
        title = detail["title"] or titles[address]
        choices = []
        for item in detail["items"]:
            if PurePosixPath(item["label"]).suffix.lower() not in EXTENSIONS:
                continue
            level, reason = matcher.rank(title, item["label"])
            choices.append({
                **item, "post": address, "title": title, "source": "vcb",
                "match_level": level, "match_reason": reason,
            })
        return choices, []

    with ThreadPoolExecutor(max_workers=3) as executor:
        calls = [
            executor.submit(copy_context().run, attachments, url) for url in list(titles)[:12]
        ]
        for call in calls:
            choices, errors = call.result()
            packs.extend(choices)
            issues.extend(errors)
    packs.sort(key=lambda item: (ORDER[item["match_level"]], item["priority"]))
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


def group_packages(folder, collection, *, keyword=""):
    matcher = PackMatcher(collection, keyword)
    items = []
    for address, name in group_index(folder).items():
        if not matcher.related(name):
            continue
        level, reason = matcher.rank(PurePosixPath(name).stem)
        items.append({
            "source": "nekomoe",
            "url": address,
            "post": GROUP_PAGE,
            "title": "喵萌奶茶屋 · 官方字幕包",
            "label": name,
            "script": pack_script(name),
            "match_level": level,
            "match_reason": reason,
        })
    items.sort(key=lambda item: (
        ORDER[item["match_level"]], "bd" not in item["label"].lower(), item["label"]
    ))
    return {"items": items, "issues": []}


def get_package(folder, staged, source, post, address, password=""):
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
            folder, staged, post, detail["title"], item, password
        )
    packages = group_index(folder) if source == "nekomoe" else {}
    if address not in packages:
        raise MediaError("SUBTITLE_SOURCE", "请从公开字幕包列表选择有效来源")
    name = packages[address]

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
            password,
        )

    if password:
        return name, fetch()  # Never store a password, not even inside a cache key.
    result = network._once(
        folder, staged, "group-package:" + network.token(address), fetch
    )
    return name, result
