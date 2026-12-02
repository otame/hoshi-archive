"""Episode version ledger stored in media/operations.sqlite3 alongside writes and published."""

import json
import time
import uuid

from .core import token
from .subtitles import database

SOURCE_TIERS = {"tv": 0, "web": 1, "bdrip": 2, "remux": 3}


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
