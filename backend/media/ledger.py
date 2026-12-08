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
_EXPLICIT_STREAM_TAG_RE = re.compile(
    r"[\[【(]\s*(?:Baha|B[- ]?Global|BGlobal|ABEMA|Crunchyroll|CR|Viu|Netflix|NF|AMZN|DSNP|Bilibili|AT[- ]?X|BS11|TOKYO\s*MX)"
    r"(?:\s+(?:\d{3,4}[pi]|WEB|AAC|AVC|HEVC|MP4|CHT|CHS))?\s*[\]】)]"
    r"|(?<![a-z0-9])(?:B[- .]?Global|Crunchyroll|Hardsub)(?![a-z0-9])"
    r"|(?:简日|繁日|简体|繁体|简中|繁中|双语|雙語|中字)[内內]嵌|[内內]嵌字幕",
    re.IGNORECASE,
)
_EXPLICIT_BD_RE = re.compile(
    r"(?<![a-z0-9])(?:BD[- .]?Rip|Blu[- .]?ray[- .]?Rip|Blu[- .]?ray|BD[- .]?Box|(?:(?:BD|Blu[- .]?ray)[- .]?)?Remux)(?![a-z0-9])"
    r"|[\[【(]\s*BD(?:\s+(?:\d{3,4}[pi]|HEVC|AV1|[xh]\.?26[45]|Hi10P|10bit|Rip|Remux|Box))?\s*[\]】)]",
    re.IGNORECASE,
)
_BARE_BD_RE = re.compile(r"(?<![a-z0-9])BD(?![a-z0-9])", re.IGNORECASE)
_BD_ENCODE_SIG_RE = re.compile(
    r"(?<![a-z0-9])Ma(?:10p|444)[ ._-]?(?:\d{3,4}p|10p)(?![a-z0-9])",
    re.IGNORECASE,
)
_FLAC_TOKEN_RE = re.compile(r"(?<![a-z0-9])FLAC(?![a-z0-9])", re.IGNORECASE)
_TECH_QUALITY_RE = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|AV1|HEVC|[xh]\.?26[45]|Hi10P|10bit)(?![a-z0-9])",
    re.IGNORECASE,
)
_LEADING_GROUP_RE = re.compile(r"^\s*[\[【]([^\]】]{1,48})[\]】]\s*(?=\S)")
_SQUARE_TAG_RE = re.compile(r"\[([^\[\]]{1,120})\]|【([^【】]{1,120})】")
_JOINT_GROUP_SPLIT_RE = re.compile(r"\s*(?:[&+/×、|]|\s[xX]\s)\s*")
_LEADING_PLATFORM_TAG_RE = re.compile(
    r"^(?:Baha|B[- ]?Global|BGlobal|ABEMA|Crunchyroll|CR|Viu|Netflix|NF|AMZN|DSNP|Bilibili|AT[- ]?X|BS11|TOKYO\s*MX)"
    r"(?:\s+(?:\d{3,4}[pi]|WEB|AAC|AVC|HEVC|MP4|CHT|CHS))?$",
    re.IGNORECASE,
)
_SCENE_SUFFIX_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._]{0,40}$")
_SCENE_PREFIX_TAIL_RE = re.compile(
    r"(?:[\]\)]|(?<![a-z0-9])(?:BDRip|BluRay|HEVC|AV1|[xh]\.?26[45]|\d{3,4}p))$",
    re.IGNORECASE,
)
_WINDOWS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|//|\\\\)")
_MAX_CLASSIFY_LEN = 512
_KNOWN_BD_GROUPS = frozenset(
    {
        "vcbstudio",
        "moozzi2",
        "mozzi2",
        "airaws",
        "ankraws",
        "beatriceraws",
        "reinforce",
        "snowraws",
        "kawaiikaraws",
        "philosophyraws",
        "u2rip",
        "dbdraws",
        "youseiraws",
        "coalgirls",
        "thora",
        "ozc",
        "ozcanime",
        "lowpowerraws",
        "mawen1250",
    }
)
_KNOWN_WEB_GROUPS = frozenset(
    {
        "ani",
        "subsplease",
        "erairaws",
        "horriblesubs",
        "ncraws",
        "toonshub",
        "varyg",
    }
)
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


def library_versions(data_dir, collection_id):
    """Installed versions, plus episodes a BD release replaced (they count as BD in the library)."""
    with database(data_dir) as db:
        rows = db.execute(
            "SELECT * FROM episode_versions WHERE collection=? AND state='installed'",
            (str(collection_id),),
        ).fetchall()
        replaced = db.execute(
            """SELECT item, tier, created FROM replaced
               WHERE collection=? AND item NOT LIKE 'extra:%'""",
            (str(collection_id),),
        ).fetchall()
    found = {
        r["item"]: {
            "id": "",
            "target": r["item"],
            "tier": r["tier"] or "bdrip",
            "revision": 1,
            "release_group": "",
            "state": "replaced",
            "created": r["created"],
        }
        for r in replaced
    }
    found.update({r["target"]: _row_to_dict(r) for r in rows})
    return found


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
    """Strip a leading release-group bracket tag unless it is a source or platform tag."""
    match = _LEADING_GROUP_RE.match(text)
    if not match:
        return text
    inner = match.group(1).strip()
    if _PURE_SOURCE_TAG_RE.fullmatch(inner) or _LEADING_PLATFORM_TAG_RE.fullmatch(inner):
        return text
    return text[match.end() :]


def _normalize_group_token(value: str) -> str:
    cleaned = re.sub(r"[,，]\s*rev\d*$", "", str(value or "").strip(), flags=re.IGNORECASE)
    return re.sub(r"[\s_.-]+", "", unicodedata.normalize("NFKC", cleaned).casefold())


def _extract_scene_group_suffix(clean: str) -> str:
    """Bounded O(n) parser for trailing scene group tags like '...1080p-VCB-Studio.mkv'."""
    text = clean.rstrip()
    if not text:
        return ""
    dot = text.rfind(".")
    if 0 < dot < len(text) - 1:
        ext = text[dot + 1 :]
        if 2 <= len(ext) <= 5 and ext.isalnum():
            text = text[:dot]
    sep_idx = max(text.rfind("-"), text.rfind("–"))
    if sep_idx <= 0 or sep_idx >= len(text) - 1:
        return ""
    candidate = text[sep_idx + 1 :].strip()
    if not _SCENE_SUFFIX_TOKEN_RE.fullmatch(candidate):
        return ""
    before = text[:sep_idx].rstrip()
    if not before or not _SCENE_PREFIX_TAIL_RE.search(before):
        return ""
    return candidate


def _known_group_source(clean: str) -> str:
    """Infer bd/web from known single-tier release groups in square/CJK brackets or scene suffixes."""
    candidates: list[str] = []
    for match in _SQUARE_TAG_RE.finditer(clean):
        tag = match.group(1) or match.group(2) or ""
        for part in _JOINT_GROUP_SPLIT_RE.split(tag):
            norm = _normalize_group_token(part)
            if norm:
                candidates.append(norm)
    suffix = _extract_scene_group_suffix(clean)
    if suffix:
        norm = _normalize_group_token(suffix)
        if norm:
            candidates.append(norm)
    has_web = any(c in _KNOWN_WEB_GROUPS for c in candidates)
    has_bd = any(c in _KNOWN_BD_GROUPS for c in candidates)
    if has_web and not has_bd:
        return "web"
    if has_bd and not has_web:
        return "bd"
    return "unknown"


def classify_release_source_evidence(text) -> tuple[str, str]:
    """Classify one release title or path segment into ((disc|bd|web|unknown), (explicit|weak|none)).

    Explicit source markers (BDMV/ISO, WEB-DL/WEBRip/HDTV, BDRip/BluRay/Remux) always outrank
    weak heuristic signals (streaming platform tags, hardsub text, Ma10p/FLAC, group whitelists).
    """
    raw = str(text or "")
    if len(raw) > _MAX_CLASSIFY_LEN:
        raw = raw[:_MAX_CLASSIFY_LEN]
    clean = unicodedata.normalize("NFKC", raw).replace("_", " ").strip()
    if not clean:
        return "unknown", "none"
    body = _strip_leading_group(clean)
    # 1. Explicit strong markers (safe for RSS filtering, v2 swap gating, and workflow tiering).
    if _DISC_RE.search(body) or (
        _BLU_RAY_TOKEN_RE.search(body) and _ISO_TOKEN_RE.search(body)
    ):
        return "disc", "explicit"
    if _EXPLICIT_WEB_RE.search(body):
        return "web", "explicit"
    if _EXPLICIT_BD_RE.search(body):
        return "bd", "explicit"
    if _BARE_BD_RE.search(body) and _TECH_QUALITY_RE.search(body):
        return "bd", "explicit"
    # 2. Weak heuristic markers (for poster/Plex display; never alters operational download rules).
    if _EXPLICIT_STREAM_TAG_RE.search(body):
        return "web", "weak"
    if _BD_ENCODE_SIG_RE.search(body) or (
        _FLAC_TOKEN_RE.search(body) and _TECH_QUALITY_RE.search(body)
    ):
        return "bd", "weak"
    group_kind = _known_group_source(clean)
    if group_kind in {"bd", "web"}:
        return group_kind, "weak"
    return "unknown", "none"


def classify_release_source(text, *, explicit_only=False) -> str:
    """Classify a single release title or path segment into disc / bd / web / unknown.

    Never concatenates multiple path segments; preserves BDMV/ISO disc semantics and
    prevents leading group names from overriding explicit WEB markers.
    """
    kind, strength = classify_release_source_evidence(text)
    if explicit_only and strength != "explicit":
        return "unknown"
    return kind


def _is_windows_path(path_str: str) -> bool:
    return bool(_WINDOWS_PATH_RE.match(str(path_str or "").strip()))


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
    path_win = _is_windows_path(normalized_path)
    folded = normalized_path.casefold() if path_win else normalized_path
    for root in norm_roots:
        root_win = _is_windows_path(root)
        if path_win != root_win:
            continue
        prefix = (root.casefold() if path_win else root) + "/"
        if folded.startswith(prefix):
            return normalized_path[len(root) + 1 :]
    return normalized_path


def _inspect_path_evidence(
    text,
    *,
    roots=(),
    allow_parent=True,
    allow_grandparent=True,
    explicit_only=False,
) -> tuple[str, str]:
    """Inspect filename and permitted folder segments independently with strength precedence."""
    raw = str(text or "").strip()
    if not raw:
        return "unknown", "none"
    normalized_path = _strip_known_roots(raw.replace("\\", "/"), roots)
    if "/" not in normalized_path:
        kind, strength = classify_release_source_evidence(normalized_path)
        if explicit_only and strength != "explicit":
            return "unknown", "none"
        return kind, strength
    parts = [
        p
        for p in PurePosixPath(normalized_path).parts
        if p and p not in ("/", "\\") and not p.endswith(":")
    ]
    if not parts:
        return "unknown", "none"
    segments: list[str] = [parts[-1]]
    if allow_parent and len(parts) >= 2:
        parent = parts[-2]
        if parent.lower() not in _STOP_PARENTS:
            segments.append(parent)
            if (
                allow_grandparent
                and len(parts) >= 3
                and _CONTAINER_SUBFOLDER_RE.fullmatch(parent.strip())
            ):
                grandparent = parts[-3]
                if grandparent.lower() not in _STOP_PARENTS:
                    segments.append(grandparent)
    weak_match: tuple[str, str] | None = None
    for seg in segments:
        kind, strength = classify_release_source_evidence(seg)
        if strength == "explicit":
            return kind, strength
        if not explicit_only and strength == "weak" and weak_match is None:
            weak_match = (kind, strength)
    return weak_match if weak_match is not None else ("unknown", "none")


def _inspect_path_source(
    text, *, roots=(), allow_parent=True, allow_grandparent=True, explicit_only=False
) -> str:
    """Inspect filename and release folder segments independently (returns disc/bd/web/unknown)."""
    return _inspect_path_evidence(
        text,
        roots=roots,
        allow_parent=allow_parent,
        allow_grandparent=allow_grandparent,
        explicit_only=explicit_only,
    )[0]


def has_bd_or_disc_source(text, *, roots=()) -> bool:
    """Return True when a title or path carries an explicit BD, Remux, or disc marker."""
    return _inspect_path_evidence(text, roots=roots, explicit_only=True)[0] in {
        "bd",
        "disc",
    }


def classify_source_text(
    text, *, roots=(), allow_parent=True, allow_grandparent=True, explicit_only=False
) -> str:
    """Classify a release title or media file path into bd / web / unknown without cross-segment leaks."""
    kind = _inspect_path_source(
        text,
        roots=roots,
        allow_parent=allow_parent,
        allow_grandparent=allow_grandparent,
        explicit_only=explicit_only,
    )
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
    # Episodes a BD release replaced no longer count for the collection that lost them.
    replaced_by_cid: dict[str, set[str]] = {}
    ops_path = Path(data_dir) / "media" / "operations.sqlite3"
    if cids and ops_path.is_file():
        with database(data_dir) as db:
            for offset in range(0, len(cids), 400):
                chunk = cids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for r in db.execute(
                    f"""SELECT collection, item FROM replaced
                        WHERE collection IN ({placeholders}) AND item NOT LIKE 'extra:%'""",
                    chunk,
                ):
                    replaced_by_cid.setdefault(str(r["collection"]), set()).add(
                        str(r["item"])
                    )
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
        gone = {
            k
            for k in replaced_by_cid.get(cid, set())
            | {k for k, r in rows_by_key.items() if r.get("replaced")}
            if k not in installed_map
        }
        published_keys = sorted(
            set(installed_map.keys())
            | {k for k, r in rows_by_key.items() if r.get("published")}
            - gone
        )

        progress_raw = report.get("progress")
        report_pub = (
            int(progress_raw.get("published") or 0)
            if isinstance(progress_raw, dict)
            else 0
        )
        if gone:
            report_pub = max(0, report_pub - len(gone))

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
                    "episode_dests": {},
                }
            else:
                result[cid] = {
                    "installed_keys": [],
                    "published_count": 0,
                    "source_tier": None,
                    "episode_tiers": {},
                    "episode_dests": {},
                }
            continue

        episode_tiers: dict[str, str] = {}
        episode_dests: dict[str, str] = {}
        for key in published_keys:
            ev = installed_map.get(key)
            row = rows_by_key.get(key)
            dest_path = ""
            if ev and ev.get("dest"):
                dest_path = str(ev["dest"]).strip()
            elif row and row.get("destination"):
                dest_path = str(row["destination"]).strip()
            if dest_path:
                episode_dests[key] = dest_path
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
            "episode_dests": episode_dests,
        }
    return result


def collection_source_tiers(
    data_dir, collections, *, roots=()
) -> dict[str, str | None]:
    """Batch-resolve each collection's published source_tier without N+1 SQLite queries."""
    summaries = collection_library_summaries(data_dir, collections, roots=roots)
    return {cid: info["source_tier"] for cid, info in summaries.items()}
