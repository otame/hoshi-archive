"""Match a forum season pack against the selected provider's actual episode keys."""

import re
import unicodedata
from collections import defaultdict
from pathlib import PurePosixPath

from ..bd_structure import bonus_material, seasons_in
from ..orders import follows_broadcast
from .arc_mapping import map_subtitle_pack
from .core import episode_identity_conflicts, infer_keys, source_keys


def normalized(title):
    return "".join(
        c for c in unicodedata.normalize("NFKC", title).casefold() if c.isalnum()
    )


def title_terms(work):
    names = [
        work.get("title"),
        work.get("original_title"),
        *work.get("romanized_titles", []),
        work.get("english_title"),
        *work.get("aliases", []),
    ]
    variants = []
    for name in names:
        if isinstance(name, str) and name.strip():
            name = unicodedata.normalize("NFKC", name).strip()
            spaced = re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", name)
            for value in (spaced, name):
                if value not in variants:
                    variants.append(value)
    return variants


def title_matches(names, title):
    text = normalized(title)
    return any(
        len(term) >= 2 and term in text for name in names if (term := normalized(name))
    )


def pack_script(label):
    simple = re.search(
        r"简体|簡體|简中|簡中|简日|簡日|\bchs\b|\bsc\b|zh[-_]?(?:hans|cn)", label, re.I
    )
    traditional = re.search(
        r"繁体|繁體|繁中|繁日|\bcht\b|\btc\b|zh[-_]?(?:hant|tw)", label, re.I
    )
    if re.search(r"简繁|簡繁|繁简|繁簡", label) or simple and traditional:
        return "mixed"
    return "zh-Hans" if simple else "zh-Hant" if traditional else ""


_PAIR = r"(?<![\d.])(\d{1,3})\s*[(（](\d{1,3})[)）]"


def paired_number(name):
    """``34(01)``：全剧第 34 集、这一季第 1 集，返回 (34, 1)。两个数谁写在前面都有，
    全剧集号不会比季内集号小。"""
    found = {
        (max(pair), min(pair))
        for m in re.finditer(_PAIR, PurePosixPath(name.replace("\\", "/")).stem)
        if (pair := (int(m[1]), int(m[2]))) and min(pair)
    }
    return next(iter(found)) if len(found) == 1 else None


def _paired_offset(items):
    """整包的 ``34(01)`` 写法差的都是同一个数（前几季的集数）时，返回这个差；否则 None。"""
    offsets = {pair[0] - pair[1] for i in items if (pair := paired_number(i["label"]))}
    return next(iter(offsets)) if len(offsets) == 1 else None


def numbered_member(name):
    stem = PurePosixPath(name.replace("\\", "/")).stem
    if re.search(
        r"(?:^|[ ._\[(-])(?:SP|special|OVA|OAD|NCOP|NCED|ED|OP|PV)\d*(?![a-z])",
        stem,
        re.I,
    ):
        return None
    if pair := paired_number(name):
        return pair[1]
    hints = re.findall(
        r"(?:\[(\d{1,3})(?:v\d+)?\]|\b(?:EP?|episode)\s*(\d{1,3})\b|第\s*(\d{1,3})\s*[话話集]|\s-\s*(\d{1,3})(?![\d-])|^(\d{1,3})(?=$|[ ._-]))",
        stem,
        re.I,
    )
    values = {int(number) for match in hints for number in match if number}
    values -= {360, 480, 576, 720}
    return next(iter(values)) if len(values) == 1 else None


def _seasons(text):
    values = set()
    numerals = dict(zip("一二三四五六七八九十", range(1, 11)))
    for m in re.finditer(
        r"(?:\bseason\s*|\bS)(\d{1,2})(?:\b|E\d)|第\s*(\d{1,2}|[一二三四五六七八九十])\s*季",
        text,
        re.I,
    ):
        v = m[1] or m[2]
        values.add(int(v) if v.isdecimal() else numerals[v])
    return values


def match_season(collection, archive_name, context, items, allowed):
    work = collection.get("work", {})
    targets = collection.get("targets") or []
    seasons = {t.get("season") for t in targets}
    if work.get("kind") != "tv" or len(targets) < 2:
        return
    if not follows_broadcast(collection):
        return
    post = context.get("attribution", "")
    names = title_terms(work)
    if not (title_matches(names, post) or title_matches(names, archive_name)):
        return
    if len(seasons) > 1:
        # Split only after reading the member's season. The same [01] must
        # never be offered to two seasons, including S00.
        scope = seasons_in(post + " " + archive_name)
        by_key = {t["key"]: t["season"] for t in targets}
        grouped = defaultdict(list)
        explicit_keys = set()
        arc_hints = map_subtitle_pack(items, collection)
        for item in items:
            member = item["label"]
            if bonus_material(member, 0 if 0 in seasons else None, work):
                continue
            keys, reason = source_keys(member, collection, release=archive_name)
            if len(keys) != 1 or keys[0] not in by_key:
                arc_key, arc_reason = arc_hints.get(item.get("id"), (None, ""))
                if not arc_key or arc_reason or arc_key not in by_key:
                    continue
                keys, reason = [arc_key], "arc_name"
            key = keys[0]
            season = by_key[key]
            if scope and season not in scope:
                continue
            if reason != "selected_season" or season == 0:
                explicit_keys.add(key)
            _add_item(item, key, context, collection, grouped, allowed)
        for season in seasons:
            wanted = {key for key, s in by_key.items() if s == season}
            _mark_best(wanted, grouped, explicit_keys)
        return
    season = next(iter(seasons))
    if not season:
        return
    # 喵萌的包名用下划线连接（Komi-san_S2_BD_JPCH.7z），先换成空格再读季号。
    season_hint = _seasons((post + " " + archive_name).replace("_", " "))
    if season_hint and season_hint != {season}:
        return
    # H72：整包年份与目标首播年明显冲突，或包内未标季的正篇总集数明显超过当前季时，
    # 不自动标记 season_matched（防止 2019 重制版 18 集误自动匹配给 2000 年 12 集老版）。
    from ..release_titles import year_conflict_detail

    _reissue = re.compile(
        r"(?:bd[- .]?(?:rip|box)|blu[- .]?ray|remaster|reissue|dvd|再版|重制|发售)",
        re.I,
    )
    year_texts = [archive_name, post, *(i.get("label") or "" for i in items[:40])]
    non_reissue_conflict = False
    for yt in year_texts:
        conflict, _, _ = year_conflict_detail(yt, collection)
        if conflict and not _reissue.search(yt):
            non_reissue_conflict = True
            break
    if non_reissue_conflict:
        return
    raw_nums = {
        n
        for i in items
        if not bonus_material(i.get("label") or "", season, work)
        and not _seasons(i.get("label") or "")
        and (n := numbered_member(i.get("label") or "")) is not None
    }
    target_nums = {t["episode"] for t in targets if t.get("episode") is not None}
    if target_nums and len(raw_nums) > len(target_nums) and max(raw_nums) > max(target_nums):
        return
    # An authenticated title match supplies the aliases printed in this particular thread.
    aliases = [*names, *(s.strip() for s in re.split(r"\s[/／]\s", post) if s.strip())]
    known_work = {**work, "aliases": aliases}
    targets_by_number = {
        t["episode"]: t["key"] for t in targets if t.get("episode") is not None
    }
    target_keys = set(targets_by_number.values())
    grouped = defaultdict(list)
    explicit_keys = set()
    # 第二季以后，光凭集号不知道是哪一季。34(01) 写明了前面还有 33 集，不会是第一季的包。
    later_season = bool(_paired_offset(items))
    for item in items:
        keys, reason = infer_keys(item["label"])
        if reason == "MAPPING_CONFLICT" or len(keys) > 1:
            continue
        if keys:
            key = keys[0]
            if episode_identity_conflicts(known_work, item["label"]):
                continue
            explicit_keys.add(key)
        else:
            number = numbered_member(item["label"])
            if number is None:
                continue
            if season > 1 and season_hint != {season}:
                if season_hint or not later_season or not paired_number(item["label"]):
                    continue
            filename = PurePosixPath(item["label"].replace("\\", "/")).stem
            prefix = re.split(
                r"\s-\s*\d|\[\d|\b(?:EP?|episode)\s*\d|第\s*\d|" + _PAIR,
                filename,
                maxsplit=1,
                flags=re.I,
            )[0]
            prefix = re.sub(r"\[[^\]]*\]", "", prefix).strip(" ._-")
            if (
                prefix != filename
                and len(normalized(prefix)) >= 2
                and not title_matches(aliases, prefix)
            ):
                continue
            key = targets_by_number.get(number)
        if key not in target_keys:
            continue
        _add_item(item, key, context, collection, grouped, allowed)
    _mark_best(target_keys, grouped, explicit_keys)


def _add_item(item, key, context, collection, grouped, allowed):
    item["key"] = key
    script = context.get("package_script")
    if item["language"] in {"zh", "und"} and script in {"zh-Hans", "zh-Hant"}:
        item["language"] = script
    if item["purpose"] == "unknown" and item.get("dialogue_timeline"):
        item["purpose"] = "dialogue"
    if allowed(item, collection.get("policy") or {}):
        grouped[key].append(item)


def _mark_best(target_keys, grouped, explicit_keys):
    # Bare numbering needs the complete pack as corroboration. A partially valid
    # package still offers the correctly scoped candidates for explicit review.
    complete = target_keys.issubset(grouped)
    order = {"zh-Hans": 0, "zh-Hant": 1, "zh": 2}
    for key in target_keys.intersection(grouped):
        choices = grouped[key]
        if not complete and key not in explicit_keys:
            continue
        rank = min(order.get(c["language"], 3) for c in choices)
        best = [c for c in choices if order.get(c["language"], 3) == rank]
        if len({c["sha256"] for c in best}) == 1:
            best[0]["season_matched"] = True
