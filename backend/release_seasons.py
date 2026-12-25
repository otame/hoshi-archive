"""一季分几段播出，以及发行包把后面几段叫作第几季。

元数据站有时把隔了几年才播的续作并进同一季（第二季记成 S01E29–E38），发行包却各叫
各的季（「S2 [01-10]」）。这里按播出日期把选中的那一季切成几段，每一段都可以由一个
发行包单独覆盖；作品在元数据站只有这一季时，第 N 段就是发行包说的第 N 季。
"""

import re
import time
import unicodedata
from dataclasses import replace
from datetime import date

from .bd_structure import seasons_in

# 相邻两集隔了这么多天才播，就算下一段。停播一两周、跨年休息都远小于它，
# 分割放送（隔一个季度）和续作都大于它。
GAP_DAYS = 60
# 元数据站连不上时，这么久之内不再为同一部作品重试，免得每次轮询都卡在超时上。
_RETRY_AFTER = 300
_failed = {}
# 「Part 2」「Cour 2」「2nd Cour」「第2クール」：同一季里的第几段。「Part 1+2」是两段。
_PART = re.compile(
    r"(?<![a-z0-9])(?:part|cour)[ ._-]*(\d)(?:\s*[-+&~、]\s*(\d))?(?!\d)"
    r"|(?<![a-z0-9])(\d)(?:st|nd|rd|th)[ ._-]+cour(?![a-z])"
    r"|第\s*([1-9一二三四五六七八九])\s*(?:クール|部分)",
    re.IGNORECASE,
)
_CJK_DIGITS = dict(zip("一二三四五六七八九", range(1, 10)))


def air_date(value):
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def stretches(episodes):
    """同一季的集表按播出日期切成的几段，``[(第一集, 最后一集), ...]``。

    有哪一集没有播出日期就不切：分不清它算前一段还是后一段。
    """
    rows = sorted(
        (int(e["episode"]), air_date(e.get("date")))
        for e in episodes
        if isinstance(e.get("episode"), int)
    )
    if not rows or any(aired is None for _, aired in rows):
        return [(rows[0][0], rows[-1][0])] if rows else []
    found, first = [], rows[0][0]
    for (number, aired), (following, later) in zip(rows, rows[1:]):
        if (later - aired).days >= GAP_DAYS:
            found.append((first, number))
            first = following
    found.append((first, rows[-1][0]))
    return found


def parts(collection, provider_episodes=None):
    """选中的那一季里，能由发行包单独覆盖的几段。

    每段是 ``{"season", "index", "first", "last", "label"}``。``index`` 是它在这一季里
    排第几段。``label`` 是发行包对这一段的叫法（第几季），只在能确定时给出：选的是
    第一季，而且元数据站上这部作品没有别的正片季——不然「S2」说的就是站上真正的
    第二季，不是这一季的后半。``provider_episodes`` 是元数据站上整部作品的集表，
    没有它就不给叫法。
    """
    if (collection.get("work") or {}).get("kind") == "movie":
        return []
    targets = [
        t
        for t in collection.get("targets") or []
        if isinstance(t.get("season"), int) and isinstance(t.get("episode"), int)
    ]
    seasons = {t["season"] for t in targets}
    if len(seasons) != 1 or len(targets) != len(collection.get("targets") or []):
        return []
    season = next(iter(seasons))
    if season < 1:
        return []
    wanted = {t["episode"] for t in targets}
    whole = [
        e
        for e in provider_episodes or []
        if e.get("season") == season and isinstance(e.get("episode"), int)
    ]
    # 元数据站的集表比片单旧（少了片单里的集）时，以片单自己记下的日期为准。
    if not wanted <= {e["episode"] for e in whole}:
        whole = targets
    found = stretches(whole)
    if len(found) < 2:
        return []
    regular = {
        e.get("season")
        for e in provider_episodes or []
        if isinstance(e.get("season"), int) and e["season"] > 0
    }
    labelled = season == 1 and regular == {1}
    return [
        {
            "season": season,
            "index": index,
            "first": first,
            "last": last,
            "label": index if labelled and index > 1 else None,
        }
        for index, (first, last) in enumerate(found, 1)
        if set(range(first, last + 1)) <= wanted
    ]


def uncollected(collection, held):
    """这一季后面单独播出、还一集都没收的那几段的集数，例如 ``{25, ..., 36}``。

    元数据站把几年的续作并成一季时（乱马½ 三季合成 36 集），收完已经出了 BD 的两段就算
    收完了，不用等后面那段播完、出碟。只看最后一段有东西的之后：前面或中间缺的仍然是缺。
    ``held`` 是已经有文件的集号。
    """
    regular = [t for t in collection.get("targets") or [] if t.get("season") != 0]
    spans = [
        set(range(p["first"], p["last"] + 1)) for p in parts({**collection, "targets": regular})
    ]
    started = [index for index, span in enumerate(spans) if span & held]
    return set().union(*spans[started[-1] + 1 :]) if started else set()


def with_parts(root, config, collection):
    """给搜索和提交下载用的片单补上 ``parts``。已经带着的原样返回。"""
    if not collection or "parts" in collection:
        return collection
    work = collection.get("work") or {}
    if work.get("kind") != "tv":
        return collection
    # 放在函数里引入：catalog 包会反过来用到下载模块。
    from .catalog import metadata
    from .catalog.common import CatalogError

    key = (work.get("provider"), str(work.get("source_id")), collection.get("order"))
    episodes = None
    if _failed.get(key, 0) < time.monotonic():
        try:
            episodes = metadata.get_episodes(
                {**config, "data_dir": root},
                work["provider"],
                work["kind"],
                work["source_id"],
                collection.get("order") or "aired",
            )
        except (CatalogError, KeyError, ValueError, TypeError, OSError):
            _failed[key] = time.monotonic() + _RETRY_AFTER
    found = parts(collection, episodes)
    return {**collection, "parts": found} if found else collection


def named_part(text, parts, season):
    """发行标题点名了这一季的哪一段。

    返回 ``(点了名, 段)``：写着别的季号（「S2」「第二季」）时按叫法找，写着「Part 2」
    一类时按第几段找；点了名却对不上任何一段的是 ``(True, None)``，什么都没点的是
    ``(False, None)``。既写别的季号又写 Part 的（那一季自己的后半）不认。
    """
    name = unicodedata.normalize("NFKC", text or "")
    advertised = seasons_in(name)
    found = {
        _CJK_DIGITS.get(digit) or int(digit)
        for groups in _PART.findall(name)
        for digit in groups
        if digit
    }
    marker = next(iter(found)) if len(found) == 1 else None
    own = [p for p in parts or () if p.get("season") == season]
    if advertised - {season}:
        if len(advertised) > 1 or found:
            return True, None
        return True, next((p for p in own if p.get("label") in advertised), None)
    if found:
        return True, next((p for p in own if p.get("index") == marker), None)
    return False, None


def part_offset(numbers, part):
    """发行包里一组集号对到这一段要加多少：集号本来就是这一段的为 0，从 01 数起的
    为这一段之前的集数，都不是时返回 ``None``。"""
    if not numbers:
        return None
    first, last = part["first"], part["last"]
    if first <= min(numbers) and max(numbers) <= last:
        return 0
    if 1 <= min(numbers) and max(numbers) <= last - first + 1:
        return first - 1
    return None


def episode_matches(evidence, season, episode, offset, parts, *, season_fixed=False):
    """单集清单和入库共用同一换算。只接受已核实的续作季号。

    ``season_fixed``：订阅里手动指定了季号，发行自己写的季号不作数（S00 仍是特别篇）。"""
    if evidence.is_decimal_or_recap or len(evidence.numbers) != 1:
        return False
    if season_fixed and evidence.season:
        evidence = replace(evidence, season=season)
    raw = evidence.numbers[0]
    if evidence.season in (None, season) and raw + offset == episode:
        return True
    for part in parts or ():
        if part["season"] != season or not part["first"] <= episode <= part["last"]:
            continue
        if evidence.season not in (None, season, part.get("label")):
            return False
        # 标题与文件可以一个用累计号，一个从 01 重新数。
        delta = part_offset([raw], part)
        return delta is not None and raw + delta == episode and offset in (0, part["first"] - 1)
    return False
