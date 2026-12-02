"""Episode version ledger stored in media/operations.sqlite3 alongside writes and published."""

import json
import re
import sqlite3
import time
import unicodedata
import uuid
from pathlib import Path, PurePosixPath

from .core import token
from .subtitles import database

SOURCE_TIERS = {"tv": 0, "web": 1, "bdrip": 2, "remux": 3}
_STOP_PARENTS = frozenset(
    {"downloads", "tv shows", "movies", "media", "library", "tmp", "temp", "bangumi"}
)
_CONTAINER_SUBFOLDER_RE = re.compile(
    r"^(?:"
    r"season[ ._-]*\d{1,3}|s\d{1,2}|specials?|sps?|extras?|bonus|ovas?|oads?|"
    r"cds?|dis[ck]s?[ ._-]*\d{0,3}|vols?(?:ume)?s?[ ._-]*\d{0,3}|"
    r"episodes?|main|video|stream|bdmv"
    r")$",
    re.IGNORECASE,
)
_DISC_RE = re.compile(
    r"(?<![a-z0-9])(?:BDMV|BD[- .]?ISO|Blu[- .]?ray\s*ISO)(?![a-z0-9])|原[盤盘]",
    re.IGNORECASE,
)
_BLU_RAY_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:BD|Blu[- .]?ray)(?![a-z0-9])",
    re.IGNORECASE,
)
_ISO_TOKEN_RE = re.compile(r"(?<![a-z0-9])ISO(?![a-z0-9])", re.IGNORECASE)
_EXPLICIT_WEB_RE = re.compile(
    r"(?<![a-z0-9])(?:WEB[- .]?(?:DL|Rip)|TV[- .]?Rip|HDTV(?:Rip)?)(?![a-z0-9])"
    r"|[\[【(]\s*WEB(?:\s+(?:\d{3,4}[pi]|HEVC|AV1|[xh]\.?26[45]|Hi10P|10bit))?\s*[\]】)]"
    r"|(?<![a-z0-9])WEB[\s.]+(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|(?:AV1|HEVC|[xh]\.?26[45]|Hi10P)(?![a-z0-9]))",
    re.IGNORECASE,
)
_EXPLICIT_BD_RE = re.compile(
    r"(?<![a-z0-9])(?:BD[- .]?Rip|Blu[- .]?ray[- .]?Rip|Blu[- .]?ray|BD[- .]?Box|(?:(?:BD|Blu[- .]?ray)[- .]?)?Remux)(?![a-z0-9])"
    r"|[\[【(]\s*BD(?:\s+(?:\d{3,4}[pi]|HEVC|AV1|[xh]\.?26[45]|Hi10P|10bit|Rip|Remux|Box))?\s*[\]】)]",
    re.IGNORECASE,
)
_BARE_BD_RE = re.compile(r"(?<![a-z0-9])BD(?![a-z0-9])", re.IGNORECASE)
_TECH_QUALITY_RE = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|AV1|HEVC|[xh]\.?26[45]|Hi10P)(?![a-z0-9])",
    re.IGNORECASE,
)
_LEADING_GROUP_RE = re.compile(r"^\s*[\[【]([^\]】]{1,48})[\]】]\s*(?=\S)")
_PURE_SOURCE_TAG_RE = re.compile(
    r"^(?:BD|BDRip|BD-Rip|Blu[- .]?ray(?:\s*Rip)?|Remux|BDRemux|BDMV|BDISO|BD-Box|WEB|WEB[- .]?DL|WEBRip|TVRip|HDTV)"
    r"(?:[\s._-]+(?:\d{3,4}[pi]|HEVC|AV1|[xh]\.?26[45]|Hi10P|10bit|FLAC|AAC|EAC3))*$",
    re.IGNORECASE,
)


def legacy_version_id(collection_id, target):
    return f"legacy:{collection_id}:{target}"


def is_legacy_version_id(version_id):
    return not version_id or str(version_id).startswith("legacy:")


def new_version_id():
    return "ver:" + uuid.uuid4().hex


def candidate_version_id(collection_id, target, asset_id, source_path):
    """Deterministic version ID for a higher-tier candidate before and after publish."""
    return (
        "ver:"
        + token([str(collection_id), str(target), str(asset_id), str(source_path)])[:24]
    )


def tier_rank(tier):
    return SOURCE_TIERS.get(str(tier or "").lower(), -1)


def _row_to_dict(row):
    if row is None:
        return None
    data = dict(row)
    for field, fallback in (("sidecars", "[]"), ("subtitle_snapshot", "{}")):
        try:
            data[field] = json.loads(data.get(field) or fallback)
        except (ValueError, TypeError):
            data[field] = json.loads(fallback)
    return data


def active_version(db, collection_id, target):
    row = db.execute(
        "SELECT * FROM episode_versions WHERE collection=? AND target=? AND state='installed'",
        (str(collection_id), str(target)),
    ).fetchone()
    return _row_to_dict(row)


def active_versions(data_dir, collection_id):
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT * FROM episode_versions WHERE collection=? AND state='installed'",
            (str(collection_id),),
        ).fetchall()
    return {r["target"]: _row_to_dict(r) for r in rows}


def record_installed_version(
    db,
    collection_id,
    target,
    *,
    source,
    dest,
    tier="unknown",
    revision=1,
    release_group="",
    transfer_id="",
    source_stamp="",
    sidecars=(),
    subtitle_snapshot=None,
    version_id=None,
    now=None,
):
    """Upsert the currently installed episode version inside the caller's operations transaction."""
    cid, key = str(collection_id), str(target)
    stamp_now = float(time.time() if now is None else now)
    sidecars_json = json.dumps(list(sidecars or ()), ensure_ascii=False, separators=(",", ":"))
    sub_json = json.dumps(
        subtitle_snapshot if isinstance(subtitle_snapshot, dict) else {},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    existing = db.execute(
        "SELECT * FROM episode_versions WHERE collection=? AND target=? AND state='installed'",
        (cid, key),
    ).fetchone()
    if existing:
        if not version_id or existing["id"] == str(version_id):
            effective_tier = (
                tier
                if tier and tier != "unknown"
                else (existing["tier"] or "unknown")
            )
            effective_group = release_group or existing["release_group"] or ""
            effective_transfer = transfer_id or existing["transfer_id"] or ""
            db.execute(
                """UPDATE episode_versions
                   SET tier=?, revision=?, release_group=?, transfer_id=?,
                       source=?, source_stamp=?, dest=?, sidecars=?,
                       subtitle_snapshot=?, updated=?
                   WHERE id=?""",
                (
                    effective_tier,
                    int(revision or existing["revision"] or 1),
                    effective_group,
                    effective_transfer,
                    str(source),
                    str(source_stamp or existing["source_stamp"] or ""),
                    str(dest),
                    sidecars_json,
                    sub_json,
                    stamp_now,
                    existing["id"],
                ),
            )
            return existing["id"]
        db.execute(
            "UPDATE episode_versions SET state='superseded', updated=? WHERE id=?",
            (stamp_now, existing["id"]),
        )
    vid = str(version_id) if version_id else legacy_version_id(cid, key)
    prior_same_id = db.execute(
        "SELECT 1 FROM episode_versions WHERE id=?", (vid,)
    ).fetchone()
    if prior_same_id and not version_id:
        vid = new_version_id()
    db.execute(
        """INSERT OR REPLACE INTO episode_versions(
               id, collection, target, tier, revision, release_group,
               transfer_id, source, source_stamp, dest, sidecars,
               subtitle_snapshot, state, pinned_tier, created, updated
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'installed','',?,?)""",
        (
            vid,
            cid,
            key,
            tier or "unknown",
            int(revision or 1),
            release_group or "",
            transfer_id or "",
            str(source),
            str(source_stamp or ""),
            str(dest),
            sidecars_json,
            sub_json,
            stamp_now,
            stamp_now,
        ),
    )
    return vid


def update_installed_dest(db, collection_id, old_dest, new_dest, *, now=None):
    stamp_now = float(time.time() if now is None else now)
    db.execute(
        """UPDATE episode_versions
           SET dest=?, updated=?
           WHERE collection=? AND dest=? AND state='installed'""",
        (str(new_dest), stamp_now, str(collection_id), str(old_dest)),
    )


def version_summary(data_dir, collection_id):
    items = active_versions(data_dir, collection_id)
    return {
        key: {
            "version_id": item["id"],
            "tier": item["tier"],
            "revision": item["revision"],
            "state": item["state"],
        }
        for key, item in items.items()
    }


def _json_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def normalize_source_tier(tier) -> str:
    """Collapse raw release tiers into unified library categories: bd / web / mixed / unknown."""
    value = re.sub(r"[\s._-]+", "", str(tier or "").strip().lower())
    if value in {
        "bd",
        "bdrip",
        "bluray",
        "blurayrip",
        "remux",
        "bdremux",
        "blurayremux",
    }:
        return "bd"
    if value in {"web", "webdl", "webrip", "tv", "tvrip", "hdtv", "hdtvrip"}:
        return "web"
    if value == "mixed":
        return "mixed"
    return "unknown"


def _strip_leading_group(text: str) -> str:
    """Strip a leading release-group bracket tag unless it is itself a pure source tag."""
    match = _LEADING_GROUP_RE.match(text)
    if not match:
        return text
    inner = match.group(1).strip()
    if _PURE_SOURCE_TAG_RE.fullmatch(inner):
        return text
    return text[match.end() :]


def classify_release_source(text) -> str:
    """Classify a single release title or path segment into disc / bd / web / unknown.

    Never concatenates multiple path segments; preserves BDMV/ISO disc semantics and
    prevents leading group names from overriding explicit WEB markers.
    """
    clean = unicodedata.normalize("NFKC", str(text or "")).replace("_", " ").strip()
    if not clean:
        return "unknown"
    body = _strip_leading_group(clean)
    if _DISC_RE.search(body) or (
        _BLU_RAY_TOKEN_RE.search(body) and _ISO_TOKEN_RE.search(body)
    ):
        return "disc"
    if _EXPLICIT_WEB_RE.search(body):
        return "web"
    if _EXPLICIT_BD_RE.search(body):
        return "bd"
    if _BARE_BD_RE.search(body) and _TECH_QUALITY_RE.search(body):
        return "bd"
    return "unknown"


def _strip_known_roots(normalized_path: str, roots) -> str:
    if not roots:
        return normalized_path
    norm_roots = sorted(
        {
            str(r).strip().replace("\\", "/").rstrip("/")
            for r in roots
            if r and str(r).strip()
        },
        key=len,
        reverse=True,
    )
    folded = normalized_path.casefold()
    for root in norm_roots:
        prefix = root.casefold() + "/"
        if folded.startswith(prefix):
            return normalized_path[len(root) + 1 :]
    return normalized_path


def _inspect_path_source(text, *, roots=()) -> str:
    """Inspect filename and release folder segments independently (returns disc/bd/web/unknown)."""
    raw = str(text or "").strip()
    if not raw:
        return "unknown"
    normalized_path = _strip_known_roots(raw.replace("\\", "/"), roots)
    if "/" not in normalized_path:
        return classify_release_source(normalized_path)
    parts = [
        p
        for p in PurePosixPath(normalized_path).parts
        if p and p not in ("/", "\\") and not p.endswith(":")
    ]
    if not parts:
        return "unknown"
    # 1. Filename itself always takes priority.
    file_kind = classify_release_source(parts[-1])
    if file_kind != "unknown":
        return file_kind
    # 2. Immediate parent directory (e.g. release folder or Season folder).
    if len(parts) < 2:
        return "unknown"
    parent = parts[-2]
    if parent.lower() in _STOP_PARENTS:
        return "unknown"
    parent_kind = classify_release_source(parent)
    if parent_kind != "unknown":
        return parent_kind
    # 3. Grandparent directory ONLY when immediate parent is a season/disc/container subfolder.
    if len(parts) >= 3 and _CONTAINER_SUBFOLDER_RE.fullmatch(parent.strip()):
        grandparent = parts[-3]
        if grandparent.lower() in _STOP_PARENTS:
            return "unknown"
        grand_kind = classify_release_source(grandparent)
        if grand_kind != "unknown":
            return grand_kind
    return "unknown"


def has_bd_or_disc_source(text, *, roots=()) -> bool:
    """Return True when a title or path carries an explicit BD, Remux, or disc marker."""
    return _inspect_path_source(text, roots=roots) in {"bd", "disc"}


def classify_source_text(text, *, roots=()) -> str:
    """Classify a release title or media file path into bd / web / unknown without cross-segment leaks."""
    kind = _inspect_path_source(text, roots=roots)
    return kind if kind in {"bd", "web"} else "unknown"


def summarize_tier(tiers) -> str | None:
    """Summarize published episode tiers into bd / web / mixed / unknown / None."""
    normalized = [normalize_source_tier(t) for t in tiers if t is not None]
    if not normalized:
        return None
    has_bd = any(t in {"bd", "mixed"} for t in normalized)
    has_web = any(t in {"web", "mixed"} for t in normalized)
    if has_bd and has_web:
        return "mixed"
    if has_bd:
        return "bd"
    if has_web:
        return "web"
    return "unknown"


def _load_transfer_metadata(data_dir, transfer_ids: set[str]) -> dict[str, dict]:
    """Read transfer title/tier metadata from existing transfer SQLite databases without creating files."""
    if not transfer_ids or not data_dir:
        return {}
    folder = Path(data_dir)
    found: dict[str, dict] = {}
    tids = sorted(transfer_ids)
    for name in ("transfer.sqlite3", "transfer-demo.sqlite3"):
        path = folder / name
        if not path.is_file():
            continue
        conn = None
        try:
            conn = sqlite3.connect(path, timeout=5)
            conn.row_factory = sqlite3.Row
            cols = {
                r[1] for r in conn.execute("PRAGMA table_info(transfers)").fetchall()
            }
            if "id" not in cols or "title" not in cols:
                continue
            tier_col = "tier" if "tier" in cols else "'unknown' AS tier"
            for offset in range(0, len(tids), 400):
                chunk = tids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, title, {tier_col} FROM transfers WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    found.setdefault(
                        str(r["id"]),
                        {
                            "id": str(r["id"]),
                            "title": r["title"] or "",
                            "tier": r["tier"] or "unknown",
                        },
                    )
        except sqlite3.Error:
            continue
        finally:
            if conn is not None:
                conn.close()
    return found


def collection_library_summaries(
    data_dir, collections, *, roots=()
) -> dict[str, dict]:
    """Batch-resolve published keys, counts, and per-episode source tiers without N+1 queries."""
    cols = list(collections or ())
    if not cols:
        return {}
    cids = [str(c["id"]) for c in cols if c.get("id")]
    installed_by_cid: dict[str, dict[str, dict]] = {}
    proofs_by_cid: dict[str, list[tuple[str, dict]]] = {}
    ops_path = Path(data_dir) / "media" / "operations.sqlite3"
    if cids and ops_path.is_file():
        with database(data_dir) as db:
            for offset in range(0, len(cids), 400):
                chunk = cids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"""SELECT collection, target, tier, source, dest, transfer_id
                        FROM episode_versions
                        WHERE state='installed' AND collection IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for r in rows:
                    installed_by_cid.setdefault(str(r["collection"]), {})[
                        str(r["target"])
                    ] = dict(r)
                proof_rows = db.execute(
                    f"""SELECT collection, id, result
                        FROM requests
                        WHERE state='done' AND id LIKE 'source-proof:%'
                          AND collection IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for pr in proof_rows:
                    tid = str(pr["id"])[len("source-proof:") :]
                    if not tid:
                        continue
                    payload = _json_dict(pr["result"])
                    if payload:
                        proofs_by_cid.setdefault(str(pr["collection"]), []).append(
                            (tid, payload)
                        )

    # Collect referenced transfer IDs that might not exist in report["transfers"].
    parsed_reports: dict[str, dict] = {}
    report_transfers_by_cid: dict[str, dict[str, dict]] = {}
    missing_transfer_ids: set[str] = set()
    for col in cols:
        cid = str(col["id"])
        report = _json_dict(col.get("report"))
        parsed_reports[cid] = report
        tmap = {
            str(t["id"]): t
            for t in (report.get("transfers") or [])
            if isinstance(t, dict) and t.get("id")
        }
        report_transfers_by_cid[cid] = tmap
        for ev in installed_by_cid.get(cid, {}).values():
            tid = str(ev.get("transfer_id") or "").strip()
            if tid and (tid not in tmap or not tmap[tid].get("tier")):
                missing_transfer_ids.add(tid)
        for tid, _ in proofs_by_cid.get(cid, ()):
            if tid and (tid not in tmap or not tmap[tid].get("tier")):
                missing_transfer_ids.add(tid)
        for r in report.get("rows") or []:
            if isinstance(r, dict):
                rtid = str(r.get("transfer_id") or "").strip()
                if rtid and (rtid not in tmap or not tmap[rtid].get("tier")):
                    missing_transfer_ids.add(rtid)

    db_transfers = _load_transfer_metadata(data_dir, missing_transfer_ids)

    result: dict[str, dict] = {}
    for col in cols:
        cid = str(col["id"])
        kind = str(col.get("kind") or "archive")
        col_roots = list(roots or ())
        if col.get("library_root"):
            col_roots.append(str(col["library_root"]))
        report = parsed_reports[cid]
        report_rows = report.get("rows")
        if not isinstance(report_rows, list):
            report_rows = []
        rows_by_key = {
            str(r["key"]): r
            for r in report_rows
            if isinstance(r, dict) and r.get("key")
        }
        transfers_by_id = {**db_transfers, **report_transfers_by_cid[cid]}
        # Merge db tier into report transfer if report transfer came from older public_transfer without tier.
        for tid, db_tr in db_transfers.items():
            if tid in transfers_by_id and not transfers_by_id[tid].get("tier"):
                transfers_by_id[tid] = {**db_tr, **transfers_by_id[tid], "tier": db_tr.get("tier")}

        def _transfer_tier(tid: str) -> str:
            tr = transfers_by_id.get(tid)
            if not tr:
                return "unknown"
            t_val = normalize_source_tier(tr.get("tier"))
            if t_val == "unknown":
                t_val = classify_source_text(tr.get("title"), roots=col_roots)
            return t_val

        proofs = proofs_by_cid.get(cid, ())

        def _proof_tids_for(key: str, ev: dict | None) -> list[str]:
            exact: list[str] = []
            by_key: list[str] = []
            ev_source = str((ev or {}).get("source") or "")
            ev_dest = str((ev or {}).get("dest") or "")
            for tid, payload in proofs:
                covered = payload.get("covered")
                dests = payload.get("destinations")
                outputs = payload.get("outputs")
                matched_exact = False
                if ev_source and (
                    (isinstance(covered, dict) and ev_source in covered)
                    or (isinstance(dests, dict) and ev_source in dests)
                ):
                    matched_exact = True
                elif ev_dest and isinstance(outputs, dict) and ev_dest in outputs:
                    matched_exact = True
                if matched_exact and tid not in exact:
                    exact.append(tid)
                pkeys = payload.get("keys")
                if isinstance(pkeys, list) and key in pkeys and tid not in by_key:
                    by_key.append(tid)
            if exact:
                return exact
            # Only use key-level historical receipt when a single transfer covered that key.
            return by_key if len(by_key) == 1 else []

        installed_map = installed_by_cid.get(cid, {})
        published_keys = sorted(
            set(installed_map.keys())
            | {k for k, r in rows_by_key.items() if r.get("published")}
        )

        progress_raw = report.get("progress")
        report_pub = (
            int(progress_raw.get("published") or 0)
            if isinstance(progress_raw, dict)
            else 0
        )

        if not published_keys:
            if report_pub > 0:
                saved_tier = report.get("source_tier")
                if saved_tier in {"bd", "web", "mixed", "unknown"}:
                    fallback = saved_tier
                elif kind == "tracking":
                    fallback = "web"
                else:
                    fallback = "unknown"
                result[cid] = {
                    "installed_keys": [],
                    "published_count": report_pub,
                    "source_tier": fallback,
                    "episode_tiers": {},
                }
            else:
                result[cid] = {
                    "installed_keys": [],
                    "published_count": 0,
                    "source_tier": None,
                    "episode_tiers": {},
                }
            continue

        episode_tiers: dict[str, str] = {}
        for key in published_keys:
            ev = installed_map.get(key)
            row = rows_by_key.get(key)
            row_trusted = bool(
                row
                and row.get("published")
                and row.get("status") != "mapping_conflict"
                and (
                    not ev
                    or not ev.get("source")
                    or not row.get("source")
                    or str(row.get("source")) == str(ev.get("source"))
                    or row.get("mapping") == "previous"
                )
            )
            tier = "unknown"
            # 1. Installed version ledger (explicit tier -> installed source path).
            if ev:
                tier = normalize_source_tier(ev.get("tier"))
                if tier == "unknown" and ev.get("source"):
                    tier = classify_source_text(ev.get("source"), roots=col_roots)
            # 2. Trusted published report row (explicit tier -> actual published source path).
            if tier == "unknown" and row_trusted:
                tier = normalize_source_tier(row.get("tier"))
                if tier == "unknown" and (row.get("source") or row.get("relative")):
                    tier = classify_source_text(
                        row.get("source") or row.get("relative"), roots=col_roots
                    )
            # 3. Explicitly linked transfer for THIS episode (never whole-collection or multi-candidate).
            if tier == "unknown":
                linked_tids: list[str] = []
                if ev and ev.get("transfer_id"):
                    linked_tids.append(str(ev["transfer_id"]))
                if row_trusted and row.get("transfer_id"):
                    rtid = str(row["transfer_id"])
                    if rtid not in linked_tids:
                        linked_tids.append(rtid)
                for ptid in _proof_tids_for(key, ev):
                    if ptid not in linked_tids:
                        linked_tids.append(ptid)
                if (
                    not linked_tids
                    and row_trusted
                    and row.get("mapping") != "previous"
                ):
                    cov = [
                        str(t)
                        for t in (row.get("covering_transfers") or [])
                        if t
                    ]
                    if len(cov) == 1:
                        linked_tids.append(cov[0])
                for tid in linked_tids:
                    t_val = _transfer_tier(tid)
                    if t_val != "unknown":
                        tier = t_val
                        break
            # 4. Only after per-episode evidence is exhausted, tracking defaults to WEB.
            if tier == "unknown" and kind == "tracking":
                tier = "web"
            episode_tiers[key] = tier

        result[cid] = {
            "installed_keys": published_keys,
            "published_count": max(len(published_keys), report_pub),
            "source_tier": summarize_tier(episode_tiers.values()),
            "episode_tiers": episode_tiers,
        }
    return result


def collection_source_tiers(
    data_dir, collections, *, roots=()
) -> dict[str, str | None]:
    """Batch-resolve each collection's published source_tier without N+1 SQLite queries."""
    summaries = collection_library_summaries(data_dir, collections, roots=roots)
    return {cid: info["source_tier"] for cid, info in summaries.items()}
