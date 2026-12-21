"""Search U2 with the linked session. Resolve private links only at download time."""

import re
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..settings_ui import settings_path
from . import u2_auth
from .sources import U2_REFERENCE, integer, make_item, size_bytes, source_http, timestamp
from .torrents import TransferError
from .transport import base_url, origin


def connection(root, config, reference=""):
    """Old Prowlarr links and results from another binding must never use this session."""
    direct = config.get("u2_mode") == "direct"
    saved = u2_auth.read(root) if direct else {}
    if reference:
        match = U2_REFERENCE.fullmatch(reference)
        if direct != bool(match) or (match and match[1] != saved.get("id")):
            raise TransferError("CONFIG_CHANGED", "U2 连接已变更，请重新搜索", 409)
    if direct and not saved:
        raise TransferError(
            "CONFIG_REQUIRED", f"请在{settings_path('u2_mode')}登录 U2，也可以上传原始种子",
            field="u2_mode",
        )
    return saved


def _params(href, path):
    """Extract query parameters only for the expected HTTPS site and endpoint."""
    try:
        url = urlsplit(urljoin(u2_auth.BASE + path, href))
        if url.scheme != "https" or url.netloc != urlsplit(u2_auth.BASE).netloc or url.path != path:
            return {}
        pairs = parse_qsl(url.query, keep_blank_values=True, max_num_fields=64)
        params = dict(pairs)
        return params if len(pairs) == len(params) else {}
    except ValueError:
        return {}


def _published(cell):
    date = cell.select_one("time[title], span[title]")
    value = date["title"] if date else cell.get_text(" ", strip=True)
    match = re.search(r"(\d{4}-\d{2}-\d{2})\s*(\d{2}:\d{2}:\d{2})", value)
    return timestamp(f"{match[1]}T{match[2]}+08:00") if match else None


def query(saved, term, page, config):
    body = u2_auth.get(
        saved, "/torrents.php", config,
        params={
            "search": term, "page": page, "search_area": 0, "search_mode": 0,
            "incldead": 0, "sort": 4, "type": "desc", "notnewword": 1,
        },
    )
    soup = BeautifulSoup(body.decode("utf-8", "replace"), "html.parser")
    table = soup.select_one("table.torrents")
    if table is None:
        if re.search(
            r"没有.{0,12}(?:种子|资源|结果)|沒有.{0,12}(?:種子|資源|結果)|nothing found|no torrents found",
            soup.get_text(" ", strip=True), re.I,
        ):
            return [], False
        raise TransferError("PARSE_FAILED", "无法识别 U2 搜索页面，请检查登录状态", 502)
    items = []
    # The second column contains a nested table with the actual release title.
    for row in table.select(":scope > tr, :scope > tbody > tr"):
        cells = row.find_all("td", recursive=False)
        link = row.select_one("table.torrentname a[href*='details.php']")
        if not link:
            continue
        tid = _params(link["href"], "/details.php").get("id", "")
        title = link.get_text().strip() or link.get("title", "")
        item = make_item(
            "u2", title, "", f"u2:{saved['id']}:{tid}",
            published=_published(cells[3]) if len(cells) > 3 else None,
            size=size_bytes(cells[4].get_text(strip=True), binary=True) if len(cells) > 4 else None,
            seeds=integer(cells[5].get_text(strip=True)) if len(cells) > 5 else None,
            config={"u2_mode": "direct"},
        )
        if item:
            items.append(item)
    if not items and table.select_one("table.torrentname"):
        raise TransferError("PARSE_FAILED", "无法识别 U2 片源，请检查站点页面", 502)
    more = any(
        _params(link["href"], "/torrents.php").get("page") == str(page + 1)
        for link in soup.select("a[href*='page=']")
    )
    return items, more


def download(root, config, reference):
    saved = connection(root, config, reference)
    if not saved:
        if not config.get("prowlarr_key") or origin(reference) != origin(
            base_url(config.get("prowlarr_url"), "prowlarr_url")
        ):
            raise TransferError("CONFIG_CHANGED", "索引器连接已变更，请重新搜索", 409)
        return source_http("u2", config).get(reference, headers={"X-Api-Key": config["prowlarr_key"]})

    # Direct search stores only the verified reference, never the signed download URL.
    tid = reference.rsplit(":", 1)[-1]
    details = u2_auth.get(saved, "/details.php", config, params={"id": tid})
    page = BeautifulSoup(details.decode("utf-8", "replace"), "html.parser")
    for link in page.select("a[href*='download.php']"):
        params = _params(link["href"], "/download.php")
        if params.get("id") == tid:
            raw = u2_auth.get(saved, "/download.php", config, params=params)
            if u2_auth.read(root).get("id") != saved["id"]:
                raise TransferError("CONFIG_CHANGED", "U2 连接已变更，请重新搜索", 409)
            return raw
    raise TransferError("PARSE_FAILED", "U2 未提供该种子的下载链接，请检查下载权限", 502)
