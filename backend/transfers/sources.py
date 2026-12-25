import hashlib
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from xml.etree import ElementTree

from ..release_groups import credited_groups
from ..settings import proxy_address
from ..settings_ui import settings_path
from .torrents import TransferError, magnet_payload
from .transport import Http, base_url, origin

BASES = {"nyaa": "https://nyaa.si", "dmhy": "https://share.dmhy.org"}
SOURCES = (*BASES, "u2")
# Private source references contain only the non-secret connection version and site ID.
U2_REFERENCE = re.compile(r"u2:([a-f0-9]{32}):([1-9][0-9]{0,18})")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def integer(value):
    try:
        return int(str(value).replace(",", ""))
    except (ValueError, TypeError):
        return None


def size_bytes(value, *, binary=False):
    """Parse "1.5 GiB"; binary=True reads a bare "GB" as GiB too, as dmhy writes it."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?)(i?)(?:b)?\s*", str(value), re.I)
    if not match:
        return None
    try:
        return int(
            float(match[1])
            * (1024 if match[3] or binary else 1000)
            ** ("kmgt".find(match[2].lower()) + 1 if match[2] else 0)
        )
    except (ValueError, OverflowError):
        return None


def enclosure_length(value):
    """An RSS enclosure length, or None for the 0/1 placeholders.

    dmhy writes length="1" on every item and AnimeGarden length="0"; neither is a size.
    """
    text = str(value or "").strip()
    if not text or text.isdecimal() and int(text) <= 1:
        return None
    return text


def timestamp(text):
    if not text:
        return None
    try:
        date = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            date = datetime.fromisoformat(text.strip().replace("/", "-"))
        except (TypeError, ValueError):
            return None
    return date.replace(tzinfo=date.tzinfo or UTC).isoformat()


_CAM_RE = re.compile(
    r"(?<![a-z0-9])(?:hd[- .]?cam|cam[- .]?rip|hd[- .]?ts|telesync|telecine|ts[- .]?rip|tc[- .]?rip)(?![a-z0-9])"
    r"|[\[【(]\s*cam\s*[\]】)]"
    r"|枪版|槍版|抢先版|搶先版|屏摄|屏攝|盗摄|盜攝|偷拍|影院拍摄|影院拍攝",
    re.IGNORECASE,
)
_VIDEO_HINT_RE = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|4k|uhd|bd[- .]?(?:rip|remux|mv|iso)|blu[- .]?ray|"
    r"remux|web[- .]?(?:dl|rip)|tvrip|hevc|avc|av1|[xh]\.?26[45]|hi10p|ma10p|ma444|mkv|mp4|m4v)(?![a-z0-9])",
    re.IGNORECASE,
)
_AUDIO_EXPLICIT_RE = re.compile(
    r"主題歌|主题歌|主题曲|主題曲|片头曲|片頭曲|片尾曲|插曲|印象曲|角色歌|"
    r"原声带|原聲帶|原声集|原聲集|サウンドトラック|イメージソング|キャラクターソング|"
    r"(?<![a-z0-9])(?:ost|original\s+soundtrack|soundtrack|theme\s+songs?|(?:op|ed)\s*single|"
    r"character\s+songs?|maxi\s+single|vocal\s+album|image\s+album|drama\s+cd|"
    r"hi[- .]?res(?:\s+audio)?|mp3|320k|alac|dsd|"
    r"\d{2}bit/\d{2,3}(?:\.\d)?khz|\d{2,3}(?:\.\d)?khz/\d{2}bit)(?![a-z0-9])"
    r"|\.flac(?=$|[\s\]】)）])",
    re.IGNORECASE,
)
_ARCHIVE_TAIL_RE = re.compile(r"\.(?:zip|rar|7z)(?=$|[\s\]】)）])", re.IGNORECASE)


def is_cam_release(title):
    return bool(_CAM_RE.search(str(title or "").replace("_", " ")))


def is_audio_release(title):
    clean = str(title or "").replace("_", " ")
    if _VIDEO_HINT_RE.search(clean):
        return False
    return bool(_AUDIO_EXPLICIT_RE.search(clean))


def is_archive_release(title):
    clean = str(title or "").replace("_", " ")
    return bool(_ARCHIVE_TAIL_RE.search(clean)) and not _VIDEO_HINT_RE.search(clean)


def classify(title):
    title = title.replace("_", " ")
    if _CAM_RE.search(title):
        return "cam"
    if not _VIDEO_HINT_RE.search(title) and _AUDIO_EXPLICIT_RE.search(title):
        return "audio"
    blu_ray = re.search(r"(?<![a-z\d])(?:BD|Blu[- .]?ray)(?![a-z\d])", title, re.I)
    if re.search(r"BD(?:MV|[- .]?ISO)|Blu[- ]?ray\s*ISO|原[盤盘]", title, re.I) or (
        blu_ray and re.search(r"\bISO\b", title, re.I)
    ):
        return "disc"
    if re.search(r"WEB[- .]?(?:DL|Rip)|TVRip", title, re.I):
        return "web"
    if (blu_ray and re.search(r"\bRemux\b", title, re.I)) or re.search(
        r"(?:BD|Blu[- ]?ray)Remux|Remux(?:BD|Blu[- ]?ray)", title, re.I
    ):
        return "remux"
    if not blu_ray and re.search(
        r"(?<![a-z\d])(?:R\d[A-Z]{0,2}[- .]?)?DVD(?:[- .]?(?:Rip|Remux|ISO|R|5|9))?(?![a-z\d])(?![- .]*order)",
        title,
        re.I,
    ):
        return "dvd"
    if re.search(r"BD[- .]?Rip|Blu[- ]?ray[- .]?Rip|[\[【(]BD(?:\s|\])", title, re.I):
        return "bdrip"
    if blu_ray and re.search(
        r"\d{3,4}[pi]|\d{3,4}x\d{3,4}|\b(?:AV1|HEVC|[xh]\.?26[45]|Hi10P)\b", title, re.I
    ):
        return "bdrip"
    if not blu_ray and re.search(r"(?:简|簡|繁|中日|双语|雙語).{0,8}(?:内嵌|內嵌|硬字幕|内封|內封)", title):
        return "web"
    return "unknown"


def safe_link(source, url, config, *, detail=False):
    if not url:
        return ""
    if source == "u2":
        if config.get("u2_mode") == "direct":
            return url if not detail and U2_REFERENCE.fullmatch(url) else ""
        try:
            # Details can carry private tracker tokens. Expose only the origin label.
            if detail or origin(url) != origin(base_url(config.get("prowlarr_url"), "prowlarr_url")):
                return ""
            parsed = urlsplit(url)
            if parsed.query:
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                filtered = [(k, v) for k, v in pairs if k.lower() != "apikey"]
                if len(filtered) != len(pairs):
                    return parsed._replace(query=urlencode(filtered)).geturl()
            return url
        except (ValueError, TransferError):
            return ""
    if not detail and url.startswith("magnet:?"):
        return url
    if source == "mikan":
        from ..tracking.feeds import mikan_base_url, validate_mikan_url

        try:
            link = validate_mikan_url(urljoin(mikan_base_url(config), url), config)
            path = urlsplit(link).path
            if detail and path.startswith("/Home/Episode/"):
                return urlsplit(link)._replace(query="", fragment="").geturl()
            if not detail and path.startswith("/Download/") and path.endswith(".torrent"):
                return link
        except ValueError:
            pass
        return ""
    url = urljoin(BASES[source], url)
    p = urlsplit(url)
    allowed = (
        {"nyaa.si", "www.nyaa.si"}
        if source == "nyaa"
        else {"share.dmhy.org", "www.dmhy.org", "dmhy.org"}
    )
    if (
        p.scheme not in ("http", "https")
        or p.hostname not in allowed
        or p.username
        or p.password
        or p.port not in (None, 80, 443)
    ):
        return ""
    if detail and p.query:
        return p._replace(query="", fragment="").geturl()
    return url


def make_item(
    source,
    title,
    detail,
    download,
    infohash="",
    size=None,
    seeds=None,
    published=None,
    config=None,
):
    config = config or {}
    detail = safe_link(source, detail, config, detail=True)
    download = safe_link(source, download, config)
    if not download or not title.strip():
        return None
    if download.startswith("magnet:"):
        try:
            infohash = magnet_payload(download).hashes[0]
        except TransferError:
            return None
    infohash = (infohash or "").lower()
    if not re.fullmatch(r"[a-f\d]{40}|[a-f\d]{64}", infohash):
        infohash = ""
    origin_id = digest(source + "|" + (detail or download))
    identity = "p:" + infohash if infohash and source != "u2" else "o:" + origin_id
    groups = credited_groups(title)
    resolution = re.search(r"(?<!\d)(2160|1080|720|480)[pPiI]", title)
    span = re.search(
        r"(?i)(?:[\[【(]|\b(?:S\d{1,2})?E)(\d{1,3})\s*[-–~～至到]\s*(?:(?:S\d{1,2})?E)?(\d{1,3})(?=[\]】)]|\b)",
        title,
    )
    coverage = (str(int(span[1])) + "–" + str(int(span[2]))) if span else None
    return {
        "id": digest(identity),
        "title": title.strip(),
        "type": classify(title),
        "group": " / ".join(groups) or None,
        "groups": groups,
        "resolution": resolution[0].lower() if resolution else None,
        "size_bytes": size,
        "seeders": seeds,
        "published": published,
        "coverage": coverage,
        "codec": next(
            (
                x
                for x in ("AV1", "HEVC", "AVC", "x265", "x264")
                if x.lower() in title.lower()
            ),
            None,
        ),
        "bit_depth": 10 if re.search(r"10[- ]?bit|Hi10P", title, re.I) else None,
        "coverage_verified": False,
        "origins": [
            {
                "id": origin_id,
                "source": source,
                "detail_url": detail,
                "_download": download,
                "_hash": infohash,
            }
        ],
        "sources": [source],
    }


def mikan_items(bid, sid, config):
    from ..tracking.feeds import mikan_season_rows

    items = []
    for row in mikan_season_rows(bid, sid, config):
        for link in (row["magnet"], row["torrent"]):
            if not link:
                continue
            item = make_item(
                "mikan", row["title"], row["detail"], link,
                size=size_bytes(row["size"], binary=True),
                published=timestamp(row["published"] + "+08:00") if row["published"] else None,
                config=config,
            )
            if item:
                items.append(item)
                break
    return items


def _xml_preview_text(body):
    if body.startswith((b"\xff\xfe", b"\xfe\xff")):
        return body.decode("utf-16", "replace")
    if b"\x00" in body[:256] and len(body) % 2 == 0:
        odd = body[1:256:2].count(0)
        even = body[0:256:2].count(0)
        return body.decode("utf-16-le" if odd >= even else "utf-16-be", "replace")
    return body.decode("utf-8", "replace")


def parse_feed(body, source, config):
    try:
        upper_raw = body.upper()
        upper_text = _xml_preview_text(body).upper()
        if (
            b"<!DOCTYPE" in upper_raw
            or b"<!ENTITY" in upper_raw
            or "<!DOCTYPE" in upper_text
            or "<!ENTITY" in upper_text
        ):
            raise ValueError
        root = ElementTree.fromstring(body)
        if local(root.tag) != "rss" or root.find("channel") is None:
            raise ValueError
    except (ElementTree.ParseError, ValueError):
        raise TransferError("PARSE_FAILED", "无法识别来源的 RSS 内容", 502) from None
    result = []
    for item in root.findall("./channel/item"):
        tags = {local(i.tag): (i.text or "").strip() for i in item}
        attrs = {
            i.get("name"): i.get("value", "") for i in item if local(i.tag) == "attr"
        }
        enc = item.find("enclosure")
        links = [
            enc.get("url") if enc is not None else "",
            attrs.get("magneturl"),
            tags.get("link"),
        ]
        download = next(
            (
                u
                for u in links
                if u and (source == "u2" or u.startswith("magnet:") or ".torrent" in u)
            ),
            "",
        )
        # Only plain RSS tags carry the post link: Nyaa's <nyaa:comments> is a comment
        # count, which used to turn into links like https://nyaa.si/2.
        plain = {i.tag.lower(): (i.text or "").strip() for i in item if "}" not in i.tag}
        details = plain.get("comments") or plain.get("guid") or plain.get("link")
        rec = make_item(
            source,
            tags.get("title", ""),
            details,
            download,
            tags.get("infohash") or attrs.get("infohash"),
            size_bytes(
                tags.get("size")
                or enclosure_length(enc.get("length") if enc is not None else None)
            ),
            integer(tags.get("seeders") or attrs.get("seeders")),
            timestamp(tags.get("pubdate")),
            config,
        )
        if rec:
            result.append(rec)
    return result


class SearchTable(HTMLParser):
    """Record links and text from result rows in the two public search formats."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = self.cell = self.anchor = None
        self.next = False
        self.has_table = False
        self.has_results = False
        self.empty_results = False
        self._in_heading = False
        self._heading_text = ""

    def handle_starttag(self, tag, attrs):
        a = {k: ("" if v is None else v) for k, v in attrs}
        if tag == "table":
            self.has_table = True
            self.has_results |= (
                a.get("id") == "topic_list"
                or "torrent-list" in a.get("class", "").split()
            )
        if tag in ("h3", "div", "p", "td"):
            self._in_heading = True
            self._heading_text = ""
        if tag == "tr":
            self.row = []
        if tag == "td" and self.row is not None:
            self.cell = {"text": "", "links": []}
            self.row.append(self.cell)
        if tag == "a":
            self.anchor = {
                "href": a.get("href", ""),
                "text": "",
                "title": a.get("title", ""),
            }
            if self.cell is not None:
                self.cell["links"].append(self.anchor)
            if "next" in a.get("rel", "").split():
                self.next = True

    def handle_data(self, data):
        if self._in_heading:
            self._heading_text += data
        if self.cell is not None:
            self.cell["text"] += data
        if self.anchor is not None:
            self.anchor["text"] += data

    def handle_endtag(self, tag):
        if tag in ("h3", "div", "p", "td") and self._in_heading:
            phrase = " ".join(self._heading_text.split()).casefold()
            if (
                phrase == "no results found"
                or "沒有可顯示資源" in phrase
                or "没有可显示资源" in phrase
            ):
                self.empty_results = True
            self._in_heading = False
            self._heading_text = ""
        if tag == "tr" and self.row:
            self.rows.append(self.row)
            self.row = None
        if tag == "td":
            self.cell = None
        if tag == "a" and self.anchor:
            if self.anchor["text"].strip() in (
                "›",
                "下頁",
                "下一頁",
                "下一页",
                "下页",
                "下一頁 →",
                "Next",
            ):
                self.next = True
            self.anchor = None


def _extract_date(text, source):
    if not text:
        return None
    if source == "dmhy":
        match = re.search(
            r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?))?",
            text,
        )
        if match:
            y, m, d, clock = match.groups()
            iso = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
            parts = clock.split(":") if clock else ["0", "0"]
            iso += " " + ":".join(f"{int(p):02d}" for p in parts)
            # dmhy lists Beijing time (its RSS says +0800 for the same posts).
            return timestamp(iso + "+08:00")
    return timestamp(text)


def parse_history(body, source, config):
    page = SearchTable()
    page.feed(body.decode("utf-8", "replace"))
    if not page.has_results:
        if page.empty_results:
            return [], False
        raise TransferError("PARSE_FAILED", "无法识别来源的历史搜索页面", 502)
    items = []
    for row in page.rows:
        links = [x for cell in row for x in cell["links"]]
        details = [
            x
            for x in links
            if re.search(r"/view/\d+|/topics?/view/", x["href"])
            and "#" not in x["href"]
        ]
        magnet = next((x["href"] for x in links if x["href"].startswith("magnet:")), "")
        torrent = next((x["href"] for x in links if ".torrent" in x["href"]), "")
        if details and (magnet or torrent):
            link = max(details, key=lambda x: len(x["text"].strip()))
            size = next(
                (
                    # dmhy's "30.0GB" is the same torrent Nyaa lists as 30.0 GiB.
                    size_bytes(x["text"], binary=source == "dmhy")
                    for x in row
                    if re.fullmatch(r"\s*[\d.]+\s*[kmgt]i?b\s*", x["text"], re.I)
                ),
                None,
            )
            seeds_at = 5
            seeds = (
                integer(row[seeds_at]["text"].strip()) if len(row) > seeds_at else None
            )
            date_cell = 4 if source == "nyaa" else 0
            date_text = row[date_cell]["text"].strip() if len(row) > date_cell else ""
            rec = make_item(
                source,
                link["text"].strip() or link["title"],
                link["href"],
                magnet or torrent,
                size=size,
                seeds=seeds,
                published=_extract_date(date_text, source),
                config=config,
            )
            if rec:
                items.append(rec)
    return items, page.next


def source_http(source, config):
    proxy = ""
    if source in BASES and source in config.get("proxy_services", []):
        proxy = proxy_address(config)
    return Http(
        direct=True, proxy=proxy, timeout=config.get("probe_timeout", 12),
        field="prowlarr_url" if source == "u2" else None,
    )


def public_page(http, source, config, url, params):
    try:
        return http.get(url, params=params)
    except TransferError as exc:
        name = "Nyaa" if source == "nyaa" else "动漫花园"
        field = exc.field
        if exc.code in {"UPSTREAM_TIMEOUT", "UPSTREAM_UNAVAILABLE"}:
            proxy = source in config.get("proxy_services", []) and proxy_address(config)
            field = "proxy_url" if proxy else "proxy_services"
            route = (
                f"已使用代理，请在{settings_path(field)}检查代理连通性"
                if proxy
                else f"正在直连，可在{settings_path(field)}中为此来源启用代理"
            )
            reason = "请求超时" if exc.code == "UPSTREAM_TIMEOUT" else "连接失败"
            message = f"{name} {reason}。{route}"
        elif exc.code == "AUTH_REQUIRED":
            field = "proxy_services"
            message = f"{name} 拒绝本次公开请求，请检查来源的访问限制或{settings_path(field)}中的代理出口"
        else:
            message = f"{name}：{exc.message}"
        raise TransferError(exc.code, message, exc.status, field=field) from None


def dmhy_keyword(query):
    """Drop the "-" that ends a word, which dmhy cannot search for.

    dmhy answers HTTP 400 to 「马修-」 and finds nothing for 「S01-」, so the title
    「物理魔法使-马修-」 used to fail every search. A "-" inside or in front of a word
    is left alone: dmhy reads 「物理魔法使-马修」 like 「物理魔法使 马修」.
    """
    return " ".join(re.sub(r"-+(?=\s|$)", " ", query).split())


def query_source(source, query, config, page=0):
    http = source_http(source, config)
    if source == "u2":
        url, key, index = (
            config.get("prowlarr_url"),
            config.get("prowlarr_key"),
            str(config.get("u2_indexer") or ""),
        )
        if not url or not key or not index.isdecimal():
            field = "prowlarr_url" if not url else "prowlarr_key" if not key else "u2_indexer"
            raise TransferError(
                "CONFIG_REQUIRED",
                f"请在{settings_path(field)}配置 Prowlarr 和 U2 索引器，也可以上传原始种子",
                field=field,
            )
        api = base_url(url, "prowlarr_url") + "/" + index + "/api"
        body = http.get(
            api,
            params={"t": "search", "q": query, "limit": 100, "offset": page * 100},
            headers={"X-Api-Key": key},
        )
        if b"<error " in body[:2048].lower():
            raise TransferError(
                "INDEXER_ERROR", "U2 搜索失败，请在 Prowlarr 检查索引器及登录状态", 502,
                field="u2_indexer",
            )
        items = parse_feed(body, source, config)
        return items, len(items) >= 100
    if source == "nyaa" and page == 0:
        url, params = BASES[source] + "/", {"page": "rss", "q": query, "c": "1_0"}
        return parse_feed(
            public_page(http, source, config, url, params), source, config
        ), True
    if source == "nyaa":
        url, params = BASES[source] + "/", {"q": query, "c": "1_0", "p": page}
    else:
        keyword = dmhy_keyword(query)
        if not keyword:
            return [], False
        # dmhy's RSS has no seeders and only length="1" for the size, so every page,
        # the first one included, comes from the list pages (numbered from 1).
        url, params = (
            BASES[source] + "/topics/list/page/" + str(page + 1),
            {"keyword": keyword},
        )
    return parse_history(public_page(http, source, config, url, params), source, config)


def merge_items(items):
    merged = {}
    for i in items:
        # Re-read earlier saved searches, which stored only the first bracket.
        groups = i.get("groups") or credited_groups(i["title"])
        previous = merged.get(i["id"])
        if not previous:
            merged[i["id"]] = {
                **i,
                "type": classify(i["title"]) if i["type"] == "unknown" else i["type"],
                "groups": list(groups),
                "group": " / ".join(groups) or None,
                "origins": list(i["origins"]),
                "sources": list(i["sources"]),
            }
            continue
        # 同一份种子在不同来源可能只在一个标题中写了副标题和章节。
        # 保留第一条标题供下载和洗版核对，别的写法仅在手动搜索时辅助判断。
        other = dict.fromkeys([*previous.get("_titles", []), i["title"], *i.get("_titles", [])])
        other.pop(previous["title"], None)
        if other:
            previous["_titles"] = list(other)
        previous["groups"] = list(dict.fromkeys([*previous["groups"], *groups]))
        previous["group"] = " / ".join(previous["groups"]) or None
        existing = {x["id"] for x in previous["origins"]}
        previous["origins"].extend(x for x in i["origins"] if x["id"] not in existing)
        previous["sources"] = sorted(set(previous["sources"] + i["sources"]))
        if previous.get("size_bytes") is None:
            previous["size_bytes"] = i.get("size_bytes")
        known = [
            x for x in (previous.get("seeders"), i.get("seeders")) if x is not None
        ]
        previous["seeders"] = max(known) if known else None
    return list(merged.values())
