"""条目对照的范围与人工排除规则，正查、反查和片源角标共用。"""

import json
from collections import defaultdict

from ..storage import json_dict
from . import fixtures
from .common import compact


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


def rejected(rows, provider, order, kind, source_id, keys, *, unbounded_season=None):
    """空范围排除整部。电影只有一个范围，按名称召回时也应排除。

    自动按名称回退时没有可核实的集段（None），不能拿同一部剧再次自动匹配。
    用户主动按名称或 ID 查询仍可另选这部剧的其他集段。
    """
    for row in rows:
        if (
            row["action"] == "reject"
            and row["provider"] == provider
            and row["ordering"] == order
            and row["kind"] == kind
            and row["work_id"] == str(source_id)
        ):
            if kind == "movie" or keys is None or row["scope"] in ("[]", compact(keys)):
                return True
            # 仅有季号时无法离线核实整季集表，不能把排除过的集段随整季重新认领。
            if unbounded_season is not None:
                prefix = f"S{int(unbounded_season):02}E"
                if any(k.startswith(prefix) for k in json.loads(row["scope"])):
                    return True
    return False


def _allowed_targets(rows, targets):
    """社区对照按 TMDB 播出集序给出，同一作品的多段合起来才是候选范围。"""
    allowed = []
    for (kind, source_id), group in target_groups(targets).items():
        if len(group) > 1:
            keys, concrete = episode_keys(group)
            if concrete and rejected(rows, "tmdb", "aired", kind, source_id, keys):
                continue
        for target in group:
            keys, exact = episode_keys([target])
            if not rejected(
                rows, "tmdb", "aired", kind, source_id, keys,
                unbounded_season=None if exact else target.get("season"),
            ):
                allowed.append(target)
    return allowed


def subject_matches(conn, ns, ids, *, excluded=None):
    """批量读本地对照。保留只有排除记录的条目，避免 Plex 按同名再次认领。"""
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
    for sid, rows in manual.items():
        manual[sid] = [r for r in rows if r["action"] == "confirm"]
        if not manual[sid]:
            original = targets.get(sid, ())
            targets[sid] = _allowed_targets(rows, original)
            if excluded is not None and not targets[sid]:
                # 不再自动匹配，但已明确绑定的片单仍需按原集段裁剪。
                excluded[sid] = original
    return manual, targets
