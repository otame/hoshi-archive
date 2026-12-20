"""Resolve Bangumi subjects to explicitly scoped metadata targets."""

import hashlib
import json
import re
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import date

from ..bd_structure import seasons_in
from . import discovery, fixtures, metadata
from .common import (
    CatalogError,
    compact,
    db_at,
    fold,
    http_json,
    namespace,
    numeric_id,
    read_url,
)
from .scopes import allowed_keys, episode_keys, excluded_keys, target_groups

_release = "https://github.com/open-ani/bangumi-tmdb/releases"
_import_lock = threading.Lock()
_refreshing = set()
_attempts = {}


def import_release(root, manifest, read_asset):
    version = manifest.get("sourceCommit")
    if manifest.get("schemaVersion") != 1 or not re.fullmatch(
        "[0-9a-f]{40}", str(version)
    ):
        raise CatalogError("对照表版本不受支持", 502)
    buckets = {}
    filename, field = "subjects.json", "subjects"
    raw = read_asset(version, filename)
    expected = (manifest.get("files", {}).get(filename) or {}).get("sha256")
    if hashlib.sha256(raw).hexdigest() != expected:
        raise CatalogError("对照表校验失败，保留原版本", 502)
    doc = json.loads(raw)
    if doc.get("schemaVersion") != 1 or not isinstance(doc.get(field), list):
        raise CatalogError("对照表格式不受支持", 502)
    for row in doc[field]:
        sid = int(numeric_id(row["bangumiId"]))
        value = buckets.setdefault(sid, {"targets": [], "episodes": []})
        value["targets"] = row["targets"]
    del raw, doc
    if not buckets:
        raise CatalogError("对照表为空", 502)
    with db_at(root) as con:
        con.execute("DELETE FROM community")
        con.executemany(
            "INSERT INTO community VALUES(?,?)",
            ((sid, compact(val)) for sid, val in buckets.items()),
        )
        con.execute(
            "INSERT OR REPLACE INTO mapping_version VALUES(1,?,?)",
            (version, time.time()),
        )


def _update_background(root, config=None):
    with db_at(root) as con:
        row = con.execute("SELECT * FROM mapping_version WHERE id=1").fetchone()
    if row and time.time() - row["refreshed"] < 86400:
        return
    path = str(root)
    with _import_lock:
        if path in _refreshing or time.time() - _attempts.get(path, 0) < 600:
            return
        _refreshing.add(path)
        _attempts[path] = time.time()

    def update():
        try:
            manifest = http_json(
                _release + "/latest/download/manifest.json", config=config
            )
            if row and manifest.get("sourceCommit") == row["version"]:
                with db_at(root) as con:
                    con.execute(
                        "UPDATE mapping_version SET refreshed=? WHERE id=1",
                        (time.time(),),
                    )
            else:
                import_release(
                    root,
                    manifest,
                    lambda version, name: read_url(
                        f"{_release}/download/data-{version}/{name}",
                        limit=128 * 1024 * 1024,
                        timeout=40,
                        config=config,
                    ),
                )
        except (CatalogError, KeyError, TypeError, ValueError):
            # Name search remains available; a later request retries the verified release.
            pass
        finally:
            with _import_lock:
                _refreshing.discard(path)

    threading.Thread(target=update, daemon=True, name="catalog-id-map").start()


def _community(root, config, subject):
    if namespace(config) == "demo":
        return {"targets": fixtures.fixture_map(subject), "episodes": []}, "demo-1"
    _update_background(root, config)
    with db_at(root) as con:
        row = con.execute(
            "SELECT payload FROM community WHERE subject=?", (subject["subject_id"],)
        ).fetchone()
        version = con.execute(
            "SELECT version FROM mapping_version WHERE id=1"
        ).fetchone()
    return (
        json.loads(row["payload"]) if row else {"targets": [], "episodes": []},
        version["version"] if version else None,
    )


def _mapped_work(config, subject, provider, kind, tmdb_id, order, declared, version):
    source = metadata.get_work(config, "tmdb", kind, tmdb_id)
    target = source
    if provider == "tvdb":
        external = (source.get("external_ids") or {}).get("tvdb")
        if not external:
            return None
        target = metadata.get_work(config, provider, kind, external)
    if order not in target["orders"]:
        return None
    episodes = metadata.get_episodes(config, provider, kind, target["source_id"], order)
    evidence = ["社区对照 " + str(version or "待同步")]
    if provider == "tvdb" and namespace(config) != "demo" and kind == "tv":
        keys, exact = _verified_tvdb_scope(config, tmdb_id, declared, episodes)
        selected = [e for e in episodes if e["key"] in keys]
        year_day = subject["date"]
        first = min((e["date"] for e in selected if e["date"]), default="")
        identity = bool(
            subject.get("episode_count")
            and len(selected) == subject["episode_count"]
            and len(year_day) == 10
            and first == year_day
        )
        exact = exact and identity and bool(keys)
        evidence.append(
            "逐集 TVDB 外部 ID 与发行范围均已核实"
            if exact
            else "仅能核实系列或部分集数；所选 TVDB 集序的集段需单独确认"
        )
    else:
        base = (
            metadata.get_episodes(config, "tmdb", kind, tmdb_id, "aired")
            if provider == "tvdb"
            else episodes
        )
        keys, exact = episode_keys(declared, base)
        if provider == "tvdb" and namespace(config) == "demo" and kind == "tv":
            # Independent fixture cross-IDs for each piece of content, including the DVD permutation.
            wanted = {e["fixture_content"] for e in base if e["key"] in keys}
            keys = sorted(e["key"] for e in episodes if e["fixture_content"] in wanted)
        available = {e["key"] for e in episodes}
        if not set(keys) <= available:
            exact = False
            evidence.append("目标库中缺少声明的集号")
        selected = [e for e in episodes if e["key"] in keys]
        year_day = subject["date"]
        first = min((e["date"] for e in selected if e["date"]), default="")
        if (
            namespace(config) == "demo"
            and kind == "tv"
            and subject["subject_id"] in (3101, 3102)
        ):
            identity = True
            evidence.append("演示夹具中逐集内容 ID 与放送分段一致")
        elif kind == "movie":
            identity = bool(
                year_day and year_day == target["date"] and subject["type"] == "Movie"
            )
        else:
            identity = bool(
                subject.get("episode_count")
                and len(selected) == subject["episode_count"]
                and len(year_day) == 10
                and first == year_day
            )
        if identity:
            evidence.append("目标类型与发行范围已核对")
        else:
            evidence.append("独立发行日期或集数证据不足，请核对范围")
        exact = exact and identity and bool(keys)
    return dict(
        work=target,
        identity_match=(kind == "movie") == (subject["type"] == "Movie"),
        order=order,
        keys=keys,
        status="verified" if exact else "suggested",
        evidence=evidence,
    )


def _verified_tvdb_scope(config, tmdb_id, declared, tvdb_episodes):
    if not declared or any(t.get("season") is None for t in declared):
        return [], False
    tmdb_rows = metadata.get_episodes(config, "tmdb", "tv", tmdb_id, "aired")
    keys, concrete = episode_keys(declared, tmdb_rows)
    if not concrete or not keys or not set(keys) <= {r["key"] for r in tmdb_rows}:
        return [], False
    by_id = {r["provider_episode_id"]: r["key"] for r in tvdb_episodes}
    result = []
    for e in tmdb_rows:
        if e["key"] not in keys:
            continue
        api_path = (
            f"/tv/{tmdb_id}/season/{e['season']}/episode/{e['episode']}/external_ids"
        )
        ids = metadata.memo(
            config, ["cross-ids", api_path], lambda: metadata.tmdb(config, api_path)  # noqa: B023 — memo 在本轮迭代内同步调用 fetch
        )
        mapped = by_id.get(str(ids.get("tvdb_id")))
        if mapped is None:
            return [], False
        result.append(mapped)
    return sorted(set(result)), len(set(result)) == len(keys)


def fingerprint(items, keys):
    return compact(
        sorted(
            (e["key"], e["provider_episode_id"], e["date"])
            for e in items
            if e["key"] in keys
        )
    )


def _air_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def suggest_download_season(card, episodes, today):
    """Read-only picker default. Never use a guess to verify or trim a season."""
    counts = defaultdict(int)
    starts = {}
    for episode in episodes:
        season = episode.get("season")
        if not season or season < 1:
            continue
        counts[season] += 1
        aired = _air_date(episode.get("date"))
        if aired and (season not in starts or aired < starts[season]):
            starts[season] = aired
    if not counts:
        return None
    if len(counts) == 1:
        return dict(season=next(iter(counts)), reason="single")

    premiere = _air_date(card.get("date"))
    titles = [card.get("title"), card.get("original_title")]
    named = seasons_in(unicodedata.normalize("NFKC", " ".join(t for t in titles if t)))
    count = card.get("episode_count")
    # 两站首播日可能跨午夜或相差一个播出周。距离相同时再看季标和集数。
    if premiere:
        nearby = {
            s: (abs((day - premiere).days), s not in named, counts[s] != count)
            for s, day in starts.items()
            if abs((day - premiere).days) <= 7
        }
        if nearby:
            best = min(nearby.values())
            winners = [s for s, rank in nearby.items() if rank == best]
            if len(winners) == 1:
                return dict(season=winners[0], reason="date")
    if len(named) == 1 and named <= counts.keys():
        return dict(season=next(iter(named)), reason="title")

    aired = [s for s, day in starts.items() if day <= today]
    if aired:
        latest = max(aired, key=lambda s: (starts[s], s))
        return dict(season=latest, reason="latest")
    # 日期缺失时不能称为“已开播”，也不默认跳到已知的未来季。
    undated = counts.keys() - starts.keys()
    if undated:
        return dict(season=min(undated), reason="undated")
    return None


def season_mapping(root, config, subject_id, provider, kind, source_id, order):
    """Only a verified whole Bangumi cour can narrow a metadata provider's season."""
    if metadata.group_of(order):
        if provider != "tmdb" or kind != "tv":
            return []
        return _group_mapping(root, config, subject_id, source_id, order)
    subj = discovery.subject(root, config, subject_id)
    if not subj.get("type") or kind != "tv":
        return []
    payload, version = _community(root, config, subj)
    groups = target_groups(payload["targets"])
    if len(groups) != 1:
        return []
    (mapped_kind, mapped_id), declared = next(iter(groups.items()))
    if mapped_kind != kind or (provider == "tmdb" and mapped_id != str(source_id)):
        return []
    mapped = _mapped_work(
        config, subj, provider, mapped_kind, mapped_id, order, declared, version
    )
    if (
        not mapped
        or mapped["status"] != "verified"
        or str(mapped["work"]["source_id"]) != str(source_id)
    ):
        return []
    keys = mapped["keys"]
    if selection_conflicts(root, config, subject_id, provider, kind, source_id, order, keys):
        return []
    return (
        keys if len(keys) > 1 and len({key.split("E")[0] for key in keys}) == 1 else []
    )


def _group_mapping(root, config, subject_id, source_id, order):
    """The verified aired scope carried over to a TMDB episode group by episode ID. It
    holds only when every episode is in the group, all in one of the group's seasons."""
    aired = season_mapping(root, config, subject_id, "tmdb", "tv", source_id, "aired")
    if not aired:
        return []
    ids = {
        e["key"]: e["provider_episode_id"]
        for e in metadata.get_episodes(config, "tmdb", "tv", source_id, "aired")
    }
    wanted = {ids[k] for k in aired if k in ids}
    keys = sorted(
        e["key"]
        for e in metadata.get_episodes(config, "tmdb", "tv", source_id, order)
        if e["provider_episode_id"] in wanted
    )
    if len(keys) != len(aired) or len({key.split("E")[0] for key in keys}) != 1:
        return []
    return keys


def _source_signature(con, config, subject):
    if namespace(config) == "demo":
        scope = fixtures.fixture_map(subject)
    else:
        # Version changes alone need no user action. A changed scope for this subject does.
        if not con.execute("SELECT 1 FROM mapping_version").fetchone():
            return None
        row = con.execute(
            "SELECT payload FROM community WHERE subject=?", (subject["subject_id"],)
        ).fetchone()
        scope = json.loads(row["payload"]) if row else None
    return hashlib.sha256(compact(scope).encode()).hexdigest()


def _response(subj, items, version):
    # Evidence may describe a useful *proposed* range even when it is unsafe to check boxes.
    for item in items:
        item["preselected_keys"] = (
            item["keys"] if item["status"] in ("verified", "locked") else []
        )
    return dict(subject=subj, items=items, version=version)


def _decisions(con, config, subject_id, provider, order):
    return con.execute(
        "SELECT * FROM decisions WHERE namespace=? AND subject=? AND provider=? AND ordering=?",
        (namespace(config), subject_id, provider, order),
    ).fetchall()


def selection_conflicts(root, config, subject_id, provider, kind, source_id, order, keys):
    """对照为空也可能是用户明确排除了范围，或已确认其他作品。不得从旧页面重新绑定。"""
    with db_at(root) as con:
        rows = _decisions(con, config, subject_id, provider, order)
    for row in rows:
        if row["action"] == "confirm":
            return (row["kind"], row["work_id"], row["scope"]) != (
                kind, str(source_id), compact(sorted(keys))
            )
    return allowed_keys(rows, provider, order, kind, source_id, keys) != keys


def _filter_candidate(item, rows, provider, order):
    if not item:
        return None
    work = item["work"]
    keys = allowed_keys(rows, provider, order, work["kind"], work["source_id"], item["keys"])
    if keys is None:
        return None
    if keys != item["keys"]:
        # 原有身份核验针对的是完整范围。剩余集段不能沿用核验结果或直接跳转。
        item.update(keys=keys, status="suggested", identity_match=False)
        item["evidence"] = ["已移除人工排除的集数，请核对剩余范围"]
    return item


def choices(
    root, config, subject_id, provider, order, q=None, kind=None, source_id=None
):
    metadata.validate(provider, kind)
    if order not in ("aired", "dvd") or (provider == "tmdb" and order != "aired"):
        raise CatalogError("无效的集序")
    subj = discovery.subject(root, config, subject_id)
    with db_at(root) as con:
        rows = _decisions(con, config, subject_id, provider, order)
        previous = con.execute(
            "SELECT signature FROM decision_sources WHERE namespace=? AND subject=? AND provider=? AND ordering=?",
            (namespace(config), subject_id, provider, order),
        ).fetchone()
        current = _source_signature(con, config, subj)
    locked = []
    for row in rows:
        if row["action"] == "reject":
            continue
        work = json.loads(row["work"])
        keys = json.loads(row["scope"])
        evidence = ["用户已确认此来源、集序和范围"]
        status = "locked"
        try:
            eps = metadata.get_episodes(
                config, provider, work["kind"], work["source_id"], order
            )
            if fingerprint(eps, keys) != row["checked"]:
                status = "review"
                evidence.append("已确认范围发生变更，请重新核对")
        except CatalogError:
            status = "review"
            evidence.append("目标暂时无法验证，保留历史决定")
        difference = None
        if (
            current
            and previous
            and previous["signature"]
            and previous["signature"] != current
        ):
            status = "review"
            evidence.append("当前社区对照范围已改变，保留原选择待核对")
            payload, version = _community(root, config, subj)
            proposals = []
            groups = target_groups(payload["targets"])
            for (target_kind, mapping_id), declared in groups.items():
                try:
                    proposed = _mapped_work(
                        config,
                        subj,
                        provider,
                        target_kind,
                        mapping_id,
                        order,
                        declared,
                        version,
                    )
                except CatalogError:
                    continue
                if _filter_candidate(proposed, rows, provider, order):
                    proposals.append(
                        {"work": proposed["work"], "keys": proposed["keys"]}
                    )
            difference = {"before": keys, "proposals": proposals}
        locked.append(
            dict(
                work=work,
                keys=keys,
                order=order,
                evidence=evidence,
                status=status,
                scope_difference=difference,
            )
        )
    if locked and not q and not source_id:
        if namespace(config) == "live":
            _update_background(root, config)
        return _response(subj, locked, None)
    payload, version = _community(root, config, subj)
    candidates = []
    if not q and not source_id:
        for (target_kind, mapping_id), targets in target_groups(payload["targets"]).items():
            try:
                item = _mapped_work(
                    config,
                    subj,
                    provider,
                    target_kind,
                    mapping_id,
                    order,
                    targets,
                    version,
                )
            except CatalogError as exc:
                if exc.status != 404 and not (
                    provider == "tvdb" and exc.status in (401, 403, 409)
                ):
                    raise
                continue
            if _filter_candidate(item, rows, provider, order):
                candidates.append(item)
        if len(candidates) > 1:
            for item in candidates:
                item["status"] = "suggested"
                item["evidence"].append("存在多个关联目标，请核对")
    if not candidates or q or source_id:
        found = {}
        if source_id:
            if not kind:
                raise CatalogError("手动查找 ID 时请指定电影或剧集")
            work = metadata.get_work(config, provider, kind, source_id)
            found[(kind, work["source_id"])] = work
        else:
            queries = (
                [q]
                if q
                else [subj["original_title"], subj["title"], *subj.get("aliases", [])]
            )
            for term in dict.fromkeys(queries):
                if not term:
                    continue
                for work in metadata.search_works(config, provider, term, kind):
                    found[(work["kind"], work["source_id"])] = work
        for work in list(found.values())[:30]:
            # 按别名可另选其他集段，手输目标 ID 还可复核整部排除。两者都不恢复自动匹配。
            blocked = excluded_keys(rows, provider, order, work["kind"], work["source_id"])
            if not source_id and (blocked is None or (blocked and not q)):
                continue
            if order == "dvd" and work["kind"] == "tv" and order not in work["orders"]:
                work = metadata.get_work(
                    config, provider, work["kind"], work["source_id"]
                )
            if order not in work["orders"]:
                continue
            evidence = [
                "手动指定 ID，需核对类型和范围"
                if source_id
                else "名称或别名候选，待确认"
            ]
            if (work["kind"] == "movie") != (subj["type"] == "Movie"):
                evidence.append("作品类型不同")
            if work["date"] and subj["date"] and work["date"][:4] != subj["date"][:4]:
                evidence.append("首播年份不同，请核对是否续季或重制")
            identity_match = (
                blocked is not None and not blocked
                and bool(subj.get("original_title") and subj.get("date"))
                and (work["kind"] == "movie") == (subj["type"] == "Movie")
                and fold(work.get("original_title") or "")
                == fold(subj["original_title"])
                and work.get("date") == subj["date"]
            )
            item = dict(
                work=work,
                order=order,
                keys=[],
                status="suggested",
                evidence=evidence,
                identity_match=identity_match,
            )
            candidates.append(item)
    return _response(subj, locked + candidates, version)


def decide(root, config, subject_id, provider, kind, source_id, order, keys, action):
    subject = discovery.subject(root, config, subject_id)
    metadata.validate(provider, kind, order)
    if action not in ("confirm", "reject") or not isinstance(keys, list):
        raise CatalogError("无效的确认操作或集数范围")
    work = metadata.get_work(config, provider, kind, source_id)
    episodes = metadata.get_episodes(config, provider, kind, source_id, order)
    keys = sorted(set(keys))
    if action == "confirm":
        if not keys:
            raise CatalogError("请选择收藏范围")
        if not set(keys) <= {e["key"] for e in episodes}:
            raise CatalogError("目标集号不在所选集序中", 409)
    prefix = (namespace(config), subject_id, provider, order)
    with db_at(root) as con:
        if action == "confirm":
            con.execute(
                "DELETE FROM decisions WHERE namespace=? AND subject=? AND provider=? AND ordering=? AND action='confirm'",
                prefix,
            )
            con.execute(
                "INSERT OR REPLACE INTO decision_sources VALUES(?,?,?,?,?)",
                (*prefix, _source_signature(con, config, subject)),
            )
        elif not keys:
            con.execute(
                """DELETE FROM decisions WHERE namespace=? AND subject=? AND provider=? AND ordering=?
                         AND kind=? AND work_id=? AND action='confirm'""",
                (*prefix, kind, str(source_id)),
            )
        con.execute(
            "INSERT OR REPLACE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                *prefix,
                kind,
                str(source_id),
                compact(keys),
                action,
                compact(work),
                fingerprint(episodes, keys),
            ),
        )
    return dict(
        item=dict(
            work=work,
            order=order,
            keys=keys,
            status="locked" if action == "confirm" else "rejected",
            evidence=["已保存人工决定"],
        )
    )
