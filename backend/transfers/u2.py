"""Search U2 with the linked session. Resolve private links only at download time."""

import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit

from ..settings_ui import settings_path
from . import u2_auth
from .sources import U2_REFERENCE, integer, make_item, size_bytes, source_http, timestamp
from .torrents import TransferError
from .transport import base_url, origin

_EMPTY_RE = re.compile(
    r"没有.{0,12}(?:种子|资源|结果)|沒有.{0,12}(?:種子|資源|結果)|nothing found|no torrents found",
    re.I,
)
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*(\d{2}:\d{2}:\d{2})")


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


def _published_text(title_attr, text):
    value = title_attr or text
    match = _DATE_RE.search(value)
    return timestamp(f"{match[1]}T{match[2]}+08:00") if match else None


class _U2SearchParser(HTMLParser):
    """Single-pass streaming HTML parser for U2's `table.torrents` search page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found_table = False
        self.has_torrentname = False
        self.rows = []
        self.page_hrefs = []
        self.text_parts = []
        self._skip_text = 0
        self._table_depth = 0  # depth inside the matched table.torrents (1 = direct children)
        self._in_direct_row = False
        self._row_cells = []
        self._in_direct_cell = False
        self._cell_depth = 0
        self._cell_text = []
        self._cell_date_title = None
        self._tname_depth = 0
        self._row_link = None
        self._in_detail_link = False
        self._link_text = []

    def _finish_cell(self):
        if self._in_direct_cell:
            self._row_cells.append(
                (self._cell_date_title, "".join(self._cell_text))
            )
            self._in_direct_cell = False
            self._cell_depth = 0
            self._cell_text = []
            self._cell_date_title = None

    def _finish_row(self):
        self._finish_cell()
        if self._in_direct_row:
            self.rows.append((self._row_link, self._row_cells))
            self._in_direct_row = False
            self._row_cells = []
            self._row_link = None
            self._tname_depth = 0
            self._in_detail_link = False
            self._link_text = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if tag in ("script", "style"):
            self._skip_text += 1
        if tag == "a":
            href = attr_map.get("href") or ""
            if "page=" in href:
                self.page_hrefs.append(href)
            if (
                self._tname_depth > 0
                and self._row_link is None
                and "details.php" in href
            ):
                self._row_link = [href, attr_map.get("title") or "", ""]
                self._in_detail_link = True
                self._link_text = []
        if tag == "table":
            classes = (attr_map.get("class") or "").split()
            if self._table_depth == 0 and not self.found_table and "torrents" in classes:
                self.found_table = True
                self._table_depth = 1
                return
            if self._table_depth > 0:
                self._table_depth += 1
                if self._tname_depth > 0:
                    self._tname_depth += 1
                elif self._in_direct_row and "torrentname" in classes:
                    self.has_torrentname = True
                    self._tname_depth = 1
                if self._in_direct_cell:
                    self._cell_depth += 1
                return
        if self._table_depth == 1:
            if tag == "tr":
                self._finish_row()
                self._in_direct_row = True
                self._row_cells = []
                self._row_link = None
                return
            if tag == "td" and self._in_direct_row:
                self._finish_cell()
                self._in_direct_cell = True
                self._cell_depth = 1
                self._cell_text = []
                self._cell_date_title = None
                return
        if self._in_direct_cell:
            if tag in ("time", "span") and self._cell_date_title is None and attr_map.get("title"):
                self._cell_date_title = attr_map["title"]
            elif tag == "td":
                self._cell_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip_text > 0:
            self._skip_text -= 1
        if tag == "a" and self._in_detail_link:
            self._row_link[2] = "".join(self._link_text)
            self._in_detail_link = False
            self._link_text = []
        if tag == "table" and self._table_depth > 0:
            if self._tname_depth > 0:
                self._tname_depth -= 1
            if self._table_depth == 1:
                self._finish_row()
            elif self._in_direct_cell:
                self._cell_depth -= 1
            self._table_depth -= 1
            return
        if tag == "tr" and self._table_depth == 1 and self._in_direct_row:
            self._finish_row()
            return
        if tag == "td" and self._in_direct_cell:
            self._cell_depth -= 1
            if self._cell_depth <= 0:
                self._finish_cell()

    def handle_data(self, data):
        if not self._skip_text and not self.found_table:
            self.text_parts.append(data)
        if self._in_detail_link:
            self._link_text.append(data)
        if self._in_direct_cell:
            self._cell_text.append(data)


class _U2DownloadLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v and "download.php" in v:
                    self.hrefs.append(v)


def query(saved, term, page, config):
    body = u2_auth.get(
        saved, "/torrents.php", config,
        params={
            "search": term, "page": page, "search_area": 0, "search_mode": 0,
            "incldead": 0, "sort": 4, "type": "desc", "notnewword": 1,
        },
    )
    parser = _U2SearchParser()
    parser.feed(body.decode("utf-8", "replace"))
    parser.close()
    if not parser.found_table:
        if _EMPTY_RE.search(" ".join(parser.text_parts)):
            return [], False
        raise TransferError("PARSE_FAILED", "无法识别 U2 搜索页面，请检查登录状态", 502)
    items = []
    # The second column contains a nested table with the actual release title.
    for link, cells in parser.rows:
        if not link:
            continue
        href, link_title, link_text = link
        tid = _params(href, "/details.php").get("id", "")
        title = link_text.strip() or link_title
        item = make_item(
            "u2", title, "", f"u2:{saved['id']}:{tid}",
            published=_published_text(*cells[3]) if len(cells) > 3 else None,
            size=size_bytes(cells[4][1].strip(), binary=True) if len(cells) > 4 else None,
            seeds=integer(cells[5][1].strip()) if len(cells) > 5 else None,
            config={"u2_mode": "direct"},
        )
        if item:
            items.append(item)
    if not items and parser.has_torrentname:
        raise TransferError("PARSE_FAILED", "无法识别 U2 片源，请检查站点页面", 502)
    more = any(
        _params(href, "/torrents.php").get("page") == str(page + 1)
        for href in parser.page_hrefs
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
    parser = _U2DownloadLinkParser()
    parser.feed(details.decode("utf-8", "replace"))
    parser.close()
    for href in parser.hrefs:
        params = _params(href, "/download.php")
        if params.get("id") == tid:
            raw = u2_auth.get(saved, "/download.php", config, params=params)
            if u2_auth.read(root).get("id") != saved["id"]:
                raise TransferError("CONFIG_CHANGED", "U2 连接已变更，请重新搜索", 409)
            return raw
    raise TransferError("PARSE_FAILED", "U2 未提供该种子的下载链接，请检查下载权限", 502)
