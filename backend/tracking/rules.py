"""Pure, side-effect-free RSS evaluation, per-round deduplication, and live preview rule engine."""

import re
import unicodedata

from ..bd_structure import bonus_material, episode_evidence, has_recap_marker
from ..media.core import episode_key
from ..media.ledger import classify_release_source, tier_rank
from ..release_groups import credited_groups, preferred_name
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
_TECHNICAL_MASK = re.compile(
    r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)|\b(?:8|10|12)[- ]bit\b|\[(?:360|480|540|576|720|1080|2160)\]"
    r"|(?<![a-z])(?:vol(?:ume)?s?|dis[ck]s?)[ ._-]*\d{1,3}(?:\s*[-–~～]\s*\d{1,3})?",
    re.IGNORECASE,
)
_FIN_MARKER = re.compile(
    r"[\[【][^\]】]{0,16}(?:\s|^|\d)(?:fin|end|完)\s*[\]】]|(?<![a-z0-9])(?:fin|end)(?![a-z0-9])",
    re.IGNORECASE,
)


def is_batch_title(title: str) -> bool:
    clean = unicodedata.normalize("NFKC", str(title or ""))
    if _BATCH_WORD.search(clean):
        return True
    masked = _TECHNICAL_MASK.sub(" ", clean)
    for start, end in _BATCH_RANGE.findall(masked):
        if int(start) < int(end):
            return True
    return False


def is_fin_title(title: str) -> bool:
    clean = unicodedata.normalize("NFKC", str(title or ""))
    return bool(_FIN_MARKER.search(clean))


def _compile_optional_regex(pattern: str):
    return validate_safe_regex(pattern, max_len=500, flags=re.IGNORECASE)


def _primary_group(item: dict) -> str:
    if item.get("group"):
        return str(item["group"]).strip()
    groups = item.get("groups") or credited_groups(item.get("title", ""))
    return str(groups[0]).strip() if groups else ""


def _default_season(collection: dict) -> int:
    seasons = sorted(
        {
            int(t["season"])
            for t in (collection.get("targets") or [])
            if isinstance(t, dict) and t.get("season") not in (None, 0)
        }
    )
    if seasons:
        return seasons[0]
    any_seasons = sorted(
        {
            int(t["season"])
            for t in (collection.get("targets") or [])
            if isinstance(t, dict) and t.get("season") is not None
        }
    )
    return any_seasons[0] if any_seasons else 1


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
) -> dict:
    """Pure decision function for one RSS item against subscription rules and library state."""
    title = str(item.get("title") or "").strip()
    rules = sub.get("rules") or {}
    item_group = _primary_group(item)
    item_groups = list(item.get("groups") or ([item_group] if item_group else []))
    parsed = {
        "season": None,
        "raw_episode": None,
        "mapped_episode": None,
        "target_key": None,
        "revision": 1,
        "group": item_group,
        "is_fin": is_fin_title(title),
    }

    def result(verdict: str, reason: str) -> dict:
        return {"verdict": verdict, "reason": reason, "parsed": parsed}

    # 1. Global & subscription exclude regexes
    try:
        global_ex = _compile_optional_regex(global_exclude)
    except (re.error, ValueError):
        global_ex = None
    if global_ex and global_ex.search(title):
        return result("skipped_regex", "命中全局排除规则")

    try:
        sub_ex = _compile_optional_regex(rules.get("exclude_regex", ""))
    except (re.error, ValueError):
        return result("skipped_regex", "订阅排除正则无效")
    if sub_ex and sub_ex.search(title):
        return result("skipped_regex", "命中订阅排除规则")

    # 2. Subscription include regex / resolution / release_group whitelist
    try:
        sub_in = _compile_optional_regex(rules.get("include_regex", ""))
    except (re.error, ValueError):
        return result("skipped_regex", "订阅包含正则无效")
    if sub_in and not sub_in.search(title):
        return result("skipped_regex", "未命中订阅包含规则")

    want_res = str(rules.get("resolution") or "").strip()
    if want_res and not re.search(
        rf"(?<!\d){re.escape(want_res)}(?![a-z0-9])", title, re.IGNORECASE
    ):
        return result("skipped_regex", f"分辨率不符（要求 {want_res}）")

    want_group = str(rules.get("release_group") or "").strip()
    if want_group:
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
    default_season = _default_season(collection)
    evidence = episode_evidence(title, default_season=default_season, work=work)
    skip_specials = bool(sub.get("skip_specials", True))
    if evidence.is_decimal_or_recap:
        return result("skipped_special", "已跳过小数集或无编号总集篇")
    if skip_specials and (
        bonus_material(title, default_season, work) or has_recap_marker(title)
    ):
        return result("skipped_special", "已跳过特典、特别篇或总集篇")
    if not evidence.numbers or len(evidence.numbers) != 1:
        return result("skipped_unparsed", "无法从标题唯一解析单集集号")

    season = evidence.season if evidence.season is not None else default_season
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
    target_keys = {
        t["key"] for t in (collection.get("targets") or []) if isinstance(t, dict) and t.get("key")
    }
    if target_key not in target_keys and collection.get("target_mode") != "dynamic":
        return result(
            "skipped_out_of_scope", f"目标集 {target_key} 不在当前季档案范围内"
        )

    # 7. Installed & in-flight version comparison (never downgrade BD; never duplicate in-flight)
    verdict = "submit"
    reason = f"命中追更规则，映射到 {target_key}"
    installed = (installed_versions or {}).get(target_key)
    flight = (in_flight or {}).get(target_key)
    if installed:
        inst_tier = str(installed.get("tier") or "unknown").lower()
        inst_rev = max(1, int(installed.get("revision") or 1))
        inst_group = str(installed.get("release_group") or "").strip()
        if tier_rank(inst_tier) >= tier_rank("bdrip"):
            return result("skipped_already_bd", f"{target_key} 已入库 BD 版本，绝不降级")
        if revision <= inst_rev:
            return result(
                "skipped_lower_rev",
                f"{target_key} 已入库 v{inst_rev}，跳过同版或更低版本 v{revision}",
            )
        same_group = bool(
            item_group
            and inst_group
            and preferred_name(item_group) == preferred_name(inst_group)
        )
        if (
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
        return result(
            "skipped_in_flight",
            f"{target_key} v{flight_rev} 正在下载或待入库，跳过重复/在途候选（待入库后再评估修订）",
        )

    # 8. Infohash deduplication
    ih = str(item.get("infohash") or "").strip().lower()
    if ih and seen_hashes and ih in seen_hashes:
        return result("skipped_duplicate", "该种子哈希已在订阅记录中处理过")

    return result(verdict, reason)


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
        )
        for item in items
    ]

    # Group winning candidates by target_key to prevent duplicate submissions in the same round.
    winners_by_key: dict[str, list[int]] = {}
    for idx, dec in enumerate(decisions):
        if dec["verdict"] in ("submit", "submit_v2"):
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
            exact_match = 1 if (grp and grp in {inst_group, flight_group} - {""}) else 0  # noqa: B023 — _rank 只在本轮的 max() 里调用
            pref_match = 1 if (grp and grp in pref_groups) else 0
            rev = int(p.get("revision") or 1)
            # Highest exact/preferred group match, then highest revision, then earliest index.
            return (exact_match, pref_match, rev, -idx)

        best_idx = max(indices, key=_rank)
        best_rev = int(decisions[best_idx]["parsed"].get("revision") or 1)
        for idx in indices:
            if idx != best_idx:
                decisions[idx] = {
                    **decisions[idx],
                    "verdict": "skipped_duplicate",
                    "reason": f"同轮已有更优候选对应 {tkey}（v{best_rev}），跳过重复提交",
                }

    # Final same-round infohash deduplication across distinct winners.
    round_hashes: set[str] = set()
    for idx, dec in enumerate(decisions):
        if dec["verdict"] not in ("submit", "submit_v2"):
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


def preview_feed(
    feed_spec: dict,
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
    """Fetch a feed and simulate rule decisions with zero database or transfer side effects."""
    from .feeds import fetch_feed

    fetched = fetch_feed(
        feed_spec,
        config,
        mode=mode,
        data_dir=data_dir,
        work=collection.get("work"),
        collection=collection,
        resolver=resolver,
    )
    sub_draft = {
        "feeds": [feed_spec],
        "rules": rules_draft.get("rules") or {},
        "episode_offset": int(rules_draft.get("episode_offset") or 0),
        "start_episode": int(rules_draft.get("start_episode") or 1),
        "skip_specials": bool(rules_draft.get("skip_specials", True)),
        "allow_v2_replace": bool(rules_draft.get("allow_v2_replace", False)),
    }
    global_exclude = str(config.get("rss_global_exclude") or "")
    allow_global_v2 = bool(config.get("rss_v2_enabled", False))
    items = fetched["items"]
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
                **decision,
            }
        )
    would_submit = sum(1 for r in evaluated if r["verdict"] == "submit")
    would_submit_v2 = sum(1 for r in evaluated if r["verdict"] == "submit_v2")
    return {
        "feed_status": fetched["status"],
        "items": evaluated,
        "summary": {
            "total": len(evaluated),
            "would_submit": would_submit,
            "would_submit_v2": would_submit_v2,
            "skipped": len(evaluated) - would_submit - would_submit_v2,
        },
    }
