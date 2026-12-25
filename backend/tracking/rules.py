"""Pure, side-effect-free RSS evaluation, per-round deduplication, and live preview rule engine."""

import hashlib
import re
import unicodedata
from functools import cached_property

from .. import uncounted
from ..bd_structure import bonus_material, episode_evidence, has_recap_marker
from ..media.core import episode_key
from ..media.ledger import classify_release_source, tier_rank
from ..release_groups import credited_groups, preferred_name, same_group
from ..settings import validate_safe_regex

_BATCH_RANGE = re.compile(
    r"(?<![a-z0-9])(?<!\d\.)(?:s\d{1,2}[. _-]*)?(?:ep(?:isode)?[. ]*|e|第\s*)?"
    r"(\d{1,3})(?:v\d+)?\s*(?:集|話|话)?\s*[-–~～至到]\s*(?:s\d{1,2}[. _-]*e|ep(?:isode)?[. ]*|e|第\s*)?"
    r"(\d{1,3})(?:v\d+)?(?!\d|\.\d)",
    re.IGNORECASE,
)
_BATCH_WORD = re.compile(
    r"合集|全集|全\s*\d{1,3}\s*[集話话回]|\bbatch\b|\bcomplete\b|\bfull\s+season\b",
    re.IGNORECASE,
)
# 「Season 2 - 50」「Part 2 - 14」里的 2 是季号或分段号，后面的才是集号，不是第 2–50 集。
# 破折号两侧都有空格才算；「Season 1-2」仍是范围。
_LABEL_BEFORE_EPISODE = re.compile(
    r"(?<![a-z0-9])(?:season|part|cour)[ ._-]*\d{1,2}(?=\s+[-–]\s+\d)", re.IGNORECASE
)
_TECHNICAL_MASK = re.compile(
    r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\b(?:8|10|12)[- ]bit\b|\[(?:360|480|540|576|720|1080|2160)\]"
    r"|(?<![a-z])(?:vol(?:ume)?s?|dis[ck]s?)[ ._-]*\d{1,3}(?:\s*[-–~～]\s*\d{1,3})?",
    re.IGNORECASE,
)
_FIN_MARKER = re.compile(
    r"[\[【][^\]】]{0,16}(?:\s|^|\d)(?:fin|end|完)\s*[\]】]|(?<![a-z0-9])(?:fin|end)(?![a-z0-9])",
    re.IGNORECASE,
)

# 真的交给下载器的判定。submit_primary：主字幕组的版本来替换已入库的其他字幕组版本。
SUBMIT_VERDICTS = ("submit", "submit_v2", "submit_primary")
SUBMIT_VERDICTS_SQL = "(" + ",".join(f"'{v}'" for v in SUBMIT_VERDICTS) + ")"

# 其他字幕组的下载交给下载器这么久还没下完就算卡住：主字幕组发布了就不再等它。
STUCK_SECONDS = 3600


def feed_key(feed: dict) -> str:
    """一个订阅源的身份，记在它下过的条目上：之后换了主字幕组，凭它认出哪些集不是
    现在的主字幕组下的。地址只记摘要，不把密钥写进记录。"""
    ftype = str(feed.get("type") or "")
    if ftype == "mikan" and feed.get("bangumi_id"):
        return f"mikan:{feed['bangumi_id']}:{feed.get('subgroup_id') or ''}"
    if feed.get("keyword"):
        return f"{ftype}:{feed['keyword']}"
    url = str(feed.get("url") or "")
    return f"{ftype}:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def is_batch_title(title: str) -> bool:
    clean = unicodedata.normalize("NFKC", str(title or ""))
    if _BATCH_WORD.search(clean):
        return True
    # 换成「#」而不是空格，免得前面的数字（「作品名 3 Part 2 - 14」）又和集号连成范围。
    masked = _TECHNICAL_MASK.sub(" ", _LABEL_BEFORE_EPISODE.sub("#", clean))
    for start, end in _BATCH_RANGE.findall(masked):
        if int(start) < int(end):
            return True
    return False


def is_fin_title(title: str) -> bool:
    clean = unicodedata.normalize("NFKC", str(title or ""))
    return bool(_FIN_MARKER.search(clean))


class _Batch:
    """只在同一轮匹配中复用规则和片单范围，按原判断顺序延迟求值。"""

    def __init__(self, collection):
        self.targets = collection.get("targets") or []
        self.patterns = {}

    def regex(self, pattern):
        text = str(pattern or "").strip()
        if text not in self.patterns:
            try:
                self.patterns[text] = validate_safe_regex(text)
            except (re.error, ValueError):
                self.patterns[text] = False  # None 表示留空，False 表示无效。
        return self.patterns[text]

    @cached_property
    def season(self):
        seasons = [t.get("season") for t in self.targets if isinstance(t, dict)]
        return min((int(n) for n in seasons if n not in (None, 0)), default=0 if 0 in seasons else 1)

    @cached_property
    def keys(self):
        return {t["key"] for t in self.targets if isinstance(t, dict) and t.get("key")}


def _primary_group(item: dict) -> str:
    if item.get("group"):
        return str(item["group"]).strip()
    groups = item.get("groups") or credited_groups(item.get("title", ""))
    return str(groups[0]).strip() if groups else ""


def evaluate_item(
    item: dict,
    sub: dict,
    collection: dict,
    *,
    installed_versions: dict | None = None,
    in_flight: dict | None = None,
    seen_hashes: set[str] | None = None,
    global_exclude: str = "",
    allow_global_v2: bool = False,
    _batch: _Batch | None = None,
) -> dict:
    """Pure decision function for one RSS item against subscription rules and library state.

    ``item["backup"]`` marks an item from a backup subgroup's feed: it is downloaded only
    while the primary subgroup has not released that episode, and a later primary release
    replaces it. ``installed_versions`` / ``in_flight`` entries carry ``backup`` the same way.
    """
    title = str(item.get("title") or "").strip()
    rules = sub.get("rules") or {}
    item_group = _primary_group(item)
    item_groups = list(item.get("groups") or ([item_group] if item_group else []))
    item_backup = bool(item.get("backup"))
    parsed: dict = {
        "season": None,
        "raw_episode": None,
        "mapped_episode": None,
        "target_key": None,
        "revision": 1,
        "group": item_group,
        "is_fin": is_fin_title(title),
    }
    if item_backup:
        parsed["backup"] = True
    if item.get("feed_key"):
        parsed["feed_key"] = item["feed_key"]

    def result(verdict: str, reason: str) -> dict:
        return {"verdict": verdict, "reason": reason, "parsed": parsed}

    # 1. Global & subscription exclude regexes
    batch = _batch or _Batch(collection)
    global_ex = batch.regex(global_exclude)
    if global_ex and global_ex.search(title):
        return result("skipped_regex", "命中全局排除规则")

    sub_ex = batch.regex(rules.get("exclude_regex"))
    if sub_ex is False:
        return result("skipped_regex", "订阅排除正则无效")
    if sub_ex and sub_ex.search(title):
        return result("skipped_regex", "命中订阅排除规则")

    # 2. Subscription include regex / resolution / release_group whitelist
    sub_in = batch.regex(rules.get("include_regex"))
    if sub_in is False:
        return result("skipped_regex", "订阅包含正则无效")
    if sub_in and not sub_in.search(title):
        return result("skipped_regex", "未命中订阅包含规则")

    want_res = str(rules.get("resolution") or "").strip()
    if want_res and not re.search(
        rf"(?<!\d){re.escape(want_res)}(?![a-z0-9])", title, re.IGNORECASE
    ):
        return result("skipped_regex", f"分辨率不符（要求 {want_res}）")

    # 「限定字幕组」只管主订阅源；备用字幕组的源本来就是另一个组。
    want_group = str(rules.get("release_group") or "").strip()
    if want_group and not item_backup:
        wanted_norm = preferred_name(want_group)
        norm_groups = {preferred_name(g) for g in item_groups if g}
        if wanted_norm not in norm_groups and want_group.casefold() not in title.casefold():
            return result("skipped_regex", f"字幕组不符（要求 {want_group}）")

    # 3. Multi-episode range / batch release check
    skip_batches = rules.get("skip_batches", True)
    if skip_batches and is_batch_title(title):
        return result("skipped_batch", "已跳过合集或多集范围包")

    # 3.5 Reject explicit BD / Remux / disc releases from automated WEB RSS tracking & v2 swaps
    source_kind = classify_release_source(title, explicit_only=True)
    parsed["source_kind"] = source_kind
    if source_kind in {"bd", "disc"}:
        return result(
            "skipped_bd_source",
            "已跳过 BD/Remux/原盘发布（新番追更仅自动下载 WEB 放送单集）",
        )

    # 4. Episode evidence parsing (decimals always refused; recaps/SP/OVA honor skip_specials)
    work = collection.get("work") or {}
    default_season = batch.season
    evidence = episode_evidence(title, default_season=default_season, work=work)
    skip_specials = bool(sub.get("skip_specials", True))
    if evidence.is_decimal_or_recap:
        return result("skipped_special", "已跳过小数集或无编号总集篇")
    special = evidence.special and default_season != 0
    if skip_specials and (
        special or bonus_material(title, default_season, work) or has_recap_marker(title)
    ):
        return result("skipped_special", "已跳过特典、特别篇或总集篇")
    if not evidence.numbers or len(evidence.numbers) != 1:
        return result("skipped_unparsed", "无法从标题唯一解析单集集号")

    season = evidence.season if evidence.season is not None else default_season
    # 元数据站把续作并进同一季、字幕组却写「S2」时，用户指定的季号优先。S00 仍是特别篇。
    named_season = season
    if rules.get("season") is not None and season:
        season = int(rules["season"])
    raw_ep = int(evidence.numbers[0])
    revision = max(1, int(evidence.revision or 1))
    parsed["season"] = season
    parsed["raw_episode"] = raw_ep
    parsed["revision"] = revision

    # 5. Episode offset and start_episode check
    offset = int(sub.get("episode_offset") or 0)
    start_ep = int(sub.get("start_episode") or 1)
    mapped_ep = raw_ep + offset
    parsed["mapped_episode"] = mapped_ep
    if mapped_ep < 1 or mapped_ep < start_ep:
        return result(
            "skipped_before_start",
            f"换算后集号 E{mapped_ep:02d} 低于起始集数 E{start_ep:02d}",
        )
    target_key = episode_key(season, mapped_ep)
    parsed["target_key"] = target_key

    # 6. Target scope check
    if target_key not in batch.keys and collection.get("target_mode") != "dynamic":
        return result(
            "skipped_out_of_scope", f"目标集 {target_key} 不在当前季档案范围内"
        )
    if uncounted.entries(collection).get(target_key, {}).get("by") == "user":
        return result("skipped_out_of_scope", f"{target_key} 已标为不计入这张片单")

    # 7. Installed & in-flight version comparison (never downgrade BD; never duplicate in-flight)
    verdict = "submit"
    reason = f"命中追更规则，映射到 {target_key}"
    if named_season != season:
        reason += f"（标题写的是第 {named_season} 季，按指定的第 {season} 季）"
    installed = (installed_versions or {}).get(target_key)
    flight = (in_flight or {}).get(target_key)
    if installed:
        inst_tier = str(installed.get("tier") or "unknown").lower()
        inst_rev = max(1, int(installed.get("revision") or 1))
        inst_group = str(installed.get("release_group") or "").strip()
        if tier_rank(inst_tier) >= tier_rank("bdrip"):
            return result("skipped_already_bd", f"{target_key} 已入库 BD 版本，绝不降级")
        same_group = bool(
            item_group
            and inst_group
            and preferred_name(item_group) == preferred_name(inst_group)
        )
        # backup：已入库的不是现在的主字幕组下的（备用字幕组，或换下来的旧主字幕组）。
        # 同一个组的发布不算换组，按修订版的规则走。
        if (
            not item_backup
            and installed.get("backup")
            and inst_tier == "web"
            and not _shares_group(item_group, inst_group)
        ):
            if flight and not flight.get("backup"):
                return result(
                    "skipped_in_flight", f"{target_key} 主字幕组的版本已在下载队列中"
                )
            verdict = "submit_primary"
            reason = f"主字幕组发布了 {target_key}，替换已入库的其他字幕组版本"
        elif item_backup and not same_group:
            return result(
                "skipped_backup", f"{target_key} 已入库，备用字幕组的发布不再下载"
            )
        elif revision <= inst_rev:
            return result(
                "skipped_lower_rev",
                f"{target_key} 已入库 v{inst_rev}，跳过同版或更低版本 v{revision}",
            )
        elif (
            allow_global_v2
            and bool(sub.get("allow_v2_replace"))
            and inst_tier == "web"
            and same_group
        ):
            if flight and int(flight.get("revision") or 1) >= revision:
                return result(
                    "skipped_in_flight",
                    f"{target_key} v{flight.get('revision') or revision} 已在下载队列中",
                )
            verdict = "submit_v2"
            reason = f"同组修订更新：{target_key} v{inst_rev} → v{revision}"
        else:
            return result(
                "skipped_v2_disabled",
                f"{target_key} 发现 v{revision}，但未开启同组 v2 洗集或字幕组不一致",
            )
    elif flight:
        flight_tier = str(flight.get("tier") or "web").lower()
        flight_rev = max(1, int(flight.get("revision") or 1))
        if tier_rank(flight_tier) >= tier_rank("bdrip"):
            return result("skipped_already_bd", f"{target_key} 已有 BD 任务在途，跳过 WEB 追更")
        if (
            not item_backup
            and flight.get("backup")
            and not _shares_group(item_group, str(flight.get("release_group") or ""))
        ):
            hours = STUCK_SECONDS // 3600
            if not flight.get("stuck"):
                # 正常在下的先下完入库再换；两个都下完再挑会留下一个清不掉的下载。
                return result(
                    "deferred_primary",
                    f"{target_key} 其他字幕组的版本还在下载，入库后再换成主字幕组的版本"
                    f"（超过 {hours} 小时没下完就直接下主字幕组的）",
                )
            # 卡住了：直接下主字幕组的，轮询收尾时删掉卡住的那个下载。
            verdict = "submit"
            reason = (
                f"{target_key} 其他字幕组的下载超过 {hours} 小时没下完，"
                "改下主字幕组的版本，卡住的下载会删掉"
            )
        else:
            return result(
                "skipped_in_flight",
                f"{target_key} v{flight_rev} 正在下载或待入库，跳过重复/在途候选（待入库后再评估修订）",
            )

    # 8. Infohash deduplication
    ih = str(item.get("infohash") or "").strip().lower()
    if ih and seen_hashes and ih in seen_hashes:
        return result("skipped_duplicate", "该种子哈希已在订阅记录中处理过")

    return result(verdict, reason)


def _shares_group(a: str, b: str) -> bool:
    """两个发布署名有同一个组；读不出组名时当作同组，不凭空换组。"""
    if not a.strip() or not b.strip():
        return True
    return same_group(a, b)


def _preferred_groups(sub: dict, installed: dict, in_flight: dict) -> set[str]:
    names: set[str] = set()
    rules = sub.get("rules") or {}
    if rules.get("release_group"):
        names.add(preferred_name(str(rules["release_group"])))
    for feed in sub.get("feeds") or []:
        if isinstance(feed, dict) and feed.get("subgroup_name"):
            names.add(preferred_name(str(feed["subgroup_name"])))
    for entry in (installed or {}).values():
        if entry.get("release_group"):
            names.add(preferred_name(str(entry["release_group"])))
    for entry in (in_flight or {}).values():
        if entry.get("release_group"):
            names.add(preferred_name(str(entry["release_group"])))
    names.discard("")
    return names


def evaluate_batch(
    items: list[dict],
    sub: dict,
    collection: dict,
    *,
    installed_versions: dict | None = None,
    in_flight: dict | None = None,
    seen_hashes: set[str] | None = None,
    global_exclude: str = "",
    allow_global_v2: bool = False,
) -> list[dict]:
    """Evaluate a batch of RSS items and select at most ONE optimal candidate per target_key."""
    installed = installed_versions or {}
    flight = in_flight or {}
    batch = _Batch(collection)
    decisions = [
        evaluate_item(
            item,
            sub,
            collection,
            installed_versions=installed,
            in_flight=flight,
            seen_hashes=seen_hashes,
            global_exclude=global_exclude,
            allow_global_v2=allow_global_v2,
            _batch=batch,
        )
        for item in items
    ]

    # Group winning candidates by target_key to prevent duplicate submissions in the same round.
    winners_by_key: dict[str, list[int]] = {}
    for idx, dec in enumerate(decisions):
        if dec["verdict"] in SUBMIT_VERDICTS:
            tkey = dec["parsed"].get("target_key")
            if tkey:
                winners_by_key.setdefault(tkey, []).append(idx)

    pref_groups = _preferred_groups(sub, installed, flight)
    for tkey, indices in winners_by_key.items():
        if len(indices) <= 1:
            continue
        inst_group = preferred_name(str((installed.get(tkey) or {}).get("release_group") or ""))
        flight_group = preferred_name(str((flight.get(tkey) or {}).get("release_group") or ""))

        def _rank(idx: int):
            p = decisions[idx]["parsed"]
            grp = preferred_name(str(p.get("group") or ""))
            primary = 0 if p.get("backup") else 1
            exact_match = 1 if (grp and grp in {inst_group, flight_group} - {""}) else 0  # noqa: B023 — _rank 只在本轮的 max() 里调用
            pref_match = 1 if (grp and grp in pref_groups) else 0
            rev = int(p.get("revision") or 1)
            # The primary subgroup first, then exact/preferred group match, then highest
            # revision, then earliest index (backup feeds come after the primary one).
            return (primary, exact_match, pref_match, rev, -idx)

        best_idx = max(indices, key=_rank)
        best = decisions[best_idx]["parsed"]
        best_rev = int(best.get("revision") or 1)
        for idx in indices:
            if idx == best_idx:
                continue
            if decisions[idx]["parsed"].get("backup") and not best.get("backup"):
                decisions[idx] = {
                    **decisions[idx],
                    "verdict": "skipped_backup",
                    "reason": f"主字幕组也发布了 {tkey}，不用备用字幕组的版本",
                }
            else:
                decisions[idx] = {
                    **decisions[idx],
                    "verdict": "skipped_duplicate",
                    "reason": f"同轮已有更优候选对应 {tkey}（v{best_rev}），跳过重复提交",
                }

    # Final same-round infohash deduplication across distinct winners.
    round_hashes: set[str] = set()
    for idx, dec in enumerate(decisions):
        if dec["verdict"] not in SUBMIT_VERDICTS:
            continue
        ih = str(items[idx].get("infohash") or "").strip().lower()
        if ih:
            if ih in round_hashes:
                decisions[idx] = {
                    **dec,
                    "verdict": "skipped_duplicate",
                    "reason": "同轮存在相同哈希的重复条目",
                }
            else:
                round_hashes.add(ih)

    return decisions


def without_backup_copies(collected: list[tuple[dict, dict]]) -> list[tuple[dict, dict]]:
    """同一条发布（合作发布）同时出现在主订阅源和备用字幕组的源里时，只留主订阅源那条。

    ``collected`` 是 ``(订阅源, 条目)``，条目带 ``backup``。
    """
    primary = {item.get("guid") for _, item in collected if not item.get("backup")}
    return [
        (feed, item)
        for feed, item in collected
        if not (item.get("backup") and item.get("guid") in primary)
    ]


def _feed_label(feed_spec: dict) -> str:
    return str(
        feed_spec.get("subgroup_name")
        or feed_spec.get("keyword")
        or feed_spec.get("type")
        or ""
    )


def preview_feeds(
    feed_specs: list[dict],
    rules_draft: dict,
    collection: dict,
    config: dict,
    *,
    installed_versions: dict | None = None,
    in_flight: dict | None = None,
    mode: str = "demo",
    data_dir=None,
    resolver=None,
) -> dict:
    """Fetch the feeds (the primary one, then backups) and simulate rule decisions on all
    of their items together, with zero database or transfer side effects.

    A feed that cannot be read is listed in ``feed_errors``; when none can be read the
    first error is raised.
    """
    from ..transfers.torrents import TransferError
    from .feeds import fetch_feed

    items: list[dict] = []
    statuses: list[int] = []
    feed_errors: list[dict] = []
    first_error: Exception | None = None
    for feed_spec in feed_specs:
        try:
            fetched = fetch_feed(
                feed_spec,
                config,
                mode=mode,
                data_dir=data_dir,
                work=collection.get("work"),
                collection=collection,
                resolver=resolver,
            )
        except (TransferError, ValueError, OSError) as exc:
            if first_error is None:
                first_error = exc
            feed_errors.append(
                {
                    "feed": _feed_label(feed_spec),
                    "message": str(getattr(exc, "message", "") or exc),
                }
            )
            continue
        statuses.append(fetched["status"])
        tags = {
            "backup": bool(feed_spec.get("backup")),
            "feed_key": feed_key(feed_spec),
            "feed": _feed_label(feed_spec),
        }
        for item in fetched["items"]:
            items.append({**item, **tags})
    if first_error is not None and not statuses:
        raise first_error
    items = [item for _, item in without_backup_copies([({}, i) for i in items])]
    sub_draft = {
        "feeds": list(feed_specs),
        "rules": rules_draft.get("rules") or {},
        "episode_offset": int(rules_draft.get("episode_offset") or 0),
        "start_episode": int(rules_draft.get("start_episode") or 1),
        "skip_specials": bool(rules_draft.get("skip_specials", True)),
        "allow_v2_replace": bool(rules_draft.get("allow_v2_replace", False)),
    }
    global_exclude = str(config.get("rss_global_exclude") or "")
    allow_global_v2 = bool(config.get("rss_v2_enabled", False))
    decisions = evaluate_batch(
        items,
        sub_draft,
        collection,
        installed_versions=installed_versions or {},
        in_flight=in_flight or {},
        seen_hashes=set(),
        global_exclude=global_exclude,
        allow_global_v2=allow_global_v2,
    )
    evaluated = []
    for item, decision in zip(items, decisions):
        ih = str(item.get("infohash") or "").strip().lower()
        evaluated.append(
            {
                "guid": item["guid"],
                "title": item["title"],
                "published_at": item.get("published_at"),
                "size_bytes": item.get("size_bytes"),
                "group": item.get("group") or "",
                "infohash": ih,
                "backup": item["backup"],
                "feed": item["feed"],
                **decision,
            }
        )
    counts = {v: sum(1 for r in evaluated if r["verdict"] == v) for v in SUBMIT_VERDICTS}
    return {
        "feed_status": statuses[0] if statuses else 0,
        "items": evaluated,
        "feed_errors": feed_errors,
        "summary": {
            "total": len(evaluated),
            "would_submit": counts["submit"],
            "would_submit_v2": counts["submit_v2"],
            "would_submit_primary": counts["submit_primary"],
            "skipped": len(evaluated) - sum(counts.values()),
        },
    }
