"""自动补全整季字幕包：给缺字幕的片单去 VCB 字幕论坛和喵萌奶茶屋找整季字幕包。

找到对得上这一季的包就下载、解开，放进这张片单的字幕候选；之后由平常的入库流程选用、
写成外挂字幕（``media/workflow.py`` 只自动选 ``season_matched`` 的候选）。和自动洗版一样
是独立的后台线程，每分钟最多查一张片单，查过的片单隔几天再查；缺的集变了（新下载了一集、
换了版本）会提前再查。

没有人把关，所以宁可漏掉也不选错：

- 帖子标题（VCB）或压缩包名（喵萌）里要有一段正好是作品名，后面只跟季号、年份这类不算
  名字的内容；第二季及以后必须写明季号，年份对不上的不要。这些和自动洗版是同一套判断。
- VCB 字幕论坛上对得上的帖子不止一个时不自动选（可能是没写季号的续作），留给你在「字幕」
  页挑。喵萌的包名里写着特典、剧场版、评论音轨或只有日文的不要。
- 包里的字幕按 ``match_season`` 对集：只写了 [01] 这种集号的，整季每一集都对得上才算；
  写明 S01E01 的逐集算。时间轴比视频长的，入库时本来就不会选。
- 片源对不上的不要：WEB 的集不用标明 BD 的包，BD 的集不用标明 WEB 的包。
- 只补还缺字幕、也没标「不再为此集补字幕」的集；已经选过字幕的集不动。
- 试过的字幕包记下来，下次不再重复下载；之后论坛或喵萌有了新的包再试。

另外，从 Plex 认领进来的作品以前一律标成「不再补字幕」。现在认领时不再这样标，已经标上
的在线程第一次运行时一次性取消（``lift_adoption_waivers``），缺的字幕和其他片单一样补。
"""

import json
import logging
import re
import threading
import unicodedata
from pathlib import PurePosixPath

import requests

from .background import BackgroundService
from .bd_structure import seasons_in
from .media import network, pack_sources
from .media.core import MediaError, token
from .media.ledger import classify_release_source
from .media.season_subtitles import pack_script
from .media.subtitles import database, overrun
from .orders import follows_broadcast
from .storage import dump

log = logging.getLogger(__name__)

TICK = 60                      # 后台线程多久醒一次
CHECK_INTERVAL = 3 * 86400     # 查过一次之后，隔多久再查这张片单
ERROR_INTERVAL = 6 * 3600      # 字幕站连不上时的重试间隔
MAX_ATTACHMENTS = 4            # 一个 VCB 帖子里最多试几个附件
MAX_GROUP_PACKS = 2            # 喵萌最多试几个包
STATE_ID = "pack-autofill"     # operations 库 requests 表里每张片单的状态行
_MARKER = "__subtitle_autofill__"
_LIFTED = "adoption-waivers-lifted"
_ARCHIVES = pack_sources.EXTENSIONS

# VCB 帖子标题里描述字幕本身的词：「【双语】」「简繁日字幕」「匹配VCB版简体字幕」等。
# 括号里的标签整个去掉；括号外只去掉用空格或斜杠隔开的整段，不碰紧挨着作品名的字。
# 季号和年份另外从原标题读。
_NOISE_WORDS = (
    r"(?:字幕|双语|雙語|简体|簡體|繁体|繁體|简中|簡中|繁中|简繁|簡繁|简日|簡日|繁日|中日|"
    r"特效|匹配|适配|適配|手抄|ocr)"
)
_FORUM_TAG = re.compile(
    rf"[\[【(（][^\[\]【】()（）]*{_NOISE_WORDS}[^\[\]【】()（）]*[\]】)）]", re.IGNORECASE
)
_FORUM_NOISE = re.compile(
    rf"(?:^|(?<=[\s/／|｜]))[^\s/／|｜\[\]【】()（）]*{_NOISE_WORDS}"
    rf"[^\s/／|｜\[\]【】()（）]*(?=$|[\s/／|｜])",
    re.IGNORECASE,
)


def _forum_name(text):
    return _FORUM_NOISE.sub(" ", _FORUM_TAG.sub(" ", text))
# 喵萌的包名是「作品名_片源_语言[_其他].7z」，例如 Komi-san_S2_BD_JPCH.7z。
_GROUP_SOURCES = {
    "bd": "bd", "bdrip": "bd", "bdmv": "bd", "web": "web", "nflx": "web", "tv": "",
}
# 语言标记和越靠前越好的顺序；只有日文（jpn）的包不要。
_GROUP_SCRIPTS = {
    "jpsc": 0, "chs": 0, "sc": 0, "zho": 1, "jpch": 1, "subs": 1, "sep": 1,
    "jptc": 2, "cht": 2, "tc": 2,
}
_GROUP_EXTRAS = {"ova", "oad", "oms", "sp", "movie", "comm", "sup", "dvd", "animation"}


def _tier(value):
    value = str(value or "").lower()
    if value in ("web", "tv"):
        return "web"
    if value in ("bdrip", "remux", "bd"):
        return "bd"
    return ""


def missing_rows(collection):
    """有视频、还缺字幕、也没标「不再为此集补字幕」的集。目标冲突的集还没定下留哪个文件，
    视频也没检查过，不算；已经有对得上的字幕、只等核对片外那几条的也不算。"""
    return [
        r
        for r in (collection.get("report") or {}).get("rows") or []
        if r.get("source")
        and not (
            r.get("subtitle_satisfied") or r.get("waived") or r.get("conflict")
            or r.get("subtitle_review")
        )
    ]


def _fingerprint(rows):
    return token(sorted((r["key"], str(r.get("version_id") or "")) for r in rows))


def unsupported(collection):
    """这张片单不自动找整季字幕包的原因；可以找时返回 ``None``。"""
    from .upgrade import rules

    work = collection.get("work") or {}
    if work.get("kind") != "tv":
        return "电影不自动找整季字幕包"
    if not follows_broadcast(collection):
        return "不是按播出顺序整理的片单，不自动找整季字幕包"
    try:
        rules.target_season(collection)
    except ValueError:
        return "跨季或特别篇的片单不自动找整季字幕包"
    if len(collection.get("targets") or []) < 2:
        return "只有一集的片单不自动找整季字幕包"
    return None


def title_reason(title, collection, *, forum=False):
    """帖子标题或包名不能用来自动补字幕的原因；可以用时返回 ``None``。"""
    from .upgrade import rules

    original = unicodedata.normalize("NFKC", str(title or "")).replace("_", " ")
    name = _forum_name(original) if forum else original
    if not rules.names_work(name, collection.get("work") or {}):
        return "标题和作品名对不上"
    season = rules.target_season(collection)
    advertised = seasons_in(original)
    if advertised and advertised != {season}:
        return "不是这一季的字幕"
    if not advertised and season != 1:
        return "标题没有写明是第几季"
    if rules.year_conflicts(original, collection):
        return "标题里的年份和播出年份对不上"
    return None


def group_name(name):
    """拆开喵萌的包名：``{"title", "source", "rank"}``；不能用时返回原因字符串。"""
    stem = PurePosixPath(name).stem
    stem = re.sub(r"_[0-9a-f]{7,8}$", "", stem, flags=re.IGNORECASE)
    words = [w for w in stem.split("_") if w]
    source, rank, chinese, title = "", None, False, []
    for word in words:
        low = word.casefold()
        if low in _GROUP_EXTRAS:
            return "特典、剧场版、评论音轨或图形字幕的包"
        if low in _GROUP_SOURCES:
            source = source or _GROUP_SOURCES[low]
        elif low in _GROUP_SCRIPTS:
            chinese = True
            rank = min(rank, _GROUP_SCRIPTS[low]) if rank is not None else _GROUP_SCRIPTS[low]
        elif low == "jpn":
            continue
        else:
            title.append(word)
    if not chinese:
        return "包名里没有中文字幕标记"
    return {"title": " ".join(title), "source": source, "rank": rank}


def _pack_source(label):
    """附件名明确写着的片源：``bd``、``web`` 或空串。"""
    found = classify_release_source(label, explicit_only=True)
    return {"disc": "bd", "bd": "bd", "web": "web"}.get(found, "")


def _source_conflicts(source, tiers):
    """包写明的片源和这些集的片源对不上。"""
    return bool(source) and bool(tiers) and source not in tiers


class _Run:
    """一次检查的结果。"""

    def __init__(self, collection, rows, tried):
        self.collection = collection
        self.remaining = {r["key"] for r in rows}
        self.durations = {r["key"]: r.get("duration_seconds") for r in rows}
        self.tiers = {t for t in (_tier(r.get("tier")) for r in rows)}
        # 有一集片源不明就不按片源挑：标明 BD 或 WEB 的包都可以试。
        if "" in self.tiers:
            self.tiers = set()
        self.tried = set(tried)
        self.policy = collection.get("policy") or {}
        self.matched = set()
        self.packs = []
        self.new_tries = []
        self.notes = []
        self.errors = []

    def identity(self, *parts):
        c = self.collection
        return token([*parts, c.get("order"), sorted(t["key"] for t in c["targets"])])[:24]

    def take(self, label, result, identity):
        self.errors.extend(result.get("issues") or [])
        matched = {
            i["key"]: i for i in result.get("items") or ()
            if i.get("season_matched") and i.get("key") in self.remaining
        }
        # 片外还有对白的不会自动选用：说清楚要去核对，不要写成已经对上。
        late = {k for k, i in matched.items() if self._runs_past(k, i)}
        got = matched.keys() - late
        self.new_tries.append(identity)
        if late:
            self.notes.append(f"{label}有 {len(late)} 集的字幕超出片长，请在「字幕」页核对")
        if got:
            self.matched |= got
            self.remaining -= got
            self.packs.append(label)

    def _runs_past(self, key, item):
        try:
            duration = float(self.durations.get(key) or 0)
        except (TypeError, ValueError):
            return False
        return overrun(item, duration) in {"body", "review"}

    def wants_script(self, script):
        if script == "zh-Hant":
            return self.policy.get("allow_traditional", True) and not self.policy.get(
                "strict_simplified"
            )
        return True


def _from_forum(folder, run):
    collection = run.collection
    listing = network.search_forum(folder, collection, automatic=True)
    run.errors.extend(listing.get("issues") or [])
    posts = [p for p in listing.get("items") or () if title_reason(p["label"], collection, forum=True) is None]
    if not posts:
        return
    if len(posts) > 1:
        run.notes.append(f"VCB 字幕论坛有 {len(posts)} 个对得上的字幕帖，请在「字幕」页选一个")
        return
    post = posts[0]["url"]
    try:
        detail = network._once(
            folder,
            {"id": "__forum__"},
            "post:" + token(post),
            lambda: network._forum_post(post),
            ttl=600,
        )
    except (MediaError, ValueError, requests.RequestException) as exc:
        run.errors.append(network._issue(exc, post=post))
        return
    # 帖子页上的完整标题再核对一遍：搜索结果里的标题可能被截短。
    if title_reason(detail.get("title"), collection, forum=True):
        return
    tried = 0
    for item in detail["items"]:
        if not run.remaining or tried >= MAX_ATTACHMENTS:
            return
        if PurePosixPath(item["label"]).suffix.lower() not in _ARCHIVES:
            continue
        if not run.wants_script(item.get("script")):
            continue
        if _source_conflicts(_pack_source(item["label"]), run.tiers):
            continue
        identity = run.identity(
            "vcb", network._safe_origin(post), network._attachment_identity(item["url"])
        )
        if identity in run.tried:
            continue
        tried += 1
        try:
            result = network._fetch_listed(folder, collection, post, detail["title"], item)
        except (MediaError, ValueError, OSError, requests.RequestException) as exc:
            run.errors.append(network._issue(exc, post=post, name=item["label"]))
            continue
        run.take(f"VCB 字幕论坛「{item['label']}」", result, identity)


def _group_package(folder, collection, address, name):
    def fetch():
        raw = network._read(address, pack_sources.GROUP_HOSTS, 96 * 1024**2, "attachment")
        return network.import_subtitles(
            folder,
            collection,
            name,
            raw,
            "nekomoe",
            {
                "post": pack_sources.GROUP_PAGE,
                "attribution": "喵萌奶茶屋",
                "package_script": pack_script(name),
            },
        )

    key = token([address, collection.get("order"), sorted(t["key"] for t in collection["targets"])])
    return network._once(folder, collection, "group-season:" + key, fetch)


def _from_group(folder, run):
    collection = run.collection
    try:
        index = pack_sources.group_index(folder)
    except (MediaError, ValueError, requests.RequestException) as exc:
        run.errors.append(network._issue(exc))
        return
    choices = []
    for address, name in index.items():
        parsed = group_name(name)
        if isinstance(parsed, str):
            continue
        if not parsed["title"] or title_reason(parsed["title"], collection) is not None:
            continue
        if parsed["rank"] == 2 and not run.wants_script("zh-Hant"):
            continue
        if _source_conflicts(parsed["source"], run.tiers):
            continue
        # 片源和这些集一样的排前面，其次简体，最后按包名。
        same = 0 if parsed["source"] and parsed["source"] in run.tiers else 1
        choices.append(((same, parsed["source"] != "bd", parsed["rank"], name), address, name))
    choices.sort()
    tried = 0
    for _, address, name in choices:
        if not run.remaining or tried >= MAX_GROUP_PACKS:
            return
        identity = run.identity("nekomoe", address)
        if identity in run.tried:
            continue
        tried += 1
        try:
            result = _group_package(folder, collection, address, name)
        except (MediaError, ValueError, OSError, requests.RequestException) as exc:
            run.errors.append(network._issue(exc, name=name))
            continue
        run.take(f"喵萌奶茶屋「{name}」", result, identity)


def fill(folder, collection, rows, tried=()):
    """给 ``rows`` 里缺字幕的集找整季字幕包，导入这张片单的字幕候选。

    优先查本地缓存的喵萌索引（<5ms），未补齐时再查限速较严的 VCB 论坛。
    """
    run = _Run(collection, rows, tried)
    for source in (_from_group, _from_forum):
        if not run.remaining:
            break
        source(folder, run)
    return run


def lift_adoption_waivers(library):
    """取消认领时给现有文件标的「不再补字幕」。只做一次，返回改了几张片单。"""
    folder = library.folder
    with database(folder) as db:
        if db.execute(
            "SELECT 1 FROM requests WHERE collection=? AND id=?", (_MARKER, _LIFTED)
        ).fetchone():
            return 0
    adopted_collections = [
        r["collection_id"]
        for r in library.store.all(
            "SELECT DISTINCT collection_id FROM audit WHERE action='adopted' AND collection_id IS NOT NULL"
        )
    ]
    lifted = 0
    for cid in adopted_collections:
        # 认领登记的版本没有下载任务；之后洗版换上的新版本有，用户给它标的不动。
        with database(folder) as db:
            adopted = {
                r["id"]
                for r in db.execute(
                    "SELECT id FROM episode_versions WHERE collection=? AND transfer_id=''",
                    (cid,),
                )
            }
        if not adopted:
            continue
        with library.guard:
            row = library.store.one("SELECT * FROM collections WHERE id=?", (cid,))
            if not row or row["state"] == "deleted":
                continue
            decisions = library.from_row(row)["decisions"]
            waivers = decisions.get("waivers_v2")
            if not isinstance(waivers, dict):
                continue
            changed = False
            for key, ids in list(waivers.items()):
                if not isinstance(ids, list):
                    continue
                kept = [v for v in ids if v not in adopted]
                if len(kept) != len(ids):
                    changed = True
                    if kept:
                        waivers[key] = kept
                    else:
                        del waivers[key]
            if not changed:
                continue
            with library.store.tx() as run:
                run(
                    "UPDATE collections SET decisions=?,next_run=0,updated=? WHERE id=?",
                    (dump(decisions), library.utcnow(), cid),
                )
            lifted += 1
    if lifted:
        library.record_activity(
            "subtitle_waive_lifted",
            f"{lifted} 张从 Plex 认领的片单不再标「不再补字幕」，缺的字幕会自动去找",
        )
        library.changed.set()
    with database(folder) as db:
        db.execute(
            "INSERT OR REPLACE INTO requests VALUES(?,?,'done',?,?)",
            (_MARKER, _LIFTED, json.dumps({"lifted": lifted}), library.now()),
        )
    return lifted


def enabled(config):
    return bool(config.get("subtitle_pack_autofill", True))


class SubtitleAutofill(BackgroundService):
    thread_name = "subtitle-autofill"
    join_timeout = 5
    failure_message = "自动补字幕检查失败"
    logger = log
    #: 演示模式不连外网。测试把它设成 True，再换掉 ``fill``。
    in_demo = False

    def __init__(self, library):
        self.library = library
        self.wake = threading.Event()
        BackgroundService.__init__(self, wake=self.wake)
        self.checking = threading.Lock()
        self.fill = fill
        self._lifted = False

    def _step(self):
        self.run_once()
        return TICK

    def _failure_delay(self, failures):
        return TICK * min(1 + failures, 10)

    # ---- 状态 ----

    def _states(self):
        with database(self.library.folder) as db:
            rows = db.execute(
                "SELECT collection, result FROM requests WHERE id=?", (STATE_ID,)
            ).fetchall()
        found = {}
        for row in rows:
            try:
                value = json.loads(row["result"])
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                found[row["collection"]] = value
        return found

    def state(self, cid):
        with database(self.library.folder) as db:
            row = db.execute(
                "SELECT result FROM requests WHERE collection=? AND id=?",
                (str(cid), STATE_ID),
            ).fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row["result"])
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save(self, cid, **fields):
        value = {**self.state(cid), **fields}
        value["tried"] = list(dict.fromkeys(value.get("tried") or []))[-200:]
        with database(self.library.folder) as db:
            db.execute(
                "INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?)",
                (
                    str(cid),
                    STATE_ID,
                    str(value.get("state") or "idle"),
                    json.dumps(value, ensure_ascii=False),
                    float(value.get("checked") or 0),
                ),
            )
        return value

    def request(self, cid):
        """尽快查一次这张片单。"""
        self.library.collection(cid)
        self._save(cid, next=0.0, missing="", state="queued", message="已排队，马上去找")
        self.wake.set()
        return self.describe(self.library.collection(cid))

    # ---- 挑片单 ----

    def _active(self, config):
        return enabled(config) and (config.get("mode") != "demo" or self.in_demo)

    def _due(self, now):
        states = self._states()
        best = None
        for c in self.library.listed():
            if c.get("cancelled") or c.get("state") != "active":
                continue
            rows = missing_rows(c)
            if not rows or unsupported(c):
                continue
            st = states.get(c["id"]) or {}
            if st.get("missing") == _fingerprint(rows) and float(st.get("next") or 0) > now:
                continue
            rank = float(st.get("checked") or 0)
            if best is None or rank < best[0]:
                best = (rank, c["id"])
        return best and best[1]

    def run_once(self):
        """做一轮：先取消认领时标的「不再补字幕」（只一次），再查一张到期的片单。"""
        if not self._lifted:
            lift_adoption_waivers(self.library)
            self._lifted = True
        if not self._active(self.library.config()):
            return None
        cid = self._due(self.library.now())
        return self.check(cid) if cid else None

    # ---- 检查 ----

    def check(self, cid):
        """查一张片单；返回保存下来的状态。"""
        with self.checking:
            library = self.library
            c = library.collection(cid)
            config = library.config()
            now = library.now()
            if c.get("cancelled") or c.get("state") != "active":
                return None
            rows = missing_rows(c)
            fingerprint = _fingerprint(rows)
            if not rows:
                return self._save(
                    cid, state="idle", message="", missing=fingerprint, next=now + CHECK_INTERVAL
                )
            reason = unsupported(c)
            if reason:
                return self._save(
                    cid, state="unsupported", message=reason, missing=fingerprint,
                    next=now + CHECK_INTERVAL,
                )
            prior = self.state(cid)
            try:
                with network.online_routes(config):
                    run = self.fill(library.folder, c, rows, prior.get("tried") or ())
            except Exception:
                # 记下这次出错，隔几小时再查，不要每分钟都撞在同一张片单上。
                self._save(
                    cid, state="error", message="自动找字幕包时出错，稍后再试",
                    missing=fingerprint, checked=now, next=now + ERROR_INTERVAL,
                )
                raise
            tried = [*(prior.get("tried") or []), *run.new_tries]
            if run.matched:
                text = f"从{'、'.join(run.packs)}对上 {len(run.matched)} 集"
                library.wake(cid, audit=("subtitle_autofill", "自动补字幕：" + text))
                return self._save(
                    cid, state="found", message=text + "，正在选用", missing=fingerprint,
                    checked=now, next=now + CHECK_INTERVAL, tried=tried,
                    matched=sorted(run.matched),
                )
            if run.notes:
                state, message, delay = "choose", "；".join(run.notes), CHECK_INTERVAL
            elif run.errors and not run.new_tries:
                # 论坛限流、网络不通这类一时的问题只写在作品页上，不进日志的「待处理」：
                # 几百张片单排着队查时，一次限流就会刷出几百条。
                first = run.errors[0]
                state, delay = "error", ERROR_INTERVAL
                message = "暂时没找成：" + str(first.get("message") or "字幕站暂不可用")
            else:
                state, delay = "none", CHECK_INTERVAL
                message = "VCB 字幕论坛和喵萌奶茶屋暂时没有对得上这一季的整季字幕包"
            return self._save(
                cid, state=state, message=message, missing=fingerprint, checked=now,
                next=now + delay, tried=tried, matched=[],
            )

    def describe(self, collection):
        """作品页上的一句话。"""
        config = self.library.config()
        st = self.state(collection["id"])
        rows = missing_rows(collection)
        result = {
            "enabled": enabled(config),
            "state": st.get("state") or "idle",
            "text": "",
            "last_checked_at": float(st.get("checked") or 0),
            "next_check_at": float(st.get("next") or 0),
        }
        if not rows:
            return result
        if not enabled(config):
            result["text"] = "自动补全整季字幕包没有开启"
        elif not self._active(config):
            result["state"] = "unsupported"
            result["text"] = "演示模式不连外网，不自动找整季字幕包"
        elif reason := unsupported(collection):
            result["text"] = reason
        elif collection.get("cancelled") or collection.get("state") != "active":
            result["text"] = "片单已停止或暂停，恢复后再自动找字幕包"
        elif st.get("missing") != _fingerprint(rows) or result["state"] == "queued":
            result["state"] = "queued"
            result["text"] = "排队中，稍后自动去 VCB 字幕论坛和喵萌奶茶屋找整季字幕包"
        else:
            result["text"] = st.get("message") or ""
        return result
