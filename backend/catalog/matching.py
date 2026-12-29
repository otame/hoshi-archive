"""Resolve Bangumi subjects to explicitly scoped metadata targets."""

import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import date

from .. import plex
from ..bd_structure import seasons_in
from ..logging_setup import log_swallowed
from . import discovery, fixtures, metadata
from .common import (
    CatalogError,
    compact,
    db_at,
    fold,
    http_json,
    index_community_targets,
    namespace,
    numeric_id,
    read_url,
)
from .plex_matches import (
    _build_or_get_index,
    _public_renumbering,
    detect_renumbered_episodes,
)
from .scopes import allowed_keys, episode_keys, excluded_keys, locate_season, target_groups

log = logging.getLogger(__name__)

_release = "https://github.com/open-ani/bangumi-tmdb/releases"
# The test suite turns this off: the id table is a download from GitHub, started in the
# background the first time a work is matched, and nothing may go out behind a test's back.
BACKGROUND = True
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
        index_community_targets(con, buckets)
        con.execute(
            "INSERT OR REPLACE INTO mapping_version VALUES(1,?,?)",
            (version, time.time()),
        )


def _update_background(root, config=None):
    if not BACKGROUND:
        return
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
    if kind == "tv" and namespace(config) != "demo":
        # 对照写的季在 TMDB 不存在时，换成它并进的那一段。写的季存在就照旧列出整季供选择。
        aired = (
            episodes
            if provider == "tmdb"
            else metadata.get_episodes(config, "tmdb", kind, tmdb_id, "aired")
        )
        declared = [locate_season(subject, t, aired, narrow=False) for t in declared]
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


def work_episode_renumbering(root, config, provider, kind, source_id, episodes) -> list[dict]:
    """读取本地 Plex 缓存快照，列出该作品在 Plex 与当前元数据源之间改过号的单集。"""
    if kind != "tv" or provider not in ("tmdb", "tvdb") or not config.get("plex_url"):
        return []
    try:
        status, works = plex.snapshot(
            root, {**config, "data_dir": root}, with_works=True, cached_only=True
        )
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return []
    if status.get("state") != "ready" or not works:
        return []
    by_id = _build_or_get_index(status, works)[0]
    found: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for pw in by_id.get(("tv", f"{provider}:{source_id}"), ()):
        for entry in _public_renumbering(detect_renumbered_episodes(pw, episodes, provider)):
            key = (entry["provider_episode_id"], entry["plex_key"], entry["provider_key"])
            if key not in seen:
                seen.add(key)
                found.append(entry)
    return found


def _standalone_plex_files(root, config, provider: str, work: dict, episodes: list[dict]) -> dict:
    """读取 Plex 本地快照中该独立短剧已有的文件及集数信息（不联网）。"""
    if not config.get("plex_url"):
        return {"existing_files": [], "existing_slots": set(), "ep_meta": {}}
    try:
        status, works = plex.snapshot(
            root, {**config, "data_dir": root}, with_works=True, cached_only=True
        )
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return {"existing_files": [], "existing_slots": set(), "ep_meta": {}}
    if status.get("state") != "ready" or not works:
        return {"existing_files": [], "existing_slots": set(), "ep_meta": {}}
    by_id = _build_or_get_index(status, works)[0]
    ref = ("tv", f"{provider}:{work['source_id']}")
    files: list[str] = []
    slots: set[tuple[int, int]] = set()
    ep_meta: dict[tuple[int, int], dict] = {}
    for pw in by_id.get(ref, ()):
        for raw_s, eps in (pw.get("seasons") or {}).items():
            try:
                s_num = int(raw_s)
            except (TypeError, ValueError):
                continue
            if s_num < 1:
                continue
            for e_num in eps or ():
                slots.add((s_num, int(e_num)))
                parts = ((pw.get("season_ep_parts") or {}).get(str(s_num)) or {}).get(str(e_num)) or []
                for part in parts:
                    if part and part[0] and str(part[0]) not in files:
                        files.append(str(part[0]))
            meta_s = (pw.get("season_ep_meta") or {}).get(str(s_num)) or {}
            for e_str, info in meta_s.items():
                if str(e_str).isdecimal() and isinstance(info, dict):
                    ep_meta[(s_num, int(e_str))] = info
    return {"existing_files": files, "existing_slots": slots, "ep_meta": ep_meta}


def _cross_entry_compare(
    root, config, subj: dict, provider: str, order: str, standalone_work: dict, main_s00_eps: list[dict]
) -> dict:
    """比对独立短剧与主系列特别篇的标题、日期及 Plex 已有文件，不改动原有归类。"""
    try:
        standalone_eps = [
            e
            for e in metadata.get_episodes(
                config, provider, "tv", standalone_work["source_id"], order
            )
            if isinstance(e, dict) and e.get("season") == 1
        ]
    except CatalogError:
        standalone_eps = []
    plex_info = _standalone_plex_files(root, config, provider, standalone_work, standalone_eps)
    main_pairs = {
        (fold(str(e.get("title") or "")), str(e.get("date") or "")[:10])
        for e in main_s00_eps
        if e.get("title") and e.get("date")
    }
    title_date_matched = 0
    matched_keys: list[str] = []
    for e in standalone_eps:
        key = str(e.get("key") or "")
        if key:
            matched_keys.append(key)
        pair = (fold(str(e.get("title") or "")), str(e.get("date") or "")[:10])
        if pair in main_pairs:
            title_date_matched += 1
        else:
            slot = (int(e.get("season") or 1), int(e.get("episode") or 0))
            pm = plex_info["ep_meta"].get(slot)
            if pm and (fold(str(pm.get("title") or "")), str(pm.get("date") or "")[:10]) in main_pairs:
                title_date_matched += 1
    expected_count = (
        len(standalone_eps)
        or (int(subj["episode_count"]) if isinstance(subj.get("episode_count"), int) else 0)
        or len(main_s00_eps)
    )
    present_nums = {ep for s, ep in plex_info["existing_slots"] if s == 1}
    missing = (
        [f"S01E{ep:02d}" for ep in range(1, expected_count + 1) if ep not in present_nums]
        if expected_count
        else []
    )
    return {
        "standalone_work_id": str(standalone_work["source_id"]),
        "standalone_title": str(standalone_work.get("title") or ""),
        "existing_files": plex_info["existing_files"][:20],
        "existing_count": len(present_nums),
        "expected_count": expected_count,
        "missing_count": len(missing),
        "missing_episodes": missing,
        "title_date_matched": title_date_matched,
        "keys": matched_keys
        or [f"S01E{ep:02d}" for ep in sorted(present_nums)],
        "main_series_keys": [str(e.get("key") or "") for e in main_s00_eps if e.get("key")],
        "shared_coverage": True,
        "preserved_main_mapping": True,
    }


def _find_standalone_for_special(root, config, subj: dict, provider: str, main_ids: set[str]) -> list[dict]:
    """在本地 Plex 快照里找与短剧条目精确同名+同首播年的独立剧集（排除主系列与无关短片）。"""
    if subj.get("type") == "Movie" or not config.get("plex_url"):
        return []
    year = str(subj.get("date") or "")[:4]
    if not year:
        return []
    try:
        status, works = plex.snapshot(
            root, {**config, "data_dir": root}, with_works=True, cached_only=True
        )
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return []
    if status.get("state") != "ready" or not works:
        return []
    by_name = _build_or_get_index(status, works)[1]
    names = [
        n
        for n in (subj.get("title"), subj.get("original_title"), *(subj.get("aliases") or ()))
        if n
    ]
    found_ids: list[str] = []
    seen: set[str] = set()
    prefix = provider + ":"
    for name in names:
        for pw in by_name.get(("tv", fold(name), year), ()):
            for ident in pw.get("ids") or ():
                if str(ident).startswith(prefix):
                    sid = str(ident).split(":", 1)[1]
                    if sid not in main_ids and sid not in seen:
                        seen.add(sid)
                        found_ids.append(sid)
    result = []
    for sid in found_ids:
        try:
            result.append(metadata.get_work(config, provider, "tv", sid))
        except CatalogError:
            continue
    return result


def _plex_by_id_index(root, config):
    if not config.get("plex_url"):
        return None
    try:
        status, works = plex.snapshot(
            root, {**config, "data_dir": root}, with_works=True, cached_only=True
        )
    except Exception:
        log_swallowed(log, "读取 Plex 快照失败，按没有 Plex 数据处理")
        return None
    if status.get("state") != "ready" or not works:
        return None
    return _build_or_get_index(status, works)[0]


def _annotate_renumbering_on_item(
    root, config, provider: str, order: str, item: dict, *, plex_by_id=None
):
    """为候选条目附上 Plex 集号与当前元数据源集号的改号对照，发现旧号被新内容占用时标为待核对。"""
    work = item.get("work") or {}
    if work.get("kind") != "tv" or provider not in ("tmdb", "tvdb") or not config.get("plex_url"):
        return
    by_id = plex_by_id if plex_by_id is not None else _plex_by_id_index(root, config)
    if not by_id:
        return
    plex_works = by_id.get(("tv", f"{provider}:{work['source_id']}"), ())
    if not any(pw.get("episode_ids") for pw in plex_works):
        return
    try:
        episodes = metadata.get_episodes(config, provider, "tv", work["source_id"], order)
    except CatalogError:
        return
    renumbered = work_episode_renumbering(
        root, config, provider, "tv", work["source_id"], episodes
    )
    if not renumbered:
        return
    keys = set(item.get("keys") or ())
    touched = [
        entry
        for entry in renumbered
        if not keys or entry["plex_key"] in keys or entry["provider_key"] in keys
    ]
    if not touched:
        return
    item["episode_renumbering"] = touched
    if any(entry["plex_key"] in keys and entry["occupied_by_new_content"] for entry in touched):
        item["status"] = "review"
        for entry in touched:
            if entry["plex_key"] in keys and entry["occupied_by_new_content"]:
                item.setdefault("evidence", []).append(
                    f"Plex 现用 {entry['plex_key']}（单集 ID {entry['provider_episode_id']}）"
                    f"在当前元数据源为 {entry['provider_key']}，原 {entry['plex_key']} 已被新内容"
                    f"（ID {entry['occupying_episode_id']}）占用，请先确认映射"
                )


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
        for item in locked:
            _annotate_renumbering_on_item(root, config, provider, order, item)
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
        # 主系列特别篇映射同时检查 Plex 中是否存在同名独立短剧，保留原有归类并列展示。
        special_targets = [
            t
            for t in payload["targets"]
            if isinstance(t, dict) and t.get("type") == "tv" and t.get("season") == 0
        ]
        if special_targets:
            main_ids = {str(t["id"]) for t in special_targets if t.get("id") is not None}
            main_s00_eps: list[dict] = []
            for t in special_targets:
                if t.get("id") is None:
                    continue
                try:
                    all_eps = metadata.get_episodes(config, provider, "tv", str(t["id"]), order)
                    s_keys, _ = episode_keys([t], all_eps)
                    main_s00_eps.extend(e for e in all_eps if e.get("key") in set(s_keys))
                except CatalogError:
                    continue
            for standalone in _find_standalone_for_special(root, config, subj, provider, main_ids):
                if excluded_keys(rows, provider, order, "tv", standalone["source_id"]) is None:
                    continue
                cross = _cross_entry_compare(
                    root, config, subj, provider, order, standalone, main_s00_eps
                )
                candidates.append(
                    dict(
                        work=standalone,
                        order=order,
                        keys=cross["keys"],
                        status="suggested",
                        identity_match=False,
                        cross_entry=cross,
                        evidence=[
                            f"Plex 已有同名独立短剧（{cross['existing_count']}/{cross['expected_count']} 集在库，"
                            f"标题与日期相符 {cross['title_date_matched']} 集），确认后可与主系列特别篇共享覆盖状态"
                        ],
                    )
                )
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
        special_targets = [
            t
            for t in payload["targets"]
            if isinstance(t, dict) and t.get("type") == "tv" and t.get("season") == 0
        ]
        main_s00_eps_manual: list[dict] = []
        if source_id and special_targets:
            for t in special_targets:
                if t.get("id") is None:
                    continue
                try:
                    all_eps = metadata.get_episodes(config, provider, "tv", str(t["id"]), order)
                    s_keys, _ = episode_keys([t], all_eps)
                    main_s00_eps_manual.extend(e for e in all_eps if e.get("key") in set(s_keys))
                except CatalogError:
                    continue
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
            cross = None
            suggested_keys: list[str] = []
            if source_id and work["kind"] == "tv" and special_targets:
                cross = _cross_entry_compare(
                    root, config, subj, provider, order, work, main_s00_eps_manual
                )
                if cross["existing_count"] > 0 or cross["title_date_matched"] > 0:
                    suggested_keys = cross["keys"]
                    evidence.append(
                        f"独立短剧已有 {cross['existing_count']}/{cross['expected_count']} 集，"
                        f"标题与日期相符 {cross['title_date_matched']} 集"
                    )
            item = dict(
                work=work,
                order=order,
                keys=suggested_keys,
                status="suggested",
                evidence=evidence,
                identity_match=identity_match,
                **({"cross_entry": cross} if cross else {}),
            )
            candidates.append(item)
    combined = locked + candidates
    plex_by_id = _plex_by_id_index(root, config)
    if plex_by_id:
        for item in combined:
            _annotate_renumbering_on_item(
                root, config, provider, order, item, plex_by_id=plex_by_id
            )
    return _response(subj, combined, version)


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
