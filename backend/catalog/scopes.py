"""条目对照的范围与人工排除规则，正查、反查和片源角标共用。"""

import json
from collections import defaultdict
from typing import NamedTuple

from ..storage import json_dict
from . import fixtures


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


class SubjectMatches(NamedTuple):
    confirmed: dict
    targets: dict
    rejections: dict
    # 只有被裁剪过的条目才保存原对照，供已绑定的片单和观看集号定位使用。
    originals: dict


def subject_matches(conn, ns, ids):
    """批量读本地对照。人工锁定优先，否则按作品与集序应用排除记录。"""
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
