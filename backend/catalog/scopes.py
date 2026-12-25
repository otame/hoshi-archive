"""条目对照的范围与人工排除规则，正查、反查和片源角标共用。"""

import hashlib
import json
from collections import defaultdict
from typing import NamedTuple

from ..release_seasons import GAP_DAYS, air_date
from ..storage import json_dict
from . import fixtures
from .common import compact, namespace


def target_groups(targets):
    groups = defaultdict(list)
    for target in targets:
        if isinstance(target, dict) and target.get("id") is not None:
            groups[target.get("type"), str(target["id"])].append(target)
    return groups


def episode_keys(targets, episodes=()):
    keys = set()
    concrete = True
    for target in targets:
        if target["type"] == "movie":
            keys.add("movie")
        elif target.get("season") is None:
            concrete = False
        elif target.get("episode") is None:
            season_keys = [
                e["key"] for e in episodes if e["season"] == target["season"]
            ]
            if not season_keys:
                concrete = False
            keys.update(season_keys)
        else:
            start = int(target["episode"])
            end = int(target.get("episodeEnd") or start)
            if end - start > 10000 or start > end:
                concrete = False
                continue
            keys.update(
                f"S{int(target['season']):02}E{ep:02}" for ep in range(start, end + 1)
            )
    return sorted(keys), concrete


def excluded_keys(rows, provider, order, kind, source_id):
    """同一来源、集序和作品累计排除的集号。None 表示排除整部。"""
    blocked = set()
    for row in rows:
        if (
            row["action"] == "reject"
            and row["provider"] == provider
            and row["ordering"] == order
            and row["kind"] == kind
            and row["work_id"] == str(source_id)
        ):
            if kind == "movie" or row["scope"] == "[]":
                return None
            blocked.update(json.loads(row["scope"]))
    return blocked


def allowed_keys(rows, provider, order, kind, source_id, keys):
    """先按目标集序求交集。社区合并、拆分或扩展集段不应使已排除的集重新出现。"""
    blocked = excluded_keys(rows, provider, order, kind, source_id)
    if blocked is None or (blocked and not keys):
        return None
    if not blocked:
        return keys
    return [key for key in keys if key not in blocked] or None


def _allowed_targets(rows, targets):
    """离线对照只知道 TMDB 播出集序。剔除指定集后，仍按原集号输出连续的段。"""
    for target in targets:
        if not isinstance(target, dict) or target.get("id") is None or target.get("type") not in ("tv", "movie"):
            continue
        blocked = excluded_keys(rows, "tmdb", "aired", target["type"], target["id"])
        if blocked is None:
            continue
        if not blocked:
            yield target
            continue
        if target.get("season") is None:
            continue
        season = int(target["season"])
        prefix = f"S{season:02}E"
        if not any(key.startswith(prefix) for key in blocked):
            yield target
            continue
        # 只有季号时缺少完整集表，不能把排除过的集段随整季重新认领。
        if target.get("episode") is None:
            continue
        start = int(target["episode"])
        end = int(target.get("episodeEnd") or start)
        if end < start or end - start > 10000:
            continue
        first = start
        for ep in range(start, end + 1):
            if f"{prefix}{ep:02}" in blocked:
                if first < ep:
                    yield {**target, "episode": first, "episodeEnd": ep - 1}
                first = ep + 1
        if first == start:
            yield target
        elif first <= end:
            yield {**target, "episode": first, "episodeEnd": end}


def _credential_hash(config) -> str:
    if not isinstance(config, dict):
        return ""
    return hashlib.sha256(
        compact(
            [config.get(k) for k in ("tmdb_token", "tvdb_key", "tvdb_pin")]
        ).encode()
    ).hexdigest()[:24]


def _cached_tmdb_episodes(conn, cred_hash: str, tmdb_id: str) -> tuple[list | None, float]:
    """TMDB's aired episode rows for a series as last cached, and when (zero network)."""
    row = conn.execute(
        "SELECT value, updated FROM metadata_cache WHERE namespace=? AND cache_key=?",
        (cred_hash, compact(["episodes", "tmdb", "tv", str(tmdb_id), "aired"])),
    ).fetchone()
    if not row:
        return None, 0.0
    try:
        episodes = json.loads(row["value"])
    except (ValueError, TypeError):
        return None, 0.0
    if not isinstance(episodes, list):
        return None, 0.0
    return episodes, float(row["updated"] or 0)


def _regular_seasons(episodes):
    """``{季: [(集, 播出日期), ...]}``，只含正片季，按集号排好。"""
    seasons = defaultdict(list)
    for e in episodes or ():
        if isinstance(e, dict) and e.get("season") and isinstance(e.get("episode"), int):
            seasons[int(e["season"])].append((e["episode"], str(e.get("date") or "")))
    return {season: sorted(rows) for season, rows in seasons.items()}


def _run_of(rows, card):
    """条目在这一季里的位置 ``(起, 止)``：首播日期对得上，后面的集数也够。对不上为 None。"""
    count = card["episode_count"]
    for first, (_, aired) in enumerate(rows):
        if aired == card["date"]:
            return (first, first + count - 1) if first + count <= len(rows) else None
    return None


def _apart(rows, before, after):
    """这两集之间停播得够久，确实是分开播的两段；本来就在这一季的边上也算。"""
    if before < 0 or after >= len(rows):
        return True
    ended, resumed = air_date(rows[before][1]), air_date(rows[after][1])
    return bool(ended and resumed and (resumed - ended).days >= GAP_DAYS)


def _datable(card):
    count = card.get("episode_count")
    return isinstance(count, int) and count > 0 and len(str(card.get("date") or "")) == 10


def _whole_season(target):
    return (
        isinstance(target, dict)
        and target.get("type") == "tv"
        and target.get("id") is not None
        and bool(target.get("season"))
        and target.get("episode") is None
    )


def locate_season(card, target, episodes, *, narrow=True):
    """把只写了季号的对照落到 TMDB 播出集序里真正的集段。

    对照表按 Bangumi 分季，TMDB 却常把续作并进前一季接着编号：

    * 写的季在 TMDB 不存在（「第二季」其实是 S01E15–E27）：在别的季里按首播日期和集数找，
      只有唯一一段对得上才改。
    * 写的季里还接着后面的续作（第一季只是 S01E01–E14）：日期、集数都对得上，前后又停播
      得够久，才收窄。``narrow=False`` 时不收窄。

    核实不了就原样返回。
    """
    if not _whole_season(target) or not _datable(card):
        return target
    seasons = _regular_seasons(episodes)
    season = int(target["season"])
    if rows := seasons.get(season):
        run = _run_of(rows, card) if narrow and len(rows) > card["episode_count"] else None
        if not run or not (_apart(rows, run[0] - 1, run[0]) and _apart(rows, run[1], run[1] + 1)):
            return target
        found = [(season, rows, run)]
    else:
        # 从第 1 集开始的不是并进来的续作，多半是日期写成了第一季的。
        found = [
            (number, rows, run)
            for number, rows in seasons.items()
            if (run := _run_of(rows, card)) and run[0] > 0
        ]
        if len(found) != 1:
            return target
    [(season, rows, (first, last))] = found
    return {**target, "season": season, "episode": rows[first][0], "episodeEnd": rows[last][0]}


def _locate_targets(conn, config, cards, targets):
    """用已缓存的 TMDB 集表核对这些条目的季，不联网；没有集表的保持原样。"""
    episodes = {}
    cred_hash = _credential_hash(config)
    for card in cards:
        sid = card["subject_id"]
        if not _datable(card) or not any(map(_whole_season, targets.get(sid, ()))):
            continue
        located = []
        for target in targets[sid]:
            if _whole_season(target):
                work = str(target["id"])
                if work not in episodes:
                    episodes[work] = _cached_tmdb_episodes(conn, cred_hash, work)[0]
                target = locate_season(card, target, episodes[work])
            located.append(target)
        targets[sid] = located


class SubjectMatches(NamedTuple):
    confirmed: dict
    targets: dict
    rejections: dict
    # 只有被裁剪过的条目才保存原对照，供已绑定的片单和观看集号定位使用。
    originals: dict


def subject_matches(conn, config, cards):
    """批量读本地对照。人工锁定优先，否则按作品与集序应用排除记录。

    ``cards`` 带着首播日期和集数时，只写季号的对照先落到真正的集段（见 ``locate_season``）。
    """
    ns = namespace(config)
    ids = [card["subject_id"] for card in cards]
    manual = defaultdict(list)
    targets = {}
    for offset in range(0, len(ids), 400):
        chunk = ids[offset : offset + 400]
        params = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT * FROM decisions WHERE namespace=? AND subject IN ({params})",
            [ns, *chunk],
        ):
            manual[row["subject"]].append(row)
        if ns == "demo":
            for sid in chunk:
                targets[sid] = fixtures.fixture_map({"subject_id": sid})
        else:
            for row in conn.execute(
                f"SELECT subject, payload FROM community WHERE subject IN ({params})", chunk
            ):
                targets[row["subject"]] = json_dict(row["payload"]).get("targets") or []
    if ns == "live":
        _locate_targets(conn, config, cards, targets)
    originals, rejections = {}, {}
    for sid, rows in manual.items():
        manual[sid] = [r for r in rows if r["action"] == "confirm"]
        if not manual[sid]:
            rejections[sid] = rows
            original = targets.get(sid, [])
            targets[sid] = list(_allowed_targets(rows, original))
            if targets[sid] != original:
                originals[sid] = original
    return SubjectMatches(manual, targets, rejections, originals)
