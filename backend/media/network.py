"""Source-specific subtitle acquisition. Quota-consuming requests have a durable receipt."""

import base64
import binascii
import json
import math
import re
import struct
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from ..bd_structure import titles_of
from ..rate_limit import DOMAIN_LIMITER
from ..settings import proxy_address
from ..settings_ui import settings_path
from .core import MediaError, stamp, token
from .season_subtitles import pack_script, title_matches, title_terms
from .subtitles import (
    LIMIT_FILE,
    allowed,
    database,
    import_subtitles,
    language,
    purpose,
)

FORUM = "https://bbs.acgrip.com/"
_FORUM_CACHE = {"id": "__forum__"}
# The forum lets a guest search once every 3 seconds; keep a little margin.
_FORUM_SEARCH_INTERVAL = 4
# Shorter waits happen inside the request instead of asking the user to retry.
_FORUM_SEARCH_MAX_WAIT = 10
_FORUM_TITLE_TTL = 24 * 3600
OS_API = "https://api.opensubtitles.com/api/v1/"
_OS_HOSTS = {"api.opensubtitles.com", "vip-api.opensubtitles.com"}
_ORIG_REQUEST = requests.request
UA = "AnimeBD/1.0"
_routing = ContextVar("subtitle_network", default=None)
_search = ContextVar("subtitle_search", default=None)
# 正在进行的请求。同一来源的同一次查询只发一次，后到的等它的结果；等的人太多时直接请用户稍后再看，
# 免得一个卡住的字幕站占满处理请求的线程。
_flights = {}
_flights_lock = threading.Lock()
_FLIGHT_WAITERS = 4
_FLIGHT_WAIT = 90


class SearchClock:
    """一次字幕搜索花在来源上的时间，以及结果是什么时候取到的。

    ``fresh``：用户点了刷新，这次搜索开始之前取到的结果都不用。"""

    def __init__(self, fresh=False):
        self.started = time.time()
        self.fresh = fresh
        self.upstream = 0.0
        self.oldest = None
        self._lock = threading.Lock()

    def waited(self, seconds):
        with self._lock:
            self.upstream += seconds

    def used(self, updated):
        with self._lock:
            self.oldest = min(updated, self.oldest or updated)

    def usable(self, updated):
        return not self.fresh or updated >= self.started

    def finish(self, folder, ident, ok):
        """记下这次搜索的结果；失败时返回上一次成功的时间。"""
        with database(folder) as db:
            if ok:
                at = self.oldest or time.time()
                db.execute(
                    "INSERT OR REPLACE INTO requests VALUES('__search__',?,'done','{}',?)",
                    (ident, at),
                )
                return at
            row = db.execute(
                "SELECT updated FROM requests WHERE collection='__search__' AND id=?", (ident,)
            ).fetchone()
        return row["updated"] if row else None


@contextmanager
def search_clock(fresh=False):
    clock = SearchClock(fresh)
    handle = _search.set(clock)
    try:
        yield clock
    finally:
        _search.reset(handle)


@contextmanager
def online_routes(config):
    handle = _routing.set(config)
    try:
        yield
    finally:
        _routing.reset(handle)


def _public(address, hosts):
    try:
        u = urlsplit(address)
        port = u.port
    except (TypeError, ValueError):
        raise MediaError("SUBTITLE_HOST", "此来源不支持该附件地址") from None
    if (
        u.scheme != "https"
        or not u.hostname
        or u.hostname.lower() not in hosts
        or u.username
        or u.password
        or port not in (None, 443)
    ):
        raise MediaError("SUBTITLE_HOST", "此来源不支持该附件地址")
    return address


def _read(url, hosts, limit, allowed_types=None):
    config = _routing.get()
    proxy = (
        proxy_address(config)
        if config and "subtitles" in config.get("proxy_services", [])
        else ""
    )
    with requests.Session() as session:
        if config is not None:
            session.trust_env = False
        if proxy:
            session.proxies.update({"https": proxy})
        try:
            return _read_response(session, url, hosts, limit, allowed_types)
        except requests.Timeout:
            raise MediaError(
                "SUBTITLE_TIMEOUT",
                f"字幕站点响应超时，可重试或在{settings_path('proxy_services')}为在线字幕启用代理",
                field="proxy_services",
            ) from None
        except requests.exceptions.SSLError:
            raise MediaError(
                "SUBTITLE_TLS", f"字幕站点的 HTTPS 证书校验失败，请检查系统时间与{settings_path('proxy_url')}",
                field="proxy_url",
            ) from None
        except requests.ConnectionError:
            raise MediaError(
                "SUBTITLE_CONNECTION",
                f"无法连接字幕站点，请检查网络与{settings_path('proxy_services')}中的在线字幕代理",
                field="proxy_services",
            ) from None
        except requests.RequestException:
            raise MediaError(
                "SUBTITLE_NETWORK", "字幕站点连接中断，请重试当前来源或上传字幕包"
            ) from None


def _read_response(session, url, hosts, limit, allowed_types):
    for _ in range(5):
        target = _public(url, hosts)
        try:
            DOMAIN_LIMITER.acquire(target)
        except Exception as exc:
            if getattr(exc, "code", None) == "RATE_LIMITED":
                raise MediaError(
                    "SUBTITLE_RATE_LIMIT", getattr(exc, "message", str(exc))
                ) from None
            raise
        with session.get(
            target,
            headers={"User-Agent": UA},
            stream=True,
            timeout=(4, 18 if allowed_types == "attachment" else 7),
            allow_redirects=False,
        ) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            if response.status_code in (401, 403):
                raise MediaError("SUBTITLE_AUTH", "来源要求登录，请打开原帖或上传字幕")
            if response.status_code == 429:
                delay = DOMAIN_LIMITER.note_retry_after(target, response.headers.get("Retry-After"))
                error = MediaError(
                    "SUBTITLE_QUOTA", f"字幕站点暂时限流，请在 {math.ceil(delay)} 秒后重试"
                )
                error.delay = delay
                raise error
            if response.status_code >= 400:
                raise MediaError(
                    "SUBTITLE_SOURCE_UNAVAILABLE",
                    f"字幕站点返回 HTTP {response.status_code}，可稍后重试或选择其他来源",
                )
            mime = response.headers.get("Content-Type", "").lower()
            if allowed_types == "attachment" and "html" in mime:
                raise MediaError("SUBTITLE_AUTH", "附件返回了网页，请打开原帖确认权限")
            buf = bytearray()
            for chunk in response.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > limit:
                    raise MediaError("SUBTITLE_LIMIT", "来源文件超过大小限制")
            return bytes(buf)
    raise MediaError("SUBTITLE_REDIRECT", "来源重定向过多")


def _once(data_dir, collection, key, run, *, ttl=None, charge=False):
    """同一个请求只发一次。正在进行时等它的结果；计入额度的下载仍只看持久回执。"""
    if charge:
        return _receipt(data_dir, collection, key, run, ttl=ttl, charge=True)
    clock = _search.get()
    ident = (str(data_dir), str(collection["id"]), key)
    with _flights_lock:
        flight = _flights.get(ident)
        leading = flight is None
        if leading:
            flight = _flights[ident] = {"future": Future(), "waiting": 0}
        elif flight["waiting"] >= _FLIGHT_WAITERS:
            raise MediaError("SUBTITLE_SEARCH_BUSY", "同一个搜索正在进行，请稍后再看结果")
        else:
            flight["waiting"] += 1
    started = monotonic()
    try:
        if not leading:
            try:
                return flight["future"].result(_FLIGHT_WAIT)
            except TimeoutError:
                raise MediaError(
                    "SUBTITLE_TIMEOUT", "字幕来源迟迟没有返回，请稍后重试"
                ) from None
        try:
            result = _receipt(data_dir, collection, key, run, ttl=ttl)
        except BaseException as exc:
            flight["future"].set_exception(exc)
            raise
        flight["future"].set_result(result)
        return result
    finally:
        with _flights_lock:
            if leading:
                del _flights[ident]
            else:
                flight["waiting"] -= 1
        if clock and not leading:
            clock.waited(monotonic() - started)
            clock.used(time.time())


def _receipt(data_dir, collection, key, run, *, ttl=None, charge=False):
    clock = _search.get()
    ident = str(collection["id"])
    now = time.time()
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM requests WHERE collection=? AND id=?", (ident, key)
        ).fetchone()
        if row:
            if (
                row["state"] == "done"
                and (ttl is None or now - row["updated"] < ttl)
                and (ttl is None or clock is None or clock.usable(row["updated"]))
            ):
                if clock:
                    clock.used(row["updated"])
                return json.loads(row["result"])
            if row["state"] == "pending" and (charge or now - row["updated"] < 120):
                raise MediaError("SUBTITLE_REQUEST_PENDING", "已提交请求，结果待核对")
            if row["state"] == "failed" and now < row["updated"]:
                issue = json.loads(row["result"])
                raise MediaError(issue["code"], issue["message"], field=issue.get("field"))
        db.execute(
            "INSERT OR REPLACE INTO requests VALUES(?,?,'pending','{}',?)",
            (ident, key, now),
        )
    started = monotonic()
    try:
        result = run()
    except (requests.RequestException, MediaError, ValueError) as exc:
        if clock:
            clock.waited(monotonic() - started)
        error = (
            exc
            if isinstance(exc, MediaError)
            else MediaError("SUBTITLE_NETWORK", "字幕服务暂不可用")
        )
        # A lost response after requesting a paid URL needs reconciliation, not a second debit.
        if (
            not charge
            or isinstance(exc, MediaError)
            and error.code in {"SUBTITLE_AUTH", "SUBTITLE_QUOTA"}
        ):
            delay = getattr(error, "delay", 15 if not charge else 300)
            with database(data_dir) as db:
                db.execute(
                    "UPDATE requests SET state='failed',result=?,updated=? WHERE collection=? AND id=?",
                    (json.dumps(error.issue()), now + delay, ident, key),
                )
        raise error  # noqa: B904 — error 可能就是 exc 本身（原样重抛），不能 from exc
    if clock:
        clock.waited(monotonic() - started)
        clock.used(time.time())
    with database(data_dir) as db:
        db.execute(
            "UPDATE requests SET state='done',result=?,updated=? WHERE collection=? AND id=?",
            (json.dumps(result, ensure_ascii=False), time.time(), ident, key),
        )
    return result


def _forum_queries(terms):
    # Discuz supports OR with "|" and its public search form accepts 40 characters.
    groups = []
    query = ""
    seen = set()
    for term in terms:
        term = " ".join(term.split())[:40].strip()
        if not term or term.casefold() in seen:
            continue
        seen.add(term.casefold())
        if query and len(query) + 1 + len(term) > 40:
            groups.append(query)
            query = ""
        query = query + "|" + term if query else term
    return (groups + ([query] if query else []))[:5]


def _forum_search_window(data_dir, backoff=None):
    """Book the next free search slot and return the seconds to wait for it.

    With ``backoff``, record the pause the forum asked for instead.
    """
    # Reserve atomically across collections, including requests from other workers.
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = db.execute(
            "SELECT state, updated FROM requests WHERE collection=? AND id='search-window'",
            (_FORUM_CACHE["id"],),
        ).fetchone()
        until = row["updated"] if row else 0
        if backoff is not None:
            state, start, until = "backoff", now, max(until, now + backoff)
        else:
            start = max(now, until)
            if start - now > _FORUM_SEARCH_MAX_WAIT:
                reason = (
                    "论坛已要求暂停搜索"
                    if row["state"] == "backoff"
                    else "为避免连续向论坛提交搜索"
                )
                error = MediaError(
                    "FORUM_SEARCH_WAIT",
                    f"{reason}，{math.ceil(start - now)} 秒后可重试",
                )
                error.delay = 0  # Recheck the shared deadline on each user request.
                raise error
            state, until = "interval", start + _FORUM_SEARCH_INTERVAL
        db.execute(
            "INSERT OR REPLACE INTO requests VALUES(?, 'search-window', ?, '{}', ?)",
            (_FORUM_CACHE["id"], state, until),
        )
    return start - now


def _forum_notice(doc):
    box = doc.select_one("#messagetext")
    if box is None:
        return
    message = (box.find("p") or box).get_text(" ", strip=True)[:300]
    simplified = message.translate(
        str.maketrans(
            "沒關結頻間鐘時數過權錄組尋戶後滿", "没关结频间钟时数过权录组寻户后满"
        )
    )
    if re.search(
        r"(?:没有|未|找不到).{0,8}(?:匹配|相关).{0,6}(?:结果|帖子)", simplified
    ):
        return
    if re.search(
        r"(?:只能|最多).{0,16}搜[索寻]|频繁|间隔|"
        r"搜[索寻].{0,12}(?:次数.{0,8}(?:限制|已满|用完|上限)|已达.{0,6}上限)|"
        r"搜[索寻].{0,12}\d+\s*(?:秒|分钟|小时)后",
        simplified,
    ):
        wait = re.search(r"(\d+)\s*(秒|分钟|小时|天)", simplified)
        if wait:
            delay = (
                int(wait[1]) * {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}[wait[2]]
            )
        elif "小时" in simplified:
            delay = 3600
        elif "每天" in simplified or "每日" in simplified:
            delay = 86400
        else:
            delay = 60
        error = MediaError("FORUM_SEARCH_LIMIT", message)
        error.delay = max(1, delay)
        raise error
    if re.search(r"登录|登入|登陆|权限|用户组", simplified):
        raise MediaError("SUBTITLE_AUTH", message)
    raise MediaError("FORUM_SEARCH_MESSAGE", message or "论坛未返回搜索结果页")


def _forum_links(html, *, board=False):
    doc = BeautifulSoup(html, "html.parser")
    _forum_notice(doc)
    selector = (
        "a.xst[href], th.common a[href*='thread-']"
        if board
        else "h3.xs3 a[href], #threadlist h3 a[href]"
    )
    found = {}
    for link in doc.select(selector):
        parsed = urlsplit(urljoin(FORUM, link["href"]))
        if parsed.hostname != "bbs.acgrip.com":
            continue
        slug = re.fullmatch(r"/thread-(\d+)-\d+-\d+\.html", parsed.path)
        if slug:
            tid = slug[1]
        elif parsed.path == "/forum.php":
            tid = parse_qs(parsed.query).get("tid", [""])[0]
        else:
            continue
        if tid.isascii() and tid.isdecimal():
            found[tid] = {
                # Discuz 会给匹配的字单独套高亮标签，不能在片名中间凭空加空格。
                "label": link.get_text().strip(),
                "url": urljoin(FORUM, f"thread-{tid}-1-1.html"),
            }
    return list(found.values())


def _cached_forum_titles(data_dir):
    # Only title listings are reusable. Attachment receipts contain signed URLs.
    with database(data_dir) as db:
        rows = db.execute(
            """SELECT result, updated FROM requests WHERE collection=? AND state='done'
               AND (id GLOB 'title:*' OR id GLOB 'page:*') AND updated >= ?
               ORDER BY updated DESC""",
            (_FORUM_CACHE["id"], time.time() - _FORUM_TITLE_TTL),
        )
        found = {}
        for row in rows:
            for item in json.loads(row["result"]):
                found.setdefault(item["url"], (item, row["updated"]))
        return list(found.values())


def _forum_keyword(data_dir, query):
    params = {
        "mod": "forum",
        "searchsubmit": "yes",
        "srchtxt": query,
        "srchfid[]": "37",
    }
    address = urljoin(FORUM, "search.php") + "?" + urlencode(params)
    for attempt in range(2):
        if (wait := _forum_search_window(data_dir)) > 0:
            time.sleep(wait)
        try:
            return _forum_links(_read(address, {"bbs.acgrip.com"}, 3 * 1024**2))
        except MediaError as exc:
            if exc.code not in {"FORUM_SEARCH_LIMIT", "SUBTITLE_QUOTA"}:
                raise
            delay = getattr(exc, "delay", 60)
            _forum_search_window(data_dir, backoff=delay)
            # A short pause is waited out once; a long one goes back to the user.
            if attempt or delay > _FORUM_SEARCH_MAX_WAIT:
                raise


def search_forum(data_dir, collection, page=1, *, matcher=None, automatic=False):
    from .pack_match import PackMatcher

    try:
        page = int(page)
        if not 1 <= page <= 10000:
            raise MediaError("FORUM_PAGE", "无效的版面页码")

        def scan():
            html = _read(
                urljoin(FORUM, f"forum-37-{page}.html"), {"bbs.acgrip.com"}, 3 * 1024**2
            )
            return _forum_links(html, board=True)

        if automatic:
            # 自动下载仍只查原来的片名，不能靠宽搜到的近似标题选帖。
            terms = title_terms(collection["work"])

            def related(label):
                return title_matches(terms, label)
        else:
            matcher = matcher or PackMatcher(collection)
            terms = matcher.terms
            related = matcher.related

        matches = {}
        scores = {}
        issues = []
        tried = []

        def collect(links):
            for link in links:
                url = link["url"]
                if matches.get(url) == link or not related(link["label"]):
                    continue
                # 版面或旧缓存里的同一帖可能只显示截短的标题。
                score = (0, True) if automatic else matcher.score(link["label"])
                if url not in scores or score[0] < scores[url][0]:
                    matches[url] = link
                    scores[url] = score

        def found():
            return any(enough for _, enough in scores.values())

        def result():
            return {
                "items": [matches[url] for url in sorted(matches, key=lambda url: scores[url][0])],
                "page": page,
                "terms": tried or terms,
                "issues": [] if found() else issues,
            }

        clock = _search.get()
        if page == 1 and not (clock and clock.fresh):
            cached = _cached_forum_titles(data_dir)
            collect(item for item, _ in cached)
            if found():
                if clock:
                    clock.used(min(at for item, at in cached if item["url"] in matches))
                return result()
        try:
            collect(_once(data_dir, _FORUM_CACHE, f"page:{page}", scan, ttl=3600))
        except (MediaError, requests.RequestException) as exc:
            issues.append(_issue(exc))
            if issues[-1]["code"] in {
                "SUBTITLE_QUOTA",
                "SUBTITLE_RATE_LIMIT",
                "SUBTITLE_AUTH",
                "FORUM_SEARCH_LIMIT",
            }:
                return result()
        if page == 1 and not found():
            for query in _forum_queries(terms[:5] if automatic else terms):
                tried.extend(query.split("|"))
                try:
                    candidates = _once(
                        data_dir,
                        _FORUM_CACHE,
                        "title:" + token(query.casefold()),
                        lambda query=query: _forum_keyword(data_dir, query),
                        ttl=3600,
                    )
                except (MediaError, requests.RequestException) as exc:
                    issues.append(_issue(exc))
                    break
                collect(candidates)
                if found():
                    break
        return result()
    except (requests.RequestException, ValueError, MediaError) as exc:
        return {"items": [], "issues": [_issue(exc)], "page": page}


def _forum_post(url):
    html = _read(url, {"bbs.acgrip.com"}, 3 * 1024**2)
    doc = BeautifulSoup(html, "html.parser")
    items = []
    for a in doc.select("a[href]"):
        href = urljoin(url, a["href"])
        name = a.get_text(" ", strip=True)
        if ("attachment" in href or "/data/attachment/" in href) and Path(
            name
        ).suffix.lower() in {".srt", ".ass", ".ssa", ".zip", ".7z", ".rar"}:
            if urlsplit(href).hostname == "bbs.acgrip.com":
                reply = a.find_parent(id=re.compile(r"^post_\d+$"))
                message = reply.select_one(".t_f") if reply else None
                body = (
                    " ".join(s.strip() for s in message.stripped_strings)
                    if message
                    else ""
                )
                if re.search(
                    r"传个字体包|傳個字體包|(?:^|[【\[ ])(?:字体包|字體包|fonts?)(?:$|[】\] .])",
                    name + " " + body[-120:],
                    re.I,
                ):
                    continue
                description = a.find_parent("dl")
                note = (
                    description.get_text(" ", strip=True)[-80:] if description else ""
                )
                explicit = pack_script(name)
                script = explicit or pack_script(note) or pack_script(body[:500])
                priority = (
                    0
                    if explicit == "zh-Hans"
                    else 1
                    if script == "zh-Hans"
                    else 2
                    if script == "mixed"
                    else 5
                    if script == "zh-Hant"
                    else 3
                )
                items.append(
                    {
                        "label": name,
                        "url": href,
                        "script": script,
                        "priority": priority,
                    }
                )
    if not items:
        raise MediaError(
            "FORUM_MANUAL", "未发现可直接读取的字幕附件，请打开原帖或上传字幕"
        )
    title = doc.select_one("#thread_subject") or doc.title
    items.sort(key=lambda i: i["priority"])
    for index, item in enumerate(items):
        item["priority"] = 1000 * item["priority"] + index
    return {"title": title.get_text(" ", strip=True) if title else "", "items": items}


def _safe_origin(url):
    u = urlsplit(url)
    tid = parse_qs(u.query).get("tid", [""])[0]
    return urlunsplit(
        (
            "https",
            "bbs.acgrip.com",
            u.path,
            ("mod=viewthread&tid=" + tid if tid.isdecimal() else ""),
            "",
        )
    )


def _issue(exc, **context):
    if isinstance(exc, MediaError):
        return exc.issue(**context)
    return {"code": "SUBTITLE_NETWORK", "message": "字幕服务暂不可用", **context}


def _attachment_identity(address):
    """Discuz rotates each download signature; only the attachment number is stable."""
    u = urlsplit(_public(address, {"bbs.acgrip.com"}))
    query = parse_qs(u.query)
    if (
        u.path == "/forum.php"
        and query.get("mod") == ["attachment"]
        and len(query.get("aid", [])) == 1
    ):
        value = query["aid"][0]
        if value.isascii() and value.isdecimal():
            return ("attachment", value)
        if len(value) < 2048:
            try:
                payload = base64.b64decode(
                    value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
                )
                identifier, sep, _ = payload.partition(b"|")
                if sep and identifier.isdigit():
                    return ("attachment", identifier.decode("ascii"))
            except (binascii.Error, ValueError):
                pass
    # Unknown URL forms must match a link actually present on this post verbatim.
    # Hash the full URL to avoid storing signed query parameters in our receipt.
    return ("url", token(address))


def _fetch_listed(data_dir, collection, post_url, post_title, item, password=None):
    def fetch():
        raw = _read(item["url"], {"bbs.acgrip.com"}, 96 * 1024**2, "attachment")
        return import_subtitles(
            data_dir,
            collection,
            item["label"],
            raw,
            "vcb",
            {
                "post": _safe_origin(post_url),
                "attribution": post_title,
                "attachment": item["label"],
                "package_script": item.get("script", ""),
                "attachment_priority": item.get("priority", 3),
            },
            password,
        )

    if password:
        return fetch()  # Never store a password, not even inside a cache key.
    key = token(
        [
            _safe_origin(post_url),
            _attachment_identity(item["url"]),
            item["label"],
            collection.get("order"),
            sorted(t["key"] for t in collection.get("targets", [])),
            collection.get("policy") or {},
        ]
    )
    return _once(data_dir, collection, "forum-season:" + key, fetch)


def _attachment_choices(post):
    return [
        {"label": i["label"], "url": i["url"]} for i in post["items"]
    ]


def fetch_forum(data_dir, collection, post_url, attachment_url):
    try:
        post = _forum_post(post_url)
        wanted = _attachment_identity(attachment_url)
        item = next(
            (i for i in post["items"] if _attachment_identity(i["url"]) == wanted), None
        )
        if not item:
            raise MediaError("FORUM_ATTACHMENT", "该附件不在指定字幕帖中")
        result = _fetch_listed(data_dir, collection, post_url, post["title"], item)
        selected = {
            c["key"]: c["id"] for c in result["items"] if c.get("season_matched")
        }
        if selected:
            # Pin only explicit pack choices. Individual user decisions still win.
            with database(data_dir) as db:
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute(
                    "SELECT id,item FROM subtitles WHERE collection=?",
                    (str(collection["id"]),),
                ).fetchall()
                for row in rows:
                    c = json.loads(row["item"])
                    if c.get("source") == "vcb" and c.get("key") in selected:
                        c["preferred_pack"] = selected[c["key"]] == c["id"]
                        db.execute(
                            "UPDATE subtitles SET item=? WHERE collection=? AND id=?",
                            (
                                json.dumps(c, ensure_ascii=False),
                                str(collection["id"]),
                                c["id"],
                            ),
                        )
        return {
            **result,
            "season": {
                "matched": sorted(selected),
                "unresolved": sorted(
                    {t["key"] for t in collection.get("targets", [])} - selected.keys()
                ),
            },
            "attachments": _attachment_choices(post),
        }
    except (requests.RequestException, ValueError, MediaError) as exc:
        return {"items": [], "issues": [_issue(exc)]}


def import_forum(data_dir, collection, url):
    try:
        post = _forum_post(url)
        result = {"items": [], "issues": []}
        expected = {t["key"] for t in collection.get("targets", [])}
        matched = set()
        for item in post["items"][:12]:
            try:
                part = _fetch_listed(data_dir, collection, url, post["title"], item)
            except (requests.RequestException, ValueError, MediaError) as exc:
                result["issues"].append(_issue(exc, name=item["label"]))
                continue
            result["items"].extend(part["items"])
            result["issues"].extend(part["issues"])
            matched.update(c["key"] for c in part["items"] if c.get("season_matched"))
            if expected and matched == expected:
                break
        result["season"] = {
            "matched": sorted(matched),
            "unresolved": sorted(expected - matched),
        }
        result["attachments"] = _attachment_choices(post)
        return result
    except (requests.RequestException, ValueError, MediaError) as exc:
        return {"items": [], "issues": [_issue(exc)]}


def complete_forum_season(data_dir, collection):
    listing = search_forum(data_dir, collection, automatic=True)
    posts = listing["items"]
    if len(posts) == 1:
        result = import_forum(data_dir, collection, posts[0]["url"])
        return {**result, "posts": posts}
    issues = list(listing["issues"])
    if not issues:
        issues.append(
            {
                "code": "FORUM_CHOOSE_POST" if posts else "FORUM_NO_MATCH",
                "message": "有多个对应字幕帖，请选择一个版本匹配整季"
                if posts
                else "未找到对应字幕帖，可继续查版面或粘贴原帖地址",
            }
        )
    return {"items": [], "posts": posts, "issues": issues}


def moviehash(path):
    size = path.stat().st_size
    if size < 131072:
        return None
    with path.open("rb") as f:
        first = f.read(65536)
        f.seek(-65536, 2)
        last = f.read(65536)
    checksum = (
        size + sum(struct.unpack("<8192Q", first)) + sum(struct.unpack("<8192Q", last))
    ) & 0xFFFFFFFFFFFFFFFF
    return f"{checksum:016x}"


def _canonical(params):
    """The API redirects any query that is not sorted and lower-case."""
    return sorted((key, str(value).lower()) for key, value in params.items())


def _os_base_url(raw):
    if not raw or not isinstance(raw, str):
        return OS_API
    candidate = raw.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate.lstrip("/")
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except (TypeError, ValueError):
        return OS_API
    if (
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.hostname.lower() in _OS_HOSTS
        and not parsed.username
        and not parsed.password
        and port in (None, 443)
    ):
        return f"https://{parsed.hostname.lower()}/api/v1/"
    return OS_API


def _os_api_target(address):
    try:
        parsed = urlsplit(address)
        port = parsed.port
    except (TypeError, ValueError):
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.hostname.lower() in _OS_HOSTS
        and not parsed.username
        and not parsed.password
        and port in (None, 443)
        and parsed.path.startswith("/api/v1/")
    )


_OS_SESSIONS_LOCK = threading.Lock()
_OS_SESSIONS: dict[tuple[bool, str], requests.Session] = {}


def _os_session(no_env: bool, proxy: str) -> requests.Session:
    key = (bool(no_env), proxy or "")
    with _OS_SESSIONS_LOCK:
        session = _OS_SESSIONS.get(key)
        if session is not None:
            return session
        session = requests.Session()
        if no_env:
            session.trust_env = False
        if proxy:
            session.proxies.update({"https": proxy, "http": proxy})
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        if len(_OS_SESSIONS) >= 8:
            old = _OS_SESSIONS.pop(next(iter(_OS_SESSIONS)))
            old.close()
        _OS_SESSIONS[key] = session
        return session


def _os_json(
    method, path, config, *, session_token=None, base_url=None, params=None, **kwargs
):
    headers = {"User-Agent": UA, "Api-Key": config["opensubtitles_key"]}
    if session_token:
        headers["Authorization"] = "Bearer " + session_token
    address = _os_base_url(base_url) + path
    query = {"params": _canonical(params)} if params else {}
    routing = _routing.get() or config
    proxy = (
        proxy_address(routing)
        if routing and "subtitles" in routing.get("proxy_services", [])
        else ""
    )

    def _run(send):
        nonlocal address, query
        response = None
        for _ in range(3):
            response = send(
                method,
                address,
                headers=headers,
                timeout=(5, 20),
                allow_redirects=False,
                **query,
                **kwargs,
            )
            if method != "GET" or response.status_code not in (301, 302, 307, 308):
                break
            # Follow the canonical address, but never carry the key to another host.
            target = urljoin(address, response.headers.get("Location", ""))
            if not _os_api_target(target):
                break
            address, query = target, {}
        return response

    if requests.request is _ORIG_REQUEST:
        response = _run(_os_session(routing is not None, proxy).request)
    else:
        if proxy and "proxies" not in kwargs:
            kwargs = {**kwargs, "proxies": {"https": proxy}}
        response = _run(requests.request)
    if response.status_code in (401, 403):
        raise MediaError(
            "SUBTITLE_AUTH", f"OpenSubtitles 授权失效，请在{settings_path('opensubtitles_key')}检查账号和应用密钥",
            field="opensubtitles_key",
        )
    if response.status_code in (406, 429):
        wait = response.headers.get("Retry-After", "3600")
        seconds = int(wait) if wait.isdecimal() else 3600
        DOMAIN_LIMITER.note_retry_after(address, wait)
        error = MediaError(
            "SUBTITLE_QUOTA", f"OpenSubtitles 请求受限，{seconds} 秒后可重试"
        )
        error.delay = seconds
        raise error
    if response.status_code >= 300:
        raise MediaError("SUBTITLE_NETWORK", "OpenSubtitles 服务暂不可用")
    return response.json()


def _os_candidates(config, collection, row, target):
    work = collection["work"]
    p = Path(row["source"])
    params = {
        "languages": "ze,zh-cn,zh-tw",
        "type": "movie" if work["kind"] == "movie" else "episode",
    }
    fingerprint = moviehash(p)
    if fingerprint:
        params["moviehash"] = fingerprint
    if work.get("provider") == "tmdb":
        if work["kind"] == "movie":
            params["tmdb_id"] = work["source_id"]
        else:
            params.update(
                parent_tmdb_id=work["source_id"],
                season_number=target["season"],
                episode_number=target["episode"],
            )
    elif target.get("tmdb_episode_id"):
        params["tmdb_id"] = target["tmdb_episode_id"]
    else:
        params["query"] = work.get("original_title") or work["title"]
    options = []
    for item in _os_json("GET", "subtitles", config, params=params).get("data", []):
        a = item.get("attributes", {})
        feature = a.get("feature_details") or {}
        feature_type = str(feature.get("feature_type") or "").casefold()
        if feature_type and feature_type != (
            "movie" if work["kind"] == "movie" else "episode"
        ):
            continue
        evidence = False
        if work["kind"] == "tv" and work["provider"] == "tmdb":
            if any(
                feature.get(field) is not None and str(feature[field]) != str(actual)
                for field, actual in [
                    ("season_number", target["season"]),
                    ("episode_number", target["episode"]),
                    ("parent_tmdb_id", work["source_id"]),
                ]
            ):
                continue
            evidence = all(
                feature.get(field) is not None
                for field in ("season_number", "episode_number", "parent_tmdb_id")
            )
        elif work["kind"] == "movie":
            ids = work.get("external_ids") or {}
            expected = (
                work["source_id"]
                if work["provider"] == "tmdb"
                else ids.get("tmdb") or ids.get("tmdb_id")
            )
            if (
                expected
                and feature.get("tmdb_id")
                and str(expected) != str(feature["tmdb_id"])
            ):
                continue
            evidence = bool(expected and str(feature.get("tmdb_id")) == str(expected))
        elif target.get("tmdb_episode_id") and feature.get("tmdb_id"):
            if str(target["tmdb_episode_id"]) != str(feature["tmdb_id"]):
                continue
            evidence = True
        for f in a.get("files", []):
            if not isinstance(f, dict) or f.get("file_id") is None:
                continue
            langs = language(a.get("language", ""))
            label = f.get("file_name") or a.get("release") or "字幕"
            has_full = (
                a.get("foreign_parts_only") is False
                and purpose(
                    label + " " + str(a.get("release") or ""), titles_of(work)
                )
                != "partial"
                and not a.get("ai_translated")
                and not a.get("machine_translated")
            )
            options.append(
                {
                    "id": "os:" + str(f["file_id"]),
                    "file_id": f["file_id"],
                    "label": label,
                    "key": row["key"],
                    "language": langs,
                    "purpose": "dialogue" if has_full else "unknown",
                    "trusted": bool(
                        evidence and fingerprint and a.get("moviehash_match") is True
                    ),
                    "source": "opensubtitles",
                    "attribution": (a.get("uploader") or {}).get("name", ""),
                }
            )
    return options


_os_tokens = {}
_os_login = threading.Lock()
OS_TOKEN_SECONDS = 12 * 3600


def _os_session_info(config, rejected=None):
    """Sign in once and reuse the token and VIP base URL."""
    if not config.get("opensubtitles_username"):
        raise MediaError(
            "SUBTITLE_AUTH", f"下载字幕需要用户授权，请在{settings_path('opensubtitles_username')}填写账号",
            field="opensubtitles_username",
        )
    fields = ("opensubtitles_key", "opensubtitles_username", "opensubtitles_password")
    account = token([config.get(f, "") for f in fields])
    with _os_login:
        cached = _os_tokens.get(account)
        if cached:
            if len(cached) == 3:
                value, base_url, expires = cached
            else:
                value, expires = cached
                base_url = OS_API
            if value and value != rejected and time.time() < expires:
                return value, base_url
            if rejected and value == rejected:
                _os_tokens.pop(account, None)
        login = _os_json(
            "POST",
            "login",
            config,
            json={
                "username": config["opensubtitles_username"],
                "password": config.get("opensubtitles_password", ""),
            },
        )
        value = login.get("token")
        if not value:
            raise MediaError(
                "SUBTITLE_AUTH", f"OpenSubtitles 登录失败，请在{settings_path('opensubtitles_username')}检查账号",
                field="opensubtitles_username",
            )
        base_url = _os_base_url(login.get("base_url"))
        _os_tokens[account] = (value, base_url, time.time() + OS_TOKEN_SECONDS)
        return value, base_url


def _os_session(config, rejected=None):
    return _os_session_info(config, rejected=rejected)[0]


def _os_request_link(config, file_id):
    session_token, base_url = _os_session_info(config)
    for attempt in range(2):
        try:
            kwargs = {"base_url": base_url} if base_url != OS_API else {}
            return _os_json(
                "POST",
                "download",
                config,
                session_token=session_token,
                json={"file_id": file_id},
                **kwargs,
            )
        except MediaError as exc:
            # An expired session is refused before any download credit is used.
            if exc.code != "SUBTITLE_AUTH" or attempt:
                raise
            session_token, base_url = _os_session_info(config, rejected=session_token)


def _os_download(config, data_dir, collection, opt):
    _os_session(config)
    # Persist an issued short-lived link privately so an interrupted file GET can
    # be retried during its lifetime without requesting another download credit.
    receipt = _once(
        data_dir,
        collection,
        "paid:" + opt["id"],
        lambda: {
            "value": _os_request_link(config, opt["file_id"]),
            "issued": time.time(),
        },
        charge=True,
    )
    if time.time() - receipt["issued"] >= 3 * 3600:
        raise MediaError(
            "SUBTITLE_LINK_EXPIRED", "临时字幕授权已过期，请重新选择字幕来源或上传文件"
        )
    result = receipt["value"]
    if not isinstance(result, dict) or not result.get("link"):
        raise MediaError("SUBTITLE_NETWORK", "OpenSubtitles 未返回有效下载地址，请重试")
    raw = _read(
        result["link"],
        {
            "api.opensubtitles.com",
            "vip-api.opensubtitles.com",
            "dl.opensubtitles.com",
            "www.opensubtitles.com",
            "opensubtitles.com",
        },
        LIMIT_FILE,
        "attachment",
    )
    name = Path(result.get("file_name") or opt["label"]).name
    meta = {k: opt[k] for k in ("key", "language", "purpose", "trusted", "attribution")}
    meta["remote_id"] = opt["id"]
    imported = import_subtitles(data_dir, collection, name, raw, "opensubtitles", meta)
    if not imported["items"]:
        raise MediaError("SUBTITLE_INVALID", "下载文件没有有效字幕，请选择其他候选")
    with database(data_dir) as db:
        db.execute(
            "UPDATE requests SET result=? WHERE collection=? AND id=?",
            (
                json.dumps({"issued": 0, "value": {}}),
                str(collection["id"]),
                "paid:" + opt["id"],
            ),
        )
    return imported


def renew_subtitle(data_dir, collection, candidate_id):
    """Explicitly release an unresolved reservation; never invalidate a saved subtitle."""
    ident = str(collection["id"])
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        candidate = db.execute(
            "SELECT 1 FROM subtitles WHERE collection=? AND id=?", (ident, candidate_id)
        ).fetchone()
        if not candidate or not str(candidate_id).startswith("os:"):
            return {
                "items": [],
                "issues": [
                    {
                        "code": "SUBTITLE_CANDIDATE",
                        "message": "找不到该 OpenSubtitles 候选",
                    }
                ],
            }
        activity = db.execute(
            "SELECT * FROM requests WHERE collection=? AND id IN (?,?)",
            (ident, "paid:" + candidate_id, "download:" + candidate_id),
        ).fetchall()
        for r in activity:
            if r["id"].startswith("download:") and r["state"] == "done":
                return {"items": json.loads(r["result"])["items"], "issues": []}
            if r["state"] == "pending" and time.time() - r["updated"] < 120:
                return {
                    "items": [],
                    "issues": [
                        {
                            "code": "SUBTITLE_REQUEST_PENDING",
                            "message": "已有下载请求正在执行，请稍后核对",
                        }
                    ],
                }
            if (
                r["state"] == "failed"
                and r["updated"] > time.time()
                and json.loads(r["result"]).get("code") == "SUBTITLE_QUOTA"
            ):
                return {"items": [], "issues": [json.loads(r["result"])]}
        db.execute(
            "DELETE FROM requests WHERE collection=? AND id IN (?,?)",
            (ident, "paid:" + candidate_id, "download:" + candidate_id),
        )
    return {"items": [], "issues": [], "renewed": True}


SEARCH_TTL = 6 * 3600


def _matching_subtitle(options, collection, row):
    from .decisions import chosen_subtitle_id

    chosen = chosen_subtitle_id(
        collection.get("decisions"), row["key"], version_id=row.get("version_id")
    )
    matching = [opt for opt in options if opt["id"] == chosen]
    if not matching:
        eligible = [
            opt for opt in options
            if opt["trusted"] and allowed(opt, collection.get("policy", {}))
        ]
        if eligible:
            def priority(opt):
                return {"zh-Hans": 0, "zh-Hant": 1, "zh": 2}.get(opt["language"], 3)

            rank = min(map(priority, eligible))
            matching = [opt for opt in eligible if priority(opt) == rank]
    return matching[0] if len(matching) == 1 else None


def search_episode(data_dir, config, collection, row, *, current=None):
    """只读已核验的一行。附件先进入私有缓存，调用者核对版本后才加入可选字幕。"""
    key = row["key"]
    result = {"items": [], "issues": []}
    staged = {**collection, "subtitle_preview": True}
    try:
        if config.get("mode") == "demo":
            if key not in ("S01E11", "S01E12"):
                return result
            exact = key == "S01E11"
            return import_subtitles(
                data_dir,
                staged,
                f"{key}.{'BD' if exact else 'TV'}.chs.srt",
                "1\n00:00:00,100 --> 00:00:02,000\n演示对白。\n".encode(),
                "demo-online",
                {
                    "key": key,
                    "trusted": exact,
                    "purpose": "dialogue",
                    "edition": "BD" if exact else "TV",
                    "attribution": "演示字幕组",
                },
            )
        if not config.get("opensubtitles_key"):
            raise MediaError(
                "SUBTITLE_AUTH", f"请在{settings_path('opensubtitles_key')}填写 OpenSubtitles 应用密钥",
                field="opensubtitles_key",
            )
        target = next(t for t in collection["targets"] if t["key"] == key)
        search_id = "search:" + token(
            [
                row["source"],
                stamp(row["source"]),
                key,
                collection["order"],
                config["opensubtitles_key"],
                row["source_identity"],
                row["version_id"],
            ]
        )
        options = _once(
            data_dir,
            collection,
            search_id,
            lambda: _os_candidates(config, collection, row, target),
            ttl=SEARCH_TTL,
        )
        result["items"] = options
        opt = _matching_subtitle(options, collection, row)
        if opt and (current is None or current()):
            part = _once(
                data_dir,
                collection,
                "download:" + opt["id"],
                lambda: _os_download(config, data_dir, staged, opt),
            )
            # 同一附件的付费回执可复用，匹配证据必须来自本次视频查询。
            result["downloaded"] = [
                {**item, "key": key, "trusted": opt["trusted"]} for item in part["items"]
            ]
            result["issues"].extend(part["issues"])
    except (MediaError, requests.RequestException, ValueError, OSError) as exc:
        result["issues"].append(_issue(exc, key=key))
        if hasattr(exc, "delay"):
            result["retry_after"] = exc.delay
    return result


def save_episode(data_dir, collection, row, result):
    """把候选与下载内容一起绑定本次视频，旧回执本身不能用于选字幕。"""
    video = [row["source_identity"], row["version_id"]]
    with database(data_dir) as db:
        db.executemany(
            "INSERT OR REPLACE INTO subtitles VALUES(?,?,?)",
            [
                (
                    str(collection["id"]), item["id"],
                    json.dumps({**item, "online_video": video}, ensure_ascii=False),
                )
                for item in [*result["items"], *result.get("downloaded", [])]
            ],
        )


def search_online(data_dir, config, collection, assets, decisions=None):
    """手工查询维持原有整批接口。后台直接使用已保存的报告行。"""
    from .workflow import build_plan

    decisions = decisions or {}
    rows = build_plan(data_dir, config, collection, assets, decisions)["rows"]
    result = {"items": [], "issues": []}
    for row in rows:
        if not row.get("source") or row["subtitle_satisfied"] or row["waived"]:
            continue
        part = search_episode(data_dir, config, {**collection, "decisions": decisions}, row)
        if part["items"]:
            save_episode(data_dir, collection, row, part)
        result["items"].extend(part["items"])
        result["issues"].extend(part["issues"])
    return result
